"""Milestones (a post's value at a fixed age) and the daily snapshot-selection rule.

Windows (WINDOWS): 7 days, 30 days and 90 days; "1d" only for testing (ALLOW_TEST_WINDOWS=1).
Rules per window (docs/WEB_APP_PLAN.md, "Automation rules"), e.g. 7 days:
- The value comes from the first capture at >= 168 h after publication.
- A capture at >= 192 h is marked late and keeps its actual age.
- Posts first seen at >= 192 h after publication never get that window's milestone
  (they only have "lifetime as of date" snapshots).
- At most one milestone per post, window and metric, linked to its source snapshot. A
  missing/unsupported source metric stays missing; no value is fabricated.

Daily selection rule (reporting helper; the plan leaves reporting granularity open):
- For each local calendar day (IANA timezone, DST-aware), the day's value of a lifetime
  metric is the LAST status=ok snapshot captured that day. Days without an ok snapshot
  have no value. Day-over-day change = difference of consecutive available days' values;
  lifetime totals are never summed.
"""
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from . import models as m
from .db import as_utc

# window -> (hours, late_hours). Capture at >= hours; late at >= late_hours; a post first seen at
# >= late_hours never gets that window. Every window is captured once per post.
WINDOWS = {"1d": (24, 48), "7d": (168, 192), "30d": (720, 744), "90d": (2160, 2184)}
WINDOW_LABELS = {"1d": "1 day (testing only)", "7d": "7 days", "30d": "30 days", "90d": "90 days"}
WINDOW_ADJ = {"1d": "1-day", "7d": "7-day", "30d": "30-day", "90d": "90-day"}   # for messages
TEST_WINDOWS = ("1d",)          # captured and selectable only with ALLOW_TEST_WINDOWS=1
RETRY_SPAN_HOURS = 48           # targeted captures are retried this long after a window opens
MILESTONE_HOURS, LATE_HOURS = WINDOWS["7d"]


def test_windows_enabled() -> bool:
    """Testing aid (e.g. a 1-day window to see a real milestone write within a day). Off by default."""
    return os.environ.get("ALLOW_TEST_WINDOWS", "").strip().lower() in ("1", "true", "yes")


def active_windows() -> tuple[str, ...]:
    return tuple(w for w in WINDOWS if w not in TEST_WINDOWS or test_windows_enabled())


def age_hours(published: datetime, at: datetime) -> float:
    return (as_utc(at) - as_utc(published)).total_seconds() / 3600


def milestone_eligibility(published: datetime | None, first_seen: datetime | None,
                          captured_at: datetime, window: str = m.MILESTONE_7D) -> tuple[bool, bool]:
    """-> (eligible, is_late) for a capture at captured_at, for one window."""
    hours, late = WINDOWS[window]
    if published is None or first_seen is None:
        return False, False
    if age_hours(published, first_seen) >= late:
        return False, False  # discovered too late: never this window's milestone
    age = age_hours(published, captured_at)
    if age < hours:
        return False, False
    return True, age >= late


def has_milestone(db: Session, media_id: int, milestone: str = m.MILESTONE_7D) -> bool:
    return db.scalar(select(exists().where(m.Milestone.media_id == media_id,
                                           m.Milestone.milestone == milestone)))


def record_if_due(db: Session, run: m.SyncRun, media: m.Media, captured_at: datetime) -> int:
    """Create every due milestone (7/30/90 days; 1 day when testing) for this media from this
    run's snapshots, if eligible and not yet recorded. Skips when the run's insights request
    for the media failed (all rows status=error) so a later run can still capture it. Returns
    rows created. The caller commits; the unique constraint backs up the existence check."""
    due = []
    for window in active_windows():
        eligible, late = milestone_eligibility(media.published_at, media.first_seen_at, captured_at, window)
        if eligible and not has_milestone(db, media.id, window):
            due.append((window, late))
    if not due:
        return 0
    snaps = list(db.scalars(select(m.MetricSnapshot).where(
        m.MetricSnapshot.run_id == run.id, m.MetricSnapshot.subject_type == "media",
        m.MetricSnapshot.media_id == media.id)))
    if not snaps or all(s.status == m.SNAP_ERROR for s in snaps):
        return 0
    age = age_hours(media.published_at, captured_at)
    for window, late in due:
        for s in snaps:
            db.add(m.Milestone(media_id=media.id, milestone=window, metric=s.metric, snapshot_id=s.id,
                               run_id=run.id, captured_at=captured_at, age_hours=age, is_late=late))
    return len(snaps) * len(due)


