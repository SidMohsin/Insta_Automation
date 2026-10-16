"""Phase 9: reporting (per-post rows, weekly/monthly summaries, CSV). Read-only.

Semantics (docs/WEB_APP_PLAN.md + workbook review):
- 7-day values come ONLY from milestone rows (linked to the source snapshot captured at
  >= 168 h). They are 'on_time' (< 192 h) or 'late'; posts without a milestone have none.
- Lifetime values are the most recent capture of each post, labelled "as of <timestamp>".
  They are totals at that moment, never gains, and are never mixed into 7-day figures.
- Summaries: 7-day totals/averages use ON-TIME 7-day values only; late and missing 7-day
  values are counted explicitly. Lifetime totals are reported separately and labelled.
- Reporting periods use the post's publish time in the CLIENT's timezone (ISO week starting
  Monday; calendar month).
- Engagement = Instagram total_interactions (PROVISIONAL definition, pending confirmation).
Every query is scoped by the caller's client memberships (services.accessible_client_ids).
"""
import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import milestones as ms
from . import models as m
from . import services as svc
from .db import as_utc

METRICS = ["views", "reach", "total_interactions", "likes", "comments", "shares", "saved"]
LABELS = {"views": "Views", "reach": "Reach", "total_interactions": "Engagement (provisional: total_interactions)",
          "likes": "Likes", "comments": "Comments", "shares": "Shares", "saved": "Saves"}
ENGAGEMENT_NOTE = "Engagement = Instagram total_interactions (provisional definition, pending confirmation)."


class ReportError(Exception):
    pass


def valid_timezone(name: str) -> bool:
    """A real IANA zone in Area/City form (e.g. Asia/Kolkata), or UTC. Legacy abbreviations
    such as 'IST' or 'EST' are rejected because they are ambiguous."""
    if not name or not (name == "UTC" or "/" in name):
        return False
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


@dataclass
class Filters:
    client_id: int | None = None
    brand_id: int | None = None
    account_id: int | None = None
    assignee_id: int | None = None
    content_type: str | None = None   # media_product_type (REELS, FEED, STORY, ...)
    date_from: date | None = None     # inclusive, publish date in the client's timezone
    date_to: date | None = None       # inclusive


@dataclass
class PostRow:
    media_id: int
    client: str
    client_id: int
    timezone: str
    brand: str
    account: str
    assignee: str
    content_type: str
    shortcode: str
    permalink: str
    published_utc: datetime | None
    published_local: datetime | None
    seven_day_status: str            # on_time | late | none
    seven_day_reason: str
    seven_day_age_hours: float | None
    seven_day: dict = field(default_factory=dict)   # metric -> value or None
    lifetime_as_of: datetime | None = None
    lifetime: dict = field(default_factory=dict)    # metric -> value or None


def _scoped_media(db: Session, user: m.User, f: Filters):
    q = (select(m.Media, m.InstagramAccount, m.Client, m.Brand)
         .join(m.InstagramAccount, m.InstagramAccount.id == m.Media.account_id)
         .join(m.Client, m.Client.id == m.InstagramAccount.client_id)
         .join(m.Brand, m.Brand.id == m.InstagramAccount.brand_id))
    ids = svc.accessible_client_ids(db, user)
    if ids is not None:
        q = q.where(m.InstagramAccount.client_id.in_(ids or {-1}))
    if f.client_id is not None:
        if ids is not None and f.client_id not in ids:
            raise svc.AccessDenied("client")
        q = q.where(m.InstagramAccount.client_id == f.client_id)
    if f.brand_id is not None:
        q = q.where(m.InstagramAccount.brand_id == f.brand_id)
    if f.account_id is not None:
        q = q.where(m.InstagramAccount.id == f.account_id)
    if f.assignee_id is not None:
        q = q.where(m.InstagramAccount.assigned_user_id == f.assignee_id)
    if f.content_type:
        q = q.where(m.Media.media_product_type == f.content_type)
    # Coarse UTC pre-filter (+/- 1 day covers every timezone); exact check in the client's zone.
    if f.date_from:
        q = q.where(m.Media.published_at >= datetime.combine(f.date_from - timedelta(days=1), datetime.min.time()))
    if f.date_to:
        q = q.where(m.Media.published_at < datetime.combine(f.date_to + timedelta(days=2), datetime.min.time()))
    return db.execute(q.order_by(m.Media.published_at.desc().nulls_last(), m.Media.id)).all()


