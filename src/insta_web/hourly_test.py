"""TEST-ONLY hourly refresh of seven clearly named columns in one designated test spreadsheet.

Every hour (inside the existing worker cycle) the posts linked in that sheet get a fresh insights
capture. Instagram media insights are LIFETIME only (no hourly breakdown exists), so we write:
    Lifetime Views (latest) | Lifetime Reach (latest, estimated) | Lifetime Interactions (latest)
    | Lifetime Captured At (UTC)
    | Views Change Since Previous Capture | Interactions Change Since Previous Capture
    | Previous Capture At (UTC)
A change is the current lifetime value minus the most recent EARLIER successful snapshot of the
same post and metric (any run). It is not "activity during the last hour": Meta data can lag up
to 48 h, revisions can make it negative (kept as-is), and the interval is whatever lies between
the two captures. Reach is a unique-user estimate, so no reach change is computed. A missing
current or previous value is written as "n/a", never 0.
The mapped 7-day columns (S/T/U) are never read for writing and never touched here; genuine 7-day
values still go only through the reviewed, guarded apply.

Isolation (all must hold, checked on every run):
- HOURLY_TEST_SHEET_ID is set (empty = feature off) and is the ONLY spreadsheet ever written.
- That spreadsheet is connected in the app as a test copy, not protected, mapped, and both its
  stored title and its live title contain "test".
- All seven headers are found exactly in the header row (old or renamed headers block every
  write); a column that is mapped, holds a
  formula, or whose header changed is never written.
- Each write re-reads the row's post link and skips the row if it no longer points to the post.
Writes are idempotent (unchanged values are not re-sent), read back and audited.
"""
import logging
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from insta_sync.errors import SheetsError

from . import audit
from . import ingestion as ing
from . import links as lk
from . import models as m
from . import sources as src_svc
from .db import as_utc, utcnow
from .sheet_inspect import HOURLY_TEST_HEADERS, col_letter, normalize_header
from .security import redact

log = logging.getLogger("insta_web.hourly_test")
MAX_ROWS = 25            # bound API use: at most this many linked rows per run
UNAVAILABLE = "n/a"      # written when Meta returns no value for a metric (never a guessed number)
METRIC_KEYS = ("views", "reach", "total_interactions")


@dataclass
class RowResult:
    row: int
    shortcode: str
    status: str                      # written | unchanged | skipped | failed
    values: dict = field(default_factory=dict)
    detail: str = ""


@dataclass
class SyncResult:
    status: str                      # off | blocked | completed | partial | failed
    spreadsheet_id: str = ""
    tab: str = ""
    detail: str = ""
    rows: list = field(default_factory=list)


def _blocked(sid: str, reason: str, tab: str = "") -> SyncResult:
    return SyncResult("blocked", sid, tab, reason)


def _num(v):
    return int(v) if float(v).is_integer() else v


def _fmt_ts(at) -> str:
    return as_utc(at).strftime("%Y-%m-%d %H:%M UTC")


def _ok(s) -> bool:
    return s is not None and s.status == m.SNAP_OK and s.value is not None


def _previous(db: Session, media_id: int, metric: str, before) -> m.MetricSnapshot | None:
    """Most recent earlier successful snapshot of this post and metric (from any run)."""
    return db.scalar(select(m.MetricSnapshot).where(
        m.MetricSnapshot.media_id == media_id, m.MetricSnapshot.metric == metric,
        m.MetricSnapshot.status == m.SNAP_OK, m.MetricSnapshot.value.is_not(None),
        m.MetricSnapshot.captured_at < before).order_by(m.MetricSnapshot.captured_at.desc(),
                                                        m.MetricSnapshot.id.desc()).limit(1))


