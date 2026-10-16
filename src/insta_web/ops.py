"""Operations helpers: liveness/health summary, SQLite backups, off-site copies and chat
alerts. No secrets, no client data."""
import socket
import sqlite3
import subprocess
from datetime import timedelta
from pathlib import Path

import httpx

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from . import models as m
from .db import as_utc, utcnow
from .security import redact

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


# ------------------------------------------------------------------ off-site copies
class OffsiteError(RuntimeError):
    pass


def offsite_copy(backup: Path, remote: str, keep_days: int, run=None, rclone: str = "rclone") -> str:
    """Copy one verified backup to an rclone remote (e.g. a company Google Shared Drive) and
    delete remote backups older than keep_days. rclone verifies the upload (size + checksum)
    and keeps the destination's credentials in its own config; nothing secret passes here."""
    run = run or subprocess.run
    if ":" not in remote:
        raise OffsiteError("OFFSITE_BACKUP_REMOTE must be an rclone remote such as insta-offsite:")
    folder = remote if remote.endswith((":", "/")) else remote + "/"
    target = folder + backup.name
    steps = ([rclone, "copyto", str(backup), target],
             [rclone, "delete", remote, "--min-age", f"{keep_days}d", "--include", "app-*.db"])
    for cmd in steps:
        try:
            res = run(cmd, capture_output=True, text=True, timeout=1800)
        except FileNotFoundError:
            raise OffsiteError("rclone is not installed (apt install rclone)") from None
        except subprocess.TimeoutExpired:
            raise OffsiteError(f"rclone {cmd[1]} timed out") from None
        if res.returncode != 0:
            detail = redact((res.stderr or "").strip())[-500:]
            raise OffsiteError(f"rclone {cmd[1]} failed (exit {res.returncode}): {detail}")
    return target


# ------------------------------------------------------------------ chat alerts
def alert_text(unit: str, summary: dict | None, host: str | None = None) -> str:
    """Short alert for a chat space: which unit failed and the health problems (counts only)."""
    host = host or socket.gethostname()
    if unit == "test":
        return f"Instagram Reporting on {host}: test alert. Alerts are working."
    lines = [f"Instagram Reporting on {host}: {unit} failed."]
    if summary is None:
        lines.append("Health: unavailable (database could not be read).")
    else:
        lines.append(f"Health: {summary['status']}.")
        lines += [f"- {p}" for p in summary.get("problems", [])]
    lines.append(f"On the server: journalctl -u {unit} -n 50")
    return "\n".join(lines)


def send_alert(webhook_url: str, text: str, post=None) -> None:
    """POST {"text": ...} (Google Chat and Slack incoming webhooks). The URL contains a key:
    it is never printed, logged or put in an error message."""
    if not webhook_url.lower().startswith("https://"):
        raise ValueError("ALERT_WEBHOOK_URL must start with https://")
    post = post or httpx.post
    try:
        r = post(webhook_url, json={"text": text[:3500]}, timeout=15)
    except httpx.HTTPError as e:
        raise RuntimeError(f"alert webhook could not be reached ({type(e).__name__})") from None
    if r.status_code >= 300:
        raise RuntimeError(f"alert webhook answered HTTP {r.status_code}")
