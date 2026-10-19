"""Phase 8: guarded apply of a reviewed dry-run plan, with a durable write ledger.

Gates (all must pass, otherwise nothing is read or written):
- SHEETS_WRITE_ENABLED is on (off by default)
- a manager allowed writes to the sheet ("Allow writes to this sheet") and writes are approved
- the source mapping is confirmed and the plan was built from the current mapping/header
- the plan is a fresh preview (built within MAX_PLAN_AGE)
- the reviewer confirms the exact number of proposed cells shown in the preview

Procedure:
1. Re-read the header cells and, for every pending 'propose' item, the target cell and the
   row's link cell (values + formulas).
2. Decide per item, never overwriting anything:
   - header changed -> whole apply blocked
   - link cell no longer the planned post -> skipped_row_changed
   - formula in the cell -> skipped_formula
   - cell already equals the proposed value -> already_present (no write)
   - cell not blank -> skipped_not_blank (manual edit since the preview; preserved)
   - blank -> planned
3. Commit the ledger ('planned') BEFORE writing; write planned cells (RAW) in one batch.
4. Read the written cells back -> verified / verify_failed.
Re-running the same plan only retries items without a verified/already_present ledger entry,
so retries are idempotent and an interrupted apply resumes safely.
"""
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from insta_sync.errors import SheetsError

from . import links as lk
from . import models as m
from . import planner as pl
from . import sheet_inspect as si
from . import sources as src_svc
from .db import as_utc, utcnow
from .security import redact

MAX_PLAN_AGE = timedelta(hours=24)
DONE = ("verified", "already_present")
STATUSES = ("planned", "written", "verified", "already_present", "verify_failed", "failed",
            "skipped_not_blank", "skipped_formula", "skipped_row_changed")


class ApplyBlocked(Exception):
    pass


def blockers(settings, source: m.SheetSource, plan: m.WritePlan, now=None) -> list[str]:
    now = now or utcnow()
    out = []
    if not settings.sheets_write_enabled:
        out.append("Sheet writes are disabled on this server (SHEETS_WRITE_ENABLED is off).")
    if not source.writes_allowed:
        out.append(src_svc.WRITES_NOT_ALLOWED)
    elif source.sync_mode != "write" or source.write_approved_fingerprint != source.header_fingerprint:
        # Same rule for every write path (manual apply, automatic sync, add columns).
        out.append("This sheet is not approved for writes: run a dry run on its page and approve writes first.")
    if source.status != "mapped":
        out.append("The sheet's mapping needs review (status: %s)." % source.status)
    problem = pl.window_problem(source)
    if problem:
        out.append(problem)
    if plan.header_fingerprint != source.header_fingerprint:
        out.append("The preview was built from a different header/mapping. Build a new preview.")
    if as_utc(plan.created_at) < now - MAX_PLAN_AGE:
        out.append("The preview is older than 24 hours. Build a new preview and review it.")
    if plan.status not in ("preview", "applied", "partial"):
        out.append(f"The preview cannot be applied (status: {plan.status}).")
    return out


def done_item_ids(db: Session, plan_id: int) -> set[int]:
    q = (select(m.WriteLedgerEntry.plan_item_id).join(m.ApplyRun, m.ApplyRun.id == m.WriteLedgerEntry.apply_run_id)
         .where(m.ApplyRun.plan_id == plan_id, m.WriteLedgerEntry.status.in_(DONE)))
    return set(db.scalars(q))


def _number(text: str):
    f = float(text)
    return int(f) if f.is_integer() else f