def row_values(db: Session, run_id: int, media_id: int) -> dict:
    """The seven column values for one post: this run's lifetime capture plus the change
    versus the previous successful capture of views and total_interactions (none for reach)."""
    got = {s.metric: s for s in db.scalars(select(m.MetricSnapshot).where(
        m.MetricSnapshot.run_id == run_id, m.MetricSnapshot.media_id == media_id))}
    out = {k: (_num(got[k].value) if _ok(got.get(k)) else UNAVAILABLE) for k in METRIC_KEYS}
    captured = next((s.captured_at for s in got.values() if s.captured_at), None)
    out["captured_at"] = _fmt_ts(captured) if captured else UNAVAILABLE
    prev_times = {}
    for metric, key in (("views", "views_change"), ("total_interactions", "interactions_change")):
        cur = got.get(metric)
        prev = _previous(db, media_id, metric, cur.captured_at) if _ok(cur) else None
        if prev is None:
            out[key] = UNAVAILABLE
        else:
            out[key] = _num(cur.value - prev.value)   # negative kept: Meta revised the counter
            prev_times[metric] = _fmt_ts(prev.captured_at)
    times = sorted(set(prev_times.values()))
    if not times:
        out["previous_captured_at"] = UNAVAILABLE
    elif len(times) == 1:
        out["previous_captured_at"] = times[0]
    else:
        out["previous_captured_at"] = (f"views {prev_times.get('views', UNAVAILABLE)}; "
                                       f"interactions {prev_times.get('total_interactions', UNAVAILABLE)}")
    return out


def find_columns(headers: list) -> dict:
    """{key: 0-based column index} for the seven test headers (exact, normalized)."""
    found = {}
    for i, h in enumerate(headers):
        key = HOURLY_TEST_HEADERS.get(normalize_header(h))
        if key and key not in found:
            found[key] = i
    return found


