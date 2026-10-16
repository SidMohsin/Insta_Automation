"""Operations helpers: liveness/health summary and SQLite backups. No secrets, no client data."""
import sqlite3
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from . import models as m
from .db import as_utc, utcnow

WORKER_STALE = timedelta(hours=2)        # hourly worker: no completed cycle for 2 h = problem
SYNC_OVERDUE = timedelta(hours=2)


def health_summary(db: Session, now=None) -> dict:
    """Machine-readable status for uptime monitors and the `healthcheck` command. Counts only."""
    now = now or utcnow()
    problems = []
    try:
        version = db.execute(text("select version_num from alembic_version")).scalar()
    except Exception:  # noqa: BLE001
        return {"status": "error", "problems": ["database unreadable"]}
    last = db.scalar(select(m.WorkerCycle).where(m.WorkerCycle.status == "completed")
                     .order_by(m.WorkerCycle.started_at.desc()).limit(1))
    age_min = None
    if last is None:
        problems.append("worker has never completed a cycle")
    else:
        age = now - as_utc(last.started_at)
        age_min = int(age.total_seconds() // 60)
        if age > WORKER_STALE:
            problems.append(f"no completed worker cycle for {age_min} min")
    failed = sum(1 for s in db.scalars(select(m.SheetSource).where(m.SheetSource.sync_enabled.is_(True)))
                 if s.last_sync_status in ("failed", "blocked")
                 or (s.next_sync_at and as_utc(s.next_sync_at) < now - SYNC_OVERDUE))
    if failed:
        problems.append(f"{failed} sheet sync(s) failed, blocked or overdue")
    reauth = db.scalar(select(m.InstagramAccount.id).where(
        m.InstagramAccount.enabled.is_(True),
        m.InstagramAccount.status.in_((m.NEEDS_REAUTH, m.MISSING_PERMISSIONS))).limit(1))
    if reauth:
        problems.append("an Instagram account needs reconnecting")
    return {"status": "ok" if not problems else "degraded", "migration": version,
            "worker_last_cycle_min_ago": age_min, "problems": problems}


def backup_sqlite(database_url: str, dest_dir: str | Path, keep_days: int = 30, now=None) -> Path:
    """Consistent online backup (SQLite backup API; safe while the app and worker run, WAL
    included). Keeps `keep_days` days of `app-YYYYmmddTHHMMSSZ.db` files in dest_dir."""
    if not database_url.startswith("sqlite:///"):
        raise ValueError("backup_sqlite only supports SQLite; use the database's own backup tool otherwise.")
    src_path = database_url.removeprefix("sqlite:///")
    now = now or utcnow()
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / f"app-{now:%Y%m%dT%H%M%SZ}.db"
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    try:
        out = sqlite3.connect(target)
        try:
            src.backup(out)
            ok = out.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            out.close()
    finally:
        src.close()
    if ok != "ok":
        target.unlink(missing_ok=True)
        raise RuntimeError(f"backup integrity check failed: {ok}")
    cutoff = now - timedelta(days=keep_days)
    for old in dest.glob("app-*.db"):
        try:
            stamp = old.stem.removeprefix("app-")
            from datetime import datetime, timezone
            when = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if when < cutoff:
            old.unlink(missing_ok=True)
    return target