def apply_plan(db: Session, user: m.User | None, plan: m.WritePlan, writer, settings, *,
               expected_proposals: int, now=None) -> m.ApplyRun:
    source = db.get(m.SheetSource, plan.source_id)
    problems = blockers(settings, source, plan, now)
    items = list(db.scalars(select(m.WritePlanItem).where(m.WritePlanItem.plan_id == plan.id,
                                                          m.WritePlanItem.decision == pl.PROPOSE)
                            .order_by(m.WritePlanItem.row_number, m.WritePlanItem.column_index)))
    if expected_proposals != len(items):
        problems.append("The preview you reviewed does not match the stored plan. Reload and review again.")
    if problems:
        raise ApplyBlocked(" ".join(problems))

    run = m.ApplyRun(plan_id=plan.id, source_id=source.id, reviewed_by_user_id=user.id if user else None,
                     status="running", counts={})
    db.add(run)
    db.commit()
    done = done_item_ids(db, plan.id)
    pending = [i for i in items if i.id not in done]
    counts = {s: 0 for s in STATUSES} | {"previously_done": len(items) - len(pending)}
    if not pending:
        return _finish(db, run, plan, counts, "no_op", None)

    tab = source.tab_name
    maps = src_svc.mappings(db, source.id)
    link_letter = maps["live_link"].column_letter
    hdr_row = source.header_row or 1
    headers = (source.inspection or {}).get("headers") or []
    header_cells = {f"{mp.column_letter}{hdr_row}": headers[mp.column_index] if mp.column_index < len(headers) else ""
                    for mp in maps.values()}
    target = {i.id: f"{i.column_letter}{i.row_number}" for i in pending}
    link_cells = {i.id: f"{link_letter}{i.row_number}" for i in pending}
    try:
        current = writer.read_cells(tab, sorted(set(header_cells) | set(target.values()) | set(link_cells.values())))
    except SheetsError as e:
        return _finish(db, run, plan, counts, "failed", f"Could not re-read the sheet: {redact(str(e))[:300]}")

    changed = [c for c, h in header_cells.items()
               if si.normalize_header((current.get(c) or (None, None))[0]) != si.normalize_header(h)]
    if changed:
        source.status = "drifted"
        return _finish(db, run, plan, counts, "blocked",
                       f"Header changed in {', '.join(sorted(changed))}; nothing was written. Re-inspect the sheet.")

    entries = {}
    for i in pending:
        cell = target[i.id]
        value, formula = current.get(cell, (None, None))
        link_now = (current.get(link_cells[i.id]) or (None, None))[0]
        e = m.WriteLedgerEntry(apply_run_id=run.id, plan_item_id=i.id, spreadsheet_id=source.spreadsheet_id,
                               tab_name=tab, cell=cell, value_before=None if pl.is_blank(value) else str(value)[:200],
                               new_value=i.proposed_value, status="planned", detail="")
        if lk.parse_instagram_url(link_now).shortcode != i.shortcode:
            e.status, e.detail = "skipped_row_changed", "the row's post link changed since the preview"
        elif formula:
            e.status, e.detail = "skipped_formula", "the cell now contains a formula"
        elif not pl.is_blank(value) and pl.same_value(value, float(i.proposed_value)):
            e.status, e.detail, e.read_back = "already_present", "cell already holds this value", str(value)
        elif not pl.is_blank(value):
            e.status, e.detail = "skipped_not_blank", "the cell was filled since the preview; preserved"
        entries[i.id] = e
        db.add(e)
    db.commit()  # durable: the ledger exists before any write call

    to_write = {e.cell: _number(e.new_value) for e in entries.values() if e.status == "planned"}
    if to_write:
        try:
            writer.write_cells(tab, to_write)
        except SheetsError as ex:
            for e in entries.values():
                if e.status == "planned":
                    e.status, e.detail, e.updated_at = "failed", f"write failed: {redact(str(ex))[:300]}", utcnow()
            return _finish(db, run, plan, _count(entries.values(), counts), "failed",
                           "The write request failed; nothing is assumed written. Re-run to retry safely.")
        for e in entries.values():
            if e.status == "planned":
                e.status, e.updated_at = "written", utcnow()
        db.commit()
        try:
            back = writer.read_cells(tab, list(to_write))
        except SheetsError as ex:
            return _finish(db, run, plan, _count(entries.values(), counts), "partial",
                           f"Written, but read-back failed ({redact(str(ex))[:200]}). Re-run to verify.")
        for e in entries.values():
            if e.status == "written":
                got = (back.get(e.cell) or (None, None))[0]
                e.read_back = None if got is None else str(got)[:200]
                ok = got is not None and pl.same_value(got, float(e.new_value))
                e.status = "verified" if ok else "verify_failed"
                e.detail = "" if ok else "read-back value differs from the written value"
                e.updated_at = utcnow()

    counts = _count(entries.values(), counts)
    status = "failed" if counts["failed"] and not (counts["verified"] or counts["already_present"]) else \
        ("partial" if counts["failed"] or counts["verify_failed"] else "completed")
    return _finish(db, run, plan, counts, status, None)


def _count(entries, counts):
    counts = dict(counts)
    for s in STATUSES:
        counts[s] = 0
    for e in entries:
        counts[e.status] += 1
    return counts


def _finish(db, run, plan, counts, status, summary):
    run.counts, run.status, run.error_summary, run.finished_at = counts, status, summary, utcnow()
    if status in ("completed", "no_op"):
        plan.status = "applied"
    elif status in ("partial", "failed"):
        plan.status = "partial"
    db.commit()
    return run


def ledger(db: Session, run_id: int) -> list[m.WriteLedgerEntry]:
    return list(db.scalars(select(m.WriteLedgerEntry).where(m.WriteLedgerEntry.apply_run_id == run_id)
                           .order_by(m.WriteLedgerEntry.id)))
