"""General automatic sheet synchronization (one connected sheet tab per run).

Each run: lock the sheet -> validate mapping/header -> read the link column -> match links to
this client's posts (bounded discovery for unmatched links) -> refresh lifetime insights of the
matched posts when stale -> decide every mapped cell -> dry run, or write + re-read + verify ->
record per-row/per-cell outcomes -> schedule the next run -> release the lock.

Only explicitly linked rows are touched; posts are never appended. Writes happen ONLY when the
sheet is approved for writing (sync_mode 'write', approved for the current header layout, test
copy in this milestone) AND the global SHEETS_WRITE_ENABLED switch is on; otherwise the run is a
dry run that records exactly what would change.

Field policies:
- 7-day fields (S/T/U etc.): the same decision as the manual preview (planner.decide_7d); written
  only into BLANK cells, only when the sheet's auto 7-day setting is on. Never overwritten.
- Lifetime/previous/change/timestamp fields: refreshed each sync ('refresh') or only into blank
  cells ('fill_blank'), per the sheet's lifetime policy. A missing lifetime value never
  replaces a cell; previous/change cells show "n/a" when no comparable capture exists.
- Formula cells are never written; a header change blocks the run until the mapping is
  re-confirmed.
"""
import logging
import os
import socket
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from insta_sync.errors import SheetsError

from . import audit
from . import ingestion as ing
from . import links as lk
from . import metric_history as mh
from . import milestones as ms
from . import models as m
from . import planner as pl
from . import sheet_inspect as si
from . import sources as src_svc
from .db import as_utc, utcnow
from .security import redact

log = logging.getLogger("insta_web.sheet_sync")

INTERVALS = {60: "Every hour", 360: "Every 6 hours", 720: "Every 12 hours", 1440: "Every 24 hours"}
DEFAULT_INTERVAL = 360
LIFETIME_POLICIES = {"refresh": "Refresh every sync", "fill_blank": "Only fill blank cells"}
LOCK_TTL = timedelta(minutes=30)
DISCOVERY_COOLDOWN = timedelta(minutes=15)   # per account
LIFETIME_MAX_AGE = timedelta(minutes=55)     # refresh a linked post's insights if older than this
DRY_RUN_VALID_FOR = timedelta(days=7)        # approval needs a dry run at most this old
MAX_LINK_ROWS = 2000
MAX_REFRESH_PER_SYNC = 200
WRITE_BATCH = 200
INTERRUPTED = "Interrupted: the server stopped before this sync finished. The next sync starts fresh."

# Cell / row outcomes
WOULD_WRITE, PLANNED, VERIFIED, VERIFY_FAILED = "would_write", "planned", "verified", "verify_failed"
UNCHANGED, SKIPPED, UNMATCHED, FAILED = "unchanged", "skipped", "unmatched", "failed"


def _ts(at, tz: str | None = None) -> str:
    """'2026-10-19 14:05 IST' in the client's timezone (UTC when none/unknown)."""
    try:
        zone = ZoneInfo(tz or "UTC")
    except Exception:  # noqa: BLE001 - unknown name: fall back to UTC, never fail a sync
        zone = ZoneInfo("UTC")
    local = as_utc(at).astimezone(zone)
    return local.strftime("%Y-%m-%d %H:%M ") + (local.tzname() or "UTC")


def default_holder() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


# ------------------------------------------------------------------ write gates
def write_blockers(settings, source: m.SheetSource) -> list[str]:
    """Why this sheet cannot be WRITTEN right now (empty = writes allowed). Shown in the UI."""
    out = []
    if not settings.sheets_write_enabled:
        out.append("Sheet writes are disabled on this server (SHEETS_WRITE_ENABLED is off).")
    if source.sync_mode != "write":
        out.append("This sheet's writes have not been approved yet, so runs are test runs (nothing is written).")
    elif source.write_approved_fingerprint != source.header_fingerprint:
        out.append("Writes were approved for a different header layout; run a test and approve again.")
    if not source.writes_allowed:
        out.append(src_svc.WRITES_NOT_ALLOWED)
    if source.status != "mapped":
        out.append(f"The column mapping needs review (status: {source.status}).")
    problem = pl.window_problem(source)
    if problem:
        out.append(problem)
    return out


