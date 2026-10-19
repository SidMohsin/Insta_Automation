"""Phase 7: dry-run write planner (preview only).

Reads the sheet (read-only reader: values + formulas), re-checks the header fingerprint and
the confirmed mapping, matches links (Phase 6), and decides for every link row and every
mapped 7-day destination column exactly one outcome. It makes ZERO write calls; the result
is stored as a WritePlan for review. Applying a plan is Phase 8 and not implemented here.

Value rules (see docs/WEB_APP_PLAN.md, workbook review):
- 7-day destinations take values ONLY from the post's 7-day milestone rows (which link to the
  source snapshot captured at >= 168 h). The latest lifetime snapshot is never used.
- No milestone -> blank, with the reason. Late milestones (>= 192 h) are excluded unless the
  per-sheet setting allows them; when excluded they are flagged "late value available".
- Missing/unsupported/error metric -> blank, never 0.
- Any non-blank destination cell (numeric 0, "0.0", "NA", text) is preserved; a different
  proposed value is reported as a conflict. Formula cells are never targets.
- Duplicate post links: only the first row (lowest row number) can receive values; later rows
  are flagged duplicate with a pointer to the first.
"""
import re
from dataclasses import dataclass

from sqlalchemy.orm import Session

from . import links as lk
from . import milestones as ms
from . import models as m
from . import sheet_inspect as si
from . import sources as src_svc
from .db import as_utc, utcnow

# "window": when the sheet's milestone columns (views_7d etc.) are measured: 7 or 30 days
# ("1d" only for testing). Sheets connected before this setting existed keep 7 days.
DEFAULT_SETTINGS = {"reach_metric": "reach", "engagement_metric": "total_interactions",
                    "include_late": False, "allow_ageless_columns": False, "window": "7d"}
SHEET_WINDOWS = ("7d", "30d")
REACH_OPTIONS = {"reach": ["reach"]}
ENGAGEMENT_OPTIONS = {"total_interactions": ["total_interactions"],
                      "sum_basic": ["likes", "comments", "shares", "saved"]}

PROPOSE = "propose"
SAME = "already_filled_same"
CONFLICT = "conflict_existing_value"
FORMULA_CELL = "protected_formula_cell"
NO_MILESTONE = "blank_no_7day_value"
LATE = "late_value_available"
UNAVAILABLE = "blank_metric_unavailable"
UNMATCHED = "unmatched"
DUPLICATE = "duplicate_link"
AGELESS = "review_mapping_ageless"
NOT_A_POST = "not_a_post_link"
DECISIONS = (PROPOSE, SAME, CONFLICT, FORMULA_CELL, NO_MILESTONE, LATE, UNAVAILABLE, UNMATCHED, DUPLICATE,
             AGELESS, NOT_A_POST)


class PlanError(Exception):
    pass


def effective_settings(source: m.SheetSource) -> dict:
    s = dict(DEFAULT_SETTINGS)
    s.update({k: v for k, v in (source.plan_settings or {}).items() if k in DEFAULT_SETTINGS})
    if s["reach_metric"] not in REACH_OPTIONS:
        s["reach_metric"] = DEFAULT_SETTINGS["reach_metric"]
    if s["engagement_metric"] not in ENGAGEMENT_OPTIONS:
        s["engagement_metric"] = DEFAULT_SETTINGS["engagement_metric"]
    s["include_late"] = bool(s["include_late"])
    s["allow_ageless_columns"] = bool(s["allow_ageless_columns"])
    # The saved window is returned as saved, never replaced by another one: when it is not
    # available (window_problem) every sync, preview and write of the sheet is blocked instead.
    return s


# Settings whose change alters what a sync would write: changing any of them withdraws approval.
PLANNING_KEYS = ("reach_metric", "engagement_metric", "include_late", "allow_ageless_columns")
_TEST_TITLE = re.compile(r"\btest\b", re.IGNORECASE)


def is_test_sheet(source: m.SheetSource) -> bool:
    """The agreed test-sheet rule: the stored spreadsheet title contains the word "test"
    (any case; a whole word, so "Latest" or "Contest" do not count)."""
    return bool(_TEST_TITLE.search(source.spreadsheet_title or ""))


def sheet_windows(source: m.SheetSource | None = None) -> tuple[str, ...]:
    """Windows this sheet may use for its milestone columns. The 1-day test window only with
    ALLOW_TEST_WINDOWS=1 AND a test sheet (no source given: never offered)."""
    test = source is not None and ms.test_windows_enabled() and is_test_sheet(source)
    return (("1d",) if test else ()) + SHEET_WINDOWS


