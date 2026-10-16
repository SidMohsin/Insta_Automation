"""Background worker: one cycle processes every Instagram account independently.

Per account, in order:
- disabled                          -> skipped (recorded)
- needs_reauth / missing_permissions -> skipped (recorded; no API call)
- token expired (stored expiry)      -> marked needs_reauth, failed (recorded)
- a run already in progress          -> skipped_busy
- no scheduled full run in the last DAILY_INTERVAL -> full ingestion (scheduled_daily)
- else posts whose 7-day window is open -> targeted capture (scheduled_milestone)
- else                               -> up_to_date

Overlap prevention: a single-row lease in `worker_lock`, taken with an atomic
conditional UPDATE and extended (heartbeat) after every account. A crashed worker's
lease expires after LOCK_TTL; the next cycle marks its cycle `interrupted` and closes
runs left `running` (their stored data is kept).

Run hourly (Task Scheduler: `python -m insta_web worker --once`) or keep a loop running
(`python -m insta_web worker --interval-minutes 60`). Hourly cycles keep 7-day captures
inside the 168-192 h window; full ingestion still happens only once per DAILY_INTERVAL.
"""
import logging
import os
import socket
from datetime import timedelta

from sqlalchemy import select, update

from . import audit
from . import ingestion as ing
from . import models as m
from . import services as svc
from .db import as_utc, utcnow
from .milestones import due_media
from .security import CryptoError, TokenCipher, redact

log = logging.getLogger("insta_web.worker")

LOCK_NAME = "scheduler"
LOCK_TTL = timedelta(minutes=30)
DAILY_INTERVAL = timedelta(hours=23)  # slightly under 24 h so an hourly schedule never drifts a day
DAILY_RETRY_AFTER_FAILURE = timedelta(hours=3)  # a failed daily run is retried after this, not hourly
SCHEDULED_TRIGGERS = (ing.TRIGGER_SCHEDULED_DAILY,)

SKIPPED = ("skipped_disabled", "skipped_needs_reauth", "skipped_missing_permissions", "skipped_busy")


def default_holder() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


# ---------------------------------------------------------------- lease
def acquire_lock(db, holder: str, now) -> bool:
    res = db.execute(update(m.WorkerLock)
                     .where(m.WorkerLock.name == LOCK_NAME,
                            (m.WorkerLock.holder.is_(None)) | (m.WorkerLock.expires_at < now))
                     .values(holder=holder, acquired_at=now, expires_at=now + LOCK_TTL))
    db.commit()
    return res.rowcount == 1


class LeaseLost(Exception):
    """This worker no longer owns the lease (it expired and another worker took it)."""


def heartbeat(db, holder: str, now) -> bool:
    """Extend our lease. Atomic: only succeeds while we still hold an unexpired lease, so
    an expired worker can never overwrite a newer worker's lease. Returns False if lost."""
    res = db.execute(update(m.WorkerLock)
                     .where(m.WorkerLock.name == LOCK_NAME, m.WorkerLock.holder == holder,
                            m.WorkerLock.expires_at >= now)
                     .values(expires_at=now + LOCK_TTL))
    db.commit()
    return res.rowcount == 1


def release_lock(db, holder: str) -> None:
    """Release only our own lease (no-op if another worker took it over)."""
    db.execute(update(m.WorkerLock).where(m.WorkerLock.name == LOCK_NAME, m.WorkerLock.holder == holder)
               .values(holder=None, expires_at=None))
    db.commit()


def recover_interrupted_cycles(db, holder: str, now) -> int:
    n = 0
    for c in db.scalars(select(m.WorkerCycle).where(m.WorkerCycle.status == "running",
                                                     m.WorkerCycle.holder != holder)):
        c.status, c.finished_at = "interrupted", now
        c.error_summary = "Worker stopped before finishing; its lease expired."
        n += 1
    db.commit()
    return n


# ---------------------------------------------------------------- per-account decision
def last_scheduled_full_run(db, account_id: int):
    """Latest finished scheduled full run, whatever its outcome (failed runs count as
    attempts, otherwise an account whose posts all fail would be fully re-ingested
    every hour)."""
    return db.scalar(select(m.SyncRun).where(
        m.SyncRun.account_id == account_id, m.SyncRun.trigger.in_(SCHEDULED_TRIGGERS),
        m.SyncRun.status.in_((m.RUN_SUCCESS, m.RUN_PARTIAL, m.RUN_FAILED)))
        .order_by(m.SyncRun.started_at.desc()).limit(1))


def daily_run_due(last, now) -> bool:
    if last is None:
        return True
    wait = DAILY_RETRY_AFTER_FAILURE if last.status == m.RUN_FAILED else DAILY_INTERVAL
    return as_utc(last.started_at) <= now - wait