def approval_blockers(source: m.SheetSource, now=None) -> list[str]:
    """What must be true before an admin/manager may approve writes for this sheet."""
    now = now or utcnow()
    out = []
    if source.status != "mapped":
        out.append("Confirm the column mapping first.")
    if not source.writes_allowed:
        out.append(src_svc.WRITES_NOT_ALLOWED)
    if source.last_dry_run_at is None or as_utc(source.last_dry_run_at) < now - DRY_RUN_VALID_FOR:
        out.append("Run a test first (at most 7 days old) and check it.")
    elif source.last_dry_run_fingerprint != source.header_fingerprint:
        out.append("The last test used a different header layout; run a new test.")
    problem = pl.window_problem(source)
    if problem:
        out.append(problem)
    return out


# ------------------------------------------------------------------ per-sheet lock
def acquire_lock(db: Session, source_id: int, holder: str, now) -> bool:
    res = db.execute(update(m.SheetSource).where(
        m.SheetSource.id == source_id,
        or_(m.SheetSource.sync_lock_until.is_(None), m.SheetSource.sync_lock_until < now))
        .values(sync_lock_holder=holder, sync_lock_until=now + LOCK_TTL)
        .execution_options(synchronize_session=False))   # the database row decides, atomically
    db.commit()
    db.expire_all()
    return res.rowcount == 1


def release_lock(db: Session, source_id: int, holder: str) -> None:
    db.execute(update(m.SheetSource).where(m.SheetSource.id == source_id,
                                           m.SheetSource.sync_lock_holder == holder)
               .values(sync_lock_holder=None, sync_lock_until=None)
               .execution_options(synchronize_session=False))
    db.commit()
    db.expire_all()


# ------------------------------------------------------------------ row reasons
def row_reason(res, discovery: dict) -> str:
    st = res.status
    if res.duplicate:
        return "same post as an earlier row; only the first row is updated"
    if st == lk.NOT_A_URL:
        return "invalid URL"
    if st == lk.EXTERNAL:
        return "not an Instagram link"
    if st == lk.UNSUPPORTED:
        return "unsupported Instagram link (not a post or reel)"
    if st == lk.OTHER_CLIENT:
        return "post belongs to an account of another client; never written here"
    if st == lk.AMBIGUOUS:
        return "ambiguous: post found on several connected accounts; not written"
    if st == lk.INDEX_INCOMPLETE:
        return "not discovered yet: this client's accounts have not been fully scanned"
    if st == lk.NOT_FOUND:
        if not discovery.get("accounts"):
            return "no connected Instagram account for this client can see this post"
        if discovery.get("ran"):
            return (f"not found in the newest {ing.DISCOVERY_WINDOW} posts of this client's connected accounts "
                    f"(checked {discovery['ran']}); it may be older, a collab/third-party post, or not yet indexed")
        return (f"not discovered yet; recent posts are checked again after {discovery.get('next', 'the cooldown')}")
    return st.replace("_", " ")


@dataclass
class Target:
    item: m.SheetSyncItem
    value: object
    kind: str            # '7d' or 'live'
    fill_blank: bool


@dataclass
class Ctx:
    source: m.SheetSource
    run: m.SheetSyncRun
    now: object
    notes: list = field(default_factory=list)


# ------------------------------------------------------------------ main entry
def run_source(db: Session, source: m.SheetSource, *, cipher, settings, graph_factory, reader_factory,
               writer_factory, trigger: str = "scheduled", user: m.User | None = None, now=None,
               holder: str | None = None) -> m.SheetSyncRun | None:
    """Synchronize one sheet. Returns the run, or None when another sync holds the sheet."""
    started = start_run(db, source, trigger=trigger, user=user, now=now, holder=holder)
    if started is None:
        return None
    return execute_run(db, started, cipher=cipher, settings=settings, graph_factory=graph_factory,
                       reader_factory=reader_factory, writer_factory=writer_factory)


@dataclass(frozen=True)
class Started:
    """A sync that holds the sheet's lock and has a 'running' run row (see start_run)."""
    source_id: int
    run_id: int
    holder: str
    now: object


