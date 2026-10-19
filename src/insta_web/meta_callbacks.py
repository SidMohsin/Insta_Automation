"""Meta deauthorize and data-deletion callbacks (Facebook Login).

Data deletion - CONFIRMED against Meta's data-deletion callback documentation:
  POST form field `signed_request` = "<base64url(sig)>.<base64url(payload)>",
  sig = HMAC-SHA256(payload_b64, app_secret); payload JSON has "algorithm": "HMAC-SHA256",
  "issued_at", "expires" and the app-scoped "user_id"; the response is JSON
  {"url": <status page>, "confirmation_code": <code>}.

Deauthorize - UNRESOLVED: no official Meta page describing this callback was available in
this project's verification; only third-party write-ups describe the same signed_request
format with "user_id". The same verification is applied, but `issued_at` is only checked
when present, and this format must be confirmed before relying on it in production.

Replay / idempotency: every processed request is stored as a hash in
meta_callback_receipts; replaying the exact same signed_request returns the stored result
and changes nothing. Freshness: `issued_at` older than MAX_AGE or further in the future
than FUTURE_SKEW is rejected.

Retention policy:
- deauthorize: the stored (encrypted) Meta token and permission list are removed; the
  app-scoped user id is kept so the same person can reconnect.
- data deletion: token, name, permissions and pending discovery rows are removed and the
  app-scoped user id is replaced by an irreversible hash. Client Instagram business data
  (accounts, media, metric snapshots) is not personal data of the Facebook user and is kept.
  Audit records never contain the Facebook user id.
"""
import base64
import hashlib
import hmac
import json
import secrets
import time

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import models as m

MAX_AGE_SECONDS = 24 * 3600   # Meta delivers immediately; a day tolerates delayed retries
FUTURE_SKEW_SECONDS = 300     # clock difference tolerated for issued_at in the future
DEAUTHORIZE, DATA_DELETION = "deauthorize", "data_deletion"


class SignedRequestError(Exception):
    pass


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def fb_user_hash(fb_user_id: str) -> str:
    return hashlib.sha256(str(fb_user_id).encode()).hexdigest()


def request_hash(signed_request: str) -> str:
    return hashlib.sha256(signed_request.encode()).hexdigest()


def parse_signed_request_any(signed_request: str | None, app_secrets, **kw) -> dict:
    """Verify against each configured secret: Facebook Login callbacks are signed with the Meta
    app secret, Instagram Login callbacks with the Instagram app secret. Any other failure
    (malformed, stale, ...) is final; only a signature mismatch tries the next secret."""
    configured = [s for s in app_secrets if s]
    if not configured:
        raise SignedRequestError("app secret not configured")
    for i, secret in enumerate(configured):
        try:
            return parse_signed_request(signed_request, secret, **kw)
        except SignedRequestError as e:
            if str(e) != "bad signature" or i == len(configured) - 1:
                raise


