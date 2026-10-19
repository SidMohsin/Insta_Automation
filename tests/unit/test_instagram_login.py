"""Instagram API with Instagram Login (no Facebook Page), alongside the existing Facebook Login
path. Meta is faked: these tests prove our handling of the documented request/response shapes,
not that Meta's live endpoints behave as documented (that needs the manual OAuth test)."""
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from insta_sync.errors import MetaApiError
from insta_web import meta_connector as mc
from insta_web import models as m
from insta_web import services as svc
from insta_web import worker as wk
from insta_web.__main__ import migrate
from insta_web.app import create_app
from insta_web.db import make_engine, make_session_factory
from insta_web.security import TokenCipher, generate_key
from insta_web.settings import Settings

FB_TOKEN = "EAAFAKEfacebooktoken0123456789abcdefghij"
IG_TOKEN = "IGAAFAKElonglivedtoken0123456789abcdefgh"
IG_ID = "17841400000000077"          # professional account ID (/me user_id): media + insights
SCOPED_ID = "26000000000000123"      # app-scoped ID (/me id, token exchange user_id, Meta callbacks)


# ------------------------------------------------------------------ fakes
class FakeResp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class FakeHttp:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def request(self, method, url, timeout=None, **kw):
        self.calls.append((method, url, kw))
        return self.responses.pop(0)


class FakeIgOAuth:
    def __init__(self, user_id=SCOPED_ID, permissions=("instagram_business_basic", "instagram_business_manage_insights"),
                 error=None):
        self.user_id, self.permissions, self.error, self.codes, self.refreshed = user_id, permissions, error, [], []

    def exchange_code(self, code):
        self.codes.append(code)
        if self.error:
            raise self.error
        return mc.InstagramTokenResult(IG_TOKEN, datetime.now(timezone.utc) + timedelta(days=60),
                                       self.user_id, tuple(self.permissions))

    def refresh(self, token):
        self.refreshed.append(token)
        if self.error:
            raise self.error
        return mc.InstagramTokenResult(IG_TOKEN + "R", datetime.now(timezone.utc) + timedelta(days=60))


def make_graph(kind, calls, me=None):
    class G:
        def __init__(self, token):
            calls.append((kind, token))

        def me(self):
            return me or {"id": SCOPED_ID, "user_id": IG_ID, "username": "pinecap", "account_type": "BUSINESS"}

        def get_account(self, ig):
            return {"id": ig, "username": "pinecap", "followers_count": 5, "media_count": 1}

        def iter_media(self, ig, limit):
            return iter([{"id": "M1", "media_product_type": "REELS", "media_type": "VIDEO",
                          "permalink": "https://www.instagram.com/reel/PINE1/", "timestamp": "2026-10-14T10:00:00+0000"}])

        def get_media_insights(self, item):
            return [{"name": "views", "values": [{"value": 12}]}, {"name": "reach", "values": [{"value": 9}]}], []
    return G


@pytest.fixture
def world(tmp_path):
    url = f"sqlite:///{(tmp_path / 'ig.db').as_posix()}"
    migrate(url)
    sf = make_session_factory(make_engine(url))
    key = generate_key()
    cipher = TokenCipher(key)
    with sf() as db:
        admin = m.User(email="admin@x.com", role="ADMIN")
        c1, c2 = m.Client(name="Pinecap Test"), m.Client(name="Other")
        db.add_all([admin, c1, c2])
        db.flush()
        b1, b2 = m.Brand(client_id=c1.id, name="Pinecap"), m.Brand(client_id=c2.id, name="O")
        db.add_all([b1, b2])
        db.flush()
        fb = m.MetaConnection(owner_user_id=admin.id, fb_user_id="fb-1", fb_user_name="FB", provider="facebook",
                              token_ciphertext=cipher.encrypt(FB_TOKEN), granted_permissions=["x"],
                              missing_permissions=[], status=m.ACTIVE)
        db.add(fb)
        db.flush()
        old = m.InstagramAccount(ig_user_id="ig-old", ig_username="legacy", page_id="p", connection_id=fb.id,
                                 client_id=c1.id, brand_id=b1.id, enabled=True, status=m.ACTIVE)
        db.add(old)
        db.commit()
        ids = {"c1": c1.id, "c2": c2.id, "b1": b1.id, "b2": b2.id, "fb": fb.id, "old": old.id}
    settings = Settings(app_env="development", dev_login_enabled=True, database_url=url, session_secret="s" * 40,
                        token_encryption_key=key, meta_app_id="1", meta_app_secret="msecret",
                        instagram_app_id="igapp", instagram_app_secret="igsecret")
    calls, ig_oauth = [], FakeIgOAuth()
    app = create_app(settings, session_factory=sf, graph_factory=make_graph("facebook", calls),
                     instagram_graph_factory=make_graph("instagram", calls), instagram_oauth=ig_oauth)
    return {"sf": sf, "ids": ids, "app": app, "settings": settings, "calls": calls, "oauth": ig_oauth,
            "cipher": cipher, "url": url}