def start_run(db: Session, source: m.SheetSource, *, trigger: str, user: m.User | None = None, now=None,
              holder: str | None = None) -> Started | None:
    """Take the sheet's lock and record a 'running' run. None = another sync holds the sheet.
    Split from execute_run so the website can start a sync inside the request (duplicate clicks
    and the worker are refused at once) and do the work in the background."""
    now = now or utcnow()
    holder = holder or f"{default_holder()}:{uuid.uuid4().hex[:8]}"
    sid = source.id
    if not acquire_lock(db, sid, holder, now):
        return None
    # We hold the lock, so any run of this sheet still marked 'running' was cut off (server
    # stopped or restarted mid-sync). Say so instead of showing it as running forever.
    for old in db.scalars(select(m.SheetSyncRun).where(m.SheetSyncRun.source_id == sid,
                                                       m.SheetSyncRun.status == "running")):
        old.status, old.error_summary, old.finished_at = "failed", INTERRUPTED, now
    run = m.SheetSyncRun(source_id=sid, trigger=trigger, initiated_by_user_id=user.id if user else None,
                         mode="dry_run", status="running", started_at=now, counts={}, blocked_reasons=[],
                         header_fingerprint=source.header_fingerprint)
    db.add(run)
    db.commit()
    return Started(sid, run.id, holder, now)


def execute_run(db: Session, started: Started, *, cipher, settings, graph_factory, reader_factory,
                writer_factory) -> m.SheetSyncRun:
    """Do the sync for a started run; always finalizes the run and releases the lock."""
    sid, run_id, holder, now = started.source_id, started.run_id, started.holder, started.now
    try:
        source = db.get(m.SheetSource, sid)
        run = db.get(m.SheetSyncRun, run_id)
        _sync(db, Ctx(source, run, now), cipher=cipher, settings=settings, graph_factory=graph_factory,
              reader_factory=reader_factory, writer_factory=writer_factory)
    except Exception as e:  # noqa: BLE001 - finalize the run whatever happens
        db.rollback()
        log.exception("Sheet sync %s crashed (%s)", run_id, type(e).__name__)
        run = db.get(m.SheetSyncRun, run_id)
        run.status, run.error_summary = "failed", f"Unexpected error ({type(e).__name__})"
        db.commit()
    finally:
        try:
            _finalize(db, sid, run_id, now)
        finally:
            release_lock(db, sid, holder)
    return db.get(m.SheetSyncRun, run_id)


def _finalize(db: Session, source_id: int, run_id: int, now) -> None:
    run = db.get(m.SheetSyncRun, run_id)
    source = db.get(m.SheetSource, source_id)
    if run.status == "running":
        run.status = "completed"
    run.finished_at = utcnow()
    source.last_sync_at = now
    source.last_sync_status = run.status
    source.last_sync_error = redact(run.error_summary)[:500] if run.error_summary else None
    source.next_sync_at = now + timedelta(minutes=source.sync_interval_minutes or DEFAULT_INTERVAL)
    if run.mode == "dry_run" and run.status in ("completed", "partial"):
        source.last_dry_run_at, source.last_dry_run_fingerprint = now, run.header_fingerprint
    db.commit()
    counts = run.counts or {}
    actor = db.get(m.User, run.initiated_by_user_id) if run.initiated_by_user_id else None
    audit.record(db, "sheet.sync", actor_label="worker" if run.trigger == "scheduled" else "user",
                 actor=actor, entity_type="sheet_source", entity_id=source_id, client_id=source.client_id,
                 outcome="ok" if run.status == "completed" else run.status,
                 details={"run_id": run.id, "mode": run.mode, "trigger": run.trigger,
                          "spreadsheet_id": source.spreadsheet_id, "tab": source.tab_name,
                          "rows": counts.get("link_rows", 0), "written": counts.get(VERIFIED, 0),
                          "would_write": counts.get(WOULD_WRITE, 0), "failed": counts.get(FAILED, 0),
                          "unmatched": counts.get("rows_unmatched", 0), "error": run.error_summary or ""})


def _block(ctx: Ctx, reason: str) -> None:
    ctx.run.status, ctx.run.error_summary = "blocked", reason