def process_account(db, cipher, acc: m.InstagramAccount, graph_factory, settings, now,
                    progress=None) -> dict:
    out = {"account_id": acc.id, "username": acc.ig_username, "client_id": acc.client_id}
    if not acc.enabled:
        return out | {"outcome": "skipped_disabled"}
    conn = acc.connection
    if conn.status == m.MISSING_PERMISSIONS:
        return out | {"outcome": "skipped_missing_permissions"}
    if conn.status == m.NEEDS_REAUTH or acc.status == m.NEEDS_REAUTH:
        return out | {"outcome": "skipped_needs_reauth"}
    if conn.token_expires_at is not None and as_utc(conn.token_expires_at) <= now:
        ing._fail_reauth(acc, "Meta authorization expired. Reconnect Instagram.")
        db.commit()
        audit.record(db, "account.token_expired", actor_label="worker", entity_type="instagram_account",
                     entity_id=acc.id, client_id=acc.client_id, outcome="failed")
        return out | {"outcome": "failed", "detail": "token_expired"}
    if ing.account_busy(db, acc.id, now):
        return out | {"outcome": "skipped_busy"}

    last = last_scheduled_full_run(db, acc.id)
    try:
        if daily_run_due(last, now):
            run = ing.run_media_ingestion(db, cipher, acc, None, graph_factory,
                                          max_media=settings.ingest_max_media,
                                          trigger=ing.TRIGGER_SCHEDULED_DAILY, now=now, progress=progress)
        else:
            due = due_media(db, acc.id, now)
            if not due:
                return out | {"outcome": "up_to_date"}
            run = ing.run_milestone_capture(db, cipher, acc, graph_factory, due, now=now, progress=progress)
    except ing.AccountBusy:
        return out | {"outcome": "skipped_busy"}

    kinds = {e.kind for e in ing.run_errors(db, run.id)}
    outcome = {m.RUN_SUCCESS: "ok", m.RUN_PARTIAL: "partial", m.RUN_FAILED: "failed"}.get(run.status, run.status)
    detail = ("needs_reauth" if acc.status == m.NEEDS_REAUTH else
              "rate_limited" if "rate_limit" in kinds else run.error_summary)
    audit.record(db, f"ingestion.{run.trigger}", actor_label="worker", entity_type="sync_run",
                 entity_id=run.id, client_id=acc.client_id, outcome=outcome,
                 details={"account_id": acc.id, "status": run.status, "media_processed": run.media_processed,
                          "snapshots_ok": run.snapshots_ok, "error_kinds": sorted(kinds)})
    return out | {"outcome": outcome, "run_id": run.id, "trigger": run.trigger, "detail": detail}


