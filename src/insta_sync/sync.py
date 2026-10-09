"""Orchestration: Meta -> normalized rows -> Google Sheets."""
from datetime import date as Date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .errors import MetaApiError, SheetsError
from .meta_client import ACCOUNT_METRICS
from .normalize import (DAILY_HEADERS, MEDIA_HEADERS, account_rows, followers_row,
                        media_rows, utc_now_str)

DAILY_TAB = "Daily_Account"
MEDIA_TAB = "Media"
FATAL_KINDS = ("invalid_token", "permission", "rate_limit", "network")
# Meta's account insights day buckets end at midnight US Pacific (observed live:
# time_series end_time = 07:00 UTC during PDT). Daily windows follow that zone.
META_DAY_TZ = ZoneInfo("America/Los_Angeles")


def report_days(n: int, now=None) -> list[tuple[str, int, int]]:
    """The n complete Meta (Pacific) days ending yesterday, oldest first, as
    (date_label, since_unix, until_unix). DST-aware: a day may be 23 or 25 hours."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(META_DAY_TZ).date()
    out = []
    for i in range(n, 0, -1):
        d: Date = today - timedelta(days=i)
        start = datetime.combine(d, time.min, META_DAY_TZ)
        end = datetime.combine(d + timedelta(days=1), time.min, META_DAY_TZ)
        out.append((d.isoformat(), int(start.timestamp()), int(end.timestamp())))
    return out


def collect(meta, cfg, *, now=None):
    """Fetch everything from Meta. Returns (account, daily_rows, media_rows, warnings)."""
    warnings = []
    fetched_at = utc_now_str()
    account = meta.get_account(cfg.ig_account_id)
    account.setdefault("id", cfg.ig_account_id)

    daily = []
    today = (now or datetime.now(timezone.utc)).astimezone(META_DAY_TZ).date().isoformat()
    f = followers_row(account, today, fetched_at)
    if f:
        daily.append(f)
    for date, since, until in report_days(cfg.account_days, now):
        responses = {}
        for metric in ACCOUNT_METRICS:
            try:
                responses[metric] = meta.get_account_metric(account["id"], metric, since, until)
            except MetaApiError as e:
                if e.kind in FATAL_KINDS:
                    raise
                warnings.append(f"account {metric} {date}: {e}")
        rows, missing = account_rows(account, date, responses, fetched_at)
        daily += rows
        warnings += [f"account {m} {date}: no value returned (not recorded as 0)" for m in missing]

    media_items = list(meta.iter_media(account["id"], cfg.media_limit))
    if cfg.test_media_id and all(m["id"] != cfg.test_media_id for m in media_items):
        media_items.append(meta.get_media(cfg.test_media_id))

    media = []
    for item in media_items:
        try:
            entries, errs = meta.get_media_insights(item)
        except MetaApiError as e:
            if e.kind in FATAL_KINDS:
                raise
            warnings.append(f"media {item['id']}: {e}")
            continue
        rows, missing = media_rows(account, item, entries, fetched_at)
        media += rows
        warnings += [f"media {item['id']} {err}" for err in errs]
        warnings += [f"media {item['id']} {m}: no value returned (not recorded as 0)" for m in missing]
    return account, daily, media, warnings


def write(sheets, daily, media, warnings=None) -> dict:
    sheets.ensure_tab(DAILY_TAB, DAILY_HEADERS)
    sheets.ensure_tab(MEDIA_TAB, MEDIA_HEADERS)
    result = {
        DAILY_TAB: sheets.upsert(DAILY_TAB, DAILY_HEADERS, daily),
        MEDIA_TAB: sheets.upsert(MEDIA_TAB, MEDIA_HEADERS, media),
    }
    # Formatting is cosmetic: data is already written, so a failure is a warning.
    for tab, headers in ((DAILY_TAB, DAILY_HEADERS), (MEDIA_TAB, MEDIA_HEADERS)):
        try:
            sheets.format_tab(tab, headers)
        except SheetsError as e:
            if warnings is not None:
                warnings.append(f"formatting {tab} failed: {e}")
    return result


def snapshot(sheets) -> dict:
    return {
        DAILY_TAB: sheets.summarize(DAILY_TAB, DAILY_HEADERS),
        MEDIA_TAB: sheets.summarize(MEDIA_TAB, MEDIA_HEADERS),
    }


def run_sync(meta, sheets, cfg) -> dict:
    account, daily, media, warnings = collect(meta, cfg)
    result = write(sheets, daily, media, warnings)
    return {"account": account.get("username"), "fetched": {"daily": len(daily), "media": len(media)},
            "written": result, "warnings": warnings, "daily_rows": daily, "media_rows": media}
