"""Media ingestion: list (paginated) -> upsert media index -> collect lifetime insights
-> append metric snapshots. One SyncRun per call, per account.

Reuses the legacy Meta conventions unchanged:
- pagination: insta_sync.meta_client.MetaClient.iter_media (cursor-based)
- metric lists: insta_sync.meta_client.MEDIA_METRICS (per media_product_type)
- per-metric fallback + error classification: MetaClient.get_media_insights / classify_error

Commit boundaries: the run row is committed first; the media index is committed after
listing; each media item's snapshots are committed individually. A later failure can
therefore never erase earlier media or observations, and the run row always ends in
success / partial / failed with counts that match what was stored.
"""
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from insta_sync.errors import MetaApiError
from insta_sync.meta_client import MEDIA_METRICS

from . import models as m
from .db import as_utc, utcnow
from .meta_connector import graph_for
from .security import CryptoError, TokenCipher, redact

log = logging.getLogger("insta_web.ingestion")

DEFAULT_MAX_MEDIA = 1000
TRIGGER_MANUAL = "manual_ingest"
ABORT_KINDS = ("invalid_token", "rate_limit")  # stop the whole run
_SHORTCODE = re.compile(r"instagram\.com/(?:[A-Za-z0-9_.]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")


# ---------------------------------------------------------------- pure helpers
def parse_meta_timestamp(value) -> datetime | None:
    """'2026-09-17T17:53:05+0000' -> aware UTC datetime; None if absent/unparseable."""
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            return datetime.strptime(value, fmt).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def shortcode_from_permalink(permalink) -> str | None:
    if not permalink:
        return None
    hit = _SHORTCODE.search(permalink)
    return hit.group(1) if hit else None


def requested_metrics(item: dict) -> list[str]:
    """Same selection MetaClient.get_media_insights uses."""
    return MEDIA_METRICS.get(item.get("media_product_type"), MEDIA_METRICS["FEED"])