def csrf_of(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def login(c, email, role):
    c.post("/dev/login", data={"email": email, "role": role, "csrf_token": csrf_of(c.get("/dev/login").text)})
    return csrf_of(c.get("/").text)


def member(w, email, key):
    with w["sf"]() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == email))
        db.add(m.ClientMembership(user_id=uid, client_id=w["ids"][key]))
        db.commit()


def connect(w, c):
    start = c.get("/connect/instagram", follow_redirects=False)
    assert start.status_code == 303
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    return c.get(f"/auth/instagram/callback?state={state}&code=IGCODE", follow_redirects=False), state


# ------------------------------------------------------------------ URL, token exchange, refresh
def test_login_url_is_instagram_business_login_with_insights_scope():
    s = Settings(instagram_app_id="igapp", instagram_app_secret="igsecret",
                 instagram_redirect_uri="https://app.example/auth/instagram/callback")
    u = urlsplit(mc.build_instagram_login_url(s, "STATE"))
    q = parse_qs(u.query)
    assert (u.scheme, u.netloc, u.path) == ("https", "www.instagram.com", "/oauth/authorize")
    assert q["client_id"] == ["igapp"] and q["response_type"] == ["code"] and q["state"] == ["STATE"]
    assert q["scope"] == ["instagram_business_basic,instagram_business_manage_insights"]
    assert q["redirect_uri"] == ["https://app.example/auth/instagram/callback"] and "igsecret" not in u.query


@pytest.mark.parametrize("short", [
    {"access_token": "SHORT", "user_id": 777, "permissions": "instagram_business_basic,instagram_business_manage_insights"},
    {"data": [{"access_token": "SHORT", "user_id": "777",
               "permissions": ["instagram_business_basic", "instagram_business_manage_insights"]}]},
])
def test_code_exchange_then_long_lived_token(short):
    http = FakeHttp(FakeResp(200, short), FakeResp(200, {"access_token": "LONG", "token_type": "bearer",
                                                         "expires_in": 5183944}))
    s = Settings(instagram_app_id="igapp", instagram_app_secret="igsecret")
    tok = mc.InstagramOAuth(s, session=http).exchange_code("CODE")
    assert tok.access_token == "LONG" and tok.user_id == "777"
    assert tok.permissions == ("instagram_business_basic", "instagram_business_manage_insights")
    assert 59 <= (tok.expires_at - datetime.now(timezone.utc)).days <= 60
    (m1, u1, kw1), (m2, u2, kw2) = http.calls
    assert (m1, u1) == ("POST", "https://api.instagram.com/oauth/access_token")
    assert kw1["data"]["grant_type"] == "authorization_code" and kw1["data"]["code"] == "CODE"
    assert (m2, u2) == ("GET", "https://graph.instagram.com/access_token")
    assert kw2["params"]["grant_type"] == "ig_exchange_token" and kw2["params"]["access_token"] == "SHORT"
    assert "LONG" not in repr(tok) and "[REDACTED]" in repr(tok)


