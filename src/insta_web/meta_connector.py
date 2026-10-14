"""Facebook Login (for Business) OAuth + discovery, built on the existing MetaClient.

Authenticated Graph calls go through insta_sync.meta_client.MetaClient (token in
the Authorization header, never in the URL). The code-for-token exchange is the
only call that must carry the app secret; it is sent as documented by Meta and
its error messages are built from Meta's error body only, never from the URL.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests

from insta_sync.errors import MetaApiError
from insta_sync.meta_client import MetaClient, classify_error

from .settings import REQUIRED_META_PERMISSIONS, Settings


@dataclass(frozen=True)
class TokenResult:
    access_token: str
    expires_at: datetime | None

    def __repr__(self):
        return f"TokenResult(access_token=[REDACTED], expires_at={self.expires_at})"


@dataclass(frozen=True)
class Discovered:
    ig_user_id: str
    ig_username: str
    page_id: str
    page_name: str


def build_login_url(settings: Settings, state: str) -> str:
    """Facebook Login for Business uses config_id; without one we fall back to the
    classic dialog with an explicit scope (the permission set proven live)."""
    params = {
        "client_id": settings.meta_app_id,
        "redirect_uri": settings.meta_redirect_uri,
        "state": state,
        "response_type": "code",
    }
    if settings.meta_login_config_id:
        params["config_id"] = settings.meta_login_config_id
        params["override_default_response_type"] = "true"
    else:
        params["scope"] = ",".join(REQUIRED_META_PERMISSIONS)
    return f"https://www.facebook.com/{settings.graph_version}/dialog/oauth?{urlencode(params)}"


def missing_permissions(granted: list[str]) -> list[str]:
    return [p for p in REQUIRED_META_PERMISSIONS if p not in set(granted)]


class GraphClient(MetaClient):
    """MetaClient plus the identity/discovery reads needed for onboarding."""

    def me(self) -> dict:
        return self._get("me", {"fields": "id,name"})

    def granted_permissions(self) -> list[str]:
        body = self._get("me/permissions")
        return sorted(p["permission"] for p in body.get("data", []) if p.get("status") == "granted")

    def discover_instagram_accounts(self, max_pages: int = 500) -> list[Discovered]:
        """Pages the user can act on -> their linked IG professional account."""
        out, after, seen = [], None, 0
        while True:
            params = {"fields": "id,name,instagram_business_account{id,username}", "limit": 100}
            if after:
                params["after"] = after
            body = self._get("me/accounts", params)
            for page in body.get("data", []):
                seen += 1
                ig = page.get("instagram_business_account")
                if ig and ig.get("id"):
                    out.append(Discovered(str(ig["id"]), ig.get("username", ""),
                                          str(page["id"]), page.get("name", "")))
            paging = body.get("paging", {})
            after = paging.get("cursors", {}).get("after")
            if not after or not paging.get("next") or seen >= max_pages:
                return out


class MetaOAuth:
    """Code exchange. Separate from GraphClient because no user token exists yet."""

    def __init__(self, settings: Settings, session=None, timeout: float = 30):
        self.settings = settings
        self._s = session or requests.Session()
        self._timeout = timeout
        self._url = f"https://graph.facebook.com/{settings.graph_version}/oauth/access_token"

    def _token_call(self, params: dict) -> TokenResult:
        try:
            r = self._s.get(self._url, params=params, timeout=self._timeout)
        except requests.RequestException as e:
            raise MetaApiError(f"Network error during token exchange ({type(e).__name__})",
                               kind="network") from None
        try:
            body = r.json()
        except ValueError:
            raise MetaApiError(f"Non-JSON token response (HTTP {r.status_code})",
                               status=r.status_code) from None
        if r.status_code >= 400 or "error" in body:
            err = body.get("error", {})
            raise MetaApiError(f"Token exchange failed: {err.get('message', 'unknown error')}",
                               code=err.get("code"), subcode=err.get("error_subcode"),
                               kind=classify_error(r.status_code, err), status=r.status_code)
        token = body.get("access_token")
        if not token:
            raise MetaApiError("Token exchange returned no access token")
        exp = body.get("expires_in")
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=int(exp))) if exp else None
        return TokenResult(token, expires_at)

    def exchange_code(self, code: str) -> TokenResult:
        short = self._token_call({
            "client_id": self.settings.meta_app_id,
            "client_secret": self.settings.meta_app_secret,
            "redirect_uri": self.settings.meta_redirect_uri,
            "code": code,
        })
        # Long-lived user token (about 60 days) for server-side use.
        return self._token_call({
            "grant_type": "fb_exchange_token",
            "client_id": self.settings.meta_app_id,
            "client_secret": self.settings.meta_app_secret,
            "fb_exchange_token": short.access_token,
        })
