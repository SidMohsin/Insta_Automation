"""Business logic for the onboarding slice. Every read/write that touches client
data goes through the access helpers here (server-side authorization)."""
import hashlib
import secrets
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from insta_sync.errors import MetaApiError
from insta_sync.normalize import extract_media_value

from . import audit
from . import models as m
from .db import as_utc, utcnow
from .meta_connector import (PROFESSIONAL_ACCOUNT_TYPES, GraphClient, InstagramTokenResult, TokenResult,
                             graph_for, missing_instagram_permissions, missing_permissions)
from .security import CryptoError, TokenCipher, redact

STATE_TTL = timedelta(minutes=10)
PERMISSION_ERROR = "permission_error"


class AccessDenied(Exception):
    pass


class StateError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason  # missing | unknown | wrong_user | used | expired


class SelectionError(Exception):
    pass


# ---------------------------------------------------------------- access control
def is_admin(user: m.User) -> bool:
    return user.role == "ADMIN"


def accessible_client_ids(db: Session, user: m.User) -> set[int] | None:
    """None means unrestricted (ADMIN)."""
    if is_admin(user):
        return None
    rows = db.scalars(select(m.ClientMembership.client_id).where(m.ClientMembership.user_id == user.id))
    return set(rows)


def can_access_client(db: Session, user: m.User, client_id: int) -> bool:
    ids = accessible_client_ids(db, user)
    return ids is None or client_id in ids


def require_client(db: Session, user: m.User, client_id: int) -> m.Client:
    client = db.get(m.Client, client_id)
    if client is None or not can_access_client(db, user, client_id):
        raise AccessDenied("client")  # same error for missing and forbidden
    return client


def visible_clients(db: Session, user: m.User) -> list[m.Client]:
    q = select(m.Client).order_by(m.Client.name)
    ids = accessible_client_ids(db, user)
    if ids is not None:
        q = q.where(m.Client.id.in_(ids or {-1}))
    return list(db.scalars(q))


def visible_accounts(db: Session, user: m.User) -> list[m.InstagramAccount]:
    q = select(m.InstagramAccount).order_by(m.InstagramAccount.ig_username)
    ids = accessible_client_ids(db, user)
    if ids is not None:
        q = q.where(m.InstagramAccount.client_id.in_(ids or {-1}))
    return list(db.scalars(q))


def require_account(db: Session, user: m.User, account_id: int) -> m.InstagramAccount:
    acc = db.get(m.InstagramAccount, account_id)
    if acc is None or not can_access_client(db, user, acc.client_id):
        raise AccessDenied("account")
    return acc


def require_connection(db: Session, user: m.User, connection_id: int) -> m.MetaConnection:
    conn = db.get(m.MetaConnection, connection_id)
    if conn is None or (conn.owner_user_id != user.id and not is_admin(user)):
        raise AccessDenied("connection")
    return conn


def can_manage_clients(user: m.User) -> bool:
    return user.role in ("ADMIN", "STUDIO_MANAGER")


def can_manage_membership(db: Session, actor: m.User, client_id: int, target: m.User) -> bool:
    """Team assignment. ADMIN: anyone on any client. STUDIO_MANAGER: only CREATOR users, only on
    clients the manager is a member of (never other managers or admins, never themselves).
    Admins already see every client, so a membership for an ADMIN target is never needed."""
    if is_admin(actor):
        return True
    return (actor.role == "STUDIO_MANAGER" and target.role == "CREATOR" and target.id != actor.id
            and can_access_client(db, actor, client_id))


def assignable_users(db: Session, actor: m.User) -> list[m.User]:
    """Users the actor may add to a client (active only)."""
    q = select(m.User).where(m.User.is_active.is_(True)).order_by(m.User.email)
    if is_admin(actor):
        q = q.where(m.User.role != "ADMIN")
    elif actor.role == "STUDIO_MANAGER":
        q = q.where(m.User.role == "CREATOR")
    else:
        return []
    return list(db.scalars(q))


def client_members(db: Session, client_id: int) -> list[m.User]:
    """Users holding an explicit membership (admins have implicit access and are not listed)."""
    q = (select(m.User).join(m.ClientMembership, m.ClientMembership.user_id == m.User.id)
         .where(m.ClientMembership.client_id == client_id).order_by(m.User.email))
    return list(db.scalars(q))


def users_with_client_access(db: Session, client_id: int) -> list[m.User]:
    members = select(m.ClientMembership.user_id).where(m.ClientMembership.client_id == client_id)
    q = select(m.User).where(m.User.is_active.is_(True),
                             (m.User.role == "ADMIN") | m.User.id.in_(members)).order_by(m.User.email)
    return list(db.scalars(q))


