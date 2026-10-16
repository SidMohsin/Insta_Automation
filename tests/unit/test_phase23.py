"""PHASE 2/3 UNIT TESTS - audit log, Google OIDC, account controls, Meta callbacks, token
expiry. Google and Meta are faked (no network). Live Google sign-in is NOT tested here."""
import base64
import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from insta_web import audit
from insta_web import google_oidc as go
from insta_web import models as m
from insta_web import services as svc
from insta_web import worker as wk
from insta_web.__main__ import migrate
from insta_web.app import create_app, token_expiry_state
from insta_web.db import make_engine, make_session_factory
from insta_web.meta_callbacks import SignedRequestError, parse_signed_request
from insta_web.security import TokenCipher, generate_key
from insta_web.settings import Settings, SettingsError, load_settings

TOKEN = "EAAFAKEphase23token0123456789abcdefghijklmnop"
APP_SECRET = "meta-app-secret-for-tests"
DOMAIN = "agency.example"


class FakeGoogle:
    def __init__(self):
        self.claims = None
        self.error = None
        self.codes = []
        self.verifiers = []

    def exchange_code(self, code, code_verifier):
        self.codes.append(code)
        self.verifiers.append(code_verifier)
        return "RAW.ID.TOKEN"

    def verify(self, raw):
        if self.error:
            raise go.OidcError(self.error)
        return dict(self.claims)


def good_claims(nonce, email=f"alice@{DOMAIN}", **over):
    c = {"iss": "https://accounts.google.com", "aud": "gid", "nonce": nonce, "email": email,
         "email_verified": True, "hd": DOMAIN, "name": "Alice", "sub": "google-sub-" + email.split("@")[0]}
    c.update(over)
    return c


@pytest.fixture
def world(tmp_path):
    url = f"sqlite:///{(tmp_path / 'p.db').as_posix()}"
    migrate(url)
    sf = make_session_factory(make_engine(url))
    key = generate_key()
    cipher = TokenCipher(key)
    with sf() as db:
        admin = m.User(email="admin@x.com", role="ADMIN")
        c1, c2 = m.Client(name="Client One"), m.Client(name="Client Two")
        db.add_all([admin, c1, c2])
        db.flush()
        b1, b2 = m.Brand(client_id=c1.id, name="B1"), m.Brand(client_id=c2.id, name="B2")
        db.add_all([b1, b2])
        db.flush()
        conn = m.MetaConnection(owner_user_id=admin.id, fb_user_id="fb-app-scoped-1", fb_user_name="FB",
                                token_ciphertext=cipher.encrypt(TOKEN), granted_permissions=["x"],
                                missing_permissions=[], status=m.ACTIVE)
        db.add(conn)
        db.flush()
        a1 = m.InstagramAccount(ig_user_id="ig1", ig_username="one", page_id="p", connection_id=conn.id,
                                client_id=c1.id, brand_id=b1.id, enabled=True, status=m.ACTIVE)
        a2 = m.InstagramAccount(ig_user_id="ig2", ig_username="two", page_id="p", connection_id=conn.id,
                                client_id=c2.id, brand_id=b2.id, enabled=True, status=m.ACTIVE)
        db.add_all([a1, a2])
        db.commit()
        ids = {"c1": c1.id, "c2": c2.id, "a1": a1.id, "a2": a2.id, "conn": conn.id, "admin": admin.id}
    settings = Settings(app_env="development", dev_login_enabled=True, database_url=url, session_secret="s" * 40,
                        token_encryption_key=key, meta_app_id="1", meta_app_secret=APP_SECRET,
                        google_client_id="gid", google_client_secret="gsecret", google_workspace_domain=DOMAIN)
    google = FakeGoogle()
    calls = []

    class G:  # graph that records calls; must never be used for disabled accounts
        def __init__(self, token):
            calls.append(token)

        def iter_media(self, ig, limit):
            return iter(())

        def get_account(self, ig):
            return {"id": ig, "username": "x"}

        def get_media_insights(self, item):
            return [], []
    app = create_app(settings, session_factory=sf, graph_factory=G, google_oauth=google)
    return {"sf": sf, "ids": ids, "app": app, "google": google, "settings": settings, "graph_calls": calls,
            "db_path": tmp_path / "p.db", "cipher": cipher}