def parse_signed_request(signed_request: str | None, app_secret: str, *, now: float | None = None,
                         require_issued_at: bool = False) -> dict:
    if not app_secret:
        raise SignedRequestError("app secret not configured")
    if not signed_request or "." not in signed_request:
        raise SignedRequestError("malformed")
    sig_b64, payload_b64 = signed_request.split(".", 1)
    try:
        sig = _b64url_decode(sig_b64)
        payload = json.loads(_b64url_decode(payload_b64))
    except (ValueError, json.JSONDecodeError):
        raise SignedRequestError("malformed") from None
    if not isinstance(payload, dict) or str(payload.get("algorithm", "")).upper() != "HMAC-SHA256":
        raise SignedRequestError("unsupported algorithm")
    expected = hmac.new(app_secret.encode(), payload_b64.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        raise SignedRequestError("bad signature")
    if not payload.get("user_id"):
        raise SignedRequestError("missing user_id")
    issued = payload.get("issued_at")
    if issued is None:
        if require_issued_at:
            raise SignedRequestError("missing issued_at")
    else:
        if not isinstance(issued, (int, float)) or isinstance(issued, bool):
            raise SignedRequestError("malformed issued_at")
        now = time.time() if now is None else now
        if issued < now - MAX_AGE_SECONDS:
            raise SignedRequestError("stale request")
        if issued > now + FUTURE_SKEW_SECONDS:
            raise SignedRequestError("issued_at in the future")
    return payload


def _connections(db: Session, fb_user_id: str) -> list[m.MetaConnection]:
    return list(db.scalars(select(m.MetaConnection).where(m.MetaConnection.fb_user_id == str(fb_user_id))))


def _receipt(db: Session, signed_request: str):
    return db.scalar(select(m.MetaCallbackReceipt).where(
        m.MetaCallbackReceipt.request_hash == request_hash(signed_request)))


def handle_deauthorize(db: Session, signed_request: str, payload: dict) -> tuple[int, bool]:
    """-> (connections affected, replay). Removes the stored token; accounts need
    reauthorization and keep their enabled/disabled setting."""
    if _receipt(db, signed_request) is not None:
        return 0, True
    conns = _connections(db, str(payload["user_id"]))
    for c in conns:
        c.token_ciphertext = b""
        c.token_expires_at = None
        c.granted_permissions, c.missing_permissions = [], []
        c.status, c.last_error = m.NEEDS_REAUTH, "App access was removed on Facebook. Reconnect Instagram."
        for acc in db.scalars(select(m.InstagramAccount).where(m.InstagramAccount.connection_id == c.id)):
            acc.status, acc.last_error = m.NEEDS_REAUTH, c.last_error
    db.add(m.MetaCallbackReceipt(kind=DEAUTHORIZE, request_hash=request_hash(signed_request),
                                 fb_user_hash=fb_user_hash(payload["user_id"]),
                                 issued_at=_int_or_none(payload.get("issued_at"))))
    try:
        db.commit()
    except IntegrityError:  # the same request processed concurrently
        db.rollback()
        return 0, True
    return len(conns), False


def handle_data_deletion(db: Session, signed_request: str, payload: dict) -> tuple[m.MetaDeletionRequest, int, bool]:
    """-> (deletion request, connections affected, replay). Idempotent: a replay of the
    same signed_request, or a repeat for a user with nothing left to delete, returns the
    existing confirmation code without creating a new request."""
    rec = _receipt(db, signed_request)
    uhash = fb_user_hash(payload["user_id"])
    if rec is not None:
        req = db.scalar(select(m.MetaDeletionRequest).where(
            m.MetaDeletionRequest.confirmation_code == rec.confirmation_code))
        return req, 0, True

    conns = _connections(db, str(payload["user_id"]))
    previous = db.scalar(select(m.MetaDeletionRequest).where(m.MetaDeletionRequest.fb_user_hash == uhash)
                         .order_by(m.MetaDeletionRequest.id.desc()).limit(1))
    if not conns and previous is not None:
        req, replay = previous, True
    else:
        for c in conns:
            c.token_ciphertext = b""
            c.fb_user_name = ""
            c.fb_user_id = f"deleted:{uhash[:40]}"  # irreversible; keeps the row for client data
            c.granted_permissions, c.missing_permissions = [], []
            c.token_expires_at = None
            c.status, c.last_error = m.NEEDS_REAUTH, "Data deleted at the user's request. Reconnect Instagram."
            for d in db.scalars(select(m.DiscoveredAccount).where(m.DiscoveredAccount.connection_id == c.id)):
                db.delete(d)
            for acc in db.scalars(select(m.InstagramAccount).where(m.InstagramAccount.connection_id == c.id)):
                acc.status, acc.last_error = m.NEEDS_REAUTH, c.last_error
        req = m.MetaDeletionRequest(confirmation_code=secrets.token_hex(8), fb_user_hash=uhash,
                                    status="completed", connections_affected=len(conns))
        db.add(req)
        db.flush()
        replay = False
    db.add(m.MetaCallbackReceipt(kind=DATA_DELETION, request_hash=request_hash(signed_request),
                                 fb_user_hash=uhash, issued_at=_int_or_none(payload.get("issued_at")),
                                 confirmation_code=req.confirmation_code))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        rec = _receipt(db, signed_request)
        req = db.scalar(select(m.MetaDeletionRequest).where(
            m.MetaDeletionRequest.confirmation_code == rec.confirmation_code))
        return req, 0, True
    return req, (0 if replay else len(conns)), replay


def _int_or_none(v):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