# ---------------------------------------------------------------- OAuth state
def _hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def create_oauth_state(db: Session, user: m.User, now=None) -> str:
    now = now or utcnow()
    state = secrets.token_urlsafe(32)
    db.add(m.OAuthState(state_hash=_hash(state), user_id=user.id, created_at=now,
                        expires_at=now + STATE_TTL))
    db.commit()
    return state


def consume_oauth_state(db: Session, user: m.User, state: str | None, now=None) -> None:
    """Single use, bound to the user who started the flow, expires after STATE_TTL."""
    if not state:
        raise StateError("missing")
    row = db.scalar(select(m.OAuthState).where(m.OAuthState.state_hash == _hash(state)))
    if row is None:
        raise StateError("unknown")
    if row.user_id != user.id:
        raise StateError("wrong_user")
    if row.used_at is not None:
        raise StateError("used")
    now = now or utcnow()
    row.used_at = now
    db.commit()
    if as_utc(row.expires_at) < now:
        raise StateError("expired")


# ---------------------------------------------------------------- connection + discovery
@dataclass
class ConnectOutcome:
    connection: m.MetaConnection
    discovered: list[m.DiscoveredAccount]
    missing: list[str]


def complete_connection(db: Session, cipher: TokenCipher, user: m.User, token: TokenResult,
                        graph: GraphClient) -> ConnectOutcome:
    me = graph.me()
    granted = graph.granted_permissions()
    missing = missing_permissions(granted)

    conn = db.scalar(select(m.MetaConnection).where(m.MetaConnection.owner_user_id == user.id,
                                                    m.MetaConnection.fb_user_id == str(me["id"])))
    if conn is None:
        conn = m.MetaConnection(owner_user_id=user.id, fb_user_id=str(me["id"]),
                                token_ciphertext=b"")
        db.add(conn)
    conn.fb_user_name = me.get("name", "")
    conn.token_ciphertext = cipher.encrypt(token.access_token)
    conn.token_expires_at = token.expires_at
    conn.granted_permissions = granted
    conn.missing_permissions = missing
    conn.status = m.MISSING_PERMISSIONS if missing else m.ACTIVE
    conn.last_error = (f"Missing permissions: {', '.join(missing)}" if missing else None)
    db.flush()

    # A reconnect restores accounts that were waiting for re-authorization.
    if not missing:
        for acc in db.scalars(select(m.InstagramAccount).where(m.InstagramAccount.connection_id == conn.id)):
            if acc.status in (m.NEEDS_REAUTH, m.MISSING_PERMISSIONS):
                acc.status, acc.last_error = m.ACTIVE, None

    for old in db.scalars(select(m.DiscoveredAccount).where(m.DiscoveredAccount.connection_id == conn.id)):
        db.delete(old)
    db.flush()
    found = []
    if "pages_show_list" not in missing:
        for d in graph.discover_instagram_accounts():
            row = m.DiscoveredAccount(connection_id=conn.id, ig_user_id=d.ig_user_id,
                                      ig_username=d.ig_username, page_id=d.page_id,
                                      page_name=d.page_name)
            db.add(row)
            found.append(row)
    db.commit()
    return ConnectOutcome(conn, found, missing)


class ConnectError(Exception):
    """A connection that must not be stored, with a message the person can act on."""


INSTAGRAM_LOGIN_PAGE = "Instagram Login (no Facebook Page)"


