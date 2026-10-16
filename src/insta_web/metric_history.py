"""Read model over the append-only metric snapshots: latest value, previous comparable value,
observed change. Nothing here writes; snapshots are never updated or deleted.

Semantics (Meta IG Media Insights): media metrics are LIFETIME counters (period fixed to
'lifetime'); data can lag up to 48 h; reach is an estimate of unique accounts. Therefore:
- "latest"   = the most recent successful snapshot of that post and metric (any run).
- "previous" = the most recent successful snapshot captured strictly EARLIER than "latest".
- "change"   = latest - previous, only when both are valid and comparable (same period).
  It is the difference between two captures, not activity in an hour or a day, and it can be
  negative when Meta revises a counter. Reach changes are not additive across intervals.
- A missing/unsupported/error snapshot never replaces a valid value and is never read as 0.
"""
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models as m

UNAVAILABLE = "n/a"


@dataclass
class MetricPair:
    metric: str
    current: float | None = None
    current_at: datetime | None = None
    previous: float | None = None
    previous_at: datetime | None = None
    change: float | None = None
    reason: str = ""            # why change (or current) is unavailable

    @property
    def comparable(self) -> bool:
        return self.change is not None


def _ok_snapshots(db: Session, media_id: int, metric: str, limit: int = 2):
    return list(db.scalars(select(m.MetricSnapshot).where(
        m.MetricSnapshot.media_id == media_id, m.MetricSnapshot.metric == metric,
        m.MetricSnapshot.status == m.SNAP_OK, m.MetricSnapshot.value.is_not(None))
        .order_by(m.MetricSnapshot.captured_at.desc(), m.MetricSnapshot.id.desc()).limit(limit)))


def pair(db: Session, media_id: int, metric: str) -> MetricPair:
    """Latest successful value and the previous comparable one for one post and metric."""
    snaps = _ok_snapshots(db, media_id, metric, limit=6)
    out = MetricPair(metric)
    if not snaps:
        out.reason = "no successful capture yet"
        return out
    cur = snaps[0]
    out.current, out.current_at = cur.value, cur.captured_at
    prev = next((s for s in snaps[1:] if s.captured_at < cur.captured_at), None)
    if prev is None:
        out.reason = "no earlier capture to compare with"
        return out
    out.previous, out.previous_at = prev.value, prev.captured_at
    if (prev.period or "lifetime") != (cur.period or "lifetime"):
        out.reason = f"not comparable ({prev.period} vs {cur.period})"
        return out
    out.change = cur.value - prev.value
    return out


def pairs(db: Session, media_id: int, metrics) -> dict[str, MetricPair]:
    return {k: pair(db, media_id, k) for k in metrics}


def latest_capture_status(db: Session, media_id: int, metric: str) -> m.MetricSnapshot | None:
    """The most recent snapshot of any status (to explain why a value is unavailable)."""
    return db.scalar(select(m.MetricSnapshot).where(
        m.MetricSnapshot.media_id == media_id, m.MetricSnapshot.metric == metric)
        .order_by(m.MetricSnapshot.captured_at.desc(), m.MetricSnapshot.id.desc()).limit(1))


def num(v):
    """Display/write form of a stored float: integral values as int."""
    if v is None:
        return None
    return int(v) if float(v).is_integer() else round(v, 4)