def csrf_of(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def dev_login(c, email, role):
    c.post("/dev/login", data={"email": email, "role": role, "csrf_token": csrf_of(c.get("/dev/login").text)})
    return csrf_of(c.get("/").text)


def member(w, email, client_key):
    with w["sf"]() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == email))
        db.add(m.ClientMembership(user_id=uid, client_id=w["ids"][client_key]))
        db.commit()


def invite(w, *emails, role="CREATOR"):
    """Sign-in is invite-only: an admin adds the email first (Users page / add-user)."""
    with w["sf"]() as db:
        for e in emails:
            db.add(m.User(email=e, role=role))
        db.commit()


def google_flow(w, client, claims_fn):
    start = client.get("/auth/google/start", follow_redirects=False)
    assert start.status_code == 303
    qs = parse_qs(urlsplit(start.headers["location"]).query)
    w["google"].claims = claims_fn(qs["nonce"][0])
    return client.get(f"/auth/google/callback?state={qs['state'][0]}&code=GCODE", follow_redirects=False), qs


# ------------------------------------------------------------------ Google OIDC
def test_google_start_builds_standard_request(world):
    c = TestClient(world["app"])
    r = c.get("/auth/google/start", follow_redirects=False)
    u = urlsplit(r.headers["location"])
    qs = parse_qs(u.query)
    assert u.netloc == "accounts.google.com" and qs["response_type"] == ["code"]
    assert qs["scope"] == ["openid email profile"] and qs["hd"] == [DOMAIN] and qs["client_id"] == ["gid"]
    assert len(qs["state"][0]) > 30 and len(qs["nonce"][0]) > 30 and "gsecret" not in r.headers["location"]


def test_google_login_of_added_person_has_no_client_access(world):
    invite(world, f"alice@{DOMAIN}")
    c = TestClient(world["app"])
    r, _ = google_flow(world, c, good_claims)
    assert r.status_code == 303 and r.headers["location"] == "/"
    page = c.get("/").text
    assert f"alice@{DOMAIN}" in page and "@one" not in page and "@two" not in page
    with world["sf"]() as db:
        u = db.scalar(select(m.User).where(m.User.email == f"alice@{DOMAIN}"))
        assert u.role == "CREATOR"
        assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "auth.google_login",
                                                  m.AuditLog.outcome == "ok")).actor_user_id == u.id


@pytest.mark.parametrize("claims_fn,reason", [
    (lambda n: good_claims("WRONG"), "nonce_mismatch"),
    (lambda n: good_claims(n, email="eve@evil.example", hd="evil.example"), "wrong_domain"),
    (lambda n: good_claims(n, email="eve@evil.example"), "wrong_domain"),           # hd ok, email not
    (lambda n: good_claims(n, hd=None), "wrong_domain"),                           # consumer gmail etc.
    (lambda n: good_claims(n, email_verified=False), "email_not_verified"),
    (lambda n: good_claims(n, iss="https://evil.example"), "bad_issuer"),
    (lambda n: good_claims(n, aud="someone-else"), "bad_audience"),
])
def test_google_rejects_invalid_identity_claims(world, claims_fn, reason):
    c = TestClient(world["app"])
    r, _ = google_flow(world, c, claims_fn)
    assert r.status_code == 401 and reason in r.text
    assert c.get("/", follow_redirects=False).headers["location"] == "/login"  # not signed in
    with world["sf"]() as db:
        assert db.scalar(select(m.User).where(m.User.email.like("%evil%"))) is None