def test_token_errors_never_echo_secrets():
    http = FakeHttp(FakeResp(400, {"error_type": "OAuthException", "code": 400,
                                   "error_message": "Error validating verification code"}))
    s = Settings(instagram_app_id="igapp", instagram_app_secret="igsecret")
    with pytest.raises(MetaApiError) as e:
        mc.InstagramOAuth(s, session=http).exchange_code("CODE")
    assert "verification code" in str(e.value) and "igsecret" not in str(e.value)
    http = FakeHttp(FakeResp(400, {"error": {"message": "Invalid OAuth access token", "code": 190}}))
    with pytest.raises(MetaApiError) as e:
        mc.InstagramOAuth(s, session=http).refresh("TOK")
    assert e.value.kind == "invalid_token" and "TOK" not in str(e.value)


def test_refresh_uses_ig_refresh_token():
    http = FakeHttp(FakeResp(200, {"access_token": "NEW", "expires_in": 5183944}))
    tok = mc.InstagramOAuth(Settings(), session=http).refresh("OLD")
    assert tok.access_token == "NEW"
    assert http.calls[0][1] == "https://graph.instagram.com/refresh_access_token"
    assert http.calls[0][2]["params"] == {"grant_type": "ig_refresh_token", "access_token": "OLD"}


def test_instagram_client_uses_graph_instagram_host_and_header_token():
    c = mc.InstagramGraphClient("TOK", "v23.0")
    assert c.base == "https://graph.instagram.com/v23.0"
    assert mc.GraphClient("TOK", "v23.0").base == "https://graph.facebook.com/v23.0"


def test_graph_factories_route_by_provider():
    f = mc.GraphFactories(lambda t: ("fb", t), lambda t: ("ig", t))
    assert f("T") == ("fb", "T") and f.for_provider("facebook")("T") == ("fb", "T")
    assert f.for_provider("instagram")("T") == ("ig", "T")
    assert mc.graph_for(lambda t: ("plain", t), "instagram", "T") == ("plain", "T")  # single factory: unchanged


# ------------------------------------------------------------------ web flow
def test_connect_page_offers_both_paths(world):
    c = TestClient(world["app"])
    login(c, "admin@x.com", "ADMIN")
    page = c.get("/connect").text
    assert 'href="/connect/instagram"' in page and 'href="/connect/meta"' in page and "No Facebook Page needed" in page
    assert 'href="/connect"' in c.get("/").text


def test_instagram_login_connects_without_facebook_page(world):
    c = TestClient(world["app"])
    csrf = login(c, "admin@x.com", "ADMIN")
    r, _ = connect(world, c)
    assert r.status_code == 303 and re.match(r"/connections/\d+$", r.headers["location"])
    with world["sf"]() as db:
        conn = db.scalar(select(m.MetaConnection).where(m.MetaConnection.provider == "instagram"))
        assert conn.fb_user_id == SCOPED_ID and conn.fb_user_name == "@pinecap" and conn.status == m.ACTIVE
        assert world["cipher"].decrypt(conn.token_ciphertext) == IG_TOKEN
        assert IG_TOKEN.encode() not in open(world["url"].removeprefix("sqlite:///"), "rb").read()
        d = db.scalar(select(m.DiscoveredAccount).where(m.DiscoveredAccount.connection_id == conn.id))
        assert (d.ig_user_id, d.ig_username, d.page_id) == (IG_ID, "pinecap", "")
        cid, did = conn.id, d.id
    page = c.get(f"/connections/{cid}").text
    assert "Instagram Login connection" in page and "Connected via" in page and "@pinecap" in page
    r = c.post(f"/connections/{cid}/select", data={"csrf_token": csrf, f"select_{did}": "on",
                                                   f"brand_{did}": world["ids"]["b1"]})
    assert r.status_code == 200
    with world["sf"]() as db:
        acc = db.scalar(select(m.InstagramAccount).where(m.InstagramAccount.ig_user_id == IG_ID))
        assert acc.connection_id == cid and acc.client_id == world["ids"]["c1"]
        aid = acc.id
    # test fetch and ingestion run through the Instagram Login client; the old account still uses Facebook
    world["calls"].clear()
    assert c.post(f"/accounts/{aid}/test", data={"csrf_token": csrf}).status_code == 200
    assert c.post(f"/accounts/{aid}/ingest", data={"csrf_token": csrf}).status_code == 200
    assert {k for k, _ in world["calls"]} == {"instagram"} and {t for _, t in world["calls"]} == {IG_TOKEN}
    world["calls"].clear()
    c.post(f"/accounts/{world['ids']['old']}/test", data={"csrf_token": csrf})
    assert world["calls"] == [("facebook", FB_TOKEN)]
    with world["sf"]() as db:
        media = db.scalar(select(m.Media).where(m.Media.account_id == aid))
        assert media.shortcode == "PINE1" and media.media_product_type == "REELS"


