"""PHASE 9 TESTS - reports, summaries, CSV, client timezone and the health panel.
Fixed fixtures with hand-computed expectations; no network."""
import csv
import io
import re
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from insta_web import health as hl
from insta_web import models as m
from insta_web import reports as rp
from insta_web.__main__ import migrate
from insta_web.app import create_app
from insta_web.db import make_engine, make_session_factory
from insta_web.settings import Settings

UTC = timezone.utc
NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)


def run(db, acc, at):
    r = m.SyncRun(account_id=acc.id, trigger="scheduled_daily", status=m.RUN_SUCCESS, started_at=at, max_media=1,
                  pagination_complete=True, limit_reached=False, media_discovered=1, media_created=0,
                  media_updated=1, media_processed=1, media_failed=0, snapshots_ok=0, snapshots_missing=0,
                  snapshots_unsupported=0, snapshots_error=0)
    db.add(r)
    db.flush()
    return r


def snap(db, acc, media, at, values, statuses=None, milestone=None):
    r = run(db, acc, at)
    for k, v in values.items():
        st = (statuses or {}).get(k, m.SNAP_OK)
        s = m.MetricSnapshot(run_id=r.id, account_id=acc.id, subject_type="media", media_id=media.id, metric=k,
                             value=v if st == m.SNAP_OK else None, status=st, window_kind="lifetime",
                             captured_at=at, age_hours=(at - media.published_at).total_seconds() / 3600)
        db.add(s)
        db.flush()
        if milestone is not None:
            db.add(m.Milestone(media_id=media.id, milestone=m.MILESTONE_7D, metric=k, snapshot_id=s.id, run_id=r.id,
                               captured_at=at, age_hours=s.age_hours, is_late=milestone == "late"))
    db.flush()