def run(db: Session, cipher, settings, graph_factory, reader_factory, writer_factory, now=None) -> SyncResult:
    sid = settings.hourly_test_sheet_id
    if not sid:
        return SyncResult("off")
    now = now or utcnow()
    sources = list(db.scalars(select(m.SheetSource).where(m.SheetSource.spreadsheet_id == sid)))
    if len(sources) != 1:
        return _record(db, _blocked(sid, "the test spreadsheet must be connected in the app exactly once "
                                         f"(found {len(sources)})"))
    source = sources[0]
    tab = source.tab_name
    if not source.is_test_copy or source.protected:
        return _record(db, _blocked(sid, "spreadsheet is not connected as a test copy", tab))
    if source.status != "mapped":
        return _record(db, _blocked(sid, f"sheet mapping status is '{source.status}', not 'mapped'", tab))
    if "test" not in (source.spreadsheet_title or "").lower():
        return _record(db, _blocked(sid, "stored spreadsheet title does not contain 'test'", tab))
    maps = src_svc.mappings(db, source.id)
    if "live_link" not in maps:
        return _record(db, _blocked(sid, "no post-link column is mapped", tab))

    try:
        reader = reader_factory(sid)
        live_title = reader.metadata().get("title", "")
        if "test" not in live_title.lower():
            return _record(db, _blocked(sid, "live spreadsheet title does not contain 'test'", tab))
        grid = reader.read_grid(tab, "FORMULA")
    except SheetsError as e:
        return _record(db, SyncResult("failed", sid, tab, f"could not read the sheet: {redact(str(e))[:200]}"))

    hdr = (source.header_row or 1) - 1
    headers = grid[hdr] if hdr < len(grid) else []
    cols = find_columns(headers)
    if set(cols) != set(HOURLY_TEST_HEADERS.values()):
        missing = sorted(set(HOURLY_TEST_HEADERS) - {normalize_header(h) for h in headers})
        return _record(db, _blocked(sid, f"hourly columns missing from the header row: {missing}", tab))
    mapped_idx = {mp.column_index for mp in maps.values()}
    if mapped_idx & set(cols.values()):
        return _record(db, _blocked(sid, "an hourly column is also a mapped column; refusing", tab))

    link_idx = maps["live_link"].column_index
    link_letter = maps["live_link"].column_letter
    rows = []
    for r in range(hdr + 1, len(grid)):
        cell = grid[r][link_idx] if link_idx < len(grid[r]) else ""
        if str(cell or "").strip():
            rows.append((r + 1, str(cell), ""))
    matched = [x for x in lk.match_rows(db, source.client_id, rows) if x.status == lk.MATCHED and not x.duplicate]
    matched = matched[:MAX_ROWS]
    if not matched:
        return _record(db, SyncResult("completed", sid, tab, "no linked row matches a connected post"))

    # Fresh insights for the matched posts (one targeted run per account; snapshots append-only).
    runs = {}
    by_account: dict[int, list] = {}
    for x in matched:
        by_account.setdefault(x.account_id, []).append(x.media_id)
    for acc_id, media_ids in by_account.items():
        acc = db.get(m.InstagramAccount, acc_id)
        if acc is None or not acc.enabled:
            continue
        media_rows = [db.get(m.Media, i) for i in sorted(set(media_ids))]
        run_ = ing.run_milestone_capture(db, cipher, acc, graph_factory, media_rows,
                                         trigger=ing.TRIGGER_HOURLY_TEST, now=now)
        runs[acc_id] = run_

    letters = {k: col_letter(i + 1) for k, i in cols.items()}
    result = SyncResult("completed", sid, tab)
    plan = {}
    for x in matched:
        run_ = runs.get(x.account_id)
        if run_ is None or run_.status == m.RUN_FAILED:
            result.rows.append(RowResult(x.row, x.shortcode, "failed",
                                         detail=(run_.error_summary if run_ else "account disabled") or "fetch failed"))
            continue
        plan[x.row] = (x, row_values(db, run_.id, x.media_id))

    if plan:
        writer = writer_factory(sid)
        hdr_cells = {f"{letters[k]}{hdr + 1}": k for k in letters}
        cells = list(hdr_cells)
        for row in plan:
            cells += [f"{letters[k]}{row}" for k in letters] + [f"{link_letter}{row}"]
        try:
            current = writer.read_cells(tab, cells)
        except SheetsError as e:
            return _record(db, SyncResult("failed", sid, tab, f"could not re-read cells: {redact(str(e))[:200]}"))
        changed = [c for c, k in hdr_cells.items()
                   if HOURLY_TEST_HEADERS.get(normalize_header((current.get(c) or (None, None))[0])) != k]
        if changed:
            return _record(db, _blocked(sid, f"hourly header changed in {', '.join(sorted(changed))}", tab))
        updates, row_cells = {}, {}
        for row, (x, vals) in plan.items():
            link_now = (current.get(f"{link_letter}{row}") or (None, None))[0]
            if lk.parse_instagram_url(link_now).shortcode != x.shortcode:
                result.rows.append(RowResult(row, x.shortcode, "skipped", detail="row's post link changed"))
                continue
            formulas = [k for k in letters if (current.get(f"{letters[k]}{row}") or (None, None))[1]]
            if formulas:
                result.rows.append(RowResult(row, x.shortcode, "skipped",
                                             detail=f"formula in hourly cell(s) {formulas}; never overwritten"))
                continue
            row_updates = {}
            for k, v in vals.items():
                cell = f"{letters[k]}{row}"
                if str((current.get(cell) or (None, None))[0]) != str(v):
                    row_updates[cell] = v
            # Timestamp alone changing is still a fresh sync; only skip when nothing changed at all.
            updates.update(row_updates)
            row_cells[row] = row_updates
            result.rows.append(RowResult(row, x.shortcode, "written" if row_updates else "unchanged", vals))
        if updates:
            try:
                writer.write_cells(tab, updates)
                back = writer.read_cells(tab, list(updates))
            except SheetsError as e:
                for rr in result.rows:
                    if rr.status == "written":
                        rr.status, rr.detail = "failed", f"write failed: {redact(str(e))[:200]}"
                return _record(db, result, "failed", "write or read-back failed; safe to retry next hour")
            for rr in result.rows:
                if rr.status != "written":
                    continue
                bad = [c for c, v in row_cells[rr.row].items() if str((back.get(c) or (None, None))[0]) != str(v)]
                if bad:
                    rr.status, rr.detail = "failed", f"read-back differs in {', '.join(bad)}"
    if any(rr.status == "failed" for rr in result.rows):
        result.status = "partial" if any(rr.status in ("written", "unchanged") for rr in result.rows) else "failed"
    return _record(db, result)


def _record(db: Session, result: SyncResult, status: str | None = None, detail: str | None = None) -> SyncResult:
    if status:
        result.status = status
    if detail:
        result.detail = detail
    rows = [" ".join([f"row {r.row}", r.shortcode, r.status] + [f"{k}={v}" for k, v in r.values.items()]
                     + ([r.detail] if r.detail else [])) for r in result.rows]
    log.info("Hourly test sync %s: sheet %s tab %r rows %s %s", result.status, result.spreadsheet_id,
             result.tab, rows, result.detail)
    audit.record(db, "sheet.hourly_test_sync", actor_label="worker", entity_type="spreadsheet",
                 outcome="ok" if result.status == "completed" else result.status,
                 details={"spreadsheet_id": result.spreadsheet_id, "tab": result.tab, "detail": result.detail,
                          "rows": rows})
    return result