def test_reconnect_reuses_connection_and_account(world):
    c = TestClient(world["app"])
    csrf = login(c, "admin@x.com", "ADMIN")
    connect(world, c)
    with world["sf"]() as db:
        conn = db.scalar(select(m.MetaConnection).where(m.MetaConnection.provider == "instagram"))
        d = db.scalar(select(m.DiscoveredAccount).where(m.DiscoveredAccount.connection_id == conn.id))
        cid, did = conn.id, d.id
    c.post(f"/connections/{cid}/select", data={"csrf_token": csrf, f"select_{did}": "on", f"brand_{did}": world["ids"]["b1"]})
    with world["sf"]() as db:
        conn = db.get(m.MetaConnection, cid)
        conn.status = m.NEEDS_REAUTH
        acc = db.scalar(select(m.InstagramAccount).where(m.InstagramAccount.ig_user_id == IG_ID))
        acc.status = m.NEEDS_REAUTH
        db.commit()
    assert 'href="/connect/instagram">Reconnect Instagram' in c.get("/").text
    connect(world, c)
    with world["sf"]() as db:
        assert db.scalar(select(m.MetaConnection).where(m.MetaConnection.provider == "instagram")).id == cid
        assert len(list(db.scalars(select(m.MetaConnection).where(m.MetaConnection.provider == "instagram")))) == 1
        accs = list(db.scalars(select(m.InstagramAccount).where(m.InstagramAccount.ig_user_id == IG_ID)))
        assert len(accs) == 1 and accs[0].status == m.ACTIVE
        assert db.get(m.MetaConnection, world["ids"]["fb"]).provider == "facebook"   # untouched


def test_denied_and_failed_logins_store_nothing(world):
    c = TestClient(world["app"])
    login(c, "admin@x.com", "ADMIN")
    start = c.get("/connect/instagram", follow_redirects=False)
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    r = c.get(f"/auth/instagram/callback?state={state}&error=access_denied&error_reason=user_denied"
              "&error_description=The+user+denied+your+request.")
    assert r.status_code == 400 and "was not approved" in r.text
    # state is single-use and bound to the user
    assert "state used" in c.get(f"/auth/instagram/callback?state={state}&code=X").text
    world["oauth"].error = MetaApiError("Instagram token request failed: Error validating verification code",
                                        kind="api")
    r, _ = connect(world, c)
    assert r.status_code == 502 and "verification code" in r.text
    with world["sf"]() as db:
        assert db.scalar(select(m.MetaConnection).where(m.MetaConnection.provider == "instagram")) is None


def test_personal_account_and_missing_insights_permission(world):
    c = TestClient(world["app"])
    login(c, "admin@x.com", "ADMIN")
    app2 = create_app(world["settings"], session_factory=world["sf"], graph_factory=make_graph("facebook", []),
                      instagram_graph_factory=make_graph("instagram", [], me={"id": SCOPED_ID, "user_id": IG_ID, "username": "me",
                                                                              "account_type": "PERSONAL"}),
                      instagram_oauth=FakeIgOAuth())
    c2 = TestClient(app2)
    login(c2, "admin@x.com", "ADMIN")
    r, _ = connect(world, c2)
    assert r.status_code == 400 and "personal Instagram account" in r.text and "Professional account" in r.text
    world["oauth"].permissions = ("instagram_business_basic",)
    r, _ = connect(world, c)
    page = c.get(r.headers["location"]).text
    assert "Missing required permissions" in page and "instagram_business_manage_insights" in page
    assert 'href="/connect/instagram">Reconnect Instagram' in page