def _numeric(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def classify_insights(item: dict, entries: list[dict], errors: list[str]) -> dict[str, tuple]:
    """-> {metric: (status, value, period, detail)}. Never turns a missing value into 0."""
    unsupported = {}
    for err in errors:  # MetaClient fallback format: "<metric>: <message>"
        name, _, msg = err.partition(":")
        unsupported[name.strip()] = msg.strip()
    out = {}
    for metric in requested_metrics(item):
        if metric in unsupported:
            out[metric] = (m.SNAP_UNSUPPORTED, None, None, redact(unsupported[metric]))
        else:
            out[metric] = (m.SNAP_MISSING, None, None, "not returned by Meta")
    for e in entries:  # later duplicates of the same metric replace earlier ones
        name = e.get("name")
        if not name:
            continue
        values = e.get("values") or []
        period = e.get("period")
        if not values or "value" not in values[0] or values[0]["value"] is None:
            out[name] = (m.SNAP_MISSING, None, period, "no value returned")
        elif _numeric(values[0]["value"]):
            out[name] = (m.SNAP_OK, float(values[0]["value"]), period, None)
        else:
            out[name] = (m.SNAP_ERROR, None, period, "non-numeric value (not stored)")
    return out


# ---------------------------------------------------------------- listing + media index
@dataclass
class Listing:
    items: list[dict]
    complete: bool          # cursors exhausted: every media item was listed
    limit_reached: bool     # stopped at max_media while more items exist
    error: MetaApiError | None = None


LIST_PROGRESS_EVERY = 25  # call progress() roughly once per listed page


def list_media(graph, ig_user_id: str, max_media: int, progress=None) -> Listing:
    """Follow cursors via MetaClient.iter_media. Asks for one item beyond max_media to
    tell 'no more media' apart from 'stopped at the safety limit'. `progress` (optional)
    is called periodically and may raise RunCancelled to stop safely."""
    items, seen, raw = [], set(), 0
    try:
        for it in graph.iter_media(ig_user_id, max_media + 1):
            raw += 1
            if progress and raw % LIST_PROGRESS_EVERY == 0:
                progress()
            mid = str(it.get("id") or "")
            if not mid or mid in seen:
                continue
            seen.add(mid)
            items.append(it)
    except MetaApiError as e:
        return Listing(items[:max_media], complete=False, limit_reached=False, error=e)
    if raw > max_media:
        return Listing(items[:max_media], complete=False, limit_reached=True)
    return Listing(items, complete=True, limit_reached=False)


def upsert_media(db: Session, account: m.InstagramAccount, items: list[dict], now: datetime):
    """Insert new media, refresh known media. Returns ({ig_media_id: Media}, created, updated)."""
    ids = [str(i["id"]) for i in items]
    existing = {r.ig_media_id: r for r in db.scalars(select(m.Media).where(
        m.Media.account_id == account.id, m.Media.ig_media_id.in_(ids or ["-"])))}
    rows, created, updated = {}, 0, 0
    for it in items:
        mid = str(it["id"])
        row = existing.get(mid)
        if row is None:
            row = m.Media(account_id=account.id, ig_media_id=mid, first_seen_at=now)
            db.add(row)
            created += 1
        else:
            updated += 1
        # Only overwrite fields Meta actually returned; keep earlier values otherwise.
        if it.get("media_type"):
            row.media_type = it["media_type"]
        if it.get("media_product_type"):
            row.media_product_type = it["media_product_type"]
        if it.get("permalink"):
            row.permalink = it["permalink"]
            row.shortcode = shortcode_from_permalink(it["permalink"]) or row.shortcode
        if "caption" in it:
            row.caption = it.get("caption")
        ts = parse_meta_timestamp(it.get("timestamp"))
        if ts:
            row.published_at = ts
        row.last_seen_at = now
        row.is_available = True
        rows[mid] = row
    db.flush()
    return rows, created, updated


def mark_unlisted_unavailable(db: Session, account: m.InstagramAccount, listed_ids: set[str]) -> int:
    """Only call after a COMPLETE scan. Rows are kept (history), just flagged."""
    n = 0
    for row in db.scalars(select(m.Media).where(m.Media.account_id == account.id,
                                                m.Media.is_available.is_(True))):
        if row.ig_media_id not in listed_ids:
            row.is_available = False
            n += 1
    return n


# ---------------------------------------------------------------- snapshots
def store_snapshots(db: Session, run: m.SyncRun, media: m.Media, results: dict[str, tuple],
                    captured_at: datetime) -> dict[str, int]:
    """Append one row per metric for this run. Idempotent within a run: an existing
    (run, media, metric) row is updated instead of duplicated."""
    published = as_utc(media.published_at)
    age = (captured_at - published).total_seconds() / 3600 if published else None
    existing = {s.metric: s for s in db.scalars(select(m.MetricSnapshot).where(
        m.MetricSnapshot.run_id == run.id, m.MetricSnapshot.subject_type == "media",
        m.MetricSnapshot.media_id == media.id))}
    counts = {m.SNAP_OK: 0, m.SNAP_MISSING: 0, m.SNAP_UNSUPPORTED: 0, m.SNAP_ERROR: 0}
    for metric, (status, value, period, detail) in results.items():
        snap = existing.get(metric)
        if snap is None:
            snap = m.MetricSnapshot(run_id=run.id, account_id=media.account_id, subject_type="media",
                                    media_id=media.id, metric=metric)
            db.add(snap)
        snap.status, snap.value, snap.detail = status, (value if status == m.SNAP_OK else None), detail
        snap.period, snap.window_kind = period or "lifetime", "lifetime"
        snap.captured_at, snap.age_hours = captured_at, age
        counts[status] += 1
    return counts


def collect_media_metrics(db: Session, run: m.SyncRun, media: m.Media, item: dict, graph,
                          captured_at: datetime) -> dict[str, int]:
    """One insights request (MetaClient falls back per metric if needed). Non-fatal
    API errors are stored as status=error rows plus a RunError; fatal ones propagate."""
    try:
        entries, errors = graph.get_media_insights(item)
    except MetaApiError as e:
        if e.kind in ABORT_KINDS:
            raise
        msg = redact(str(e))
        db.add(m.RunError(run_id=run.id, media_id=media.id, stage="insights", kind=e.kind,
                          code=e.code if isinstance(e.code, int) else None, message=msg))
        results = {name: (m.SNAP_ERROR, None, None, msg) for name in requested_metrics(item)}
        return store_snapshots(db, run, media, results, captured_at) | {"failed": 1}
    return store_snapshots(db, run, media, classify_insights(item, entries, errors), captured_at)


# ---------------------------------------------------------------- orchestration
TRIGGER_SCHEDULED_DAILY = "scheduled_daily"
TRIGGER_SCHEDULED_MILESTONE = "scheduled_milestone"
TRIGGER_HOURLY_TEST = "hourly_test"  # test-only refresh of posts linked in the hourly test sheet
TRIGGER_DISCOVERY = "discovery"      # bounded newest-media listing for newly pasted sheet links
TRIGGER_SHEET_SYNC = "sheet_sync"    # lifetime refresh of posts linked in synced sheets
DISCOVERY_WINDOW = 50                # newest media listed per account during discovery
RUN_STALE_AFTER = timedelta(hours=6)  # a "running" run older than this was interrupted


class AccountBusy(Exception):
    """Another ingestion run for this account is still running."""


class RunCancelled(Exception):
    """Raised by a progress callback (e.g. the worker lost its lease). The run stops at
    the next safe point; data committed so far is kept and the run is closed."""


def _fail_reauth(account: m.InstagramAccount, message: str):
    account.status = account.connection.status = m.NEEDS_REAUTH
    account.last_error = account.connection.last_error = message


def recover_interrupted_runs(db: Session, now: datetime, account_id: int | None = None) -> int:
    """Close runs left in 'running' by a killed process. Their stored data is kept."""
    q = select(m.SyncRun).where(m.SyncRun.status == m.RUN_RUNNING,
                                m.SyncRun.started_at < now - RUN_STALE_AFTER)
    if account_id is not None:
        q = q.where(m.SyncRun.account_id == account_id)
    n = 0
    for run in db.scalars(q):
        run.status = m.RUN_FAILED if run.media_processed == 0 else m.RUN_PARTIAL
        run.error_summary = "Interrupted: the process stopped before the run finished; stored data is kept."
        run.finished_at = now
        db.add(m.RunError(run_id=run.id, stage="account", kind="interrupted",
                          message="Run had no finish record; marked interrupted by recovery."))
        n += 1
    if n:
        db.commit()
    return n


def account_busy(db: Session, account_id: int, now: datetime) -> bool:
    return db.scalar(select(func.count()).select_from(m.SyncRun).where(
        m.SyncRun.account_id == account_id, m.SyncRun.status == m.RUN_RUNNING,
        m.SyncRun.started_at >= now - RUN_STALE_AFTER)) > 0


def _start_run(db, account, user, trigger, max_media, now) -> m.SyncRun:
    recover_interrupted_runs(db, now, account.id)
    if account_busy(db, account.id, now):
        raise AccountBusy(f"An ingestion run for @{account.ig_username} is already running.")
    run = m.SyncRun(account_id=account.id, initiated_by_user_id=user.id if user else None,
                    trigger=trigger, status=m.RUN_RUNNING, started_at=now, max_media=max_media,
                    pagination_complete=False, limit_reached=False, media_discovered=0, media_created=0,
                    media_updated=0, media_processed=0, media_failed=0, snapshots_ok=0,
                    snapshots_missing=0, snapshots_unsupported=0, snapshots_error=0)
    db.add(run)
    try:
        db.commit()  # uq_sync_runs_one_running_per_account makes this the atomic busy check
    except IntegrityError:
        db.rollback()
        raise AccountBusy(f"An ingestion run for @{account.ig_username} is already running.") from None
    return run


def _guarded(db, run_id, body) -> m.SyncRun:
    try:
        body()
    except RunCancelled as e:
        db.rollback()  # only the in-flight media item is discarded; earlier commits stay
        run = db.get(m.SyncRun, run_id)
        db.add(m.RunError(run_id=run_id, stage="account", kind="cancelled", message=str(e)[:300]))
        run.status = m.RUN_FAILED if run.media_processed == 0 else m.RUN_PARTIAL
        run.error_summary = f"Stopped safely: {e}. Data stored before it is kept."
        run.finished_at = utcnow()
        db.commit()
        raise
    except Exception as e:  # noqa: BLE001 - never leave a run stuck in "running"
        db.rollback()
        log.exception("Ingestion run %s crashed (%s)", run_id, type(e).__name__)
        run = db.get(m.SyncRun, run_id)
        db.add(m.RunError(run_id=run_id, stage="account", kind="internal",
                          message=f"Unexpected error: {type(e).__name__}"))
        run.status = m.RUN_FAILED if run.media_processed == 0 else m.RUN_PARTIAL
        run.error_summary = f"Unexpected error ({type(e).__name__}); data stored before it is kept."
        run.finished_at = utcnow()
        db.commit()
    return db.get(m.SyncRun, run_id)


def run_media_ingestion(db: Session, cipher: TokenCipher, account: m.InstagramAccount,
                        user: m.User | None, graph_factory, *, max_media: int = DEFAULT_MAX_MEDIA,
                        trigger: str = TRIGGER_MANUAL, now=None, progress=None) -> m.SyncRun:
    """Full ingestion: list all media (paginated), upsert, insights for each.
    `now` (tests/simulations) fixes the clock for the whole run. Raises AccountBusy
    if another run for the account is still running. `progress` is called during
    listing and after every media item; it may raise RunCancelled (re-raised after
    the run is closed)."""
    clock = (lambda: now) if now is not None else utcnow
    run = _start_run(db, account, user, trigger, max_media, clock())
    return _guarded(db, run.id,
                    lambda: _ingest(db, cipher, account, run, graph_factory, max_media, clock, progress))


def run_milestone_capture(db: Session, cipher: TokenCipher, account: m.InstagramAccount,
                          graph_factory, media_rows: list[m.Media], *, user: m.User | None = None,
                          trigger: str = TRIGGER_SCHEDULED_MILESTONE, now=None,
                          progress=None) -> m.SyncRun:
    """Targeted run: insights only for the given (already indexed) media, e.g. posts
    whose 7-day window is open. Same snapshot/milestone rules as a full run."""
    clock = (lambda: now) if now is not None else utcnow
    run = _start_run(db, account, user, trigger, len(media_rows), clock())
    run.media_discovered = len(media_rows)
    db.commit()

    def body():
        graph = _graph_or_finish(db, cipher, account, run, graph_factory)
        if graph is None:
            return
        pairs = [(x, {"id": x.ig_media_id, "media_type": x.media_type,
                      "media_product_type": x.media_product_type}) for x in media_rows]
        _collect_and_finish(db, account, run, graph, pairs, clock, [], progress)
    return _guarded(db, run.id, body)


def _finish(db: Session, run: m.SyncRun, status: str, summary: str | None):
    run.status, run.error_summary, run.finished_at = status, summary, utcnow()
    db.commit()


def _graph_or_finish(db, cipher, account, run, graph_factory):
    if account.connection.status == m.NEEDS_REAUTH:
        db.add(m.RunError(run_id=run.id, stage="account", kind="invalid_token",
                          message="Authorization expired or was revoked."))
        _finish(db, run, m.RUN_FAILED, "Authorization expired or was revoked. Reconnect Instagram.")
        return None
    try:
        token = cipher.decrypt(account.connection.token_ciphertext)
    except CryptoError as e:
        db.add(m.RunError(run_id=run.id, stage="account", kind="credential", message=str(e)))
        _finish(db, run, m.RUN_FAILED, f"Stored credential unreadable ({e}). Reconnect Instagram.")
        return None
    return graph_for(graph_factory, account.connection.provider, token)


def _ingest(db, cipher, account, run, graph_factory, max_media, clock, progress=None):
    graph = _graph_or_finish(db, cipher, account, run, graph_factory)
    if graph is None:
        return

    # 1. List media (paginated) and update the media index.
    listing = list_media(graph, account.ig_user_id, max_media, progress)
    run.pagination_complete, run.limit_reached = listing.complete, listing.limit_reached
    problems = []
    if listing.error is not None:
        e = listing.error
        msg = redact(str(e))
        db.add(m.RunError(run_id=run.id, stage="list_media", kind=e.kind,
                          code=e.code if isinstance(e.code, int) else None, message=msg))
        if e.kind == "invalid_token":
            _fail_reauth(account, msg)
        problems.append(f"Media listing stopped early ({e.kind}); {len(listing.items)} item(s) listed.")
        if not listing.items:
            return _finish(db, run, m.RUN_FAILED, " ".join(problems))
    if listing.limit_reached:
        problems.append(f"Stopped at the safety limit of {max_media} media; older media were not scanned.")

    rows, created, updated = upsert_media(db, account, listing.items, clock())
    if listing.complete:
        mark_unlisted_unavailable(db, account, set(rows))
    run.media_discovered, run.media_created, run.media_updated = len(listing.items), created, updated
    db.commit()

    pairs = [(rows[str(item["id"])], item) for item in listing.items]
    _collect_and_finish(db, account, run, graph, pairs, clock, problems, progress)


def _collect_and_finish(db, account, run, graph, pairs, clock, problems, progress=None):
    """Insights per media, each media committed on its own (snapshots + milestone)."""
    from .milestones import record_if_due  # local import: milestones imports models only

    aborted = None
    for media, item in pairs:
        captured_at = clock()
        try:
            counts = collect_media_metrics(db, run, media, item, graph, captured_at)
        except MetaApiError as e:
            db.rollback()
            msg = redact(str(e))
            db.add(m.RunError(run_id=run.id, media_id=media.id, stage="insights", kind=e.kind,
                              code=e.code if isinstance(e.code, int) else None, message=msg))
            if e.kind == "invalid_token":
                _fail_reauth(account, msg)
            aborted = e.kind
            db.commit()
            break
        db.flush()
        record_if_due(db, run, media, captured_at)
        run.media_processed += 1
        run.media_failed += counts.get("failed", 0)
        run.snapshots_ok += counts[m.SNAP_OK]
        run.snapshots_missing += counts[m.SNAP_MISSING]
        run.snapshots_unsupported += counts[m.SNAP_UNSUPPORTED]
        run.snapshots_error += counts[m.SNAP_ERROR]
        db.commit()
        if progress:
            progress()  # may raise RunCancelled; this media item is already committed

    if aborted:
        left = len(pairs) - run.media_processed
        problems.append(f"Stopped early ({aborted}); {left} media item(s) not processed.")
    if run.media_failed:
        problems.append(f"Insights failed for {run.media_failed} media item(s).")
    succeeded = run.media_processed - run.media_failed
    if pairs and succeeded == 0:
        status = m.RUN_FAILED
    elif problems:
        status = m.RUN_PARTIAL
    else:
        status = m.RUN_SUCCESS
    _finish(db, run, status, " ".join(problems) or None)


def run_discovery(db: Session, cipher: TokenCipher, account: m.InstagramAccount, graph_factory, *,
                  window: int = DISCOVERY_WINDOW, now=None) -> m.SyncRun:
    """List only the newest `window` media of one account (one page for the default window),
    index new posts and capture lifetime insights for the NEW ones only. Never marks older
    media unavailable (the listing is deliberately partial). Same run guard as ingestion
    (AccountBusy if another run is active)."""
    clock = (lambda: now) if now is not None else utcnow
    run = _start_run(db, account, None, TRIGGER_DISCOVERY, window, clock())

    def body():
        graph = _graph_or_finish(db, cipher, account, run, graph_factory)
        if graph is None:
            return
        listing = list_media(graph, account.ig_user_id, window)
        run.limit_reached = listing.limit_reached
        problems = []
        if listing.error is not None:
            e = listing.error
            msg = redact(str(e))
            db.add(m.RunError(run_id=run.id, stage="list_media", kind=e.kind,
                              code=e.code if isinstance(e.code, int) else None, message=msg))
            if e.kind == "invalid_token":
                _fail_reauth(account, msg)
            problems.append(f"Discovery listing stopped early ({e.kind}).")
            if not listing.items:
                return _finish(db, run, m.RUN_FAILED, " ".join(problems))
        before = {r for (r,) in db.execute(select(m.Media.ig_media_id).where(m.Media.account_id == account.id))}
        rows, created, updated = upsert_media(db, account, listing.items, clock())
        run.media_discovered, run.media_created, run.media_updated = len(listing.items), created, updated
        account.last_discovery_at = clock()
        db.commit()
        new_pairs = [(rows[str(i["id"])], i) for i in listing.items if str(i["id"]) not in before]
        _collect_and_finish(db, account, run, graph, new_pairs, clock, problems)
    return _guarded(db, run.id, body)


# ---------------------------------------------------------------- read helpers (callers enforce access)
def latest_run(db: Session, account_id: int) -> m.SyncRun | None:
    return db.scalar(select(m.SyncRun).where(m.SyncRun.account_id == account_id)
                     .order_by(m.SyncRun.id.desc()).limit(1))


def recent_runs(db: Session, account_id: int, limit: int = 10) -> list[m.SyncRun]:
    return list(db.scalars(select(m.SyncRun).where(m.SyncRun.account_id == account_id)
                           .order_by(m.SyncRun.id.desc()).limit(limit)))


def run_errors(db: Session, run_id: int, limit: int = 20) -> list[m.RunError]:
    return list(db.scalars(select(m.RunError).where(m.RunError.run_id == run_id)
                           .order_by(m.RunError.id).limit(limit)))


@dataclass
class MediaView:
    media: m.Media
    metrics: dict = field(default_factory=dict)   # metric -> latest MetricSnapshot
    captured_at: datetime | None = None


def media_overview(db: Session, account_id: int, limit: int = 200) -> tuple[list[MediaView], dict]:
    """Newest media first, each with its most recent run's observations."""
    media = list(db.scalars(select(m.Media).where(m.Media.account_id == account_id)
                            .order_by(m.Media.published_at.desc().nulls_last(), m.Media.id.desc())
                            .limit(limit)))
    ids = [x.id for x in media]
    latest = dict(db.execute(select(m.MetricSnapshot.media_id, func.max(m.MetricSnapshot.run_id))
                             .where(m.MetricSnapshot.media_id.in_(ids or [-1]))
                             .group_by(m.MetricSnapshot.media_id)).all())
    views = {x.id: MediaView(x) for x in media}
    if latest:
        for s in db.scalars(select(m.MetricSnapshot).where(
                m.MetricSnapshot.media_id.in_(list(latest)),
                m.MetricSnapshot.run_id.in_(set(latest.values())))):
            if latest.get(s.media_id) == s.run_id:
                v = views[s.media_id]
                v.metrics[s.metric] = s
                v.captured_at = s.captured_at
    totals = {
        "media": db.scalar(select(func.count()).select_from(m.Media).where(m.Media.account_id == account_id)),
        "available": db.scalar(select(func.count()).select_from(m.Media).where(
            m.Media.account_id == account_id, m.Media.is_available.is_(True))),
        "snapshots": db.scalar(select(func.count()).select_from(m.MetricSnapshot).where(
            m.MetricSnapshot.account_id == account_id)),
    }
    return [views[i] for i in ids], totals