def _sync(db: Session, ctx: Ctx, *, cipher, settings, graph_factory, reader_factory, writer_factory) -> None:
    source, run, now = ctx.source, ctx.run, ctx.now
    blockers = write_blockers(settings, source)
    run.mode = "dry_run" if blockers else "write"
    run.blocked_reasons = blockers
    db.commit()
    problem = pl.window_problem(source)          # scheduled and manual runs alike: never another window
    if problem:
        return _block(ctx, problem)
    if source.status != "mapped":
        return _block(ctx, f"The column mapping needs review (status: {source.status}).")
    maps = src_svc.mappings(db, source.id)
    if "live_link" not in maps:
        return _block(ctx, "No post-link column is mapped.")
    write_maps = sorted([mp for mp in maps.values() if mp.field in src_svc.WRITE_FIELDS],
                        key=lambda mp: mp.column_index)

    # ---- read the tab (values + formulas) and re-validate the confirmed header
    try:
        reader = reader_factory(source.spreadsheet_id)
        values = reader.read_grid(source.tab_name, "UNFORMATTED_VALUE")
        formulas = reader.read_grid(source.tab_name, "FORMULA")
    except SheetsError as e:
        run.status, run.error_summary = "failed", f"Could not read the sheet: {redact(str(e))[:300]}"
        return
    hdr = (source.header_row or 1) - 1
    width = len((source.inspection or {}).get("headers") or [])
    headers = [str(x) for x in (values[hdr] if hdr < len(values) else [])]
    headers += [""] * max(0, width - len(headers))
    if si.header_fingerprint(headers[:width]) != source.header_fingerprint:
        source.status = "drifted"
        db.commit()
        return _block(ctx, "The header row changed since the mapping was confirmed. Re-inspect the sheet and "
                           "confirm the mapping again.")
    plan_settings = pl.effective_settings(source)
    for mp in write_maps:
        h = headers[mp.column_index] if mp.column_index < len(headers) else ""
        age = si.detect_age(h)
        if si.manual_metric_reason(h) or (mp.field in src_svc.METRIC_FIELDS and not si.age_fits(mp.field, age, plan_settings["window"])) \
                or (mp.field in src_svc.LIVE_FIELDS and age is not None):
            return _block(ctx, f"Column {mp.column_letter} no longer fits its mapped field; review the mapping.")

    # ---- link rows
    li = maps["live_link"].column_index
    bi = maps["brand"].column_index if "brand" in maps else None
    rows = []
    for r in range(hdr + 1, min(len(values), hdr + 1 + MAX_LINK_ROWS)):
        row = values[r]
        link = row[li] if li < len(row) else ""
        if pl.is_blank(link):
            continue
        rows.append((r + 1, link, row[bi] if bi is not None and bi < len(row) else ""))
    if len(values) > hdr + 1 + MAX_LINK_ROWS:
        ctx.notes.append(f"Only the first {MAX_LINK_ROWS} data rows are synchronized.")
    results = lk.match_rows(db, source.client_id, rows)

    # ---- bounded discovery for links not in the media index yet
    discovery = _discover(db, ctx, results, cipher, graph_factory)
    if discovery.get("ran_any"):
        results = lk.match_rows(db, source.client_id, rows)

    # ---- refresh lifetime insights of matched posts when stale (only if lifetime fields are mapped)
    matched = [x for x in results if x.status == lk.MATCHED and not x.duplicate]
    unusable = _account_problems(db, matched)
    if any(mp.field in src_svc.LIVE_FIELDS for mp in write_maps):
        _refresh(db, ctx, [x for x in matched if x.account_id not in unusable], cipher, graph_factory)

    # ---- decide every mapped cell of every linked row
    targets, counts = [], {"link_rows": len(results)}
    first_row_of = {}
    for res in results:
        if res.shortcode and res.shortcode not in first_row_of:
            first_row_of[res.shortcode] = res.row
    ms_cache, media_cache = {}, {}
    for res in results:
        base = dict(run_id=run.id, row_number=res.row, link_status="duplicate" if res.duplicate else res.status,
                    shortcode=res.shortcode, media_id=res.media_id, account_id=res.account_id)
        if res.status != lk.MATCHED or res.duplicate:
            db.add(m.SheetSyncItem(**base, outcome=UNMATCHED if not res.duplicate else SKIPPED,
                                   reason=row_reason(res, discovery)))
            counts["rows_unmatched" if not res.duplicate else "rows_duplicate"] = \
                counts.get("rows_unmatched" if not res.duplicate else "rows_duplicate", 0) + 1
            continue
        if res.account_id in unusable:
            db.add(m.SheetSyncItem(**base, outcome=SKIPPED, reason=unusable[res.account_id]))
            counts["rows_account_unavailable"] = counts.get("rows_account_unavailable", 0) + 1
            continue
        counts["rows_matched"] = counts.get("rows_matched", 0) + 1
        if res.media_id not in media_cache:
            media_cache[res.media_id] = db.get(m.Media, res.media_id)
        history = mh.pairs(db, res.media_id, {si.FIELDS[mp.field]["metric"] for mp in write_maps
                                               if "metric" in si.FIELDS[mp.field]} | {"views", "total_interactions"})
        for mp in write_maps:
            r0 = res.row - 1
            existing = values[r0][mp.column_index] if mp.column_index < len(values[r0]) else None
            formula = formulas[r0][mp.column_index] if r0 < len(formulas) and mp.column_index < len(formulas[r0]) else None
            item = m.SheetSyncItem(**base, field=mp.field, cell=f"{mp.column_letter}{res.row}",
                                   value_before=None if pl.is_blank(existing) else str(existing)[:200],
                                   outcome=SKIPPED, reason="")
            db.add(item)
            if isinstance(formula, str) and formula.startswith("="):
                item.reason = "cell contains a formula; never written"
                continue
            if mp.field in src_svc.METRIC_FIELDS:
                window = pl.field_window(mp.field, plan_settings)
                if (res.media_id, window) not in ms_cache:
                    ms_cache[(res.media_id, window)] = ms.milestone_for(db, res.media_id, window)
                d = pl.decide_7d(mp.field, headers[mp.column_index], existing, formula, res, first_row_of,
                                 plan_settings, ms_cache[(res.media_id, window)], media_cache[res.media_id], now)
                item.proposed_value = d.proposed_value
                if d.milestone is not None:
                    item.value_captured_at = as_utc(d.milestone.captured_at)
                if d.decision == pl.SAME:
                    item.outcome, item.reason = UNCHANGED, d.reason
                elif d.decision == pl.PROPOSE and not source.auto_write_7d:
                    item.reason = f"{d.reason}; automatic writing of milestone values (7/30/90 days) is off for this sheet"
                elif d.decision == pl.PROPOSE:
                    item.reason = d.reason
                    targets.append(Target(item, _number(d.proposed_value), "7d", True))
                else:
                    item.reason = d.reason
                continue
            value, captured, reason = _live_value(mp.field, history, source.client.timezone)
            item.value_captured_at = as_utc(captured) if captured else None
            if value is None:
                item.reason = reason
                continue
            item.proposed_value = str(value)
            fill_blank = source.lifetime_policy == "fill_blank"
            if not pl.is_blank(existing) and _same(existing, value):
                item.outcome, item.reason = UNCHANGED, "cell already holds the latest value"
            elif fill_blank and not pl.is_blank(existing):
                item.reason = "cell is not blank and this sheet's lifetime policy only fills blank cells"
            else:
                item.reason = reason or "latest value"
                targets.append(Target(item, value, "live", fill_blank))
    db.flush()

    if run.mode == "dry_run":
        for t in targets:
            t.item.outcome = WOULD_WRITE
    else:
        _write(db, ctx, targets, maps, writer_factory)
    db.flush()
    for it in db.scalars(select(m.SheetSyncItem).where(m.SheetSyncItem.run_id == run.id,
                                                       m.SheetSyncItem.field.is_not(None))):
        counts[it.outcome] = counts.get(it.outcome, 0) + 1
    run.counts = counts
    if counts.get(FAILED) or counts.get(VERIFY_FAILED):
        run.status = "partial" if counts.get(VERIFIED) else "failed"
        run.error_summary = run.error_summary or "Some cells could not be written; they are retried next sync."
    elif run.status == "running":
        run.status = "completed"
    if ctx.notes:
        run.error_summary = " ".join(filter(None, [run.error_summary, *ctx.notes]))
    db.commit()