def window_problem(source: m.SheetSource) -> str | None:
    """Why the sheet's saved measurement age cannot be used (None = usable). Blocks every sync,
    preview and write of the sheet; the saved value is kept for an admin/manager to resolve."""
    saved = (source.plan_settings or {}).get("window")
    if saved is None or saved in sheet_windows(source):
        return None
    if saved in ms.TEST_WINDOWS:
        why = ("test windows are switched off on this server (ALLOW_TEST_WINDOWS)" if not ms.test_windows_enabled()
               else "it is only allowed on test sheets (title containing the word 'test')")
        return (f"This sheet is set to the 1-day test age, but {why}. Nothing is synchronized or written "
                f"until a manager or admin chooses 7 or 30 days on the sheet's page.")
    return (f"This sheet's saved measurement age ({saved!r}) is not available. Nothing is synchronized or "
            f"written until a manager or admin chooses 7 or 30 days on the sheet's page.")


def field_window(field: str, settings: dict) -> str:
    """The milestone a metric field is filled from: fixed for 90-day fields, else the sheet's window."""
    return si.FIELDS[field].get("window") or settings["window"]


def source_metrics(field: str, settings: dict) -> list[str]:
    if field in ("reach_7d", "reach_90d"):
        return REACH_OPTIONS[settings["reach_metric"]]
    if field in ("engagement_7d", "engagement_90d"):
        return ENGAGEMENT_OPTIONS[settings["engagement_metric"]]
    return [si.FIELDS[field]["metric"]]


def is_blank(v) -> bool:
    """Only truly empty cells are blank; numeric 0, '0.0', 'NA' and text are filled."""
    return v is None or (isinstance(v, str) and v.strip() == "")


def fmt(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:.4f}".rstrip("0").rstrip(".")


def same_value(existing, value: float) -> bool:
    try:
        return float(str(existing).replace(",", "").strip()) == float(value)
    except ValueError:
        return False


def _no_milestone_reason(media: m.Media, now, window: str = m.MILESTONE_7D) -> str:
    label = ms.WINDOW_ADJ[window]
    hours, late = ms.WINDOWS[window]
    if media.published_at is None:
        return f"publish time unknown; no {label} value"
    seen = ms.age_hours(media.published_at, media.first_seen_at)
    age = ms.age_hours(media.published_at, now)
    if seen >= late:
        return f"post first seen {seen:.0f} h after publishing; a {label} value cannot exist"
    if age < hours:
        return f"{label} window not reached yet (post is {age:.0f} h old)"
    return f"no {label} capture recorded (the worker must run between {hours} h and {late} h after publishing)"


@dataclass
class SevenDay:
    decision: str
    reason: str
    proposed_value: str | None = None
    milestone: object = None


def decide_7d(field: str, header: str, existing, formula, res, first_row_of: dict, settings: dict,
              milestone, media, now) -> SevenDay:
    """The single milestone-cell decision (7/30/90 days) used by the manual preview AND the
    automatic sync. `milestone` must be the field's window (field_window); `milestone`/`media`
    are only consulted for matched, non-duplicate post rows."""
    metrics = source_metrics(field, settings)
    window = field_window(field, settings)
    label = ms.WINDOW_ADJ[window]
    if isinstance(formula, str) and formula.startswith("="):
        return SevenDay(FORMULA_CELL, "cell contains a formula; never written")
    if res.duplicate:
        return SevenDay(DUPLICATE, f"same post as row {first_row_of[res.shortcode]}; only that row is planned")
    if res.status != lk.MATCHED:
        return SevenDay(UNMATCHED, f"{res.status.replace('_', ' ')}" + (f": {res.detail}" if res.detail else ""))
    if si.detect_age(header) is None and not settings["allow_ageless_columns"]:
        return SevenDay(AGELESS, "destination header states no measurement age; enable 'allow ageless columns' "
                                 "to plan it")
    mv = milestone
    if mv is None:
        return SevenDay(NO_MILESTONE, _no_milestone_reason(media, now, window))
    if mv.is_late and not settings["include_late"]:
        return SevenDay(LATE, f"late value available (captured at {mv.age_hours:.1f} h); excluded by the "
                              f"'include late values' setting", milestone=mv)
    parts = [mv.values.get(x) for x in metrics]
    bad = [x for x, p in zip(metrics, parts) if p is None or p[0] != m.SNAP_OK or p[1] is None]
    if bad:
        status = {x: (mv.values.get(x) or ("not captured",))[0] for x in bad}
        return SevenDay(UNAVAILABLE, f"metric not available in the {label} capture: "
                        + ", ".join(f"{k} ({v})" for k, v in status.items()), milestone=mv)
    value = sum(p[1] for p in parts)
    late_note = f" (late capture at {mv.age_hours:.1f} h)" if mv.is_late else ""
    if is_blank(existing):
        return SevenDay(PROPOSE, f"blank cell; {label} value captured at {mv.age_hours:.1f} h{late_note}",
                        fmt(value), mv)
    if same_value(existing, value):
        return SevenDay(SAME, "cell already holds this value; nothing to write", fmt(value), mv)
    return SevenDay(CONFLICT, f"cell already holds {str(existing)[:40]!r}; preserved, never overwritten",
                    fmt(value), mv)


