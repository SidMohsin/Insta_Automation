"""Email + password sign-in: admin-issued temporary password (shown once), forced change,
generic errors, lockout, expiry, deactivation, and no secret ever stored or logged."""
import re
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from insta_web import models as m
from insta_web import passwords as pw
from insta_web.db import utcnow
from test_phase23 import DOMAIN, csrf_of, dev_login, world  # noqa: F401


def admin_client(w):
    c = TestClient(w["app"])
    return c, dev_login(c, "admin@x.com", "ADMIN")


def add_with_password(w, email=f"worker@{DOMAIN}", role="CREATOR"):
    c, csrf = admin_client(w)
    r = c.post("/users", data={"csrf_token": csrf, "email": email, "role": role, "with_password": "1"})
    assert r.status_code == 200 and "Temporary password for" in r.text
    assert r.headers.get("cache-control") == "no-store"
    temp = re.search(r'id="temp-pw"[^>]*>([^<]+)<', r.text).group(1)
    return temp, c, csrf, r


def password_login(w, email, password):
    c = TestClient(w["app"])
    csrf = csrf_of(c.get("/login").text)
    return c, c.post("/login/password", data={"csrf_token": csrf, "email": email, "password": password},
                     follow_redirects=False)


def test_hashing_and_rules():
    h = pw.hash_password("a long enough phrase")
    assert h.startswith("scrypt$") and "a long enough phrase" not in h
    assert pw.verify_password("a long enough phrase", h) and not pw.verify_password("wrong", h)
    assert not pw.verify_password("x", "garbage") and not pw.verify_password("x", None)
    assert pw.hash_password("same") != pw.hash_password("same")                 # random salt
    assert pw.password_problems("short") and pw.password_problems("password123")
    assert pw.password_problems("worker-is-me-1", "worker@gmail.com")             # contains email name
    assert pw.password_problems("reels fill up by tuesday", "worker@gmail.com") == []
    assert re.fullmatch(r"[A-Za-z0-9]{4}-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}", pw.temporary_password())


def test_temporary_password_forces_a_change_then_works(world):
    temp, _, _, page = add_with_password(world)
    with world["sf"]() as db:
        u = db.scalar(select(m.User).where(m.User.email == f"worker@{DOMAIN}"))
        assert u.must_change_password and u.password_hash and temp not in u.password_hash
        logs = " ".join(str(a.details) for a in db.scalars(select(m.AuditLog)))
        assert temp not in logs                                                  # never audited
    c, r = password_login(world, f"Worker@{DOMAIN.upper()}", temp)
    assert r.headers["location"] == "/account/password"
    assert temp not in str(c.cookies.get("ir_session"))
    for path in ("/", "/sources", "/reports"):                                   # everything else is closed
        assert c.get(path, follow_redirects=False).headers["location"] == "/account/password"
    csrf = csrf_of(c.get("/account/password").text)
    r = c.post("/account/password", data={"csrf_token": csrf, "current": temp, "new": "short", "confirm": "short"})
    assert r.status_code == 400 and "at least 10" in r.text
    r = c.post("/account/password", data={"csrf_token": csrf, "current": temp, "new": "reels fill up by tuesday",
                                          "confirm": "reels fill up by tuesday"}, follow_redirects=False)
    assert r.status_code == 303 and c.get("/", follow_redirects=False).status_code == 200
    _, r = password_login(world, f"worker@{DOMAIN}", temp)                       # temporary one is gone
    assert r.headers["location"] == "/login"
    c2, r = password_login(world, f"worker@{DOMAIN}", "reels fill up by tuesday")
    assert r.headers["location"] == "/" and c2.get("/", follow_redirects=False).status_code == 200


def test_generic_errors_lockout_and_expiry(world):
    temp, admin, csrf, _ = add_with_password(world)
    _, r = password_login(world, f"nobody@{DOMAIN}", "whatever-123")
    assert r.headers["location"] == "/login"
    for _ in range(pw.LOCK_AFTER):
        password_login(world, f"worker@{DOMAIN}", "wrong-password-1")
    _, r = password_login(world, f"worker@{DOMAIN}", temp)                       # right password, but locked
    assert r.headers["location"] == "/login"
    with world["sf"]() as db:
        u = db.scalar(select(m.User).where(m.User.email == f"worker@{DOMAIN}"))
        assert u.locked_until is not None
        u.locked_until = None                                                    # lock over
        u.password_expires_at = utcnow() - timedelta(minutes=1)                  # temporary password expired
        db.commit()
    _, r = password_login(world, f"worker@{DOMAIN}", temp)
    assert r.headers["location"] == "/login"
    with world["sf"]() as db:
        reasons = [a.details.get("reason") for a in db.scalars(select(m.AuditLog).where(
            m.AuditLog.action == "auth.password_login", m.AuditLog.outcome == "failed"))]
        assert {"unknown_or_unavailable", "wrong_password", "locked_now", "locked", "temporary_expired"} <= set(reasons)


def test_deactivated_or_removed_password_cannot_sign_in(world):
    temp, admin, csrf, _ = add_with_password(world)
    with world["sf"]() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == f"worker@{DOMAIN}"))
    admin.post(f"/users/{uid}/deactivate", data={"csrf_token": csrf})
    _, r = password_login(world, f"worker@{DOMAIN}", temp)
    assert r.headers["location"] == "/login"
    admin.post(f"/users/{uid}/activate", data={"csrf_token": csrf})
    admin.post(f"/users/{uid}/remove-password", data={"csrf_token": csrf})
    _, r = password_login(world, f"worker@{DOMAIN}", temp)
    assert r.headers["location"] == "/login"


def test_only_admins_issue_temporary_passwords(world):
    temp, admin, csrf, _ = add_with_password(world, f"mgr@{DOMAIN}", "STUDIO_MANAGER")
    with world["sf"]() as db:
        admin_id = db.scalar(select(m.User.id).where(m.User.email == "admin@x.com"))
    c, r = password_login(world, f"mgr@{DOMAIN}", temp)
    csrf2 = csrf_of(c.get("/account/password").text)
    c.post("/account/password", data={"csrf_token": csrf2, "current": temp, "new": "a manager phrase here",
                                      "confirm": "a manager phrase here"})
    csrf2 = csrf_of(c.get("/").text)
    assert c.post(f"/users/{admin_id}/temp-password", data={"csrf_token": csrf2}).status_code == 404
    assert admin.post(f"/users/{admin_id}/temp-password", data={"csrf_token": csrf}).status_code == 404  # not yourself


def test_google_sign_in_is_never_forced_to_change_password(world):
    """must_change applies only to sessions that signed in with the temporary password."""
    add_with_password(world, f"admin2@{DOMAIN}", "ADMIN")
    c = TestClient(world["app"])
    dev_login(c, f"admin2@{DOMAIN}", "ADMIN")                       # another sign-in method (dev = like Google)
    assert c.get("/", follow_redirects=False).status_code == 200


def test_signed_in_user_without_password_can_set_one(world):
    """A Google-only user (here the dev login) sets a password from the account page; it then
    works for email sign-in. No current password is asked because there is none."""
    c = TestClient(world["app"])
    dev_login(c, "admin@x.com", "ADMIN")
    page = c.get("/account").text
    assert "Set a password" in page and "ask an admin" not in page
    csrf = csrf_of(c.get("/account/password").text)
    c.post("/account/password", data={"csrf_token": csrf, "new": "reels fill up by friday", "confirm": "reels fill up by friday"})
    _, r = password_login(world, "admin@x.com", "reels fill up by friday")
    assert r.headers["location"] == "/"