def test_google_rejects_bad_state_missing_flow_and_invalid_token(world):
    c = TestClient(world["app"])
    r = c.get("/auth/google/callback?state=x&code=GCODE")                 # no pending flow
    assert r.status_code == 401 and "no_pending_login" in r.text
    c.get("/auth/google/start", follow_redirects=False)
    r = c.get("/auth/google/callback?state=forged&code=GCODE")
    assert r.status_code == 401 and "state_mismatch" in r.text
    world["google"].error = "invalid_id_token"                             # bad signature / expired
    r, _ = google_flow(world, c, good_claims)
    assert r.status_code == 401 and "invalid_id_token" in r.text
    assert world["google"].codes == ["GCODE"]  # code never exchanged for forged/missing state


def test_google_flow_is_single_use_and_expires():
    s = {}
    go.begin(s, Settings(google_client_id="gid", google_client_secret="x", google_workspace_domain=DOMAIN))
    flow = dict(s[go.SESSION_KEY])
    with pytest.raises(go.OidcError) as e:
        go.take_flow(s, "anything")
    assert e.value.reason == "state_mismatch" and go.SESSION_KEY not in s   # popped even on failure
    s[go.SESSION_KEY] = flow
    with pytest.raises(go.OidcError):
        go.take_flow(s, "x", now=flow["exp"] + 1)


def test_google_inactive_user_rejected_and_session_rotated(world):
    with world["sf"]() as db:
        db.add(m.User(email=f"bob@{DOMAIN}", role="ADMIN", is_active=False))
        db.commit()
    c = TestClient(world["app"])
    r, _ = google_flow(world, c, lambda n: good_claims(n, email=f"bob@{DOMAIN}"))
    assert r.status_code == 401 and "user_disabled" in r.text
    invite(world, f"alice@{DOMAIN}")
    c2 = TestClient(world["app"])
    c2.get("/login")
    before = c2.cookies.get("ir_session")
    google_flow(world, c2, good_claims)
    assert c2.cookies.get("ir_session") != before


def test_google_not_configured_and_production_fails_closed(monkeypatch, tmp_path, world):
    app = create_app(Settings(app_env="development", database_url=world["settings"].database_url,
                              session_secret="s" * 40), session_factory=world["sf"])
    assert TestClient(app).get("/auth/google/start").status_code == 503
    for k in ("GOOGLE_OIDC_CLIENT_ID", "GOOGLE_OIDC_CLIENT_SECRET", "GOOGLE_WORKSPACE_DOMAIN", "DEV_LOGIN_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SESSION_SECRET", "x" * 40)
    with pytest.raises(SettingsError, match="Google sign-in is required"):
        load_settings(tmp_path / "none.env")
    monkeypatch.setenv("GOOGLE_WORKSPACE_DOMAIN", "user@agency.example")
    with pytest.raises(SettingsError, match="GOOGLE_WORKSPACE_DOMAIN must be a domain"):
        load_settings(tmp_path / "none.env")


# ------------------------------------------------------------------ audit log
def test_audit_details_never_store_secrets():
    d = audit.safe_details({"access_token": TOKEN, "client_secret": "s", "code": "c", "state": "st",
                            "nonce": "n", "id_token": "t", "signed_request": "sr", "api_key": "k",
                            "message": f"failed access_token={TOKEN}", "note": f"Bearer {TOKEN}",
                            "error_code": 190, "username": "one"})
    assert set(d) == {"message", "note", "error_code", "username"}
    assert TOKEN not in json.dumps(d) and d["error_code"] == 190


def test_audit_view_is_scoped_by_client(world):
    admin = TestClient(world["app"])
    csrf = dev_login(admin, "admin@x.com", "ADMIN")
    admin.post(f"/accounts/{world['ids']['a1']}/disable", data={"csrf_token": csrf})
    admin.post(f"/accounts/{world['ids']['a2']}/disable", data={"csrf_token": csrf})
    assert admin.get("/audit").text.count("account.disable") == 2

    mgr = TestClient(world["app"])
    dev_login(mgr, "mgr@x.com", "STUDIO_MANAGER")
    member(world, "mgr@x.com", "c1")
    page = mgr.get("/audit").text
    assert page.count("account.disable") == 1 and "two" not in page.split("Audit log", 1)[1]
    assert "auth.dev_login" not in page  # client-less events are admin-only
    assert TOKEN.encode() not in world["db_path"].read_bytes()