# Retry policy for TARGETED (hourly) captures. A post whose insights keep failing is
# retried by the hourly worker at most MAX_TARGETED_ATTEMPTS times and never after
# RETRY_DEADLINE_HOURS. After that only the regular daily full ingestion keeps taking
# snapshots of it; if one of those succeeds, record_if_due still records a (late)
# milestone with its real age. Nothing is fabricated when insights stay unavailable.
RETRY_DEADLINE_HOURS = LATE_HOURS + 24          # 216 h
MAX_TARGETED_ATTEMPTS = 6
# Failures that say nothing about the post itself (account-wide or transient transport).
NOT_COUNTED_KINDS = ("rate_limit", "invalid_token", "network", "cancelled", "interrupted", "internal")


def failed_targeted_attempts(db: Session, media_ids: list[int], since: datetime | None = None) -> dict[int, int]:
    """Number of targeted-capture runs (started at/after `since`, i.e. within the window that is
    open now) whose insights request for each media failed."""
    if not media_ids:
        return {}
    from .ingestion import TRIGGER_SCHEDULED_MILESTONE
    q = (select(m.RunError.media_id, func.count(func.distinct(m.RunError.run_id)))
         .join(m.SyncRun, m.SyncRun.id == m.RunError.run_id)
         .where(m.RunError.media_id.in_(media_ids), m.RunError.stage == "insights",
                m.SyncRun.trigger == TRIGGER_SCHEDULED_MILESTONE,
                m.RunError.kind.not_in(NOT_COUNTED_KINDS)))
    if since is not None:
        q = q.where(m.SyncRun.started_at >= since)
    return dict(db.execute(q.group_by(m.RunError.media_id)).all())


def due_media(db: Session, account_id: int, now: datetime) -> list[m.Media]:
    """Media that need a targeted capture now, for any active window (7/30/90 days; 1 day when
    testing): published between `hours` and `hours + 48 h` ago, first seen before the window's
    late cutoff, no milestone for that window yet, still listed by Instagram, and fewer than
    MAX_TARGETED_ATTEMPTS failed targeted attempts within the open window."""
    windows = active_windows()
    open_ranges = [and_(m.Media.published_at <= now - timedelta(hours=WINDOWS[w][0]),
                        m.Media.published_at > now - timedelta(hours=WINDOWS[w][0] + RETRY_SPAN_HOURS))
                   for w in windows]
    rows = list(db.scalars(select(m.Media).where(
        m.Media.account_id == account_id, m.Media.is_available.is_(True),
        m.Media.published_at.is_not(None), m.Media.first_seen_at.is_not(None), or_(*open_ranges))))
    if not rows:
        return []
    have = set(db.execute(select(m.Milestone.media_id, m.Milestone.milestone).where(
        m.Milestone.media_id.in_([x.id for x in rows])).distinct()).all())
    due = []
    for x in rows:
        age, seen = age_hours(x.published_at, now), age_hours(x.published_at, x.first_seen_at)
        if any(WINDOWS[w][0] <= age < WINDOWS[w][0] + RETRY_SPAN_HOURS and seen < WINDOWS[w][1]
               and (x.id, w) not in have for w in windows):
            due.append(x)
    attempts = failed_targeted_attempts(db, [x.id for x in due], since=now - timedelta(hours=RETRY_SPAN_HOURS))
    return [x for x in due if attempts.get(x.id, 0) < MAX_TARGETED_ATTEMPTS]


@dataclass
class MilestoneView:
    captured_at: datetime
    age_hours: float
    is_late: bool
    values: dict  # metric -> (status, value)


def milestone_for(db: Session, media_id: int, window: str = m.MILESTONE_7D) -> MilestoneView | None:
    rows = list(db.scalars(select(m.Milestone).where(m.Milestone.media_id == media_id,
                                                     m.Milestone.milestone == window)))
    if not rows:
        return None
    first = rows[0]
    return MilestoneView(first.captured_at, first.age_hours, first.is_late,
                         {r.metric: (r.snapshot.status, r.snapshot.value) for r in rows})


# ---------------------------------------------------------------- daily selection
def daily_values(db: Session, media_id: int, metric: str, tz: str = "UTC") -> dict[date, float]:
    """Last ok snapshot per local calendar day (see module docstring)."""
    zone = ZoneInfo(tz)
    out: dict[date, tuple[datetime, float]] = {}
    for s in db.scalars(select(m.MetricSnapshot).where(
            m.MetricSnapshot.media_id == media_id, m.MetricSnapshot.metric == metric,
            m.MetricSnapshot.status == m.SNAP_OK).order_by(m.MetricSnapshot.captured_at, m.MetricSnapshot.id)):
        at = as_utc(s.captured_at)
        day = at.astimezone(zone).date()
        if day not in out or at >= out[day][0]:
            out[day] = (at, s.value)
    return {d: v for d, (_, v) in sorted(out.items())}


def daily_changes(values: dict[date, float]) -> dict[date, float]:
    """Change vs the previous AVAILABLE day (gaps are not interpolated or summed)."""
    days = sorted(values)
    return {d: values[d] - values[p] for p, d in zip(days, days[1:])}