@pytest.fixture
def world(tmp_path):
    url = f"sqlite:///{(tmp_path / 'r.db').as_posix()}"
    migrate(url)
    sf = make_session_factory(make_engine(url))
    with sf() as db:
        admin = m.User(email="admin@x.com", role="ADMIN")
        anita = m.User(email="anita@x.com", role="CREATOR")
        ca = m.Client(name="Dabur", timezone="Asia/Kolkata")
        cb = m.Client(name="LA Co", timezone="America/Los_Angeles")
        db.add_all([admin, anita, ca, cb])
        db.flush()
        db.add(m.ClientMembership(user_id=anita.id, client_id=ca.id))
        ba, ba2, bb = m.Brand(client_id=ca.id, name="Amla"), m.Brand(client_id=ca.id, name="Vatika, \"Pro\""), \
            m.Brand(client_id=cb.id, name="=HYPERLINK(\"x\")")
        db.add_all([ba, ba2, bb])
        db.flush()
        conn = m.MetaConnection(owner_user_id=admin.id, fb_user_id="f", fb_user_name="F", token_ciphertext=b"x",
                                granted_permissions=[], missing_permissions=[], status=m.ACTIVE)
        db.add(conn)
        db.flush()
        a1 = m.InstagramAccount(ig_user_id="1", ig_username="amla", page_id="p", connection_id=conn.id,
                                client_id=ca.id, brand_id=ba.id, assigned_user_id=anita.id, enabled=True, status=m.ACTIVE)
        a2 = m.InstagramAccount(ig_user_id="2", ig_username="vatika", page_id="p", connection_id=conn.id,
                                client_id=ca.id, brand_id=ba2.id, enabled=True, status=m.ACTIVE)
        b1 = m.InstagramAccount(ig_user_id="3", ig_username="la_acc", page_id="p", connection_id=conn.id,
                                client_id=cb.id, brand_id=bb.id, enabled=True, status=m.ACTIVE)
        db.add_all([a1, a2, b1])
        db.flush()

        def media(acc, sc, pub, ptype="REELS", seen_h=2):
            x = m.Media(account_id=acc.id, ig_media_id=sc, shortcode=sc, media_product_type=ptype, published_at=pub,
                        first_seen_at=pub + timedelta(hours=seen_h), last_seen_at=NOW,
                        permalink=f"https://www.instagram.com/reel/{sc}/")
            db.add(x)
            db.flush()
            return x
        # October (IST) posts on account amla
        p1 = media(a1, "P1", datetime(2026, 10, 2, 6, tzinfo=UTC))
        snap(db, a1, p1, p1.published_at + timedelta(hours=168.5),
             {"views": 100, "reach": 50, "total_interactions": 10}, milestone="on_time")
        snap(db, a1, p1, NOW, {"views": 5000, "reach": 900, "total_interactions": 70})          # newer lifetime
        p2 = media(a1, "P2", datetime(2026, 10, 3, 6, tzinfo=UTC))
        snap(db, a1, p2, p2.published_at + timedelta(hours=170), {"views": 300, "reach": 0, "total_interactions": 20},
             statuses={"reach": m.SNAP_MISSING}, milestone="on_time")
        p3 = media(a1, "P3", datetime(2026, 10, 4, 6, tzinfo=UTC))
        snap(db, a1, p3, p3.published_at + timedelta(hours=200), {"views": 999, "reach": 99, "total_interactions": 9},
             milestone="late")
        p4 = media(a1, "P4", datetime(2026, 10, 5, 6, tzinfo=UTC), seen_h=300)
        snap(db, a1, p4, NOW, {"views": 40, "reach": 30, "total_interactions": 3})
        # boundary posts (IST): 18:00Z Sep 30 = 23:30 IST Sep 30; 19:00Z Sep 30 = 00:30 IST Oct 1
        media(a2, "SEP30", datetime(2026, 9, 30, 18, tzinfo=UTC), ptype="FEED")
        media(a2, "OCT01", datetime(2026, 9, 30, 19, tzinfo=UTC), ptype="FEED")
        # week boundary (IST): Sun 11 Oct 23:59 IST = 18:29Z; Mon 12 Oct 00:01 IST = 18:31Z
        media(a2, "SUNLATE", datetime(2026, 10, 11, 18, 29, tzinfo=UTC), ptype="FEED")
        media(a2, "MONEARLY", datetime(2026, 10, 11, 18, 31, tzinfo=UTC), ptype="FEED")
        # LA client: 01 Nov 07:30Z = 00:30 PDT 1 Nov (Nov); 31 Oct 06:30Z = 23:30 PDT 30 Oct
        media(b1, "LANOV", datetime(2026, 11, 1, 7, 30, tzinfo=UTC))
        media(b1, "LAOCT", datetime(2026, 10, 31, 6, 30, tzinfo=UTC))
        db.commit()
        ids = {"admin": admin.id, "anita": anita.id, "ca": ca.id, "cb": cb.id, "a1": a1.id, "a2": a2.id, "b1": b1.id,
               "ba": ba.id, "conn": conn.id}
    settings = Settings(app_env="development", dev_login_enabled=True, database_url=url, session_secret="s" * 40)
    return {"sf": sf, "ids": ids, "app": create_app(settings, session_factory=sf), "url": url}


def rows(w, user="admin", **f):
    with w["sf"]() as db:
        return rp.post_rows(db, db.get(m.User, w["ids"][user]), rp.Filters(**f), now=NOW)


def by_sc(rs):
    return {r.shortcode: r for r in rs}


# ------------------------------------------------------------------ rows and 7-day semantics
def test_post_rows_seven_day_status_and_lifetime_as_of(world):
    r = by_sc(rows(world, account_id=world["ids"]["a1"]))
    assert r["P1"].seven_day_status == "on_time" and r["P1"].seven_day["views"] == 100     # not 5000
    assert r["P1"].lifetime["views"] == 5000 and r["P1"].lifetime_as_of == NOW
    assert r["P2"].seven_day["reach"] is None                                              # missing, not 0
    assert r["P3"].seven_day_status == "late" and "late" in r["P3"].seven_day_reason
    assert r["P4"].seven_day_status == "none" and "first seen 300 h" in r["P4"].seven_day_reason
    assert r["P4"].lifetime["views"] == 40


