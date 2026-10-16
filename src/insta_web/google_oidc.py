"""Google OpenID Connect sign-in, invite-only: only people an admin added can sign in.

Flow: authorization code + state + nonce (both single-use, kept in the signed session
cookie with a 10-minute expiry). The ID token's signature, audience, issuer and expiry
are verified by google-auth (`google.oauth2.id_token.verify_oauth2_token`, which fetches
Google's public certificates). This module then requires: matching nonce,
email_verified == true and, only when GOOGLE_WORKSPACE_DOMAIN is set, `hd` == that domain
and an email in it. Any Google account works otherwise (company or personal).
Invite-only: an email nobody added (Users page or `add-user`) is refused ("not_invited");
no account is ever created at sign-in. Authorization still comes only from the DB
(role + client memberships), and disabled users are refused on every request.

Hardening: PKCE (S256) on the code flow; ID-token clock-skew tolerance CLOCK_SKEW_SECONDS.

Identity binding (resolve_user): users are identified by Google's stable `sub` claim via
user_identities. Email is used only once, to link a verified identity to an existing,
active, not-yet-linked user with that exact email. An email already linked to a different
`sub` (e.g. a reassigned mailbox) is refused, never inherited; an admin must resolve it.
"""
import base64
import hashlib
import hmac
import secrets
import time
from urllib.parse import urlencode

import requests

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
FLOW_TTL_SECONDS = 600
SESSION_KEY = "google_oidc"
CLOCK_SKEW_SECONDS = 60  # tolerance for iat/exp checks between Google and this server
PROVIDER = "google"


class OidcError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _hash(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


def begin(session: dict, settings) -> str:
    state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)  # 86 chars, within RFC 7636's 43-128
    session[SESSION_KEY] = {"state": _hash(state), "nonce": nonce, "verifier": verifier,
                            "exp": int(time.time()) + FLOW_TTL_SECONDS}
    params = {
        "client_id": settings.google_client_id, "redirect_uri": settings.google_redirect_uri,
        "response_type": "code", "scope": "openid email profile", "state": state, "nonce": nonce,
        "code_challenge": pkce_challenge(verifier), "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    if settings.google_workspace_domain:
        params["hd"] = settings.google_workspace_domain  # UI hint only; enforced on the ID token
    return f"{AUTH_URL}?{urlencode(params)}"


def take_flow(session: dict, state: str | None, now: float | None = None) -> tuple[str, str]:
    """Pop and validate the pending flow; returns (expected nonce, PKCE code_verifier)."""
    flow = session.pop(SESSION_KEY, None)
    if not flow:
        raise OidcError("no_pending_login")
    if not state or not hmac.compare_digest(_hash(state), flow.get("state", "")):
        raise OidcError("state_mismatch")
    if (now or time.time()) > flow.get("exp", 0):
        raise OidcError("expired")
    if not flow.get("verifier"):
        raise OidcError("no_pending_login")
    return flow["nonce"], flow["verifier"]


def validate_claims(claims: dict, *, client_id: str, domain: str, nonce: str) -> tuple[str, str]:
    """Checks on top of signature/expiry verification. Returns (normalized email, sub)."""
    if claims.get("iss") not in ISSUERS:
        raise OidcError("bad_issuer")
    aud = claims.get("aud")
    if aud != client_id and not (isinstance(aud, list) and client_id in aud):
        raise OidcError("bad_audience")
    if not nonce or not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
        raise OidcError("nonce_mismatch")
    if claims.get("email_verified") is not True:
        raise OidcError("email_not_verified")
    email = str(claims.get("email", "")).strip().lower()
    if email.count("@") != 1 or email.endswith("@"):
        raise OidcError("missing_email")
    domain = (domain or "").strip().lower()
    if domain:  # optional extra rule: only this Google Workspace domain
        if str(claims.get("hd", "")).lower() != domain or not email.endswith("@" + domain):
            raise OidcError("wrong_domain")
    subject = str(claims.get("sub") or "").strip()
    if not subject:
        raise OidcError("missing_subject")
    return email, subject


def resolve_user(db, email: str, subject: str, name: str = ""):
    """Map a verified Google identity to a user an admin added. Returns (user, how) where how
    is 'identity' | 'linked'. Raises OidcError on conflicts, inactive users, or an email
    nobody added ('not_invited'). Never creates users, never changes roles or memberships."""
    from sqlalchemy import select

    from . import models as m
    from .db import utcnow

    ident = db.scalar(select(m.UserIdentity).where(m.UserIdentity.provider == PROVIDER,
                                                   m.UserIdentity.subject == subject))
    if ident is not None:
        user = db.get(m.User, ident.user_id)
        if not user.is_active:
            raise OidcError("user_disabled")
        if user.email != email:  # email changed in Workspace: follow it unless it collides
            other = db.scalar(select(m.User).where(m.User.email == email, m.User.id != user.id))
            if other is not None:
                raise OidcError("email_conflict")
            user.email = email
        ident.last_login_at = utcnow()
        db.commit()
        return user, "identity"

    user = db.scalar(select(m.User).where(m.User.email == email))
    if user is not None:
        linked = db.scalar(select(m.UserIdentity).where(m.UserIdentity.provider == PROVIDER,
                                                        m.UserIdentity.user_id == user.id))
        if linked is not None:  # this email belongs to a different Google identity
            raise OidcError("identity_conflict")
        if not user.is_active:
            raise OidcError("user_disabled")
        db.add(m.UserIdentity(user_id=user.id, provider=PROVIDER, subject=subject,
                              email_at_link=email, last_login_at=utcnow()))
        db.commit()
        return user, "linked"

    raise OidcError("not_invited")


class GoogleOAuth:
    """Code exchange + ID token verification (network calls to Google)."""

    def __init__(self, settings, session=None, timeout: float = 15):
        self.settings = settings
        self._s = session or requests.Session()
        self._timeout = timeout

    def exchange_code(self, code: str, code_verifier: str) -> str:
        try:
            r = self._s.post(TOKEN_URL, data={
                "code": code, "client_id": self.settings.google_client_id,
                "client_secret": self.settings.google_client_secret,
                "redirect_uri": self.settings.google_redirect_uri, "grant_type": "authorization_code",
                "code_verifier": code_verifier,
            }, timeout=self._timeout)
        except requests.RequestException as e:
            raise OidcError(f"network_{type(e).__name__}") from None
        try:
            body = r.json()
        except ValueError:
            raise OidcError("token_endpoint_non_json") from None
        if r.status_code >= 400 or "id_token" not in body:
            raise OidcError(f"token_exchange_failed:{body.get('error', r.status_code)}")
        return body["id_token"]

    def verify(self, raw_id_token: str) -> dict:
        from google.auth.transport.requests import Request
        from google.oauth2 import id_token
        try:  # verifies signature (Google certs), aud, exp/iat, issuer
            return id_token.verify_oauth2_token(raw_id_token, Request(), self.settings.google_client_id,
                                                clock_skew_in_seconds=CLOCK_SKEW_SECONDS)
        except ValueError:
            raise OidcError("invalid_id_token") from None
