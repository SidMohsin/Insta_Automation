"""Role boundaries for user management, team assignment and the per-user pages.
Every forbidden action is attempted directly (no UI) and must leave the database unchanged."""
from fastapi.testclient import TestClient
from sqlalchemy import select

from insta_web import models as m
from test_phase23 import DOMAIN, csrf_of, dev_login, good_claims, google_flow, member, world  # noqa: F401


def uid(w, email):
    with w["sf"]() as db:
        return db.scalar(select(m.User.id).where(m.User.email == email))


def user(w, email):
    with w["sf"]() as db:
        return db.scalar(select(m.User).where(m.User.email == email))


def memberships(w, email):
    with w["sf"]() as db:
        return set(db.scalars(select(m.ClientMembership.client_id).where(m.ClientMembership.user_id == uid(w, email))))


def signed_in(w, email, role):
    c = TestClient(w["app"])
    return c, dev_login(c, email, role)


# ------------------------------------------------------------------ admin-only user management
def test_creator_and_manager_cannot_use_user_management(world):
    target, _ = signed_in(world, "t@x.com", "CREATOR")
    tid = uid(world, "t@x.com")
    for role in ("CREATOR", "STUDIO_MANAGER"):
        c, csrf = signed_in(world, f"{role.lower()}@x.com", role)
        assert c.get("/users").status_code == 404
        assert c.post("/users", data={"csrf_token": csrf, "email": "new@x.com", "role": "ADMIN"}).status_code == 404
        assert c.post(f"/users/{tid}/role", data={"csrf_token": csrf, "role": "ADMIN"}).status_code == 404
        assert c.post(f"/users/{tid}/deactivate", data={"csrf_token": csrf}).status_code == 404
        me = uid(world, f"{role.lower()}@x.com")
        assert c.post(f"/users/{me}/role", data={"csrf_token": csrf, "role": "ADMIN"}).status_code == 404
        assert 'href="/users"' not in c.get("/").text
    assert user(world, "new@x.com") is None
    assert user(world, "t@x.com").role == "CREATOR" and user(world, "t@x.com").is_active
    assert user(world, "creator@x.com").role == "CREATOR" and user(world, "studio_manager@x.com").role == "STUDIO_MANAGER"


def test_user_management_requires_csrf(world):
    c, _ = signed_in(world, "admin@x.com", "ADMIN")
    assert c.post("/users", data={"email": "new@x.com", "role": "CREATOR"}).status_code == 403
    assert user(world, "new@x.com") is None


def test_admin_preprovisions_user_and_first_google_sign_in_links_it(world):
    admin, csrf = signed_in(world, "admin@x.com", "ADMIN")
    assert 'href="/users"' in admin.get("/").text
    r = admin.post("/users", data={"csrf_token": csrf, "email": f" Sam@{DOMAIN} ", "role": "STUDIO_MANAGER"})
    assert r.status_code == 200 and f"Added sam@{DOMAIN} as STUDIO_MANAGER" in r.text
    assert "no Google sign-in yet" in admin.get("/users").text
    # wrong domain and duplicates are refused
    admin.post("/users", data={"csrf_token": csrf, "email": "eve@evil.example", "role": "ADMIN"})
    assert user(world, "eve@evil.example") is None
    assert "already exists" in admin.post("/users", data={"csrf_token": csrf, "email": f"sam@{DOMAIN}",
                                                          "role": "CREATOR"}).text
    assert user(world, f"sam@{DOMAIN}").role == "STUDIO_MANAGER"

    sam = TestClient(world["app"])
    r, _ = google_flow(world, sam, lambda n: good_claims(n, email=f"sam@{DOMAIN}"))
    assert r.status_code == 303
    with world["sf"]() as db:
        u = db.scalar(select(m.User).where(m.User.email == f"sam@{DOMAIN}"))
        assert u.role == "STUDIO_MANAGER"  # role set by the admin survives the first sign-in
        assert db.scalar(select(m.UserIdentity).where(m.UserIdentity.user_id == u.id)).subject == "google-sub-sam"
        assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "user.create")).actor_user_id == world["ids"]["admin"]
    page = sam.get("/").text
    assert "have access to any clients yet" in page  # no memberships yet: clear landing page
    acct = sam.get("/account").text
    assert f"sam@{DOMAIN}" in acct and "STUDIO_MANAGER" in acct and "Google" in acct