# ------------------------------------------------------------------ helpers
def _number(text):
    f = float(text)
    return int(f) if f.is_integer() else f


def _same(existing, value) -> bool:
    if isinstance(value, (int, float)):
        return pl.same_value(existing, value)
    return str(existing).strip() == str(value).strip()


def _live_value(field_key: str, history: dict, tz: str | None = None):
    """-> (value to write or None, captured_at, reason). Times are in the client's timezone."""
    spec = si.FIELDS[field_key]
    kind = spec["kind"]
    if kind == "captured_at":
        at = max((p.current_at for p in history.values() if p.current_at), default=None)
        return (_ts(at, tz), at, "time of the latest capture") if at else (None, None, "no successful capture yet")
    if kind == "previous_captured_at":
        times = {k: p.previous_at for k, p in history.items() if p.previous_at and k in ("views", "total_interactions")}
        if not times:
            return mh.UNAVAILABLE, None, "no earlier capture to compare with"
        uniq = sorted({_ts(t, tz) for t in times.values()})
        if len(uniq) == 1:
            return uniq[0], max(times.values()), "time of the previous capture"
        return "; ".join(f"{k} {_ts(t, tz)}" for k, t in sorted(times.items())), max(times.values()), \
            "previous captures differ by metric"
    p = history.get(spec["metric"])
    if kind == "lifetime":
        if p is None or p.current is None:
            return None, None, f"{spec['metric']}: {p.reason if p else 'not captured'}; cell left unchanged"
        return mh.num(p.current), p.current_at, f"latest lifetime value captured {_ts(p.current_at, tz)}"
    if kind == "previous":
        if p is None or p.previous is None:
            return mh.UNAVAILABLE, p.current_at if p else None, (p.reason if p else "not captured")
        return mh.num(p.previous), p.previous_at, f"previous capture {_ts(p.previous_at, tz)}"
    if kind == "change":
        if p is None or not p.comparable:
            return mh.UNAVAILABLE, p.current_at if p else None, (p.reason if p else "not captured")
        return mh.num(p.change), p.current_at, (f"change between captures {_ts(p.previous_at, tz)} and "
                                                f"{_ts(p.current_at, tz)} (not activity per hour)")
    return None, None, "unsupported field"