def _latest_lifetime(db: Session, media_ids: list[int]) -> dict:
    """media_id -> (captured_at, {metric: value or None}) from the most recent run with snapshots."""
    if not media_ids:
        return {}
    latest = dict(db.execute(select(m.MetricSnapshot.media_id, func.max(m.MetricSnapshot.run_id))
                             .where(m.MetricSnapshot.media_id.in_(media_ids))
                             .group_by(m.MetricSnapshot.media_id)).all())
    out = {}
    for s in db.scalars(select(m.MetricSnapshot).where(m.MetricSnapshot.media_id.in_(list(latest)),
                                                       m.MetricSnapshot.run_id.in_(set(latest.values())))):
        if latest.get(s.media_id) != s.run_id:
            continue
        at, vals = out.setdefault(s.media_id, (as_utc(s.captured_at), {}))
        vals[s.metric] = s.value if s.status == m.SNAP_OK else None
    return out


def post_rows(db: Session, user: m.User, f: Filters, now=None) -> list[PostRow]:
    rows = _scoped_media(db, user, f)
    life = _latest_lifetime(db, [x.Media.id for x in rows])
    out = []
    for media, acc, client, brand in rows:
        tz = ZoneInfo(client.timezone if valid_timezone(client.timezone) else m.DEFAULT_CLIENT_TZ)
        pub = as_utc(media.published_at)
        local = pub.astimezone(tz) if pub else None
        if (f.date_from or f.date_to) and local is None:
            continue
        if f.date_from and local.date() < f.date_from:
            continue
        if f.date_to and local.date() > f.date_to:
            continue
        mv = ms.milestone_for(db, media.id)
        if mv is None:
            status, reason, age, seven = "none", _why_none(media, now), None, {}
        else:
            status = "late" if mv.is_late else "on_time"
            reason = f"captured at {mv.age_hours:.1f} h" + (" (late)" if mv.is_late else "")
            age = mv.age_hours
            seven = {k: (v if st == m.SNAP_OK else None) for k, (st, v) in mv.values.items()}
        at, lvals = life.get(media.id, (None, {}))
        out.append(PostRow(
            media_id=media.id, client=client.name, client_id=client.id, timezone=str(tz), brand=brand.name,
            account=acc.ig_username, assignee=acc.assigned_user.email if acc.assigned_user else "",
            content_type=media.media_product_type or "", shortcode=media.shortcode or media.ig_media_id,
            permalink=media.permalink or "", published_utc=pub, published_local=local,
            seven_day_status=status, seven_day_reason=reason, seven_day_age_hours=age,
            seven_day={k: seven.get(k) for k in METRICS}, lifetime_as_of=at,
            lifetime={k: lvals.get(k) for k in METRICS}))
    return out


def _why_none(media: m.Media, now) -> str:
    if media.published_at is None:
        return "publish time unknown"
    from .db import utcnow
    now = now or utcnow()
    seen = ms.age_hours(media.published_at, media.first_seen_at)
    age = ms.age_hours(media.published_at, now)
    if seen >= ms.LATE_HOURS:
        return f"first seen {seen:.0f} h after publishing; no 7-day value possible"
    if age < ms.MILESTONE_HOURS:
        return f"not 7 days old yet ({age:.0f} h)"
    return "no 7-day capture recorded"


# ---------------------------------------------------------------- summaries
def period_start(local: datetime, period: str) -> date:
    d = local.date()
    if period == "week":
        return d - timedelta(days=d.weekday())   # ISO week, Monday start
    if period == "month":
        return d.replace(day=1)
    raise ReportError("period must be 'week' or 'month'")


