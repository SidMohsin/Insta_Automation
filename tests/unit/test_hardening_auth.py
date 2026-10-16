"""HARDENING TESTS (Google identity binding, PKCE, clock skew, production redirect rules,
Meta callback freshness/replay/idempotency/retention). Google and Meta are faked; no
network. Live Google sign-in and live Meta callbacks are NOT verified here."""
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from insta_web import google_oidc as go
from insta_web import models as m
from insta_web.__main__ import unlink_identity
from insta_web.settings import SettingsError, load_settings
from test_phase23 import DOMAIN, TOKEN, good_claims, google_flow, invite, signed, world  # noqa: F401


def users(w):
    with w["sf"]() as db:
        return {u.email: (u.id, u.role) for u in db.scalars(select(m.User))}


def identities(w):
    with w["sf"]() as db:
        return [(i.user_id, i.subject) for i in db.scalars(select(m.UserIdentity))]


def login_as(w, email, sub):
    c = TestClient(w["app"])
    r, _ = google_flow(w, c, lambda n: good_claims(n, email=email, sub=sub))
    return r, c


# ------------------------------------------------------------------ Scope 3: identity binding
def test_first_login_of_added_person_binds_sub(world):
    invite(world, f"alice@{DOMAIN}")
    r, _ = login_as(world, f"alice@{DOMAIN}", "sub-alice")
    assert r.status_code == 303
    uid, role = users(world)[f"alice@{DOMAIN}"]
    assert role == "CREATOR" and identities(world) == [(uid, "sub-alice")]


def test_existing_user_is_linked_once_and_keeps_role(world):
    with world["sf"]() as db:
        db.add(m.User(email=f"carol@{DOMAIN}", role="ADMIN"))
        db.commit()
    r, _ = login_as(world, f"carol@{DOMAIN}", "sub-carol")
    assert r.status_code == 303
    uid, role = users(world)[f"carol@{DOMAIN}"]
    assert role == "ADMIN" and identities(world) == [(uid, "sub-carol")]  # no promotion, no demotion


def test_reassigned_email_cannot_inherit_existing_account(world):
    invite(world, f"alice@{DOMAIN}")
    login_as(world, f"alice@{DOMAIN}", "sub-alice-original")
    with world["sf"]() as db:
        u = db.scalar(select(m.User).where(m.User.email == f"alice@{DOMAIN}"))
        u.role = "ADMIN"
        db.commit()
    r, c = login_as(world, f"alice@{DOMAIN}", "sub-new-person")   # same mailbox, different Google account
    assert r.status_code == 401 and "identity_conflict" in r.text
    assert c.get("/", follow_redirects=False).headers["location"] == "/login"
    assert len(identities(world)) == 1 and users(world)[f"alice@{DOMAIN}"][1] == "ADMIN"


def test_identity_followed_by_sub_when_email_changes(world):
    invite(world, f"alice@{DOMAIN}")
    login_as(world, f"alice@{DOMAIN}", "sub-alice")
    uid = users(world)[f"alice@{DOMAIN}"][0]
    r, _ = login_as(world, f"alice.smith@{DOMAIN}", "sub-alice")
    assert r.status_code == 303
    assert users(world).get(f"alice.smith@{DOMAIN}", (None,))[0] == uid
    assert f"alice@{DOMAIN}" not in users(world)


def test_email_change_colliding_with_another_user_is_refused(world):
    invite(world, f"alice@{DOMAIN}", f"bob@{DOMAIN}")
    login_as(world, f"alice@{DOMAIN}", "sub-alice")
    login_as(world, f"bob@{DOMAIN}", "sub-bob")
    r, _ = login_as(world, f"bob@{DOMAIN}", "sub-alice")   # alice's identity now claims bob's email
    assert r.status_code == 401 and "email_conflict" in r.text
    assert f"alice@{DOMAIN}" in users(world) and f"bob@{DOMAIN}" in users(world)


def test_duplicate_subject_rejected_by_database(world):
    invite(world, f"alice@{DOMAIN}")
    login_as(world, f"alice@{DOMAIN}", "sub-alice")
    with world["sf"]() as db:
        other = m.User(email=f"zed@{DOMAIN}", role="CREATOR")
        db.add(other)
        db.flush()
        db.add(m.UserIdentity(user_id=other.id, provider="google", subject="sub-alice", email_at_link="x"))
        with pytest.raises(IntegrityError):
            db.commit()