def _client_accounts(db: Session, client_id: int) -> list[m.InstagramAccount]:
    return list(db.scalars(select(m.InstagramAccount).where(m.InstagramAccount.client_id == client_id,
                                                            m.InstagramAccount.enabled.is_(True))))


def _usable(acc: m.InstagramAccount) -> str | None:
    if not acc.enabled:
        return "account access unavailable: the account is disabled"
    if acc.status != m.ACTIVE or acc.connection.status != m.ACTIVE:
        st = acc.status if acc.status != m.ACTIVE else acc.connection.status
        return f"account access unavailable: {st.replace('_', ' ')} (reconnect Instagram)"
    return None


def _account_problems(db: Session, matched) -> dict[int, str]:
    out = {}
    for acc_id in {x.account_id for x in matched}:
        problem = _usable(db.get(m.InstagramAccount, acc_id))
        if problem:
            out[acc_id] = problem
    return out


def _discover(db: Session, ctx: Ctx, results, cipher, graph_factory) -> dict:
    need = [x for x in results if x.kind == "post" and x.status in (lk.NOT_FOUND, lk.INDEX_INCOMPLETE)]
    accounts = [a for a in _client_accounts(db, ctx.source.client_id) if _usable(a) is None]
    info = {"accounts": len(accounts)}
    if not need or not accounts:
        return info
    ran, nexts = [], []
    for acc in accounts:
        last = as_utc(acc.last_discovery_at) if acc.last_discovery_at else None
        if last and last > ctx.now - DISCOVERY_COOLDOWN:
            nexts.append(last + DISCOVERY_COOLDOWN)
            continue
        acc.last_discovery_at = ctx.now          # cooldown also applies to failed attempts
        db.commit()
        try:
            r = ing.run_discovery(db, cipher, acc, graph_factory, now=ctx.now)
            if r.status != m.RUN_FAILED:
                ran.append(acc.id)
            else:
                ctx.notes.append(f"Discovery for @{acc.ig_username} failed: {r.error_summary or 'see run'}")
        except ing.AccountBusy:
            ctx.notes.append(f"Discovery for @{acc.ig_username} skipped: another run is active.")
    if ran:
        info["ran"], info["ran_any"] = _ts(ctx.now), True
    elif nexts:
        info["next"] = _ts(min(nexts))
    return info


def _refresh(db: Session, ctx: Ctx, matched, cipher, graph_factory) -> None:
    stale_by_account: dict[int, list[int]] = {}
    for x in matched:
        latest = mh.pair(db, x.media_id, "views").current_at or mh.pair(db, x.media_id, "reach").current_at
        if latest is None or as_utc(latest) < ctx.now - LIFETIME_MAX_AGE:
            stale_by_account.setdefault(x.account_id, [])
            if x.media_id not in stale_by_account[x.account_id]:
                stale_by_account[x.account_id].append(x.media_id)
    budget = MAX_REFRESH_PER_SYNC
    for acc_id, media_ids in stale_by_account.items():
        if budget <= 0:
            ctx.notes.append("Refresh limit reached; remaining posts use their latest stored values.")
            break
        acc = db.get(m.InstagramAccount, acc_id)
        media_rows = [db.get(m.Media, i) for i in media_ids[:budget]]
        budget -= len(media_rows)
        try:
            r = ing.run_milestone_capture(db, cipher, acc, graph_factory, media_rows,
                                          trigger=ing.TRIGGER_SHEET_SYNC, now=ctx.now)
            if r.status == m.RUN_FAILED:
                ctx.notes.append(f"Refresh for @{acc.ig_username} failed ({r.error_summary or 'see run'}); "
                                 f"latest stored values used.")
        except ing.AccountBusy:
            ctx.notes.append(f"@{acc.ig_username} is busy; latest stored values used.")


