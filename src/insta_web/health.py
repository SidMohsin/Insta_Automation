"""Phase 9: in-app health panel. Only conditions the stored data can actually detect:

- accounts needing reconnection   (account or connection status needs_reauth/missing_permissions)
- tokens expired / expiring soon  (meta_connections.token_expires_at within EXPIRY_WARN_DAYS)
- no successful worker cycle      (no worker_cycles row with status 'completed' within 2 h;
                                   ADMIN only, it is system-wide)
- failed ingestion runs           (sync_runs status 'failed' within the last 24 h)
- sheets with changed headers     (sheet_sources status 'drifted', plus 'error')
- apply conflicts / failures      (apply_runs failed/partial/blocked within 7 days, and ledger rows
                                   skipped/failed/verify_failed within 7 days)
Client data is scoped by the caller's memberships; ADMIN sees everything.
"""
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models as m
from . import services as svc
from .db import as_utc, utcnow

WORKER_STALE = timedelta(hours=2)
FAILED_RUN_WINDOW = timedelta(hours=24)
APPLY_WINDOW = timedelta(days=7)
SYNC_OVERDUE = timedelta(hours=2)  # a due sheet sync this late means the worker is not running
EXPIRY_WARN_DAYS = 14
LEDGER_PROBLEMS = ("skipped_not_blank", "skipped_formula", "skipped_row_changed", "failed", "verify_failed")


@dataclass
class Alert:
    kind: str
    severity: str        # error | warning
    message: str
    link: str = ""


def _in_scope(ids, client_id) -> bool:
    return ids is None or client_id in ids


def alerts(db: Session, user: m.User, now=None) -> list[Alert]:
    now = now or utcnow()
    ids = svc.accessible_client_ids(db, user)
    out: list[Alert] = []

    for acc in db.scalars(select(m.InstagramAccount).order_by(m.InstagramAccount.id)):
        if not _in_scope(ids, acc.client_id) or not acc.enabled:
            continue
        conn = acc.connection
        reconnect = "/connect/instagram" if conn.provider == m.PROVIDER_INSTAGRAM else "/connect/meta"
        if acc.status in (m.NEEDS_REAUTH, m.MISSING_PERMISSIONS) or conn.status in (m.NEEDS_REAUTH, m.MISSING_PERMISSIONS):
            out.append(Alert("reconnect", "error", f"@{acc.ig_username} needs reconnection "
                             f"({conn.status if conn.status != m.ACTIVE else acc.status}).", reconnect))
            continue
        if conn.token_expires_at is not None:
            days = (as_utc(conn.token_expires_at) - now).total_seconds() / 86400
            if days <= 0:
                out.append(Alert("token_expired", "error", f"@{acc.ig_username}: Meta authorization expired.",
                                 reconnect))
            elif days <= EXPIRY_WARN_DAYS:
                out.append(Alert("token_expiring", "warning",
                                 (f"@{acc.ig_username}: Instagram authorization expires in {int(days)} day(s) and automatic "
                                  "renewal has not succeeded yet. Check the worker, or reconnect."
                                  if conn.provider == m.PROVIDER_INSTAGRAM else
                                  f"@{acc.ig_username}: Meta authorization expires in {int(days)} day(s). Reconnect before then."),
                                 reconnect))

    if ids is None:  # system-wide worker health: ADMIN only
        last_ok = db.scalar(select(m.WorkerCycle).where(m.WorkerCycle.status == "completed")
                            .order_by(m.WorkerCycle.started_at.desc()).limit(1))
        if last_ok is None:
            out.append(Alert("worker", "error", "The background worker has never completed a cycle.", "/audit"))
        elif as_utc(last_ok.started_at) < now - WORKER_STALE:
            hours = (now - as_utc(last_ok.started_at)).total_seconds() / 3600
            out.append(Alert("worker", "error", f"No successful worker cycle for {hours:.1f} h "
                             f"(expected hourly). Check the scheduled task and the logs folder.", "/audit"))

    for run in db.scalars(select(m.SyncRun).where(m.SyncRun.status == m.RUN_FAILED,
                                                  m.SyncRun.started_at >= now - FAILED_RUN_WINDOW)
                          .order_by(m.SyncRun.id.desc())):
        acc = db.get(m.InstagramAccount, run.account_id)
        if acc and _in_scope(ids, acc.client_id):
            out.append(Alert("failed_run", "error", f"Ingestion run #{run.id} for @{acc.ig_username} failed "
                             f"({run.trigger}): {run.error_summary or 'see run errors'}",
                             f"/accounts/{acc.id}/media"))

    for src in db.scalars(select(m.SheetSource).where(m.SheetSource.status.in_(("drifted", "error")))
                          .order_by(m.SheetSource.id)):
        if _in_scope(ids, src.client_id):
            what = "header row changed; mapping review required" if src.status == "drifted" else \
                f"cannot be read ({(src.last_error or '')[:120]})"
            out.append(Alert("sheet_" + src.status, "warning" if src.status == "drifted" else "error",
                             f"Sheet '{src.spreadsheet_title or src.spreadsheet_id} / {src.tab_name}': {what}.",
                             f"/sources/{src.id}"))

    # Automatic sheet sync: last run failed/blocked/partial, or overdue (worker not running).
    for src in db.scalars(select(m.SheetSource).where(m.SheetSource.sync_enabled.is_(True))
                          .order_by(m.SheetSource.id)):
        if not _in_scope(ids, src.client_id):
            continue
        name = f"'{src.spreadsheet_title or src.spreadsheet_id} / {src.tab_name}'"
        if src.last_sync_status in ("failed", "blocked", "partial"):
            out.append(Alert("sheet_sync", "warning" if src.last_sync_status == "partial" else "error",
                             f"Automatic sync of {name} {src.last_sync_status}"
                             + (f": {src.last_sync_error[:160]}" if src.last_sync_error else "."),
                             f"/sources/{src.id}"))
        elif src.next_sync_at and as_utc(src.next_sync_at) < now - SYNC_OVERDUE:
            out.append(Alert("sheet_sync", "warning",
                             f"Automatic sync of {name} is overdue since {as_utc(src.next_sync_at):%Y-%m-%d %H:%M} UTC "
                             f"(is the worker running?).", f"/sources/{src.id}"))

    for run in db.scalars(select(m.ApplyRun).where(m.ApplyRun.started_at >= now - APPLY_WINDOW)
                          .order_by(m.ApplyRun.id.desc())):
        src = db.get(m.SheetSource, run.source_id)
        if not src or not _in_scope(ids, src.client_id):
            continue
        problems = {k: run.counts.get(k, 0) for k in LEDGER_PROBLEMS if run.counts.get(k)}
        if run.status in ("failed", "partial", "blocked") or problems:
            detail = ", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in problems.items())
            out.append(Alert("apply", "error" if run.status in ("failed", "blocked") else "warning",
                             f"Apply run #{run.id} on '{src.tab_name}' {run.status}"
                             + (f" ({detail})" if detail else "") + (f": {run.error_summary}" if run.error_summary else ""),
                             f"/applies/{run.id}"))
    return out
