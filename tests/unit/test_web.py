"""WEB APP UNIT TESTS - Meta is mocked; no network. These do NOT prove live OAuth."""
import logging
import re
from datetime import datetime, timedelta, timezone

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import select

from insta_sync.errors import MetaApiError
from insta_web import models as m
from insta_web import services as svc
from insta_web.__main__ import migrate
from insta_web.app import create_app
from insta_web.db import make_engine, make_session_factory
from insta_web.meta_connector import Discovered, MetaOAuth, TokenResult, build_login_url
from insta_web.security import CryptoError, RedactingFilter, TokenCipher, generate_key, redact
from insta_web.settings import (REQUIRED_META_PERMISSIONS, Settings, SettingsError,
                                load_settings)

FAKE_TOKEN = "EAAFAKEtoken0123456789abcdefghijklmnopqrstuvwxyz"
REEL = {"id": "18002823698793885", "media_type": "VIDEO", "media_product_type": "REELS",
        "permalink": "https://www.instagram.com/reel/DdZcH_lhe9R/", "timestamp": "2026-09-17T17:53:05+0000"}


# ------------------------------------------------------------------ fakes
class FakeGraph:
    def __init__(self, token, *, granted=REQUIRED_META_PERMISSIONS, accounts=None, fail=None):
        self.token = token
        self.granted = list(granted)
        self.accounts = accounts if accounts is not None else [
            Discovered("17841422786562119", "mohsin_ig_", "111", "Social Insights Test")]
        self.fail = fail

    def me(self):
        return {"id": "fb-1", "name": "Test FB User"}

    def granted_permissions(self):
        return sorted(self.granted)

    def discover_instagram_accounts(self):
        return self.accounts

    def get_account(self, ig_id):
        if self.fail:
            raise self.fail
        return {"id": ig_id, "username": "mohsin_ig_", "followers_count": 0, "media_count": 1}

    def iter_media(self, ig_id, limit):
        yield REEL

    def get_media_insights(self, media):
        return ([{"name": "views", "period": "lifetime", "values": [{"value": 355}]},
                 {"name": "saved", "period": "lifetime", "values": [{"value": 0}]},
                 {"name": "reach", "period": "lifetime", "values": []}], [])


class FakeOAuth:
    def __init__(self):
        self.codes = []

    def exchange_code(self, code):
        self.codes.append(code)
        return TokenResult(FAKE_TOKEN, datetime.now(timezone.utc) + timedelta(days=60))


# ------------------------------------------------------------------ fixtures
@pytest.fixture
def env(tmp_path):
    url = f"sqlite:///{(tmp_path / 'app.db').as_posix()}"
    migrate(url)
    settings = Settings(app_env="development", dev_login_enabled=True, database_url=url,
                        session_secret="s" * 40, token_encryption_key=generate_key(),
                        meta_app_id="123456", meta_app_secret="APP-SECRET-VALUE")
    sf = make_session_factory(make_engine(url))
    state = {"graph_kwargs": {}}
    graph_factory = lambda token: FakeGraph(token, **state["graph_kwargs"])
    oauth = FakeOAuth()
    app = create_app(settings, session_factory=sf, graph_factory=graph_factory, oauth=oauth)
    return {"app": app, "sf": sf, "settings": settings, "state": state, "oauth": oauth,
            "db_path": tmp_path / "app.db"}


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def login(client, email, role="ADMIN"):
    page = client.get("/dev/login")
    r = client.post("/dev/login", data={"email": email, "role": role, "csrf_token": csrf_of(page.text)},
                    follow_redirects=False)
    assert r.status_code == 303
    return csrf_of(client.get("/").text)


def seed_client(sf, name="Dabur", brand="Amla", members=()):
    with sf() as db:
        c = m.Client(name=name)
        db.add(c)
        db.flush()
        b = m.Brand(client_id=c.id, name=brand)
        db.add(b)
        for uid in members:
            db.add(m.ClientMembership(user_id=uid, client_id=c.id))
        db.commit()
        return c.id, b.id


def user_id(sf, email):
    with sf() as db:
        return db.scalar(select(m.User.id).where(m.User.email == email))


def connect(client, env):
    start = client.get("/connect/meta", follow_redirects=False)
    assert start.status_code == 303
    state = re.search(r"state=([^&]+)", start.headers["location"]).group(1)
    r = client.get(f"/auth/meta/callback?code=AUTHCODE&state={state}", follow_redirects=False)
    return r