def _write(db: Session, ctx: Ctx, targets: list[Target], maps: dict, writer_factory) -> None:
    source, run = ctx.source, ctx.run
    if not targets:
        return
    for t in targets:
        t.item.outcome = PLANNED
    db.commit()  # durable: planned items exist before any write call
    try:
        writer = writer_factory(source.spreadsheet_id)
        hdr_row = source.header_row or 1
        headers = (source.inspection or {}).get("headers") or []
        cols = {mp.column_letter: mp.column_index for mp in maps.values()}
        header_cells = {f"{letter}{hdr_row}": headers[i] if i < len(headers) else "" for letter, i in cols.items()}
        link_letter = maps["live_link"].column_letter
        link_cells = {t.item.row_number: f"{link_letter}{t.item.row_number}" for t in targets}
        current = writer.read_cells(source.tab_name, sorted(set(header_cells) | {t.item.cell for t in targets}
                                                            | set(link_cells.values())))
    except SheetsError as e:
        for t in targets:
            t.item.outcome, t.item.reason = FAILED, f"could not re-read the sheet: {redact(str(e))[:200]}"
        return
    changed = [c for c, h in header_cells.items()
               if si.normalize_header((current.get(c) or (None, None))[0]) != si.normalize_header(h)]
    if changed:
        source.status = "drifted"
        for t in targets:
            t.item.outcome, t.item.reason = SKIPPED, f"header changed in {', '.join(sorted(changed))}; nothing written"
        run.error_summary = "The header row changed during the sync; nothing was written. Re-inspect the sheet."
        return
    updates = {}
    for t in targets:
        it = t.item
        value_now, formula_now = current.get(it.cell, (None, None))
        link_now = (current.get(link_cells[it.row_number]) or (None, None))[0]
        if lk.parse_instagram_url(link_now).shortcode != it.shortcode:
            it.outcome, it.reason = SKIPPED, "the row's post link changed during the sync; retried next sync"
        elif formula_now:
            it.outcome, it.reason = SKIPPED, "the cell now contains a formula; never written"
        elif t.fill_blank and not pl.is_blank(value_now):
            it.outcome, it.reason = SKIPPED, "the cell was filled since it was read; preserved"
        elif not pl.is_blank(value_now) and _same(value_now, t.value):
            it.outcome, it.reason = UNCHANGED, "cell already holds this value"
        else:
            it.value_before = None if pl.is_blank(value_now) else str(value_now)[:200]
            updates[it.cell] = t.value
    db.commit()
    planned = [t for t in targets if t.item.cell in updates]
    for i in range(0, len(planned), WRITE_BATCH):
        batch = planned[i:i + WRITE_BATCH]
        cells = {t.item.cell: updates[t.item.cell] for t in batch}
        try:
            writer.write_cells(source.tab_name, cells)
        except SheetsError as e:
            for t in batch:
                t.item.outcome, t.item.reason = FAILED, f"write failed: {redact(str(e))[:200]}"
            db.commit()
            continue
        try:
            back = writer.read_cells(source.tab_name, list(cells))
        except SheetsError as e:
            for t in batch:
                t.item.outcome, t.item.reason = VERIFY_FAILED, f"written, but read-back failed: {redact(str(e))[:150]}"
            db.commit()
            continue
        for t in batch:
            got = (back.get(t.item.cell) or (None, None))[0]
            t.item.read_back = None if got is None else str(got)[:200]
            ok = got is not None and _same(got, t.value)
            t.item.outcome = VERIFIED if ok else VERIFY_FAILED
            if not ok:
                t.item.reason = "read-back value differs from the written value"
        db.commit()


# ------------------------------------------------------------------ add missing columns
class SetupError(Exception):
    pass


def add_blockers(settings, source: m.SheetSource) -> list[str]:
    """Why header cells cannot be added right now: exactly the write rules (approved sheet,
    writes allowed, global switch). The approval is withdrawn afterwards because the mapping changes."""
    return write_blockers(settings, source)


def addable_fields(db: Session, source: m.SheetSource) -> list[str]:
    mapped = {mp.field for mp in src_svc.mappings(db, source.id).values()}
    return [f for f in si.STANDARD_HEADERS if f not in mapped]