def test_admin_changes_roles_but_not_their_own(world):
    admin, csrf = signed_in(world, "admin@x.com", "ADMIN")
    signed_in(world, "c@x.com", "CREATOR")
    admin.post(f"/users/{uid(world, 'c@x.com')}/role", data={"csrf_token": csrf, "role": "STUDIO_MANAGER"})
    assert user(world, "c@x.com").role == "STUDIO_MANAGER"
    admin.post(f"/users/{uid(world, 'c@x.com')}/role", data={"csrf_token": csrf, "role": "OWNER"})
    assert user(world, "c@x.com").role == "STUDIO_MANAGER"  # unknown roles refused
    r = admin.post(f"/users/{world['ids']['admin']}/role", data={"csrf_token": csrf, "role": "CREATOR"})
    assert "cannot change your own role" in r.text and user(world, "admin@x.com").role == "ADMIN"
    r = admin.post(f"/users/{world['ids']['admin']}/deactivate", data={"csrf_token": csrf})
    assert "cannot deactivate your own account" in r.text and user(world, "admin@x.com").is_active


def test_deactivation_ends_sessions_and_blocks_google_sign_in(world):
    admin, csrf = signed_in(world, "admin@x.com", "ADMIN")
    admin.post("/users", data={"csrf_token": csrf, "email": f"alice@{DOMAIN}", "role": "CREATOR"})  # admin adds her
    alice = TestClient(world["app"])
    google_flow(world, alice, good_claims)
    assert alice.get("/").status_code == 200
    aid = uid(world, f"alice@{DOMAIN}")
    admin.post(f"/users/{aid}/deactivate", data={"csrf_token": csrf})
    assert alice.get("/", follow_redirects=False).headers["location"] == "/login"   # existing session dead
    assert alice.get("/reports/posts.csv", follow_redirects=False).status_code == 303
    again = TestClient(world["app"])
    r, _ = google_flow(world, again, good_claims)
    assert r.status_code == 401 and "user_disabled" in r.text
    # a deactivated user cannot be given client access
    r = admin.post(f"/clients/{world['ids']['c1']}/members", data={"csrf_token": csrf, "user_id": aid})
    assert "Reactivate the user first" in r.text and memberships(world, f"alice@{DOMAIN}") == set()
    admin.post(f"/users/{aid}/activate", data={"csrf_token": csrf})
    r, _ = google_flow(world, TestClient(world["app"]), good_claims)
    assert r.status_code == 303


# ------------------------------------------------------------------ team assignment
def test_studio_manager_assigns_creators_only_on_their_own_clients(world):
    mgr, csrf = signed_in(world, "mgr@x.com", "STUDIO_MANAGER")
    member(world, "mgr@x.com", "c1")
    signed_in(world, "cr@x.com", "CREATOR")
    signed_in(world, "mgr2@x.com", "STUDIO_MANAGER")
    c1, c2 = world["ids"]["c1"], world["ids"]["c2"]
    page = mgr.get("/clients").text
    assert "cr@x.com" in page and "mgr2@x.com" not in page and "Client Two" not in page

    assert mgr.post(f"/clients/{c1}/members", data={"csrf_token": csrf, "user_id": uid(world, "cr@x.com")}).status_code == 200
    assert memberships(world, "cr@x.com") == {c1}
    # other client, other managers, admins and themselves are all refused
    assert mgr.post(f"/clients/{c2}/members", data={"csrf_token": csrf, "user_id": uid(world, "cr@x.com")}).status_code == 404
    assert mgr.post(f"/clients/{c1}/members", data={"csrf_token": csrf, "user_id": uid(world, "mgr2@x.com")}).status_code == 404
    assert mgr.post(f"/clients/{c1}/members", data={"csrf_token": csrf, "user_id": world["ids"]["admin"]}).status_code == 404
    assert mgr.post(f"/clients/{c1}/members/{uid(world, 'mgr@x.com')}/remove", data={"csrf_token": csrf}).status_code == 404
    assert memberships(world, "cr@x.com") == {c1} and memberships(world, "mgr2@x.com") == set()
    assert memberships(world, "mgr@x.com") == {c1}