def test_inactive_linked_user_rejected(world):
    invite(world, f"alice@{DOMAIN}")
    login_as(world, f"alice@{DOMAIN}", "sub-alice")
    with world["sf"]() as db:
        db.scalar(select(m.User).where(m.User.email == f"alice@{DOMAIN}")).is_active = False
        db.commit()
    r, _ = login_as(world, f"alice@{DOMAIN}", "sub-alice")
    assert r.status_code == 401 and "user_disabled" in r.text


def test_missing_sub_rejected():
    with pytest.raises(go.OidcError) as e:
        go.validate_claims({**good_claims("n"), "sub": ""}, client_id="gid", domain=DOMAIN, nonce="n")
    assert e.value.reason == "missing_subject"


def test_unlink_identity_cli_keeps_role(world):
    invite(world, f"alice@{DOMAIN}")
    login_as(world, f"alice@{DOMAIN}", "sub-alice")
    with world["sf"]() as db:
        db.scalar(select(m.User).where(m.User.email == f"alice@{DOMAIN}")).role = "STUDIO_MANAGER"
        db.commit()
    assert unlink_identity(world["settings"], f"alice@{DOMAIN}") == 0
    assert identities(world) == [] and users(world)[f"alice@{DOMAIN}"][1] == "STUDIO_MANAGER"
    with world["sf"]() as db:
        assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "user.unlink_identity")) is not None


# ------------------------------------------------------------------ Scope 5: PKCE, skew, production config
def test_pkce_challenge_sent_and_verifier_used(world):
    invite(world, f"alice@{DOMAIN}")
    c = TestClient(world["app"])
    r, qs = google_flow(world, c, good_claims)
    assert r.status_code == 303
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["code_challenge"][0] == go.pkce_challenge(world["google"].verifiers[-1])
    assert 43 <= len(world["google"].verifiers[-1]) <= 128
    assert world["google"].verifiers[-1] not in r.headers.get("location", "")


def test_id_token_verification_uses_clock_skew(monkeypatch):
    seen = {}

    def fake_verify(token, request, audience, clock_skew_in_seconds=0):
        seen.update(audience=audience, skew=clock_skew_in_seconds)
        return {"ok": True}
    import google.oauth2.id_token as idt
    monkeypatch.setattr(idt, "verify_oauth2_token", fake_verify)
    from insta_web.settings import Settings
    go.GoogleOAuth(Settings(google_client_id="gid")).verify("raw")
    assert seen == {"audience": "gid", "skew": go.CLOCK_SKEW_SECONDS} and go.CLOCK_SKEW_SECONDS == 60


@pytest.mark.parametrize("redirect,expected", [
    (None, "GOOGLE_REDIRECT_URI must be set explicitly"),
    ("http://reports.example.com/auth/google/callback", "GOOGLE_REDIRECT_URI must use https://"),
    ("https://reports.example.com/auth/google/callback", None),
])
def test_production_requires_explicit_https_google_redirect(monkeypatch, tmp_path, redirect, expected):
    for k, v in {"APP_ENV": "production", "SESSION_SECRET": "x" * 40, "GOOGLE_OIDC_CLIENT_ID": "gid",
                 "GOOGLE_OIDC_CLIENT_SECRET": "s", "GOOGLE_WORKSPACE_DOMAIN": DOMAIN}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DEV_LOGIN_ENABLED", raising=False)
    monkeypatch.delenv("GOOGLE_REDIRECT_URI", raising=False)
    if redirect:
        monkeypatch.setenv("GOOGLE_REDIRECT_URI", redirect)
    if expected:
        with pytest.raises(SettingsError, match=expected):
            load_settings(tmp_path / "none.env")
    else:
        assert load_settings(tmp_path / "none.env").google_redirect_uri == redirect


# ------------------------------------------------------------------ Scope 4: Meta callbacks
def fresh(user="fb-app-scoped-1", issued=None, **extra):
    return {"algorithm": "HMAC-SHA256", "user_id": user,
            "issued_at": int(time.time()) if issued is None else issued, **extra}


def count(w, model):
    with w["sf"]() as db:
        return db.scalar(select(func.count()).select_from(model))


