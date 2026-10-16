"""Invite-only sign-in: only people an admin added (Users page or `add-user`) can sign in with
Google. Any Google account works unless GOOGLE_WORKSPACE_DOMAIN is set; nobody is ever created
at sign-in. Google is faked; no network."""
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from insta_web import models as m
from insta_web.__main__ import add_user, main
from insta_web.app import create_app
from insta_web.settings import Settings, load_settings
from test_phase23 import DOMAIN, csrf_of, dev_login, good_claims, google_flow, invite, world  # noqa: F401


def no_domain_app(w):
    """Same world, but GOOGLE_WORKSPACE_DOMAIN left empty (any Google account may be added)."""
    settings = Settings(**{**w["settings"].__dict__, "google_workspace_domain": ""})
    return create_app(settings, session_factory=w["sf"], google_oauth=w["google"]), settings


def emails(w):
    with w["sf"]() as db:
        return {u.email for u in db.scalars(select(m.User))}


def test_person_nobody_added_is_refused_and_nothing_is_created(world):
    before = emails(world)
    c = TestClient(world["app"])
    r, _ = google_flow(world, c, good_claims)                      # alice@agency.example, never added
    assert r.status_code == 401 and "has not been added" in r.text and "not_invited" in r.text
    assert c.get("/", follow_redirects=False).headers["location"] == "/login"
    assert emails(world) == before
    with world["sf"]() as db:
        a = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "auth.google_login"))
        assert a.outcome == "failed" and a.details["reason"] == "not_invited"


def test_without_domain_any_added_google_account_can_sign_in(world):
    app, _ = no_domain_app(world)
    c = TestClient(app)
    start = parse_qs(urlsplit(c.get("/auth/google/start", follow_redirects=False).headers["location"]).query)
    assert "hd" not in start                                       # no company-only hint
    gmail = lambda n: good_claims(n, email="freelancer@gmail.com", hd=None, sub="sub-free")
    world["app"] = app
    r, _ = google_flow(world, c, gmail)
    assert r.status_code == 401 and "not_invited" in r.text        # personal Gmail, not added yet
    invite(world, "freelancer@gmail.com")
    r, _ = google_flow(world, TestClient(app), gmail)
    assert r.status_code == 303                                    # added by an admin: signs in
    r, _ = google_flow(world, TestClient(app), lambda n: good_claims(n, email_verified=False))
    assert r.status_code == 401 and "email_not_verified" in r.text  # Google must have verified it


def test_domain_rule_still_applies_when_set(world):
    invite(world, "eve@evil.example")                              # added, but outside the domain
    r, _ = google_flow(world, TestClient(world["app"]), lambda n: good_claims(n, email="eve@evil.example",
                                                                               hd="evil.example"))
    assert r.status_code == 401 and "wrong_domain" in r.text


def test_admin_adds_person_on_users_page_then_they_sign_in(world):
    app, _ = no_domain_app(world)
    admin = TestClient(app)
    csrf = dev_login(admin, "admin@x.com", "ADMIN")
    r = admin.post("/users", data={"csrf_token": csrf, "email": "Worker@Gmail.com", "role": "CREATOR"})
    assert "Added worker@gmail.com as CREATOR" in r.text
    world["app"] = app
    r, _ = google_flow(world, TestClient(app), lambda n: good_claims(n, email="worker@gmail.com", hd=None))
    assert r.status_code == 303
    with world["sf"]() as db:
        u = db.scalar(select(m.User).where(m.User.email == "worker@gmail.com"))
        assert u.role == "CREATOR" and db.scalar(select(m.UserIdentity).where(m.UserIdentity.user_id == u.id))


def test_add_user_cli_bootstraps_the_first_admin(world, capsys):
    settings = Settings(**{**world["settings"].__dict__, "google_workspace_domain": ""})
    assert add_user(settings, "Owner@Example.com", "ADMIN") == 0
    assert add_user(settings, "owner@example.com", "ADMIN") == 1          # already exists
    assert add_user(settings, "not-an-email", "ADMIN") == 2
    with world["sf"]() as db:
        u = db.scalar(select(m.User).where(m.User.email == "owner@example.com"))
        assert u.role == "ADMIN" and u.is_active
        assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "user.create",
                                                  m.AuditLog.entity_id == u.id)).actor_label == "cli"
    assert add_user(world["settings"], "x@other.example", "ADMIN") == 2    # domain rule when set
    assert "could never log in" in capsys.readouterr().err


def test_production_starts_without_workspace_domain(monkeypatch, tmp_path):
    for k in ("GOOGLE_WORKSPACE_DOMAIN", "DEV_LOGIN_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SESSION_SECRET", "x" * 40)
    monkeypatch.setenv("GOOGLE_OIDC_CLIENT_ID", "gid")
    monkeypatch.setenv("GOOGLE_OIDC_CLIENT_SECRET", "gsecret")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "https://reporting.example.com/auth/google/callback")
    s = load_settings(tmp_path / "none.env")
    assert s.google_configured and s.google_workspace_domain == "" and not s.dev_login_enabled
    monkeypatch.delenv("GOOGLE_OIDC_CLIENT_SECRET")
    with pytest.raises(Exception, match="GOOGLE_OIDC_CLIENT_SECRET"):
        load_settings(tmp_path / "none.env")                        # still fails closed without a client


def test_add_user_command_is_wired(monkeypatch, tmp_path):
    url = f"sqlite:///{(tmp_path / 'c.db').as_posix()}"
    from insta_web import settings as st
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)          # never read the real .env
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.delenv("DEV_LOGIN_ENABLED", raising=False)
    assert main(["migrate"]) == 0
    assert main(["add-user", "--email", "boss@example.com", "--role", "ADMIN"]) == 0
    assert main(["set-role", "--email", "boss@example.com", "--role", "STUDIO_MANAGER"]) == 0