# ---------------------------------------------------------------- cycle
def run_cycle(session_factory, settings, graph_factory, *, holder: str | None = None, now=None,
              clock=None, instagram_oauth=None, sheets_factories=None):
    """One pass over all accounts. Returns the WorkerCycle, or None if another worker
    holds the lease. Never raises for a single account's failure. If the lease is lost
    mid-cycle the cycle stops ('aborted') without touching the new owner's lease.
    `now` fixes the clock; `clock` (callable) lets tests advance time during a cycle."""
    holder = holder or default_holder()
    fixed = now
    if clock is None:
        clock = (lambda: fixed) if fixed is not None else utcnow
    db = session_factory()
    try:
        if not acquire_lock(db, holder, clock()):
            log.info("Another worker holds the lease; skipping this cycle.")
            return None
        try:
            recover_interrupted_cycles(db, holder, clock())
            ing.recover_interrupted_runs(db, clock())
            cycle = m.WorkerCycle(holder=holder, status="running", started_at=clock(), outcomes=[],
                                  accounts_considered=0, accounts_processed=0, accounts_skipped=0,
                                  accounts_failed=0)
            db.add(cycle)
            db.commit()
            try:
                cipher = TokenCipher(settings.token_encryption_key)
            except CryptoError as e:
                cycle.status, cycle.error_summary, cycle.finished_at = "failed", str(e), clock()
                db.commit()
                return cycle

            # Instagram Login tokens are renewed before they can expire (Facebook ones cannot be).
            ig_oauth = instagram_oauth
            if ig_oauth is None and settings.instagram_login_configured:
                from .meta_connector import InstagramOAuth
                ig_oauth = InstagramOAuth(settings)
            if ig_oauth is not None:
                try:
                    refreshed = svc.refresh_instagram_tokens(db, cipher, ig_oauth, clock())
                    if any(refreshed.values()):
                        log.info("Instagram token refresh: %s", refreshed)
                except Exception as e:  # never let a refresh problem stop ingestion
                    db.rollback()
                    log.warning("Instagram token refresh skipped (%s)", type(e).__name__)

            outcomes = []

            def renew():
                if not heartbeat(db, holder, clock()):
                    raise ing.RunCancelled("worker lost its lease")

            lost = False
            for acc_id in list(db.scalars(select(m.InstagramAccount.id).order_by(m.InstagramAccount.id))):
                acc = db.get(m.InstagramAccount, acc_id)
                try:
                    renew()  # before starting an account: never begin work without the lease
                    res = process_account(db, cipher, acc, graph_factory, settings, clock(), progress=renew)
                except ing.RunCancelled:
                    db.rollback()
                    outcomes.append({"account_id": acc_id, "outcome": "aborted", "detail": "lease lost"})
                    lost = True
                    break
                except Exception as e:  # noqa: BLE001 - isolate every account
                    db.rollback()
                    log.exception("Worker: account %s failed (%s)", acc_id, type(e).__name__)
                    res = {"account_id": acc_id, "outcome": "failed",
                           "detail": f"unexpected error: {type(e).__name__}"}
                    audit.record(db, "worker.account_error", actor_label="worker",
                                 entity_type="instagram_account", entity_id=acc_id,
                                 client_id=getattr(acc, "client_id", None), outcome="failed",
                                 details={"error": type(e).__name__})
                if res.get("detail"):
                    res["detail"] = redact(str(res["detail"]))[:300]
                outcomes.append(res)

            cycle = db.get(m.WorkerCycle, cycle.id)
            cycle.outcomes = outcomes
            cycle.accounts_considered = len(outcomes)
            cycle.accounts_skipped = sum(o["outcome"] in SKIPPED for o in outcomes)
            cycle.accounts_failed = sum(o["outcome"] == "failed" for o in outcomes)
            cycle.accounts_processed = len(outcomes) - cycle.accounts_skipped - cycle.accounts_failed
            if lost:
                cycle.accounts_processed -= 1  # the aborted account
                cycle.status = "aborted"
                cycle.error_summary = "Lease lost (another worker took over); remaining accounts not processed."
                log.warning("Worker %s lost its lease; cycle %s aborted.", holder, cycle.id)
            else:
                cycle.status = "completed"
            cycle.finished_at = clock()
            db.commit()
            # TEST ONLY (off unless HOURLY_TEST_SHEET_ID is set): after the cycle result is saved, still
            # under the lease. It records its own outcome and can never change the cycle's.
            if not lost and settings.hourly_test_sheet_id:
                run_hourly_test(db, cipher, settings, graph_factory, sheets_factories, clock())
                db.refresh(cycle)  # a rolled-back hourly error must not leave the cycle expired
            if not lost:
                run_sheet_syncs(db, cipher, settings, graph_factory, sheets_factories, holder, clock)
                db.refresh(cycle)
            return cycle
        finally:
            release_lock(db, holder)
    finally:
        db.close()


def default_sheets_factories(settings):
    from .sheet_inspect import SheetsReader
    from .sheet_writer import SheetsWriter
    return (lambda sid: SheetsReader(settings.google_service_account_file, sid),
            lambda sid: SheetsWriter(settings.google_service_account_file, sid))


def run_hourly_test(db, cipher, settings, graph_factory, sheets_factories, now):
    """The test-only hourly sheet refresh. Never raises into the cycle."""
    from . import hourly_test
    reader_f, writer_f = sheets_factories or default_sheets_factories(settings)
    try:
        return hourly_test.run(db, cipher, settings, graph_factory, reader_f, writer_f, now)
    except Exception as e:  # noqa: BLE001 - a test feature must not break the worker
        db.rollback()
        log.exception("Hourly test sync failed (%s)", type(e).__name__)
        audit.record(db, "sheet.hourly_test_sync", actor_label="worker", outcome="failed",
                     details={"spreadsheet_id": settings.hourly_test_sheet_id, "error": type(e).__name__})
        return None


def run_sheet_syncs(db, cipher, settings, graph_factory, sheets_factories, holder, clock):
    """General automatic sheet sync for every enabled sheet that is due (sheet_sync.run_due).
    Runs after collection, under the worker lease; one sheet's failure never stops the others,
    and a sync problem never changes the cycle's own outcome."""
    from . import sheet_sync
    reader_f, writer_f = sheets_factories or default_sheets_factories(settings)

    def renew():
        if not heartbeat(db, holder, clock()):
            raise ing.RunCancelled("worker lost its lease")
    try:
        results = sheet_sync.run_due(db, cipher=cipher, settings=settings, graph_factory=graph_factory,
                                     reader_factory=reader_f, writer_factory=writer_f, now=clock(),
                                     holder=holder, before_each=renew)
        if results:
            log.info("Sheet syncs: %s", results)
        return results
    except ing.RunCancelled:
        db.rollback()
        log.warning("Sheet syncs stopped: worker lost its lease.")
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.exception("Sheet syncs failed (%s)", type(e).__name__)
    return None


def latest_cycles(db, limit: int = 10):
    return list(db.scalars(select(m.WorkerCycle).order_by(m.WorkerCycle.id.desc()).limit(limit)))