def complete_instagram_connection(db: Session, cipher: TokenCipher, user: m.User,
                                  token: InstagramTokenResult, graph) -> ConnectOutcome:
    """Instagram Login: the token belongs to exactly one Instagram professional account.
    It is stored as a connection (provider 'instagram') with that one discovered account,
    which the person then assigns to a client/brand on the connection page as usual."""
    me = graph.me()
    # Two documented IDs: `user_id` is the professional account ID (<IG_ID>) used to read media
    # and insights; `id` is the app-scoped user ID, which the token exchange returns and Meta's
    # deauthorize/data-deletion callbacks carry, so the connection is keyed by it.
    ig_id = str(me.get("user_id") or "")
    scoped_id = str(me.get("id") or token.user_id or ig_id)
    if not ig_id:
        raise ConnectError("Instagram did not return the account ID. Try connecting again.")
    if token.user_id and str(token.user_id) not in (scoped_id, ig_id):
        raise ConnectError("Instagram returned inconsistent account IDs. Try connecting again.")
    account_type = str(me.get("account_type") or "").upper()
    if account_type and account_type not in PROFESSIONAL_ACCOUNT_TYPES:
        raise ConnectError(f"@{me.get('username', '')} is a personal Instagram account. Switch it to a "
                           "Professional account (Business or Creator) in the Instagram app, then connect again.")
    missing = missing_instagram_permissions(token.permissions) if token.permissions else []

    conn = db.scalar(select(m.MetaConnection).where(m.MetaConnection.owner_user_id == user.id,
                                                    m.MetaConnection.provider == m.PROVIDER_INSTAGRAM,
                                                    m.MetaConnection.fb_user_id == scoped_id))
    if conn is None:
        conn = m.MetaConnection(owner_user_id=user.id, fb_user_id=scoped_id, token_ciphertext=b"",
                                provider=m.PROVIDER_INSTAGRAM)
        db.add(conn)
    conn.fb_user_name = f"@{me.get('username', '')}"
    conn.token_ciphertext = cipher.encrypt(token.access_token)
    conn.token_expires_at = token.expires_at
    conn.granted_permissions = list(token.permissions)
    conn.missing_permissions = missing
    conn.status = m.MISSING_PERMISSIONS if missing else m.ACTIVE
    conn.last_error = (f"Missing permissions: {', '.join(missing)}" if missing else None)
    db.flush()
    if not missing:
        for acc in db.scalars(select(m.InstagramAccount).where(m.InstagramAccount.connection_id == conn.id)):
            if acc.status in (m.NEEDS_REAUTH, m.MISSING_PERMISSIONS):
                acc.status, acc.last_error = m.ACTIVE, None
    for old in db.scalars(select(m.DiscoveredAccount).where(m.DiscoveredAccount.connection_id == conn.id)):
        db.delete(old)
    db.flush()
    row = m.DiscoveredAccount(connection_id=conn.id, ig_user_id=ig_id, ig_username=me.get("username", ""),
                              page_id="", page_name=INSTAGRAM_LOGIN_PAGE)
    db.add(row)
    db.commit()
    return ConnectOutcome(conn, [row], missing)


# Instagram Login tokens last ~60 days and can be refreshed once at least 24 h old. The worker
# refreshes them when they have this much life left (so they are always well past 24 h old).
IG_REFRESH_WITHIN = timedelta(days=30)


def refresh_instagram_tokens(db: Session, cipher: TokenCipher, oauth, now=None) -> dict:
    """Refresh due Instagram Login tokens. Facebook Login tokens cannot be refreshed and are
    never touched. Returns counts. An invalid token marks the connection for reconnect."""
    now = now or utcnow()
    out = {"refreshed": 0, "failed": 0, "needs_reauth": 0}
    conns = db.scalars(select(m.MetaConnection).where(m.MetaConnection.provider == m.PROVIDER_INSTAGRAM,
                                                      m.MetaConnection.status == m.ACTIVE))
    for conn in list(conns):
        exp = as_utc(conn.token_expires_at) if conn.token_expires_at else None
        if exp is None or exp - now > IG_REFRESH_WITHIN:
            continue
        if exp <= now:
            conn.status, conn.last_error = m.NEEDS_REAUTH, "Instagram authorization expired. Reconnect Instagram."
            _flag_accounts(db, conn, m.NEEDS_REAUTH, conn.last_error)
            out["needs_reauth"] += 1
            db.commit()
            continue
        try:
            new = oauth.refresh(cipher.decrypt(conn.token_ciphertext))
        except (MetaApiError, CryptoError) as e:
            kind = getattr(e, "kind", "credential")
            if kind in ("invalid_token", "credential"):
                conn.status = m.NEEDS_REAUTH
                conn.last_error = "Instagram authorization was revoked or expired. Reconnect Instagram."
                _flag_accounts(db, conn, m.NEEDS_REAUTH, conn.last_error)
                out["needs_reauth"] += 1
            else:
                out["failed"] += 1  # transient: retried next cycle, token still valid
            db.commit()
            audit.record(db, "instagram.token_refresh", actor_label="worker", entity_type="meta_connection",
                         entity_id=conn.id, outcome="failed", details={"kind": kind})
            continue
        conn.token_ciphertext = cipher.encrypt(new.access_token)
        conn.token_expires_at = new.expires_at
        db.commit()
        out["refreshed"] += 1
        audit.record(db, "instagram.token_refresh", actor_label="worker", entity_type="meta_connection",
                     entity_id=conn.id, details={"expires_at": str(new.expires_at)})
    return out


def _flag_accounts(db: Session, conn: m.MetaConnection, status: str, message: str) -> None:
    for acc in db.scalars(select(m.InstagramAccount).where(m.InstagramAccount.connection_id == conn.id)):
        acc.status, acc.last_error = status, message


@dataclass
class Selection:
    discovered_id: int
    client_id: int
    brand_id: int
    assigned_user_id: int | None


