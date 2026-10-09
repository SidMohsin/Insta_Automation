"""Thin Meta Graph API client (Facebook Login, graph.facebook.com).

The access token is sent in the Authorization header, never in the URL, so it
cannot leak through exception messages or logs. Pagination uses cursors, not
`paging.next` (which embeds the token in its query string).
"""
import time

import requests

from .errors import MetaApiError

ACCOUNT_FIELDS = "id,username,name,followers_count,media_count"
MEDIA_FIELDS = "id,caption,media_type,media_product_type,permalink,timestamp"

# Account-level metrics, requested one at a time so one unsupported metric
# does not hide the others.
ACCOUNT_METRICS = [
    "reach", "views", "accounts_engaged", "total_interactions", "likes",
    "comments", "shares", "saves", "replies", "reposts",
    "follows_and_unfollows", "profile_links_taps",
]

MEDIA_METRICS = {
    "REELS": ["reach", "views", "likes", "comments", "shares", "saved",
              "total_interactions", "ig_reels_avg_watch_time",
              "ig_reels_video_view_total_time"],
    "FEED": ["reach", "views", "likes", "comments", "shares", "saved",
             "total_interactions"],
    "STORY": ["reach", "views", "replies", "shares", "total_interactions",
              "navigation"],
}


def classify_error(status, err: dict) -> str:
    code = err.get("code")
    if code == 190 or status == 401:
        return "invalid_token"
    if code in (4, 17, 32, 613, 80002, 80003, 80006):
        return "rate_limit"
    if code == 10 or (isinstance(code, int) and 200 <= code <= 299):
        return "permission"
    if code == 100:
        return "invalid_param"
    return "api"


class MetaClient:
    def __init__(self, token: str, version: str = "v23.0", *, session=None,
                 max_retries: int = 3, backoff: float = 1.0, timeout: float = 30):
        self._token = token
        self.base = f"https://graph.facebook.com/{version}"
        self._s = session or requests.Session()
        self._retries = max_retries
        self._backoff = backoff
        self._timeout = timeout

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = f"{self.base}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self._token}"}
        for attempt in range(self._retries + 1):
            try:
                r = self._s.get(url, params=params, headers=headers, timeout=self._timeout)
            except requests.RequestException as e:
                if attempt < self._retries:
                    time.sleep(self._backoff * 2 ** attempt)
                    continue
                raise MetaApiError(
                    f"Network error calling Meta ({type(e).__name__})", kind="network"
                ) from None
            if r.status_code >= 500 and attempt < self._retries:
                time.sleep(self._backoff * 2 ** attempt)
                continue
            try:
                body = r.json()
            except ValueError:
                raise MetaApiError(f"Non-JSON response from Meta (HTTP {r.status_code})",
                                   status=r.status_code) from None
            if r.status_code >= 400 or (isinstance(body, dict) and "error" in body):
                err = body.get("error", {}) if isinstance(body, dict) else {}
                raise MetaApiError(
                    f"Meta API error {err.get('code')}/{err.get('error_subcode')}: "
                    f"{err.get('message', 'unknown error')}",
                    code=err.get("code"), subcode=err.get("error_subcode"),
                    kind=classify_error(r.status_code, err), status=r.status_code,
                )
            return body
        raise MetaApiError("Network error calling Meta", kind="network")

    # ---- account ----
    def get_account(self, account_id: str) -> dict:
        return self._get(account_id, {"fields": ACCOUNT_FIELDS})

    def get_account_metric(self, account_id: str, metric: str, since: int, until: int) -> dict:
        """One metric, period=day, metric_type=total_value over [since, until)."""
        return self._get(f"{account_id}/insights", {
            "metric": metric, "period": "day", "metric_type": "total_value",
            "since": since, "until": until,
        })

    # ---- media ----
    def iter_media(self, account_id: str, limit: int, page_size: int = 25):
        """Yield up to `limit` media items, newest first, following cursors."""
        yielded, after = 0, None
        while yielded < limit:
            params = {"fields": MEDIA_FIELDS, "limit": min(page_size, limit - yielded)}
            if after:
                params["after"] = after
            body = self._get(f"{account_id}/media", params)
            for item in body.get("data", []):
                yield item
                yielded += 1
                if yielded >= limit:
                    return
            paging = body.get("paging", {})
            after = paging.get("cursors", {}).get("after")
            if not after or not paging.get("next"):
                return

    def get_media(self, media_id: str) -> dict:
        return self._get(media_id, {"fields": MEDIA_FIELDS})

    def get_media_insights(self, media: dict) -> tuple[list[dict], list[str]]:
        """Return (insight entries, per-metric errors). If the batched request is
        rejected as invalid, retry metric by metric so one bad metric cannot hide
        the rest. Auth/permission/rate/network errors propagate."""
        kind = media.get("media_product_type")
        metrics = MEDIA_METRICS.get(kind, MEDIA_METRICS["FEED"])
        mid = media["id"]
        try:
            return self._get(f"{mid}/insights", {"metric": ",".join(metrics)}).get("data", []), []
        except MetaApiError as e:
            if e.kind != "invalid_param":
                raise
        entries, errors = [], []
        for m in metrics:
            try:
                entries += self._get(f"{mid}/insights", {"metric": m}).get("data", [])
            except MetaApiError as e:
                if e.kind in ("invalid_token", "permission", "rate_limit", "network"):
                    raise
                errors.append(f"{m}: {e}")
        return entries, errors
