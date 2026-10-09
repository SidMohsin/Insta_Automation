"""Turn Meta API responses into flat sheet rows. Missing values are never zero-filled."""
from datetime import datetime, timezone

DAILY_HEADERS = ["row_key", "date", "ig_username", "ig_account_id", "metric_name",
                 "metric_value", "period", "fetched_at"]
MEDIA_HEADERS = ["row_key", "ig_username", "ig_account_id", "media_id", "media_type",
                 "media_product_type", "caption", "permalink", "media_timestamp",
                 "metric_name", "metric_value", "period", "fetched_at"]


TS_FORMAT = "%Y-%m-%d %H:%M:%S UTC"


def utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime(TS_FORMAT)


def fmt_ts(value: str) -> str:
    """Meta timestamps ('2026-09-17T17:53:05+0000') -> '2026-09-17 17:53:05 UTC'.
    Unparseable values are kept as-is rather than dropped."""
    if not value:
        return ""
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").astimezone(timezone.utc).strftime(TS_FORMAT)
    except ValueError:
        return value


def daily_key(account_id, date, metric, period) -> str:
    return f"{account_id}|{date}|{metric}|{period}"


def media_key(account_id, media_id, metric, period) -> str:
    return f"{account_id}|{media_id}|{metric}|{period}"


def extract_total_value(entry: dict):
    """total_value response entry -> number, or None if absent."""
    tv = entry.get("total_value")
    if not isinstance(tv, dict) or "value" not in tv:
        return None
    return tv["value"]


def extract_media_value(entry: dict):
    values = entry.get("values")
    if not values or "value" not in values[0]:
        return None
    return values[0]["value"]


def account_rows(account: dict, date: str, metric_responses: dict, fetched_at: str):
    """metric_responses: {metric: response_body}. Returns (rows, missing_metrics)."""
    rows, missing = [], []
    for metric, body in metric_responses.items():
        entry = next((e for e in body.get("data", []) if e.get("name") == metric), None)
        val = extract_total_value(entry) if entry else None
        if val is None:
            missing.append(metric)
            continue
        period = entry.get("period", "day")
        rows.append({
            "row_key": daily_key(account["id"], date, metric, period),
            "date": date, "ig_username": account.get("username", ""),
            "ig_account_id": account["id"], "metric_name": metric,
            "metric_value": val, "period": period, "fetched_at": fetched_at,
        })
    return rows, missing


def followers_row(account: dict, date: str, fetched_at: str):
    if account.get("followers_count") is None:
        return None
    return {
        "row_key": daily_key(account["id"], date, "followers_count", "snapshot"),
        "date": date, "ig_username": account.get("username", ""),
        "ig_account_id": account["id"], "metric_name": "followers_count",
        "metric_value": account["followers_count"], "period": "snapshot",
        "fetched_at": fetched_at,
    }


def media_rows(account: dict, media: dict, entries: list, fetched_at: str):
    rows, missing = [], []
    for e in entries:
        val = extract_media_value(e)
        if val is None:
            missing.append(e.get("name", "?"))
            continue
        name, period = e["name"], e.get("period", "lifetime")
        rows.append({
            "row_key": media_key(account["id"], media["id"], name, period),
            "ig_username": account.get("username", ""), "ig_account_id": account["id"],
            "media_id": media["id"], "media_type": media.get("media_type", ""),
            "media_product_type": media.get("media_product_type", ""),
            "caption": media.get("caption", ""), "permalink": media.get("permalink", ""),
            "media_timestamp": fmt_ts(media.get("timestamp", "")), "metric_name": name,
            "metric_value": val, "period": period, "fetched_at": fetched_at,
        })
    return rows, missing