def test_monthly_summary_math_on_fixed_fixture(world):
    s = [x for x in rp.summaries(rows(world, account_id=world["ids"]["a1"]), "month")]
    assert len(s) == 1 and s[0]["period_start"] == date(2026, 10, 1)
    s = s[0]
    assert (s["posts"], s["posts_with_on_time_7d"], s["posts_with_late_7d_only"], s["posts_without_7d"]) == (4, 2, 1, 1)
    assert (s["7d_views_total"], s["7d_views_avg"]) == (400, 200)          # P1 100 + P2 300; late P3 excluded
    assert (s["7d_reach_total"], s["7d_reach_avg"], s["7d_reach_posts_missing"]) == (50, 50, 1)
    assert (s["7d_total_interactions_total"], s["7d_total_interactions_avg"]) == (30, 15)
    assert s["lifetime_views_total_as_of_latest"] == 5000 + 300 + 999 + 40  # separate, labelled, never mixed


def test_lifetime_never_becomes_a_gain(world):
    s = rp.summaries(rows(world, account_id=world["ids"]["a1"]), "week")
    assert all(x["7d_views_total"] in (None, 100, 300, 400) for x in s)    # 7-day totals only from captures
    assert not any("gain" in k or "delta" in k for x in s for k in x)


# ------------------------------------------------------------------ timezone periods
def test_month_and_week_boundaries_in_client_timezone(world):
    r = by_sc(rows(world))
    assert rp.period_start(r["SEP30"].published_local, "month") == date(2026, 9, 1)
    assert rp.period_start(r["OCT01"].published_local, "month") == date(2026, 10, 1)
    assert rp.period_start(r["SUNLATE"].published_local, "week") == date(2026, 10, 5)
    assert rp.period_start(r["MONEARLY"].published_local, "week") == date(2026, 10, 12)
    assert r["LANOV"].timezone == "America/Los_Angeles"
    assert rp.period_start(r["LANOV"].published_local, "month") == date(2026, 11, 1)
    assert rp.period_start(r["LAOCT"].published_local, "month") == date(2026, 10, 1)
    with pytest.raises(rp.ReportError):
        rp.period_start(r["LAOCT"].published_local, "quarter")


def test_date_filter_uses_client_local_date(world):
    got = {x.shortcode for x in rows(world, client_id=world["ids"]["ca"], date_from=date(2026, 10, 1),
                                     date_to=date(2026, 10, 1))}
    assert got == {"OCT01"}                                                  # 19:00Z Sep 30 = 1 Oct in IST


@pytest.mark.parametrize("name,ok", [("Asia/Kolkata", True), ("America/Los_Angeles", True), ("UTC", True),
                                     ("IST", False), ("EST", False), ("Not/AZone", False), ("", False),
                                     ("../etc/passwd", False)])
def test_timezone_validation(name, ok):
    assert rp.valid_timezone(name) is ok


# ------------------------------------------------------------------ filters and access
def test_all_filters(world):
    ids = world["ids"]
    assert {x.shortcode for x in rows(world, brand_id=ids["ba"])} == {"P1", "P2", "P3", "P4"}
    assert {x.shortcode for x in rows(world, account_id=ids["b1"])} == {"LANOV", "LAOCT"}
    assert {x.shortcode for x in rows(world, assignee_id=ids["anita"])} == {"P1", "P2", "P3", "P4"}
    assert {x.shortcode for x in rows(world, content_type="FEED")} == {"SEP30", "OCT01", "SUNLATE", "MONEARLY"}
    assert len(rows(world)) == 10