@pytest.mark.parametrize("payload,status", [
    (fresh(issued=int(time.time()) - 2 * 86400), 400),   # stale
    (fresh(issued=int(time.time()) + 3600), 400),        # from the future
    ({"algorithm": "HMAC-SHA256", "user_id": "fb-app-scoped-1"}, 400),  # deletion requires issued_at
    (fresh(issued="yesterday"), 400),                    # malformed issued_at
])
def test_data_deletion_rejects_stale_future_missing_and_malformed(world, payload, status):
    c = TestClient(world["app"])
    assert c.post("/meta/data-deletion", data={"signed_request": signed(payload)}).status_code == status
    with world["sf"]() as db:
        conn = db.get(m.MetaConnection, world["ids"]["conn"])
        assert conn.status == m.ACTIVE and conn.token_ciphertext != b""
    assert count(world, m.MetaDeletionRequest) == 0


def test_data_deletion_is_idempotent_and_anonymizes_user_id(world):
    c = TestClient(world["app"])
    sr = signed(fresh())
    first = c.post("/meta/data-deletion", data={"signed_request": sr}).json()
    replay = c.post("/meta/data-deletion", data={"signed_request": sr}).json()
    later = c.post("/meta/data-deletion", data={"signed_request": signed(fresh(issued=int(time.time()) + 1))}).json()
    assert first == replay and later["confirmation_code"] == first["confirmation_code"]
    assert count(world, m.MetaDeletionRequest) == 1 and count(world, m.MetaCallbackReceipt) == 2
    with world["sf"]() as db:
        conn = db.get(m.MetaConnection, world["ids"]["conn"])
        assert conn.fb_user_id.startswith("deleted:") and "fb-app-scoped-1" not in conn.fb_user_id
        assert conn.token_ciphertext == b"" and conn.fb_user_name == ""
        assert db.scalar(select(func.count()).select_from(m.InstagramAccount)) == 2  # client data kept
    raw = world["db_path"].read_bytes()
    assert b"fb-app-scoped-1" not in raw and sr.encode() not in raw and TOKEN.encode() not in raw


def test_deauthorize_removes_token_and_replay_is_noop(world):
    c = TestClient(world["app"])
    sr = signed(fresh())
    assert c.post("/meta/deauthorize", data={"signed_request": sr}).status_code == 200
    with world["sf"]() as db:
        conn = db.get(m.MetaConnection, world["ids"]["conn"])
        assert conn.token_ciphertext == b"" and conn.status == m.NEEDS_REAUTH
        assert conn.fb_user_id == "fb-app-scoped-1"  # kept so the same person can reconnect
        conn.status = m.ACTIVE  # pretend a reconnect happened
        db.commit()
    assert c.post("/meta/deauthorize", data={"signed_request": sr}).status_code == 200  # replay
    with world["sf"]() as db:
        assert db.get(m.MetaConnection, world["ids"]["conn"]).status == m.ACTIVE  # replay changed nothing
        assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "meta.deauthorize",
                                                  m.AuditLog.outcome == "replay")) is not None


def test_deauthorize_freshness_checked_only_when_issued_at_present(world):
    c = TestClient(world["app"])
    stale = signed(fresh(issued=int(time.time()) - 2 * 86400))
    assert c.post("/meta/deauthorize", data={"signed_request": stale}).status_code == 400
    no_ts = signed({"algorithm": "HMAC-SHA256", "user_id": "fb-app-scoped-1"})  # format unresolved
    assert c.post("/meta/deauthorize", data={"signed_request": no_ts}).status_code == 200


def test_invalid_signature_and_malformed_requests_change_nothing(world):
    c = TestClient(world["app"])
    for bad in (signed(fresh(), "wrong-secret"), "no-dot", "a.b", ""):
        assert c.post("/meta/data-deletion", data={"signed_request": bad}).status_code == 400
        assert c.post("/meta/deauthorize", data={"signed_request": bad}).status_code == 400
    with world["sf"]() as db:
        assert db.get(m.MetaConnection, world["ids"]["conn"]).status == m.ACTIVE
    assert count(world, m.MetaCallbackReceipt) == 0


def test_status_page_and_response_format_preserved(world):
    c = TestClient(world["app"])
    body = c.post("/meta/data-deletion", data={"signed_request": signed(fresh())}).json()
    assert set(body) == {"url", "confirmation_code"}
    path = urlsplit(body["url"]).path
    assert c.get(path).status_code == 200 and parse_qs(urlsplit(body["url"]).query) == {}