def build_plan(db: Session, user: m.User | None, source: m.SheetSource, reader, now=None) -> m.WritePlan:
    now = now or utcnow()
    if source.status != "mapped":
        raise PlanError("Confirm the column mapping before planning.")
    problem = window_problem(source)
    if problem:
        raise PlanError(problem)
    settings = effective_settings(source)
    maps = src_svc.mappings(db, source.id)
    metric_maps = sorted([mp for mp in maps.values() if mp.field in src_svc.METRIC_FIELDS],
                         key=lambda mp: mp.column_index)
    if "live_link" not in maps:
        raise PlanError("No post-link column is mapped.")

    values = reader.read_grid(source.tab_name, "UNFORMATTED_VALUE")
    formulas = reader.read_grid(source.tab_name, "FORMULA")
    hdr = (source.header_row or 1) - 1
    width = len((source.inspection or {}).get("headers") or [])
    headers = [str(x) for x in (values[hdr] if hdr < len(values) else [])]
    headers += [""] * max(0, width - len(headers))
    if si.header_fingerprint(headers[:width]) != source.header_fingerprint:
        source.status = "drifted"
        db.commit()
        raise PlanError("The sheet's header row changed since the mapping was confirmed. Re-inspect and confirm "
                        "the mapping again before planning.")
    for mp in metric_maps:  # defence in depth: the mapping must still be valid for the live header
        h = headers[mp.column_index] if mp.column_index < len(headers) else ""
        if si.manual_metric_reason(h):
            raise PlanError(f"Column {mp.column_letter} is a protected manual metric; review the mapping.")
        age = si.detect_age(h)
        if not si.age_fits(mp.field, age, settings["window"]):
            raise PlanError(f"Column {mp.column_letter} states a {age} measurement age; review the mapping.")

    li = maps["live_link"].column_index
    bi = maps["brand"].column_index if "brand" in maps else None
    rows = []
    for r in range(hdr + 1, len(values)):
        row = values[r]
        link = row[li] if li < len(row) else ""
        if is_blank(link):
            continue
        rows.append((r + 1, link, row[bi] if bi is not None and bi < len(row) else ""))
    results = lk.match_rows(db, source.client_id, rows)
    first_row_of = {}
    for res in results:
        if res.shortcode and res.shortcode not in first_row_of:
            first_row_of[res.shortcode] = res.row
    media_cache, milestone_cache = {}, {}

    items = []
    for res in results:
        base = dict(row_number=res.row, raw_link=res.raw_url[:500], link_status=res.status, shortcode=res.shortcode,
                    media_id=res.media_id, account_id=res.account_id)
        if res.kind != "post":
            items.append(m.WritePlanItem(**base, decision=NOT_A_POST, reason=f"link is {res.status.replace('_', ' ')}"))
            continue
        for mp in metric_maps:
            r0 = res.row - 1
            existing = values[r0][mp.column_index] if mp.column_index < len(values[r0]) else None
            formula = formulas[r0][mp.column_index] if r0 < len(formulas) and mp.column_index < len(formulas[r0]) else None
            metrics = source_metrics(mp.field, settings)
            it = m.WritePlanItem(**base, column_index=mp.column_index, column_letter=mp.column_letter,
                                 field=mp.field, metric="+".join(metrics),
                                 existing_value=None if is_blank(existing) else str(existing)[:200],
                                 decision="", reason="")
            items.append(it)
            window = field_window(mp.field, settings)
            if res.status == lk.MATCHED and not res.duplicate and (res.media_id, window) not in milestone_cache:
                milestone_cache[(res.media_id, window)] = ms.milestone_for(db, res.media_id, window)
                media_cache[res.media_id] = db.get(m.Media, res.media_id)
            d = decide_7d(mp.field, headers[mp.column_index], existing, formula, res, first_row_of, settings,
                          milestone_cache.get((res.media_id, window)), media_cache.get(res.media_id), now)
            it.decision, it.reason, it.proposed_value = d.decision, d.reason, d.proposed_value
            if d.milestone is not None:
                mv = d.milestone
                it.milestone_captured_at, it.milestone_age_hours, it.milestone_late = \
                    as_utc(mv.captured_at), mv.age_hours, mv.is_late

    counts = {d: 0 for d in DECISIONS}
    for it in items:
        counts[it.decision] += 1
    counts["link_rows"] = len(results)
    plan = m.WritePlan(source_id=source.id, created_by_user_id=user.id if user else None,
                       header_fingerprint=source.header_fingerprint, settings=settings, counts=counts)
    db.add(plan)
    db.flush()
    for it in items:
        it.plan_id = plan.id
    db.add_all(items)
    db.commit()
    return plan