# ------------------------------------------------------------------ account controls
def test_account_toggle_requires_csrf_role_and_membership(world):
    a1 = world["ids"]["a1"]
    creator = TestClient(world["app"])
    csrf_c = dev_login(creator, "c@x.com", "CREATOR")
    member(world, "c@x.com", "c1")
    assert creator.post(f"/accounts/{a1}/disable", data={"csrf_token": csrf_c}).status_code == 404  # role
    mgr = TestClient(world["app"])
    csrf_m = dev_login(mgr, "m@x.com", "STUDIO_MANAGER")
    assert mgr.post(f"/accounts/{a1}/disable", data={"csrf_token": csrf_m}).status_code == 404     # no membership
    member(world, "m@x.com", "c1")
    assert mgr.post(f"/accounts/{a1}/disable", data={}).status_code == 403                          # CSRF
    assert mgr.post(f"/accounts/{a1}/disable", data={"csrf_token": csrf_m}, follow_redirects=False).status_code == 303
    with world["sf"]() as db:
        assert db.get(m.InstagramAccount, a1).enabled is False


def test_disabled_account_not_ingested_anywhere(world):
    a1 = world["ids"]["a1"]
    admin = TestClient(world["app"])
    csrf = dev_login(admin, "admin@x.com", "ADMIN")
    admin.post(f"/accounts/{a1}/disable", data={"csrf_token": csrf})
    assert "is disabled" in admin.post(f"/accounts/{a1}/ingest", data={"csrf_token": csrf}).text
    admin.post(f"/accounts/{a1}/test", data={"csrf_token": csrf})
    cyc = wk.run_cycle(world["sf"], world["settings"], lambda t: world["app"].state.graph_factory(t), holder="t")
    assert next(o for o in cyc.outcomes if o["account_id"] == a1)["outcome"] == "skipped_disabled"
    with world["sf"]() as db:
        assert db.scalar(select(m.SyncRun).where(m.SyncRun.account_id == a1)) is None
        assert db.scalar(select(m.AccountTestResult).where(m.AccountTestResult.account_id == a1)) is None
    page = admin.get("/").text
    assert ">disabled<" in page and "Enable" in page


def test_reconnect_and_reselect_do_not_reenable_disabled_account(world):
    from test_web import FakeGraph as OAuthGraph  # reuse the onboarding fake
    a1 = world["ids"]["a1"]
    with world["sf"]() as db:
        acc = db.get(m.InstagramAccount, a1)
        acc.enabled, acc.status = False, m.NEEDS_REAUTH
        acc.connection.status = m.NEEDS_REAUTH
        db.commit()
        admin = db.get(m.User, world["ids"]["admin"])
        from insta_web.meta_connector import Discovered, TokenResult
        g = OAuthGraph("t", accounts=[Discovered("ig1", "one", "p", "Page")])
        g.me = lambda: {"id": "fb-app-scoped-1", "name": "FB"}
        svc.complete_connection(db, world["cipher"], admin, TokenResult(TOKEN, None), g)
        d = db.scalar(select(m.DiscoveredAccount).where(m.DiscoveredAccount.ig_user_id == "ig1"))
        brand = db.scalar(select(m.Brand).where(m.Brand.client_id == world["ids"]["c1"]))
        svc.select_accounts(db, admin, world["ids"]["conn"], [svc.Selection(d.id, world["ids"]["c1"], brand.id, None)])
        acc = db.get(m.InstagramAccount, a1)
        assert acc.status == m.ACTIVE and acc.enabled is False


