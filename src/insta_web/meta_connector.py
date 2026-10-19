"""Meta OAuth + discovery for both connection types, built on the existing MetaClient:
Facebook Login (graph.facebook.com, via a Facebook Page) and Instagram Login (graph.instagram.com).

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

from .settings import REQUIRED_INSTAGRAM_PERMISSIONS, REQUIRED_META_PERMISSIONS, Settings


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


# ------------------------------------------------------------------ Instagram API with Instagram Login
# No Facebook Page is needed: the Instagram professional account owner signs in on instagram.com.
# Endpoints and parameters per Meta's "Business Login for Instagram" documentation.
IG_AUTHORIZE_URL = "https://www.instagram.com/oauth/authorize"
IG_SHORT_TOKEN_URL = "https://api.instagram.com/oauth/access_token"
IG_GRAPH = "https://graph.instagram.com"
PROFESSIONAL_ACCOUNT_TYPES = ("BUSINESS", "MEDIA_CREATOR", "CREATOR")


@dataclass(frozen=True)
class InstagramTokenResult:
    access_token: str
    expires_at: datetime | None
    user_id: str = ""
    permissions: tuple = ()

    def __repr__(self):
        return (f"InstagramTokenResult(access_token=[REDACTED], expires_at={self.expires_at}, "
                f"user_id={self.user_id}, permissions={self.permissions})")


def build_instagram_login_url(settings: Settings, state: str) -> str:
    params = {
        "client_id": settings.instagram_app_id,
        "redirect_uri": settings.instagram_redirect_uri,
        "response_type": "code",
        "scope": ",".join(REQUIRED_INSTAGRAM_PERMISSIONS),
        "state": state,
    }
    return f"{IG_AUTHORIZE_URL}?{urlencode(params)}"


def missing_instagram_permissions(granted) -> list[str]:
    return [p for p in REQUIRED_INSTAGRAM_PERMISSIONS if p not in set(granted)]


def _permissions(value) -> tuple:
    if isinstance(value, str):
        return tuple(sorted(p.strip() for p in value.split(",") if p.strip()))
    return tuple(sorted(str(p) for p in (value or [])))


class InstagramGraphClient(MetaClient):
    """MetaClient against graph.instagram.com (Instagram User access token). Media listing,
    media insights and account fields use the same paths as the Facebook Login client."""

    def __init__(self, token: str, version: str = "v23.0", **kw):
        super().__init__(token, version, **kw)
        self.base = f"{IG_GRAPH}/{version}"

    def me(self) -> dict:
        # id = app-scoped user ID (what the token exchange and Meta's deauthorize/data-deletion
        # callbacks carry); user_id = the professional account ID (<IG_ID>) used for media calls.
        body = self._get("me", {"fields": "id,user_id,username,account_type,name"})
        # Documented responses are either the object itself or wrapped in data[0].
        if isinstance(body.get("data"), list) and body["data"]:
            return body["data"][0]
        return body


class InstagramOAuth:
    """Code exchange, long-lived exchange and refresh for Instagram Login. Error messages
    are built from Meta's error body only, never from the URL (which can carry the secret)."""

    def __init__(self, settings: Settings, session=None, timeout: float = 30):
        self.settings = settings
        self._s = session or requests.Session()
        self._timeout = timeout

    def _call(self, method: str, url: str, **kw) -> dict:
        try:
            r = self._s.request(method, url, timeout=self._timeout, **kw)
        except requests.RequestException as e:
            raise MetaApiError(f"Network error during Instagram token request ({type(e).__name__})",
                               kind="network") from None
        try:
            body = r.json()
        except ValueError:
            raise MetaApiError(f"Non-JSON Instagram token response (HTTP {r.status_code})",
                               status=r.status_code) from None
        if r.status_code >= 400 or "error" in body or "error_type" in body:
            err = body.get("error") if isinstance(body.get("error"), dict) else {}
            msg = err.get("message") or body.get("error_message") or "unknown error"
            code = err.get("code", body.get("code"))
            raise MetaApiError(f"Instagram token request failed: {msg}", code=code,
                               subcode=err.get("error_subcode"),
                               kind=classify_error(r.status_code, err or {"code": code}), status=r.status_code)
        return body

    @staticmethod
    def _expiry(body) -> datetime | None:
        exp = body.get("expires_in")
        return (datetime.now(timezone.utc) + timedelta(seconds=int(exp))) if exp else None

    def exchange_code(self, code: str) -> InstagramTokenResult:
        body = self._call("POST", IG_SHORT_TOKEN_URL, data={
            "client_id": self.settings.instagram_app_id,
            "client_secret": self.settings.instagram_app_secret,
            "grant_type": "authorization_code",
            "redirect_uri": self.settings.instagram_redirect_uri,
            "code": code,
        })
        short = body["data"][0] if isinstance(body.get("data"), list) and body["data"] else body
        if not short.get("access_token"):
            raise MetaApiError("Instagram token exchange returned no access token")
        # Long-lived token (about 60 days), refreshable server-side.
        long = self._call("GET", f"{IG_GRAPH}/access_token", params={
            "grant_type": "ig_exchange_token",
            "client_secret": self.settings.instagram_app_secret,
            "access_token": short["access_token"],
        })
        if not long.get("access_token"):
            raise MetaApiError("Instagram long-lived token exchange returned no access token")
        return InstagramTokenResult(long["access_token"], self._expiry(long),
                                    str(short.get("user_id", "")), _permissions(short.get("permissions")))

    def refresh(self, access_token: str) -> InstagramTokenResult:
        """Allowed for tokens at least 24 h old and not yet expired."""
        body = self._call("GET", f"{IG_GRAPH}/refresh_access_token",
                          params={"grant_type": "ig_refresh_token", "access_token": access_token})
        if not body.get("access_token"):
            raise MetaApiError("Instagram token refresh returned no access token")
        return InstagramTokenResult(body["access_token"], self._expiry(body))


class GraphFactories:
    """Picks the Graph client for a connection's provider. Calling it directly keeps the
    original single-provider behaviour (Facebook Login)."""

    def __init__(self, facebook, instagram):
        self.facebook, self.instagram = facebook, instagram

    def __call__(self, token: str):
        return self.facebook(token)

    def for_provider(self, provider: str):
        return self.instagram if provider == "instagram" else self.facebook


def graph_for(graph_factory, provider: str, token: str):
    pick = getattr(graph_factory, "for_provider", None)
    return pick(provider)(token) if pick else graph_factory(token)


def default_graph_factories(settings: Settings) -> GraphFactories:
    return GraphFactories(lambda token: GraphClient(token, settings.graph_version),
                          lambda token: InstagramGraphClient(token, settings.graph_version))