def add_columns(db: Session, source: m.SheetSource, user: m.User, fields: list[str], settings,
                reader, writer) -> list[str]:
    """Write standard headers for `fields` into EMPTY columns after every used column, then map
    them (existing mappings kept). Header cells only; no other cell is touched. Needs the same
    write permission as a sync write (global switch + writes allowed + approval)."""
    fields = [f for f in fields if f in si.STANDARD_HEADERS]
    if not fields:
        raise SetupError("Choose at least one column to add.")
    gate = add_blockers(settings, source)
    if gate:
        raise SetupError("Columns cannot be added: " + " ".join(gate))
    if source.status != "mapped":
        raise SetupError("Confirm the column mapping first.")
    maps = src_svc.mappings(db, source.id)
    already = {mp.field for mp in maps.values()} & set(fields)
    if already:
        raise SetupError("Already mapped: " + ", ".join(sorted(already)))
    grid = reader.read_grid(source.tab_name, "FORMULA")
    used = max([len([c for c in row if str(c).strip() != ""]) and
                max(i for i, c in enumerate(row) if str(c).strip() != "") + 1 for row in grid] or [0])
    first = max(used, len((source.inspection or {}).get("headers") or []))
    last = first + len(fields) - 1
    if last >= si.MAX_COLS:
        raise SetupError(f"Not enough room: the sheet already uses {first} columns (limit {si.MAX_COLS}).")
    hdr = source.header_row or 1
    cells = {f"{si.col_letter(first + i + 1)}{hdr}": si.STANDARD_HEADERS[f] for i, f in enumerate(fields)}
    current = writer.read_cells(source.tab_name, list(cells))
    if any(v not in (None, "") or fml for v, fml in current.values()):
        raise SetupError("The target cells are not empty anymore; re-inspect the sheet and try again.")
    prep = getattr(writer, "prepare_columns", None)
    if prep:
        prep(source.tab_name, last + 1, hdr, max(first - 1, 0), first, last)
    writer.write_cells(source.tab_name, cells)
    back = writer.read_cells(source.tab_name, list(cells))
    bad = [c for c, v in cells.items() if (back.get(c) or (None, None))[0] != v]
    if bad:
        raise SetupError("Headers could not be verified after writing: " + ", ".join(bad))
    src_svc.inspect_source(db, source, reader)
    choices = {mp.column_index: mp.field for mp in maps.values()}
    choices.update({first + i: f for i, f in enumerate(fields)})
    src_svc.confirm_mapping(db, user, source, choices)
    return list(cells)


# ------------------------------------------------------------------ scheduling
def due_sources(db: Session, now) -> list[m.SheetSource]:
    return list(db.scalars(select(m.SheetSource).where(
        m.SheetSource.sync_enabled.is_(True),
        or_(m.SheetSource.next_sync_at.is_(None), m.SheetSource.next_sync_at <= now))
        .order_by(m.SheetSource.next_sync_at, m.SheetSource.id)))


def run_due(db: Session, *, cipher, settings, graph_factory, reader_factory, writer_factory, now,
            holder: str | None = None, before_each=None) -> list[dict]:
    """Synchronize every enabled sheet whose next sync is due. Each sheet is isolated."""
    out = []
    for source in due_sources(db, now):
        if before_each:
            before_each()  # e.g. renew the worker lease; may raise to stop safely
        try:
            run = run_source(db, source, cipher=cipher, settings=settings, graph_factory=graph_factory,
                             reader_factory=reader_factory, writer_factory=writer_factory,
                             trigger="scheduled", now=now, holder=holder)
            out.append({"source_id": source.id, "status": run.status if run else "busy",
                        "mode": run.mode if run else None})
        except Exception as e:  # noqa: BLE001 - one sheet never stops the others
            db.rollback()
            log.exception("Sheet %s sync failed (%s)", source.id, type(e).__name__)
            out.append({"source_id": source.id, "status": "failed"})
    return out


def latest_run(db: Session, source_id: int) -> m.SheetSyncRun | None:
    return db.scalar(select(m.SheetSyncRun).where(m.SheetSyncRun.source_id == source_id)
                     .order_by(m.SheetSyncRun.id.desc()).limit(1))


def run_items(db: Session, run_id: int, limit: int = 2000) -> list[m.SheetSyncItem]:
    return list(db.scalars(select(m.SheetSyncItem).where(m.SheetSyncItem.run_id == run_id)
                           .order_by(m.SheetSyncItem.row_number, m.SheetSyncItem.id).limit(limit)))