# ------------------------------------------------------------------ Meta callbacks
def signed(payload: dict, secret=APP_SECRET) -> str:
    p = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(secret.encode(), p.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(sig).decode().rstrip("=") + "." + p


def test_signed_request_verification():
    good = {"algorithm": "HMAC-SHA256", "user_id": "fb-app-scoped-1", "issued_at": int(time.time())}
    assert parse_signed_request(signed(good), APP_SECRET)["user_id"] == "fb-app-scoped-1"
    for bad in (signed(good, "wrong-secret"), signed({**good, "algorithm": "none"}), "garbage", "",
                signed({"algorithm": "HMAC-SHA256"})):
        with pytest.raises(SignedRequestError):
            parse_signed_request(bad, APP_SECRET)
    with pytest.raises(SignedRequestError):
        parse_signed_request(signed(good), "")


def test_deauthorize_callback_marks_reauth_and_rejects_forgeries(world):
    c = TestClient(world["app"])
    forged = signed({"algorithm": "HMAC-SHA256", "user_id": "fb-app-scoped-1"}, "attacker")
    assert c.post("/meta/deauthorize", data={"signed_request": forged}).status_code == 400
    with world["sf"]() as db:
        assert db.get(m.MetaConnection, world["ids"]["conn"]).status == m.ACTIVE
    ok = signed({"algorithm": "HMAC-SHA256", "user_id": "fb-app-scoped-1"})
    assert c.post("/meta/deauthorize", data={"signed_request": ok}).status_code == 200
    with world["sf"]() as db:
        assert db.get(m.MetaConnection, world["ids"]["conn"]).status == m.NEEDS_REAUTH
        acc = db.get(m.InstagramAccount, world["ids"]["a1"])
        assert acc.status == m.NEEDS_REAUTH and acc.enabled is True


def test_data_deletion_callback_wipes_token_and_returns_status(world):
    c = TestClient(world["app"])
    r = c.post("/meta/data-deletion", data={"signed_request": signed(
        {"algorithm": "HMAC-SHA256", "user_id": "fb-app-scoped-1", "issued_at": int(time.time())})})
    body = r.json()
    assert r.status_code == 200 and re.fullmatch(r"[0-9a-f]{16}", body["confirmation_code"])
    assert body["url"] == f"http://localhost:8000/meta/data-deletion/status/{body['confirmation_code']}"
    with world["sf"]() as db:
        conn = db.get(m.MetaConnection, world["ids"]["conn"])
        assert conn.token_ciphertext == b"" and conn.fb_user_name == "" and conn.status == m.NEEDS_REAUTH
        req = db.scalar(select(m.MetaDeletionRequest))
        assert req.fb_user_hash == hashlib.sha256(b"fb-app-scoped-1").hexdigest()
    assert c.get(f"/meta/data-deletion/status/{body['confirmation_code']}").status_code == 200
    assert c.get("/meta/data-deletion/status/unknown").status_code == 404
    assert TOKEN.encode() not in world["db_path"].read_bytes()


# ------------------------------------------------------------------ token expiry (no server-side refresh)
def test_token_expiry_state_and_dashboard_warning(world):
    now = datetime(2026, 10, 14, tzinfo=timezone.utc)
    assert token_expiry_state(None, now)["state"] == "unknown"
    assert token_expiry_state(now - timedelta(hours=1), now)["state"] == "expired"
    assert token_expiry_state(now + timedelta(days=5), now) == {"state": "expiring", "days": 5}
    assert token_expiry_state(now + timedelta(days=40), now)["state"] == "ok"
    with world["sf"]() as db:
        db.get(m.MetaConnection, world["ids"]["conn"]).token_expires_at = datetime.now(timezone.utc) + timedelta(days=3)
        db.commit()
    admin = TestClient(world["app"])
    dev_login(admin, "admin@x.com", "ADMIN")
    assert "Expires in 2 day(s)" in admin.get("/").text or "Expires in 3 day(s)" in admin.get("/").text