def test_members_only_see_their_clients(world):
    got = rows(world, user="anita")
    assert {x.client for x in got} == {"Dabur"} and len(got) == 8
    from insta_web.services import AccessDenied
    with pytest.raises(AccessDenied):
        rows(world, user="anita", client_id=world["ids"]["cb"])


# ------------------------------------------------------------------ CSV
def test_posts_csv_columns_escaping_and_injection(world):
    text = rp.posts_csv(rows(world))
    parsed = list(csv.reader(io.StringIO(text)))
    assert parsed[0] == rp.POST_COLUMNS and len(parsed) == 11
    brands = {r[1] for r in parsed[1:]}
    assert 'Vatika, "Pro"' in brands                                  # comma + quotes round-trip
    assert "'=HYPERLINK(\"x\")" in brands                             # formula injection neutralised
    p1 = next(r for r in parsed if r[5] == "P1")
    col = dict(zip(parsed[0], p1))
    assert col["7d_views"] == "100" and col["lifetime_views"] == "5000" and col["7d_status"] == "on_time"
    p2 = next(r for r in parsed if r[5] == "P2")
    assert dict(zip(parsed[0], p2))["7d_reach"] == ""                 # missing stays empty, never 0


# ------------------------------------------------------------------ web
def csrf_of(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def login(c, email, role):
    c.post("/dev/login", data={"email": email, "role": role, "csrf_token": csrf_of(c.get("/dev/login").text)})
    return csrf_of(c.get("/").text)


def test_web_reports_csv_and_access(world):
    admin = TestClient(world["app"])
    login(admin, "admin@x.com", "ADMIN")
    for view in ("posts", "week", "month"):
        page = admin.get(f"/reports?view={view}").text
        assert "provisional" in page and "total_interactions" in page
    assert "P1" in admin.get("/reports?view=posts").text
    r = admin.get("/reports/posts.csv?content_type=FEED")
    assert r.headers["content-type"].startswith("text/csv") and "attachment" in r.headers["content-disposition"]
    assert len(list(csv.reader(io.StringIO(r.text)))) == 5
    s = admin.get("/reports/summary.csv?period=month")
    assert "period_start" in s.text.splitlines()[0]

    creator = TestClient(world["app"])
    login(creator, "anita@x.com", "CREATOR")
    text = creator.get("/reports/posts.csv").text
    assert "LA Co" not in text and "Dabur" in text
    assert creator.get(f"/reports?client_id={world['ids']['cb']}").status_code == 404
    assert creator.get(f"/reports/posts.csv?client_id={world['ids']['cb']}").status_code == 404


def test_client_timezone_set_validate_and_default(world):
    c = TestClient(world["app"])
    csrf = login(c, "admin@x.com", "ADMIN")
    assert "not a valid timezone" in c.post(f"/clients/{world['ids']['ca']}/timezone",
                                            data={"csrf_token": csrf, "timezone": "IST"}).text
    c.post(f"/clients/{world['ids']['ca']}/timezone", data={"csrf_token": csrf, "timezone": "Europe/London"})
    c.post("/clients", data={"csrf_token": csrf, "name": "NewCo"})
    with world["sf"]() as db:
        assert db.get(m.Client, world["ids"]["ca"]).timezone == "Europe/London"
        assert db.scalar(select(m.Client).where(m.Client.name == "NewCo")).timezone == "Asia/Kolkata"
    creator = TestClient(world["app"])
    csrf_c = login(creator, "anita@x.com", "CREATOR")
    assert creator.post(f"/clients/{world['ids']['ca']}/timezone",
                        data={"csrf_token": csrf_c, "timezone": "UTC"}).status_code == 404


# ------------------------------------------------------------------ health panel
def alerts(w, user="admin", now=NOW):
    with w["sf"]() as db:
        return hl.alerts(db, db.get(m.User, w["ids"][user]), now=now)


def kinds(a):
    return sorted(x.kind for x in a)


def test_health_all_clear_then_each_condition(world):
    with world["sf"]() as db:
        db.add(m.WorkerCycle(holder="h", status="completed", started_at=NOW - timedelta(minutes=30), outcomes=[],
                             accounts_considered=0, accounts_processed=0, accounts_skipped=0, accounts_failed=0))
        db.commit()
    assert alerts(world) == []
    with world["sf"]() as db:
        db.get(m.InstagramAccount, world["ids"]["a2"]).status = m.NEEDS_REAUTH
        db.get(m.MetaConnection, world["ids"]["conn"]).token_expires_at = NOW + timedelta(days=5)
        acc = db.get(m.InstagramAccount, world["ids"]["b1"])
        bad = run(db, acc, NOW - timedelta(hours=2))
        bad.status, bad.error_summary = m.RUN_FAILED, "listing failed"
        old = run(db, acc, NOW - timedelta(days=3))
        old.status = m.RUN_FAILED                                                     # outside 24 h: ignored
        src = m.SheetSource(client_id=world["ids"]["ca"], spreadsheet_id="S1", spreadsheet_title="T", tab_name="Tr",
                            inspection={}, status="drifted", protected=True, is_test_copy=False)
        src2 = m.SheetSource(client_id=world["ids"]["cb"], spreadsheet_id="S2", spreadsheet_title="T2", tab_name="X",
                             inspection={}, status="error", last_error="permission", protected=True, is_test_copy=False)
        db.add_all([src, src2])
        db.flush()
        plan = m.WritePlan(source_id=src.id, header_fingerprint="f", settings={}, counts={})
        db.add(plan)
        db.flush()
        db.add(m.ApplyRun(plan_id=plan.id, source_id=src.id, status="partial", started_at=NOW - timedelta(hours=1),
                          counts={"verified": 2, "skipped_not_blank": 1, "verify_failed": 1}))
        db.add(m.ApplyRun(plan_id=plan.id, source_id=src.id, status="completed", started_at=NOW - timedelta(days=30),
                          counts={"failed": 5}))                                     # outside 7 days: ignored
        db.commit()
    a = alerts(world)
    assert kinds(a) == ["apply", "failed_run", "reconnect", "sheet_drifted", "sheet_error",
                        "token_expiring", "token_expiring"]
    msgs = " ".join(x.message for x in a)
    assert "@vatika needs reconnection" in msgs and "expires in 5 day(s)" in msgs
    assert "skipped not blank: 1" in msgs and "verify failed: 1" in msgs and "listing failed" in msgs


def test_health_worker_conditions_and_scoping(world):
    assert [x.kind for x in alerts(world)] == ["worker"] and "never completed" in alerts(world)[0].message
    with world["sf"]() as db:
        db.add(m.WorkerCycle(holder="h", status="completed", started_at=NOW - timedelta(hours=3), outcomes=[],
                             accounts_considered=0, accounts_processed=0, accounts_skipped=0, accounts_failed=0))
        db.add(m.WorkerCycle(holder="h", status="aborted", started_at=NOW - timedelta(minutes=10), outcomes=[],
                             accounts_considered=0, accounts_processed=0, accounts_skipped=0, accounts_failed=0))
        db.get(m.MetaConnection, world["ids"]["conn"]).token_expires_at = NOW - timedelta(days=1)
        db.commit()
    a = alerts(world)
    assert "No successful worker cycle for 3.0 h" in " ".join(x.message for x in a)   # aborted cycle doesn't count
    assert sum(x.kind == "token_expired" for x in a) == 3
    mine = alerts(world, user="anita")
    assert "worker" not in kinds(mine)                                  # system-wide: ADMIN only
    assert all("la_acc" not in x.message for x in mine) and sum(x.kind == "token_expired" for x in mine) == 2


def test_health_page_renders(world):
    c = TestClient(world["app"])
    login(c, "admin@x.com", "ADMIN")
    page = c.get("/health").text
    assert "Health" in page and "never completed a cycle" in page