def test_creator_cannot_change_team_or_client_settings(world):
    cr, csrf = signed_in(world, "cr@x.com", "CREATOR")
    member(world, "cr@x.com", "c1")
    signed_in(world, "other@x.com", "CREATOR")
    c1 = world["ids"]["c1"]
    assert cr.post(f"/clients/{c1}/members", data={"csrf_token": csrf, "user_id": uid(world, "other@x.com")}).status_code == 404
    assert cr.post(f"/clients/{c1}/members/{uid(world, 'cr@x.com')}/remove", data={"csrf_token": csrf}).status_code == 404
    assert cr.post(f"/clients/{c1}/brands", data={"csrf_token": csrf, "name": "Sneaky"}).status_code == 404
    assert cr.post(f"/clients/{c1}/timezone", data={"csrf_token": csrf, "timezone": "UTC"}).status_code == 404
    assert cr.post("/clients", data={"csrf_token": csrf, "name": "New"}).status_code == 404
    assert cr.post(f"/accounts/{world['ids']['a1']}/disable", data={"csrf_token": csrf}).status_code == 404
    assert memberships(world, "other@x.com") == set() and memberships(world, "cr@x.com") == {c1}
    page = cr.get("/clients").text
    assert "Give access" not in page and "Add brand" not in page and "/remove" not in page


def test_removing_access_hides_client_data_and_clears_assignments(world):
    admin, csrf = signed_in(world, "admin@x.com", "ADMIN")
    cr, _ = signed_in(world, "cr@x.com", "CREATOR")
    member(world, "cr@x.com", "c1")
    with world["sf"]() as db:
        db.get(m.InstagramAccount, world["ids"]["a1"]).assigned_user_id = uid(world, "cr@x.com")
        db.commit()
    a1, a2 = world["ids"]["a1"], world["ids"]["a2"]
    page = cr.get("/").text
    assert "@one" in page and "@two" not in page
    assert cr.get(f"/accounts/{a1}/media").status_code == 200 and cr.get(f"/accounts/{a2}/media").status_code == 404
    assert "@one" in cr.get("/account").text

    admin.post(f"/clients/{world['ids']['c1']}/members/{uid(world, 'cr@x.com')}/remove", data={"csrf_token": csrf})
    assert memberships(world, "cr@x.com") == set()
    assert cr.get(f"/accounts/{a1}/media").status_code == 404 and "@one" not in cr.get("/").text
    with world["sf"]() as db:
        assert db.get(m.InstagramAccount, a1).assigned_user_id is None
        assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "membership.remove")).details == {
            "accounts_unassigned": 1}


def test_every_role_has_an_account_page_and_sign_out(world):
    for role in ("ADMIN", "STUDIO_MANAGER", "CREATOR"):
        c, csrf = signed_in(world, f"{role.lower()}@x.com", role)
        page = c.get("/account").text
        assert f"{role.lower()}@x.com" in page and role in page and 'action="/logout"' in page
        assert c.post("/logout", data={"csrf_token": csrf}, follow_redirects=False).headers["location"] == "/login"
        assert c.get("/account", follow_redirects=False).headers["location"] == "/login"


def test_assigned_creator_day_one_workflow(world):
    """Creator assigned to Client One: sees only that client, can run the allowed account
    operations, gets explanatory messages for everything else."""
    cr, csrf = signed_in(world, "cr@x.com", "CREATOR")
    member(world, "cr@x.com", "c1")
    a1, a2 = world["ids"]["a1"], world["ids"]["a2"]
    home = cr.get("/").text
    assert "@one" in home and "@two" not in home and "Connect Instagram" in home
    assert "Client One" in cr.get("/clients").text and "Client Two" not in cr.get("/clients").text
    assert "Client Two" not in cr.get("/reports").text
    # allowed operations on the assigned client's account
    assert cr.post(f"/accounts/{a1}/test", data={"csrf_token": csrf}).status_code == 200
    assert cr.post(f"/accounts/{a1}/ingest", data={"csrf_token": csrf}).status_code == 200
    # the other client's account is invisible, with a helpful message
    for r in (cr.get(f"/accounts/{a2}/media"), cr.post(f"/accounts/{a2}/ingest", data={"csrf_token": csrf})):
        assert r.status_code == 404 and "ask an admin or your studio manager" in r.text
        assert 'href="/account"' in r.text and "Sign in</a>" not in r.text  # signed-in layout, not the login one
    sheets = cr.get("/sources").text
    # workers set up their own client's sheets (connect form shown for their clients only)
    assert "Check access" in sheets and "Client One" in sheets and "Client Two" not in sheets