# ------------------------------------------------------------------ settings / dev login guard
def test_dev_login_cannot_be_enabled_outside_development(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEV_LOGIN_ENABLED", "1")
    with pytest.raises(SettingsError):
        load_settings(tmp_path / "none.env")


def test_production_requires_session_secret_and_defaults_to_production(monkeypatch, tmp_path):
    for k in ("APP_ENV", "DEV_LOGIN_ENABLED", "SESSION_SECRET"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(SettingsError):
        load_settings(tmp_path / "none.env")  # APP_ENV defaults to production


def test_production_app_has_no_dev_login_route(tmp_path):
    url = f"sqlite:///{(tmp_path / 'p.db').as_posix()}"
    migrate(url)
    app = create_app(Settings(app_env="production", database_url=url, session_secret="x" * 40))
    c = TestClient(app, base_url="https://testserver")
    assert c.get("/dev/login").status_code == 404
    assert "Development login is disabled" in c.get("/login").text


def test_settings_repr_hides_secrets():
    s = Settings(meta_app_secret="APP-SECRET-VALUE", token_encryption_key="KEY", session_secret="SESS")
    assert "APP-SECRET-VALUE" not in repr(s) and "SESS" not in repr(s)


# ------------------------------------------------------------------ encryption
def test_encryption_roundtrip_and_tamper_detection():
    key = generate_key()
    c = TokenCipher(key)
    blob = c.encrypt(FAKE_TOKEN)
    assert FAKE_TOKEN.encode() not in blob and c.decrypt(blob) == FAKE_TOKEN
    assert c.encrypt(FAKE_TOKEN) != blob  # random nonce
    tampered = blob[:-1] + bytes([blob[-1] ^ 1])
    with pytest.raises(CryptoError):
        c.decrypt(tampered)
    with pytest.raises(CryptoError):
        TokenCipher(generate_key()).decrypt(blob)  # wrong key
    with pytest.raises(CryptoError):
        c.decrypt(blob, aad=b"other-purpose")


@pytest.mark.parametrize("bad", ["", "not-base64!!", "c2hvcnQ="])
def test_invalid_keys_rejected(bad):
    with pytest.raises(CryptoError):
        TokenCipher(bad)


def test_redaction():
    s = f"GET /x?access_token={FAKE_TOKEN}&client_secret=abc&code=xyz Bearer {FAKE_TOKEN}"
    out = redact(s)
    assert FAKE_TOKEN not in out and "abc" not in out and "xyz" not in out
    rec = logging.LogRecord("t", logging.INFO, "f", 1, "token %s", (FAKE_TOKEN,), None)
    RedactingFilter().filter(rec)
    assert FAKE_TOKEN not in rec.getMessage()
    # uvicorn access-log shape: args must stay a 5-tuple, query secrets redacted
    access = logging.LogRecord("uvicorn.access", logging.INFO, "f", 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:1", "GET", "/auth/meta/callback?code=SECRETCODE&state=S", "1.1", 303), None)
    RedactingFilter().filter(access)
    assert len(access.args) == 5 and "SECRETCODE" not in access.getMessage()


# ------------------------------------------------------------------ OAuth state
def test_oauth_state_single_use_bound_and_expiring(env):
    with env["sf"]() as db:
        u1, u2 = m.User(email="a@x.com", role="ADMIN"), m.User(email="b@x.com", role="CREATOR")
        db.add_all([u1, u2])
        db.commit()
        s = svc.create_oauth_state(db, u1)
        with pytest.raises(svc.StateError) as e:
            svc.consume_oauth_state(db, u2, s)
        assert e.value.reason == "wrong_user"
        svc.consume_oauth_state(db, u1, s)
        with pytest.raises(svc.StateError) as e:
            svc.consume_oauth_state(db, u1, s)
        assert e.value.reason == "used"
        old = svc.create_oauth_state(db, u1, now=datetime.now(timezone.utc) - timedelta(minutes=11))
        with pytest.raises(svc.StateError) as e:
            svc.consume_oauth_state(db, u1, old)
        assert e.value.reason == "expired"
        for bad, reason in ((None, "missing"), ("forged", "unknown")):
            with pytest.raises(svc.StateError) as e:
                svc.consume_oauth_state(db, u1, bad)
            assert e.value.reason == reason
        # only hashes stored
        assert all(len(h) == 64 and h != s for h in db.scalars(select(m.OAuthState.state_hash)))


def test_callback_rejects_bad_state_and_never_exchanges_code(env):
    c = TestClient(env["app"])
    login(c, "admin@x.com")
    r = c.get("/auth/meta/callback?code=AUTHCODE&state=forged")
    assert r.status_code == 400 and "state unknown" in r.text
    assert env["oauth"].codes == []


def test_login_url_uses_config_id_or_scope_and_no_secret():
    s = Settings(meta_app_id="123", meta_app_secret="APP-SECRET-VALUE", meta_login_config_id="CFG9")
    url = build_login_url(s, "STATE")
    assert "config_id=CFG9" in url and "scope=" not in url and "APP-SECRET-VALUE" not in url
    url2 = build_login_url(Settings(meta_app_id="123", meta_app_secret="x"), "STATE")
    assert "scope=instagram_basic%2Cinstagram_manage_insights" in url2 and "state=STATE" in url2


def test_token_exchange_errors_do_not_leak_secret():
    class Resp:
        status_code = 400
        def json(self):
            return {"error": {"code": 100, "message": "Invalid verification code format."}}

    class Sess:
        def get(self, url, params=None, timeout=None):
            return Resp()

    oauth = MetaOAuth(Settings(meta_app_id="1", meta_app_secret="APP-SECRET-VALUE"), session=Sess())
    with pytest.raises(MetaApiError) as e:
        oauth.exchange_code("CODE")
    assert "APP-SECRET-VALUE" not in str(e.value) and "CODE" not in str(e.value)


# ------------------------------------------------------------------ connect + discovery + selection
def test_full_connect_discover_select_and_test_fetch(env):
    c = TestClient(env["app"])
    csrf = login(c, "admin@x.com", "ADMIN")
    cid, bid = seed_client(env["sf"])
    r = connect(c, env)
    assert r.status_code == 303 and r.headers["location"].startswith("/connections/")
    page = c.get(r.headers["location"])
    assert "@mohsin_ig_" in page.text and "Social Insights Test" in page.text
    with env["sf"]() as db:
        conn = db.scalar(select(m.MetaConnection))
        d = db.scalar(select(m.DiscoveredAccount))
        assert conn.status == m.ACTIVE and conn.missing_permissions == []
        assert FAKE_TOKEN.encode() not in conn.token_ciphertext
        assert db.scalar(select(m.InstagramAccount)) is None  # nothing stored before selection
    sel = c.post(f"/connections/{conn.id}/select",
                 data={"csrf_token": csrf, f"select_{d.id}": "on", f"brand_{d.id}": str(bid),
                       f"assignee_{d.id}": str(user_id(env["sf"], "admin@x.com"))},
                 follow_redirects=False)
    assert sel.status_code == 303
    with env["sf"]() as db:
        acc = db.scalar(select(m.InstagramAccount))
        assert (acc.ig_user_id, acc.client_id, acc.brand_id) == ("17841422786562119", cid, bid)
    t = c.post(f"/accounts/{acc.id}/test", data={"csrf_token": csrf}, headers={"HX-Request": "true"})
    assert t.status_code == 200 and "views: <strong>355</strong>" in t.text
    assert "saved: <strong>0</strong>" in t.text  # genuine zero kept
    assert "not returned: reach" in t.text        # missing not coerced to 0
    with env["sf"]() as db:
        res = db.scalar(select(m.AccountTestResult))
        assert res.ok and res.payload["latest_media"]["metrics"] == {"views": 355, "saved": 0}

    # Token never in any rendered page or in the raw database file
    for path in ("/", f"/connections/{conn.id}", "/clients"):
        assert FAKE_TOKEN not in c.get(path).text
    assert FAKE_TOKEN.encode() not in env["db_path"].read_bytes()
    assert FAKE_TOKEN not in str(conn) and "APP-SECRET-VALUE" not in r.headers.get("location", "")


def test_unselected_accounts_are_not_stored_and_brand_must_match_client(env):
    env["state"]["graph_kwargs"] = {"accounts": [Discovered("1", "one", "p1", "P1"),
                                                 Discovered("2", "two", "p2", "P2")]}
    c = TestClient(env["app"])
    csrf = login(c, "admin@x.com")
    cid, bid = seed_client(env["sf"])
    _, other_bid = seed_client(env["sf"], name="Other", brand="X")
    connect(c, env)
    with env["sf"]() as db:
        conn_id = db.scalar(select(m.MetaConnection.id))
        d1_id = db.scalars(select(m.DiscoveredAccount.id).order_by(m.DiscoveredAccount.ig_user_id)).first()
        admin = db.get(m.User, user_id(env["sf"], "admin@x.com"))
        with pytest.raises(svc.SelectionError):
            svc.select_accounts(db, admin, conn_id, [svc.Selection(d1_id, cid, other_bid, None)])
        db.rollback()
    c.post(f"/connections/{conn_id}/select",
           data={"csrf_token": csrf, f"select_{d1_id}": "on", f"brand_{d1_id}": str(bid)})
    with env["sf"]() as db:
        assert [a.ig_user_id for a in db.scalars(select(m.InstagramAccount))] == ["1"]


def test_assignee_must_have_client_access(env):
    c = TestClient(env["app"])
    login(c, "admin@x.com")
    cid, bid = seed_client(env["sf"])
    connect(c, env)
    with env["sf"]() as db:
        outsider = m.User(email="out@x.com", role="CREATOR")
        db.add(outsider)
        db.commit()
        admin = db.scalar(select(m.User).where(m.User.email == "admin@x.com"))
        conn = db.scalar(select(m.MetaConnection))
        d = db.scalar(select(m.DiscoveredAccount))
        with pytest.raises(svc.SelectionError, match="Assignee"):
            svc.select_accounts(db, admin, conn.id, [svc.Selection(d.id, cid, bid, outsider.id)])


# ------------------------------------------------------------------ missing permissions / expired token
def test_missing_permissions_blocks_selection_and_prompts_reconnect(env):
    env["state"]["graph_kwargs"] = {"granted": ["instagram_basic", "pages_show_list"]}
    c = TestClient(env["app"])
    csrf = login(c, "admin@x.com")
    seed_client(env["sf"])
    r = connect(c, env)
    page = c.get(r.headers["location"])
    assert "Missing required permissions" in page.text and "instagram_manage_insights" in page.text
    assert "Reconnect Instagram" in page.text
    with env["sf"]() as db:
        conn = db.scalar(select(m.MetaConnection))
        assert conn.status == m.MISSING_PERMISSIONS
        assert set(conn.missing_permissions) == {"instagram_manage_insights", "pages_read_engagement"}
        d = db.scalar(select(m.DiscoveredAccount))
    resp = c.post(f"/connections/{conn.id}/select",
                  data={"csrf_token": csrf, f"select_{d.id}": "on", f"brand_{d.id}": "1"})
    assert "missing required permissions" in resp.text.lower()


def test_expired_token_marks_needs_reauth_and_reconnect_restores(env):
    c = TestClient(env["app"])
    csrf = login(c, "admin@x.com")
    _, bid = seed_client(env["sf"])
    connect(c, env)
    with env["sf"]() as db:
        conn = db.scalar(select(m.MetaConnection))
        d = db.scalar(select(m.DiscoveredAccount))
    c.post(f"/connections/{conn.id}/select",
           data={"csrf_token": csrf, f"select_{d.id}": "on", f"brand_{d.id}": str(bid)})
    env["state"]["graph_kwargs"] = {"fail": MetaApiError("Meta API error 190/463: Session has expired",
                                                         code=190, kind="invalid_token")}
    with env["sf"]() as db:
        acc_id = db.scalar(select(m.InstagramAccount.id))
    t = c.post(f"/accounts/{acc_id}/test", data={"csrf_token": csrf}, headers={"HX-Request": "true"})
    assert "needs reauth" in t.text and "Reconnect Instagram" in t.text
    with env["sf"]() as db:
        acc = db.get(m.InstagramAccount, acc_id)
        assert acc.status == m.NEEDS_REAUTH and acc.connection.status == m.NEEDS_REAUTH
    env["state"]["graph_kwargs"] = {}
    connect(c, env)  # reconnect
    with env["sf"]() as db:
        acc = db.get(m.InstagramAccount, acc_id)
        assert acc.status == m.ACTIVE and acc.connection.status == m.ACTIVE


def test_permission_error_on_fetch_is_reported(env):
    c = TestClient(env["app"])
    csrf = login(c, "admin@x.com")
    _, bid = seed_client(env["sf"])
    connect(c, env)
    with env["sf"]() as db:
        conn = db.scalar(select(m.MetaConnection))
        d = db.scalar(select(m.DiscoveredAccount))
    c.post(f"/connections/{conn.id}/select",
           data={"csrf_token": csrf, f"select_{d.id}": "on", f"brand_{d.id}": str(bid)})
    env["state"]["graph_kwargs"] = {"fail": MetaApiError("Meta API error 10/None: no permission",
                                                         code=10, kind="permission")}
    with env["sf"]() as db:
        acc_id = db.scalar(select(m.InstagramAccount.id))
    t = c.post(f"/accounts/{acc_id}/test", data={"csrf_token": csrf}, headers={"HX-Request": "true"})
    assert "permission error" in t.text and "no permission" in t.text


# ------------------------------------------------------------------ authorization / tenant isolation
def test_users_cannot_access_other_clients_accounts(env):
    admin = TestClient(env["app"])
    csrf_a = login(admin, "admin@x.com", "ADMIN")
    cid, bid = seed_client(env["sf"])
    connect(admin, env)
    with env["sf"]() as db:
        conn = db.scalar(select(m.MetaConnection))
        d = db.scalar(select(m.DiscoveredAccount))
    admin.post(f"/connections/{conn.id}/select",
               data={"csrf_token": csrf_a, f"select_{d.id}": "on", f"brand_{d.id}": str(bid)})
    with env["sf"]() as db:
        acc_id = db.scalar(select(m.InstagramAccount.id))

    other = TestClient(env["app"])
    csrf_o = login(other, "creator@x.com", "CREATOR")
    assert "@mohsin_ig_" not in other.get("/").text
    assert other.post(f"/accounts/{acc_id}/test", data={"csrf_token": csrf_o}).status_code == 404
    assert other.get(f"/connections/{conn.id}").status_code == 404
    assert "Dabur" not in other.get("/clients").text
    assert other.post(f"/clients/{cid}/brands", data={"csrf_token": csrf_o, "name": "x"}).status_code == 404
    assert other.post("/clients", data={"csrf_token": csrf_o, "name": "New"}).status_code == 404

    # Membership grants access
    with env["sf"]() as db:
        db.add(m.ClientMembership(user_id=user_id(env["sf"], "creator@x.com"), client_id=cid))
        db.commit()
    assert "@mohsin_ig_" in other.get("/").text


def test_csrf_required_on_posts(env):
    c = TestClient(env["app"])
    login(c, "admin@x.com")
    assert c.post("/clients", data={"name": "X"}).status_code == 403
    assert c.post("/clients", data={"name": "X", "csrf_token": "wrong"}).status_code == 403


def test_unauthenticated_redirects_to_login(env):
    c = TestClient(env["app"])
    for path in ("/", "/clients", "/connect/meta", "/connections/1"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_connect_page_reports_missing_config_by_name_only(env, tmp_path):
    url = f"sqlite:///{(tmp_path / 'u.db').as_posix()}"
    migrate(url)
    app = create_app(Settings(app_env="development", dev_login_enabled=True, database_url=url,
                              session_secret="s" * 40))
    c = TestClient(app)
    login(c, "admin@x.com")
    r = c.get("/connect/meta")
    assert r.status_code == 503
    for name in ("META_APP_ID", "META_APP_SECRET", "TOKEN_ENCRYPTION_KEY"):
        assert name in r.text


# ------------------------------------------------------------------ migrations / compatibility
def test_migration_matches_models(env):
    engine = make_engine(env["settings"].database_url)
    with engine.connect() as conn:
        diffs = compare_metadata(MigrationContext.configure(conn), m.Base.metadata)
    assert diffs == []


def test_legacy_cli_config_unaffected_by_web_settings(monkeypatch, tmp_path):
    from insta_sync.cli import main as cli_main
    from insta_sync.config import load_config

    envf = tmp_path / ".env"
    envf.write_text("META_ACCESS_TOKEN=x\nINSTAGRAM_ACCOUNT_ID=17841422786562119\n"
                    "GOOGLE_SPREADSHEET_ID=1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789\n"
                    f"GOOGLE_SERVICE_ACCOUNT_FILE={envf}\n"
                    "META_APP_ID=1\nMETA_APP_SECRET=s\nTOKEN_ENCRYPTION_KEY=k\nAPP_ENV=development\n")
    for k in ("META_ACCESS_TOKEN", "INSTAGRAM_ACCOUNT_ID", "GOOGLE_SPREADSHEET_ID",
              "GOOGLE_SERVICE_ACCOUNT_FILE"):
        monkeypatch.delenv(k, raising=False)
    cfg = load_config(envf)
    assert cfg.ig_account_id == "17841422786562119"
    with pytest.raises(SystemExit):
        cli_main(["not-a-command"])  # existing argparse interface unchanged


# ------------------------------------------------------------------ check-config reports everything
WEB_VARS = ("APP_ENV", "DEV_LOGIN_ENABLED", "SESSION_SECRET", "DATABASE_URL", "TOKEN_ENCRYPTION_KEY",
            "META_APP_ID", "META_APP_SECRET", "META_LOGIN_CONFIG_ID", "META_REDIRECT_URI")


def _clear_web_env(monkeypatch):
    for k in WEB_VARS:
        monkeypatch.delenv(k, raising=False)


def test_check_config_reports_all_problems_without_values(monkeypatch, tmp_path, capsys):
    from insta_web.__main__ import check_config
    _clear_web_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEV_LOGIN_ENABLED", "1")
    monkeypatch.setenv("META_APP_SECRET", "SUPER-SECRET-VALUE")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "bad-key-value!!")
    assert check_config(tmp_path / "none.env") == 1
    out = capsys.readouterr().out
    for expected in ("DEV_LOGIN_ENABLED=1 is only allowed", "SESSION_SECRET is required",
                     "META_APP_ID is not set", "TOKEN_ENCRYPTION_KEY is not valid base64",
                     "Google sign-in is required outside development; missing: GOOGLE_OIDC_CLIENT_ID",
                     "GOOGLE_REDIRECT_URI must be set explicitly outside development",
                     "6 configuration problem(s)"):
        assert expected in out
    assert "META_APP_SECRET is not set" not in out  # it is set
    assert "SUPER-SECRET-VALUE" not in out and "bad-key-value" not in out


def test_check_config_ok(monkeypatch, tmp_path, capsys):
    from insta_web.__main__ import check_config
    _clear_web_env(monkeypatch)
    for k, v in {"APP_ENV": "development", "DEV_LOGIN_ENABLED": "1", "META_APP_ID": "1",
                 "META_APP_SECRET": "s", "TOKEN_ENCRYPTION_KEY": generate_key()}.items():
        monkeypatch.setenv(k, v)
    assert check_config(tmp_path / "none.env") == 0
    assert "OK: no configuration problems found." in capsys.readouterr().out


def test_load_settings_still_refuses_to_start_and_lists_all_blockers(monkeypatch, tmp_path):
    _clear_web_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEV_LOGIN_ENABLED", "1")
    with pytest.raises(SettingsError) as e:
        load_settings(tmp_path / "none.env")
    assert "DEV_LOGIN_ENABLED" in str(e.value) and "SESSION_SECRET" in str(e.value)


# ------------------------------------------------------------------ 127.0.0.1 -> localhost redirect
from insta_web.app import local_host_redirect

RU = "http://localhost:8000/auth/meta/callback"


@pytest.mark.parametrize("host,path,query,expected", [
    ("127.0.0.1:8000", "/auth/meta/callback", "code=a&state=b",
     "http://localhost:8000/auth/meta/callback?code=a&state=b"),
    ("127.0.0.1:8000", "/", "", "http://localhost:8000/"),
    ("127.0.0.1:8000", "//evil.example/x", "", "http://localhost:8000/evil.example/x"),
    ("localhost:8000", "/", "", None),                 # already canonical
    ("127.0.0.1:9000", "/", "", None),                 # different port
    ("127.0.0.1", "/", "", None),                      # no port
    ("evil.example", "/", "", None),
    ("127.0.0.1:8000.evil.example", "/", "", None),
    ("evil.example:8000", "/", "", None),
])
def test_local_host_redirect(host, path, query, expected):
    assert local_host_redirect(host, path, query, RU) == expected


def test_local_host_redirect_disabled_for_non_localhost_redirect_uri():
    assert local_host_redirect("127.0.0.1:8000", "/", "", "https://app.example.com/auth/meta/callback") is None
    assert local_host_redirect("127.0.0.1:8000", "/", "", "http://localhost/auth/meta/callback") is None


def test_app_redirects_127_to_localhost_preserving_path_and_query(env):
    c = TestClient(env["app"], base_url="http://127.0.0.1:8000")
    r = c.get("/auth/meta/callback?code=a&state=b", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "http://localhost:8000/auth/meta/callback?code=a&state=b"
    # Non-GET requests are not redirected; localhost requests are served normally.
    assert c.post("/logout", follow_redirects=False).status_code != 307
    local = TestClient(env["app"], base_url="http://localhost:8000")
    assert local.get("/login").status_code == 200