def summaries(rows: list[PostRow], period: str) -> list[dict]:
    groups: dict[tuple, list[PostRow]] = {}
    for r in rows:
        if r.published_local is None:
            continue
        key = (period_start(r.published_local, period), r.client, r.brand, r.account)
        groups.setdefault(key, []).append(r)
    out = []
    for (start, client, brand, account), rs in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1:]),
                                                      reverse=False):
        on_time = [r for r in rs if r.seven_day_status == "on_time"]
        s = {"period": period, "period_start": start, "client": client, "brand": brand, "account": account,
             "posts": len(rs), "posts_with_on_time_7d": len(on_time),
             "posts_with_late_7d_only": sum(r.seven_day_status == "late" for r in rs),
             "posts_without_7d": sum(r.seven_day_status == "none" for r in rs)}
        for k in METRICS:
            vals = [r.seven_day[k] for r in on_time if r.seven_day.get(k) is not None]
            s[f"7d_{k}_total"] = sum(vals) if vals else None
            s[f"7d_{k}_avg"] = (sum(vals) / len(vals)) if vals else None
            s[f"7d_{k}_posts_missing"] = len(on_time) - len(vals)
            lt = [r.lifetime[k] for r in rs if r.lifetime.get(k) is not None]
            s[f"lifetime_{k}_total_as_of_latest"] = sum(lt) if lt else None
        out.append(s)
    return out


# ---------------------------------------------------------------- CSV
POST_COLUMNS = (["client", "brand", "account", "assignee", "content_type", "shortcode", "permalink",
                 "published_utc", "published_local", "client_timezone", "7d_status", "7d_capture_age_hours"]
                + [f"7d_{k}" for k in METRICS] + ["lifetime_as_of_utc"] + [f"lifetime_{k}" for k in METRICS])


def _safe(v) -> str:
    """CSV cell: None -> '' and neutralise spreadsheet formula injection."""
    if v is None:
        return ""
    if isinstance(v, float):
        v = int(v) if v.is_integer() else round(v, 4)
    if isinstance(v, datetime):
        v = v.isoformat(timespec="seconds")
    s = str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def posts_csv(rows: list[PostRow]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(POST_COLUMNS)
    for r in rows:
        w.writerow([_safe(x) for x in [
            r.client, r.brand, r.account, r.assignee, r.content_type, r.shortcode, r.permalink,
            r.published_utc, r.published_local, r.timezone, r.seven_day_status,
            None if r.seven_day_age_hours is None else round(r.seven_day_age_hours, 1)]
            + [r.seven_day.get(k) for k in METRICS] + [r.lifetime_as_of] + [r.lifetime.get(k) for k in METRICS]])
    return buf.getvalue()


def summary_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    if not rows:
        csv.writer(buf, lineterminator="\r\n").writerow(["period", "period_start", "client", "brand", "account", "posts"])
        return buf.getvalue()
    cols = list(rows[0].keys())
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(cols)
    for r in rows:
        w.writerow([_safe(r[c]) for c in cols])
    return buf.getvalue()


# ---------------------------------------------------------------- top posts ("which content works")
def engagement_rate(values: dict) -> float | None:
    """Engagement ÷ reach × 100 (both from the same window). None if either is missing or reach is 0."""
    eng, reach = values.get("total_interactions"), values.get("reach")
    if eng is None or not reach:
        return None
    return round(eng / reach * 100, 2)


def _on_time(r: PostRow, k: str):
    return r.seven_day.get(k) if r.seven_day_status == "on_time" else None


RANKINGS = {
    "views_7d": ("Views – first 7 days", lambda r: _on_time(r, "views")),
    "engagement_7d": ("Engagement – first 7 days", lambda r: _on_time(r, "total_interactions")),
    "er_7d": ("Engagement rate – first 7 days", lambda r: engagement_rate(r.seven_day)
              if r.seven_day_status == "on_time" else None),
    "views_lifetime": ("Views – total so far", lambda r: r.lifetime.get("views")),
    "er_lifetime": ("Engagement rate – total so far", lambda r: engagement_rate(r.lifetime)),
}
DEFAULT_RANKING = "views_7d"


def top_posts(rows: list[PostRow], key: str, limit: int = 50) -> tuple[list[tuple[int, PostRow, float]], int]:
    """Posts ranked by one measure (highest first). Posts without that value are not ranked
    (never treated as 0) and are only counted. 7-day measures compare every post over the same
    first-seven-days window; lifetime measures favour older posts."""
    key = key if key in RANKINGS else DEFAULT_RANKING
    fn = RANKINGS[key][1]
    scored = [(fn(r), r) for r in rows]
    ranked = sorted([(v, r) for v, r in scored if v is not None], key=lambda x: (-x[0], x[1].shortcode))
    return [(i + 1, r, v) for i, (v, r) in enumerate(ranked[:limit])], len(scored) - len(ranked)
