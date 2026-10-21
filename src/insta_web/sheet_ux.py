"""Plain-language view of a connected sheet for the simple sheet page and the sheet list.

Nothing here changes data or relaxes a write gate: it only describes what the existing rules
(sheet_sync.write_blockers / approval_blockers, planner.window_problem) already decide, and
which columns the confirmed (or suggested) mapping fills.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from . import milestones as ms
from . import models as m
from . import planner as pl
from . import sheet_inspect as si
from . import sheet_sync as ss
from .db import as_utc, utcnow

SUGGEST_MIN_CONFIDENCE = 0.8   # same threshold the mapping table pre-selects


def suggested_choices(inspection: dict) -> dict[int, str]:
    """The confident suggestions only: one column per field (the best match), never a
    protected/formula column. Weak guesses (e.g. "Calendar Link" for the post link) are left out."""
    best: dict[str, dict] = {}
    for c in (inspection or {}).get("columns", []):
        f = c.get("proposed_field")
        if (not f or f == si.IGNORE or c.get("protected_reason") or c.get("formula_column")
                or c.get("confidence", 0) < SUGGEST_MIN_CONFIDENCE or c.get("note")):
            continue
        if f not in best or c["confidence"] > best[f]["confidence"]:
            best[f] = c
    return {c["index"]: f for f, c in best.items()}


def column_summary(choices: dict[int, str], inspection: dict, window: str) -> dict:
    """Group a mapping {column index: field} into what a person needs to know."""
    letters = {c["index"]: c["letter"] for c in (inspection or {}).get("columns", [])}
    headers = {c["index"]: (c.get("header") or "").replace("\n", " ").strip() for c in (inspection or {}).get("columns", [])}
    groups = {"link": [], "milestone": [], "ninety": [], "live": [], "read": []}
    for idx in sorted(choices):
        f = choices[idx]
        spec = si.FIELDS.get(f, {})
        item = {"letter": letters.get(idx, "?"), "header": headers.get(idx, ""), "label": spec.get("label", f)}
        if f == "live_link":
            groups["link"].append(item)
        elif spec.get("kind") == "metric" and spec.get("window") == "90d":
            groups["ninety"].append(item)
        elif spec.get("kind") == "metric":
            groups["milestone"].append(item)
        elif f in si.LIVE_FIELDS:
            groups["live"].append(item)
        else:
            groups["read"].append(item)
    protected = [{"letter": c["letter"], "header": (c.get("header") or "").replace("\n", " ").strip()}
                 for c in (inspection or {}).get("columns", []) if c.get("protected_reason")]
    return {**groups, "protected": protected, "window_label": ms.WINDOW_LABELS.get(window, window),
            "has_link": bool(groups["link"])}


def local_time(dt, tz: str = m.DEFAULT_CLIENT_TZ) -> str:
    """'21 Oct, 3:30 pm IST' in the client's timezone (falls back to UTC)."""
    if dt is None:
        return ""
    try:
        zone = ZoneInfo(tz or "UTC")
    except Exception:  # noqa: BLE001 - unknown name: show UTC rather than fail the page
        zone = ZoneInfo("UTC")
    local = as_utc(dt).astimezone(zone)
    return local.strftime("%d %b, %I:%M %p ").lstrip("0").replace(" 0", " ") + (local.tzname() or "")


def sheet_state(settings, source: m.SheetSource, now: datetime | None = None) -> dict:
    """One status for the sheet, in plain words, plus which setup steps are done.
    key: blocked | columns | test | approval | server_off | on"""
    now = now or utcnow()
    problem = pl.window_problem(source)
    mapped = source.status == "mapped"
    test_ok = (source.last_dry_run_at is not None
               and as_utc(source.last_dry_run_at) >= now - ss.DRY_RUN_VALID_FOR
               and source.last_dry_run_fingerprint == source.header_fingerprint)
    approved = (source.writes_allowed and source.sync_mode == "write"
                and source.write_approved_fingerprint == source.header_fingerprint)
    steps = {"columns": mapped, "test": mapped and (test_ok or approved), "approval": approved}
    if problem:
        return {"key": "blocked", "tone": "error", "title": "Needs attention", "detail": problem, "steps": steps}
    if source.status == "drifted":
        return {"key": "columns", "tone": "warn", "title": "The sheet's headers changed",
                "detail": "Someone renamed, added or moved a header. Check the columns again; nothing is filled "
                          "until then.", "steps": steps}
    if source.status == "error":
        return {"key": "blocked", "tone": "error", "title": "The sheet can't be read",
                "detail": source.last_error or "Check that the sheet is still shared with the app.", "steps": steps}
    if not mapped:
        return {"key": "columns", "tone": "warn", "title": "Step 1: check the columns",
                "detail": "Tell the app which column has the post links and which columns it may fill.",
                "steps": steps}
    if not approved and not test_ok:
        return {"key": "test", "tone": "warn", "title": "Step 3: run a test",
                "detail": "A test shows exactly what would be filled. Nothing is written.", "steps": steps}
    if not approved:
        return {"key": "approval", "tone": "warn", "title": "Step 4: waiting for a manager's approval",
                "detail": "The test is done. A manager or admin checks it and turns on filling.", "steps": steps}
    if not settings.sheets_write_enabled:
        return {"key": "server_off", "tone": "info", "title": "Approved: filling starts when writing is switched on",
                "detail": "This sheet is approved. Writing is still switched off for the whole app (the pilot "
                          "safety switch), so updates are test runs until an admin switches it on.", "steps": steps}
    return {"key": "on", "tone": "ok", "title": "Filling is on",
            "detail": "New post links in the sheet are filled automatically.", "steps": steps}


def _zoned(dt, tz: str | None):
    try:
        zone = ZoneInfo(tz or m.DEFAULT_CLIENT_TZ)
    except Exception:  # noqa: BLE001 - unknown name: Indian time, the company default
        zone = ZoneInfo(m.DEFAULT_CLIENT_TZ)
    return as_utc(dt).astimezone(zone)


def local_full(dt, tz: str | None = None) -> str:
    """'2026-10-21 15:30 IST' (tables; sorts naturally). Default: the company's timezone."""
    if dt is None:
        return ""
    t = _zoned(dt, tz)
    return t.strftime("%Y-%m-%d %H:%M ") + (t.tzname() or "")


def local_date(dt, tz: str | None = None) -> str:
    return _zoned(dt, tz).strftime("%Y-%m-%d") if dt is not None else ""


def local_clock(dt, tz: str | None = None) -> str:
    if dt is None:
        return ""
    t = _zoned(dt, tz)
    return t.strftime("%H:%M ") + (t.tzname() or "")