def test_not_configured_shows_setup_message(world):
    s = Settings(app_env="development", dev_login_enabled=True, database_url=world["url"], session_secret="s" * 40,
                 token_encryption_key=world["settings"].token_encryption_key, meta_app_id="1", meta_app_secret="x")
    c = TestClient(create_app(s, session_factory=world["sf"]))
    login(c, "admin@x.com", "ADMIN")
    r = c.get("/connect/instagram")
    assert r.status_code == 503 and "INSTAGRAM_APP_ID" in r.text and "INSTAGRAM_APP_SECRET" in r.text
    assert "Not set up on this server yet" in c.get("/connect").text


# ------------------------------------------------------------------ RBAC
def test_rbac_for_instagram_connections(world):
    owner = TestClient(world["app"])
    login(owner, "admin@x.com", "ADMIN")
    connect(world, owner)
    with world["sf"]() as db:
        conn = db.scalar(select(m.MetaConnection).where(m.MetaConnection.provider == "instagram"))
        d = db.scalar(select(m.DiscoveredAccount).where(m.DiscoveredAccount.connection_id == conn.id))
        cid, did = conn.id, d.id
    cr = TestClient(world["app"])
    csrf = login(cr, "cr@x.com", "CREATOR")
    assert cr.get(f"/connections/{cid}").status_code == 404           # someone else's connection
    r = cr.post(f"/connections/{cid}/select", data={"csrf_token": csrf, f"select_{did}": "on",
                                                    f"brand_{did}": world["ids"]["b2"]})
    assert r.status_code == 404
    # a creator with no client cannot start a connection from the chooser
    assert 'href="/connect/instagram"' not in cr.get("/connect").text
    # their own Instagram login can only be filed under a client they belong to
    member(world, "cr@x.com", "c1")
    _, _ = connect(world, cr)
    with world["sf"]() as db:
        mine = db.scalar(select(m.MetaConnection).where(m.MetaConnection.provider == "instagram",
                                                        m.MetaConnection.id != cid))
        d2 = db.scalar(select(m.DiscoveredAccount).where(m.DiscoveredAccount.connection_id == mine.id))
    r = cr.post(f"/connections/{mine.id}/select", data={"csrf_token": csrf, f"select_{d2.id}": "on",
                                                        f"brand_{d2.id}": world["ids"]["b2"]})
    assert r.status_code == 404


# ------------------------------------------------------------------ token refresh (worker)
def _ig_conn(world, days_left, status=m.ACTIVE, ig_id=IG_ID):
    with world["sf"]() as db:
        conn = m.MetaConnection(owner_user_id=1, fb_user_id=ig_id, fb_user_name="@pinecap", provider="instagram",
                                token_ciphertext=world["cipher"].encrypt(IG_TOKEN), granted_permissions=[],
                                missing_permissions=[], status=status,
                                token_expires_at=datetime.now(timezone.utc) + timedelta(days=days_left))
        db.add(conn)
        db.flush()
        db.add(m.InstagramAccount(ig_user_id=ig_id, ig_username="pinecap", page_id="", connection_id=conn.id,
                                  client_id=world["ids"]["c1"], brand_id=world["ids"]["b1"], enabled=True,
                                  status=m.ACTIVE))
        db.commit()
        return conn.id


def test_refresh_only_due_instagram_tokens(world):
    cid = _ig_conn(world, 20)
    oauth = FakeIgOAuth()
    with world["sf"]() as db:
        out = svc.refresh_instagram_tokens(db, world["cipher"], oauth)
        conn = db.get(m.MetaConnection, cid)
        assert out["refreshed"] == 1 and oauth.refreshed == [IG_TOKEN]
        assert world["cipher"].decrypt(conn.token_ciphertext) == IG_TOKEN + "R"
        assert db.get(m.MetaConnection, world["ids"]["fb"]).token_ciphertext != conn.token_ciphertext
        # fresh token: nothing to do; Facebook connections are never refreshed
        assert svc.refresh_instagram_tokens(db, world["cipher"], oauth)["refreshed"] == 0
        assert oauth.refreshed == [IG_TOKEN]