def select_accounts(db: Session, user: m.User, connection_id: int,
                    selections: list[Selection]) -> list[m.InstagramAccount]:
    conn = require_connection(db, user, connection_id)
    if conn.status == m.MISSING_PERMISSIONS:
        raise SelectionError("This connection is missing required permissions. Reconnect first.")
    if not selections:
        raise SelectionError("Select at least one account.")
    created = []
    for sel in selections:
        d = db.get(m.DiscoveredAccount, sel.discovered_id)
        if d is None or d.connection_id != conn.id:
            raise SelectionError("Selected account was not discovered by this connection.")
        require_client(db, user, sel.client_id)
        brand = db.get(m.Brand, sel.brand_id)
        if brand is None or brand.client_id != sel.client_id:
            raise SelectionError(f"Brand does not belong to the selected client (@{d.ig_username}).")
        if sel.assigned_user_id is not None:
            assignee = db.get(m.User, sel.assigned_user_id)
            if assignee is None or not can_access_client(db, assignee, sel.client_id):
                raise SelectionError(f"Assignee has no access to this client (@{d.ig_username}).")
        acc = db.scalar(select(m.InstagramAccount).where(m.InstagramAccount.ig_user_id == d.ig_user_id))
        if acc is not None and not can_access_client(db, user, acc.client_id):
            raise SelectionError(f"@{d.ig_username} is already connected under a client you cannot access.")
        if acc is None:
            acc = m.InstagramAccount(ig_user_id=d.ig_user_id, connection_id=conn.id,
                                     client_id=sel.client_id, brand_id=sel.brand_id, enabled=True)
            db.add(acc)
        acc.ig_username, acc.page_id, acc.connection_id = d.ig_username, d.page_id, conn.id
        acc.client_id, acc.brand_id, acc.assigned_user_id = sel.client_id, sel.brand_id, sel.assigned_user_id
        # Existing accounts keep their enabled/disabled setting: re-selecting after a
        # reconnect must not silently re-enable an account someone disabled.
        acc.status, acc.last_error = m.ACTIVE, None
        created.append(acc)
    db.commit()
    return created


# ---------------------------------------------------------------- read-only test fetch
TEST_MEDIA_LIMIT = 1


def _mark_failure(db: Session, acc: m.InstagramAccount, kind: str, message: str) -> m.AccountTestResult:
    message = redact(message)
    if kind == "invalid_token":
        acc.status = acc.connection.status = m.NEEDS_REAUTH
        acc.connection.last_error = message
    elif kind == "permission":
        acc.status = PERMISSION_ERROR
    else:
        acc.status = m.ERROR
    acc.last_error = message
    res = m.AccountTestResult(account_id=acc.id, ok=False, error_kind=kind, message=message, payload={})
    db.add(res)
    db.commit()
    return res


def run_test_fetch(db: Session, cipher: TokenCipher, acc: m.InstagramAccount,
                   graph_factory) -> m.AccountTestResult:
    """Account details + latest media insights via the account's stored credential."""
    if acc.connection.status == m.NEEDS_REAUTH:
        return _mark_failure(db, acc, "invalid_token",
                             "Authorization expired or was revoked. Reconnect Instagram.")
    try:
        token = cipher.decrypt(acc.connection.token_ciphertext)
    except CryptoError as e:
        return _mark_failure(db, acc, "credential", f"Stored credential unreadable ({e}). Reconnect Instagram.")

    graph = graph_for(graph_factory, acc.connection.provider, token)
    try:
        info = graph.get_account(acc.ig_user_id)
        media = list(graph.iter_media(acc.ig_user_id, TEST_MEDIA_LIMIT))
        latest = None
        if media:
            item = media[0]
            entries, errors = graph.get_media_insights(item)
            values, missing = {}, list(errors)
            for e in entries:
                v = extract_media_value(e)
                if v is None:
                    missing.append(e.get("name", "?"))  # never coerced to 0
                else:
                    values[e["name"]] = v
            latest = {"media_id": item["id"], "media_product_type": item.get("media_product_type"),
                      "permalink": item.get("permalink"), "timestamp": item.get("timestamp"),
                      "metrics": values, "missing": missing}
    except MetaApiError as e:
        return _mark_failure(db, acc, e.kind, str(e))

    acc.ig_username = info.get("username", acc.ig_username)
    acc.status, acc.last_error = m.ACTIVE, None
    payload = {"username": info.get("username"), "followers_count": info.get("followers_count"),
               "media_count": info.get("media_count"), "latest_media": latest}
    res = m.AccountTestResult(account_id=acc.id, ok=True, payload=payload)
    db.add(res)
    db.commit()
    return res


def latest_result(db: Session, account_id: int) -> m.AccountTestResult | None:
    return db.scalar(select(m.AccountTestResult).where(m.AccountTestResult.account_id == account_id)
                     .order_by(m.AccountTestResult.fetched_at.desc(), m.AccountTestResult.id.desc()).limit(1))