def test_revoked_or_expired_token_requires_reconnect(world):
    cid = _ig_conn(world, 10)
    oauth = FakeIgOAuth(error=MetaApiError("Invalid OAuth access token", code=190, kind="invalid_token"))
    with world["sf"]() as db:
        assert svc.refresh_instagram_tokens(db, world["cipher"], oauth)["needs_reauth"] == 1
        assert db.get(m.MetaConnection, cid).status == m.NEEDS_REAUTH
        acc = db.scalar(select(m.InstagramAccount).where(m.InstagramAccount.connection_id == cid))
        assert acc.status == m.NEEDS_REAUTH and "Reconnect Instagram" in acc.last_error
    cid2 = _ig_conn(world, -1, ig_id="17841400000000099")
    with world["sf"]() as db:
        assert svc.refresh_instagram_tokens(db, world["cipher"], FakeIgOAuth())["needs_reauth"] == 1
        assert db.get(m.MetaConnection, cid2).status == m.NEEDS_REAUTH


def test_transient_refresh_failure_keeps_connection(world):
    cid = _ig_conn(world, 10)
    oauth = FakeIgOAuth(error=MetaApiError("rate limited", code=4, kind="rate_limit"))
    with world["sf"]() as db:
        assert svc.refresh_instagram_tokens(db, world["cipher"], oauth)["failed"] == 1
        assert db.get(m.MetaConnection, cid).status == m.ACTIVE


def test_worker_cycle_refreshes_then_ingests_with_instagram_client(world):
    _ig_conn(world, 15)
    calls, oauth = [], FakeIgOAuth()
    factories = mc.GraphFactories(make_graph("facebook", calls), make_graph("instagram", calls))
    cycle = wk.run_cycle(world["sf"], world["settings"], factories, instagram_oauth=oauth)
    assert cycle.status == "completed" and oauth.refreshed == [IG_TOKEN]
    assert ("instagram", IG_TOKEN + "R") in calls and ("facebook", FB_TOKEN) in calls


# ------------------------------------------------------------------ live finding (19 Oct): two different IDs
def test_documented_id_shapes_connect_and_unrelated_token_id_is_refused(world):
    """Meta returns the app-scoped ID in the token exchange (= /me id) and the professional
    account ID as /me user_id. Media is read with user_id; the connection is keyed by id."""
    c = TestClient(world["app"])
    login(c, "admin@x.com", "ADMIN")
    r, _ = connect(world, c)
    assert r.status_code == 303
    with world["sf"]() as db:
        conn = db.scalar(select(m.MetaConnection).where(m.MetaConnection.provider == "instagram"))
        d = db.scalar(select(m.DiscoveredAccount).where(m.DiscoveredAccount.connection_id == conn.id))
        assert (conn.fb_user_id, d.ig_user_id) == (SCOPED_ID, IG_ID)
    world["oauth"].user_id = "99999999999999999"                      # matches neither ID
    r, _ = connect(world, c)
    assert r.status_code == 400 and "inconsistent account IDs" in r.text
    world["oauth"].user_id = IG_ID                                     # older shape: still accepted
    assert connect(world, c)[0].status_code == 303


def test_instagram_deauthorize_signed_with_instagram_secret_finds_the_connection(world):
    import base64, hashlib, hmac, json as _json, time as _time
    c = TestClient(world["app"])
    login(c, "admin@x.com", "ADMIN")
    connect(world, c)

    def signed(secret, payload):
        p = base64.urlsafe_b64encode(_json.dumps(payload).encode()).decode().rstrip("=")
        sig = hmac.new(secret.encode(), p.encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(sig).decode().rstrip("=") + "." + p
    body = {"algorithm": "HMAC-SHA256", "user_id": SCOPED_ID, "issued_at": int(_time.time())}
    assert c.post("/meta/deauthorize", data={"signed_request": signed("wrong-secret", body)}).status_code == 400
    assert c.post("/meta/deauthorize", data={"signed_request": signed("igsecret", body)}).status_code == 200
    with world["sf"]() as db:
        conn = db.scalar(select(m.MetaConnection).where(m.MetaConnection.provider == "instagram"))
        acc_status = [d.status for d in db.scalars(select(m.InstagramAccount).where(
            m.InstagramAccount.connection_id == conn.id))]
        assert conn.status == m.NEEDS_REAUTH and conn.token_ciphertext == b""     # token removed
        assert all(st == m.NEEDS_REAUTH for st in acc_status)
