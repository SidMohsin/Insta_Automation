"""PHASE 7 TESTS - dry-run planner. Google Sheets is faked (no network) and the planner is
checked to make zero write calls. Values must come only from genuine 7-day milestones."""
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from insta_web import models as m
from insta_web import planner as pl
from insta_web import sheet_inspect as si
from insta_web import sources as src_svc
from insta_web.__main__ import migrate
from insta_web.app import create_app
from insta_web.db import make_engine, make_session_factory
from insta_web.settings import Settings

NOW = datetime(2026, 10, 20, 12, tzinfo=timezone.utc)
HEAD = ["Brand", "Live Link", "Views Achieved(7 days ageing)", "Viewers (7 days ageing)",
        "Engagement \n(7 days ageing)", "ER% Achieved by Viewers (7 days)\n\nEngagement % = Engagement/Viewers",
        "3 Sec Hook Rate% Achieved (7 days ageing))", "Likes"]
U = "https://www.instagram.com/p/{}/"
FULL = {"views": 2173, "reach": 1314, "total_interactions": 43, "likes": 30, "comments": 5, "shares": 3, "saved": 4}


def sheet_rows():
    # brand, link, S, T, U, V(formula), W(manual), Likes
    return [
        ["Amla", U.format("OKAY01"), "", "", "", "#DIV/0!", 0, ""],          # 2 on-time capture
        ["Amla", U.format("LATE1"), "", "", "", "#DIV/0!", "", ""],      # 3 late capture
        ["Amla", U.format("OLDPOST1"), "", "", "", "#DIV/0!", "", ""],       # 4 first seen after 192 h
        ["Amla", U.format("YOUNG1"), "", "", "", "#DIV/0!", "", ""],     # 5 window not reached
        ["Amla", U.format("MISS1"), "", "", "", "#DIV/0!", "", ""],      # 6 reach missing in capture
        ["Amla", U.format("FILL1"), 0, "NA", "pending", "#DIV/0!", "", ""],  # 7 existing values kept
        ["Amla", U.format("SAME1"), 2173, "", "", "#DIV/0!", "", ""],    # 8 same value already there
        ["Amla", U.format("FORM1"), "=1+1", "", "", "#DIV/0!", "", ""],  # 9 formula in a target cell
        ["Amla", U.format("OKAY01") + "?utm_source=x", "", "", "", "#DIV/0!", "", ""],  # 10 duplicate of row 2
        ["Amla", U.format("OTHER1"), "", "", "", "#DIV/0!", "", ""],     # 11 another client's post
        ["Amla", U.format("UNKNOWN1"), "", "", "", "#DIV/0!", "", ""],   # 12 not indexed anywhere
        ["Amla", "Not Live", "", "", "", "#DIV/0!", "", ""],             # 13 not a post
        ["Amla", "", "", "", "", "#DIV/0!", "", ""],                     # 14 empty link: skipped
    ]


def grids():
    rows = sheet_rows()
    values = [HEAD] + [[("" if isinstance(c, str) and c.startswith("=") else c) for c in r] for r in rows]
    values[8][2] = 2  # displayed value of "=1+1"
    formulas = [HEAD] + [[(f"=(E{i + 2}/D{i + 2})*100" if j == 5 else c) for j, c in enumerate(r)]
                         for i, r in enumerate(rows)]
    return values, formulas


class FakeReader:
    def __init__(self):
        self.values, self.formulas = grids()
        self.calls = []

    def inspect_tab(self, tab):
        self.calls.append("inspect")
        return si.inspect_values(self.values, self.formulas)

    def read_grid(self, tab, render):
        self.calls.append(("read", render))
        return self.values if render != "FORMULA" else self.formulas


def capture(db, acc, media, age_h, values, *, late=None, statuses=None):
    """A genuine capture: run + snapshots at publish+age_h, plus milestone rows if eligible."""
    at = media.published_at + timedelta(hours=age_h)
    run = m.SyncRun(account_id=acc.id, trigger="scheduled_milestone", status=m.RUN_SUCCESS, started_at=at,
                    max_media=1, pagination_complete=True, limit_reached=False, media_discovered=1, media_created=0,
                    media_updated=1, media_processed=1, media_failed=0, snapshots_ok=0, snapshots_missing=0,
                    snapshots_unsupported=0, snapshots_error=0)
    db.add(run)
    db.flush()
    snaps = []
    for k, v in values.items():
        st = (statuses or {}).get(k, m.SNAP_OK)
        s = m.MetricSnapshot(run_id=run.id, account_id=acc.id, subject_type="media", media_id=media.id, metric=k,
                             value=v if st == m.SNAP_OK else None, status=st, window_kind="lifetime",
                             captured_at=at, age_hours=age_h)
        db.add(s)
        snaps.append(s)
    db.flush()
    if late is not None:
        for s in snaps:
            db.add(m.Milestone(media_id=media.id, milestone=m.MILESTONE_7D, metric=s.metric, snapshot_id=s.id,
                               run_id=run.id, captured_at=at, age_hours=age_h, is_late=late))
    db.flush()


@pytest.fixture
def world(tmp_path):
    url = f"sqlite:///{(tmp_path / 'p.db').as_posix()}"
    migrate(url)
    sf = make_session_factory(make_engine(url))
    with sf() as db:
        admin = m.User(email="admin@x.com", role="ADMIN")
        dabur, other = m.Client(name="Dabur"), m.Client(name="Other")
        db.add_all([admin, dabur, other])
        db.flush()
        bd, bo = m.Brand(client_id=dabur.id, name="Amla"), m.Brand(client_id=other.id, name="Z")
        db.add_all([bd, bo])
        db.flush()
        conn = m.MetaConnection(owner_user_id=admin.id, fb_user_id="f", fb_user_name="F", token_ciphertext=b"x",
                                granted_permissions=[], missing_permissions=[], status=m.ACTIVE)
        db.add(conn)
        db.flush()
        acc = m.InstagramAccount(ig_user_id="ig-d", ig_username="dabur_amla", page_id="p", connection_id=conn.id,
                                 client_id=dabur.id, brand_id=bd.id, enabled=True, status=m.ACTIVE)
        acc_o = m.InstagramAccount(ig_user_id="ig-o", ig_username="other", page_id="p", connection_id=conn.id,
                                   client_id=other.id, brand_id=bo.id, enabled=True, status=m.ACTIVE)
        db.add_all([acc, acc_o])
        db.flush()

        def media(a, sc, published, first_seen):
            x = m.Media(account_id=a.id, ig_media_id=f"id-{sc}", shortcode=sc, media_product_type="REELS",
                        published_at=published, first_seen_at=first_seen, last_seen_at=NOW)
            db.add(x)
            db.flush()
            return x
        pub = NOW - timedelta(days=20)
        ok = media(acc, "OKAY01", pub, pub + timedelta(hours=5))
        capture(db, acc, ok, 168.5, FULL, late=False)
        capture(db, acc, ok, 470, {**{k: v * 10 for k, v in FULL.items()}})   # newer lifetime snapshot (no milestone)
        late = media(acc, "LATE1", pub, pub + timedelta(hours=5))
        capture(db, acc, late, 200.0, {**FULL, "views": 500}, late=True)
        old = media(acc, "OLDPOST1", pub, pub + timedelta(hours=300))
        capture(db, acc, old, 470, FULL)                                          # lifetime only, never a milestone
        media(acc, "YOUNG1", NOW - timedelta(hours=50), NOW - timedelta(hours=49))
        miss = media(acc, "MISS1", pub, pub + timedelta(hours=5))
        capture(db, acc, miss, 169, FULL, late=False, statuses={"reach": m.SNAP_MISSING})
        for sc in ("FILL1", "SAME1", "FORM1"):
            x = media(acc, sc, pub, pub + timedelta(hours=5))
            capture(db, acc, x, 168.2, FULL, late=False)
        media(acc_o, "OTHER1", pub, pub + timedelta(hours=5))
        for a in (acc, acc_o):
            db.add(m.SyncRun(account_id=a.id, trigger="manual_ingest", status=m.RUN_SUCCESS, started_at=NOW,
                             max_media=1, pagination_complete=True, limit_reached=False, media_discovered=0,
                             media_created=0, media_updated=0, media_processed=0, media_failed=0, snapshots_ok=0,
                             snapshots_missing=0, snapshots_unsupported=0, snapshots_error=0))
        db.commit()
        reader = FakeReader()
        src = src_svc.create_source(db, admin, dabur.id, "SHEETID1234567890abcdef", "Copy", "Tracker", reader)
        src.plan_settings, src.auto_write_7d = {"window": "7d"}, False   # these tests cover 7-day sheets
        src_svc.confirm_mapping(db, admin, src, {0: "brand", 1: "live_link", 2: "views_7d", 3: "reach_7d",
                                                 4: "engagement_7d", 7: "likes_7d"})
        ids = {"admin": admin.id, "source": src.id, "dabur": dabur.id, "acc": acc.id}
    settings = Settings(app_env="development", dev_login_enabled=True, database_url=url, session_secret="s" * 40)
    app = create_app(settings, session_factory=sf, sheets_reader_factory=lambda sid: reader)
    return {"sf": sf, "ids": ids, "reader": reader, "app": app}


def plan(w, **settings):
    with w["sf"]() as db:
        src = db.get(m.SheetSource, w["ids"]["source"])
        if settings:
            src.plan_settings = {**pl.DEFAULT_SETTINGS, **settings}
            db.commit()
        p = pl.build_plan(db, db.get(m.User, w["ids"]["admin"]), src, w["reader"], now=NOW)
        items = list(db.scalars(select(m.WritePlanItem).where(m.WritePlanItem.plan_id == p.id)))
        return p, {(i.row_number, i.column_letter): i for i in items}


# ------------------------------------------------------------------ value rules
def test_values_come_only_from_the_7_day_milestone_never_the_latest_snapshot(world):
    p, it = plan(world)
    assert (it[(2, "C")].decision, it[(2, "C")].proposed_value) == (pl.PROPOSE, "2173")    # not 21730 (latest)
    assert (it[(2, "D")].decision, it[(2, "D")].proposed_value) == (pl.PROPOSE, "1314")    # Viewers = reach
    assert (it[(2, "E")].decision, it[(2, "E")].proposed_value) == (pl.PROPOSE, "43")      # total_interactions
    assert it[(2, "C")].milestone_age_hours == pytest.approx(168.5) and it[(2, "C")].milestone_late is False


def test_no_milestone_leaves_blank_with_reason(world):
    _, it = plan(world)
    assert it[(4, "C")].decision == pl.NO_MILESTONE and "first seen 300 h" in it[(4, "C")].reason
    assert it[(4, "C")].proposed_value is None                      # lifetime-only post never filled
    assert it[(5, "C")].decision == pl.NO_MILESTONE and "window not reached" in it[(5, "C")].reason


def test_late_values_excluded_by_default_and_flagged_then_optional(world):
    _, it = plan(world)
    assert it[(3, "C")].decision == pl.LATE and "late value available (captured at 200.0 h)" in it[(3, "C")].reason
    assert it[(3, "C")].proposed_value is None
    _, it = plan(world, include_late=True)
    assert (it[(3, "C")].decision, it[(3, "C")].proposed_value) == (pl.PROPOSE, "500")
    assert "late capture at 200.0 h" in it[(3, "C")].reason and it[(3, "C")].milestone_late is True


def test_missing_metric_stays_blank_never_zero(world):
    _, it = plan(world)
    assert it[(6, "D")].decision == pl.UNAVAILABLE and it[(6, "D")].proposed_value is None
    assert "reach (missing)" in it[(6, "D")].reason
    assert it[(6, "C")].decision == pl.PROPOSE                       # other metrics of the same capture still fine


def test_existing_non_blank_values_are_preserved(world):
    _, it = plan(world)
    assert (it[(7, "C")].decision, it[(7, "C")].existing_value) == (pl.CONFLICT, "0")       # numeric zero
    assert (it[(7, "D")].decision, it[(7, "D")].existing_value) == (pl.CONFLICT, "NA")
    assert (it[(7, "E")].decision, it[(7, "E")].existing_value) == (pl.CONFLICT, "pending")
    assert it[(8, "C")].decision == pl.SAME and it[(8, "D")].decision == pl.PROPOSE
    for cell in ((7, "C"), (7, "D"), (7, "E")):
        assert "preserved" in it[cell].reason


@pytest.mark.parametrize("existing", [0, 0.0, "0.0", "0", "NA", " NA", "n/a", "-"])
def test_zero_like_and_text_cells_are_filled(existing):
    assert not pl.is_blank(existing)


def test_formula_cells_and_protected_columns_never_targets(world):
    _, it = plan(world)
    assert it[(9, "C")].decision == pl.FORMULA_CELL and it[(9, "C")].proposed_value is None
    assert not any(k[1] in ("F", "G") for k in it)                   # ER% (V) and hook-rate (W) never planned
    with world["sf"]() as db:                                         # a tampered mapping is refused
        db.add(m.ColumnMapping(source_id=world["ids"]["source"], column_index=5, column_letter="F",
                               header=HEAD[5], field="comments_7d", write_policy="fill_if_empty", confidence=0))
        db.commit()
    with pytest.raises(pl.PlanError, match="protected manual metric"):
        plan(world)


def test_ageless_destination_needs_explicit_setting(world):
    _, it = plan(world)
    assert it[(2, "H")].decision == pl.AGELESS and it[(2, "H")].proposed_value is None
    _, it = plan(world, allow_ageless_columns=True)
    assert (it[(2, "H")].decision, it[(2, "H")].proposed_value) == (pl.PROPOSE, "30")


def test_engagement_definition_setting(world):
    _, it = plan(world, engagement_metric="sum_basic")
    assert it[(2, "E")].proposed_value == "42" and it[(2, "E")].metric == "likes+comments+shares+saved"
    _, it = plan(world)                                      # the saved per-sheet setting persists
    assert it[(2, "E")].proposed_value == "42"
    _, it = plan(world, engagement_metric="total_interactions")
    assert it[(2, "E")].proposed_value == "43" and it[(2, "E")].metric == "total_interactions"


# ------------------------------------------------------------------ links
def test_duplicates_unmatched_and_non_posts(world):
    p, it = plan(world)
    assert it[(10, "C")].decision == pl.DUPLICATE and "same post as row 2" in it[(10, "C")].reason
    assert it[(11, "C")].decision == pl.UNMATCHED and "other client" in it[(11, "C")].reason
    assert it[(12, "C")].decision == pl.UNMATCHED and "not found" in it[(12, "C")].reason
    assert it[(13, "")].decision == pl.NOT_A_POST
    assert not any(r == 14 for r, _ in it)                           # empty link rows are skipped
    for i in it.values():
        assert i.decision in pl.DECISIONS
        assert (i.proposed_value is not None) == (i.decision in (pl.PROPOSE, pl.SAME, pl.CONFLICT))
    assert p.counts["link_rows"] == 12


def test_header_change_stops_planning(world):
    world["reader"].values[0] = ["Brand", "Post URL"] + HEAD[2:]
    with pytest.raises(pl.PlanError, match="header row changed"):
        plan(world)
    with world["sf"]() as db:
        assert db.get(m.SheetSource, world["ids"]["source"]).status == "drifted"


# ------------------------------------------------------------------ zero writes
def test_planner_makes_zero_write_calls(world):
    values, formulas = grids()

    class Sess:
        def __init__(self):
            self.methods = []

        def request(self, method, url, **kw):
            self.methods.append(method)
            grid = formulas if "FORMULA" in str(kw.get("params")) else values

            class R:
                status_code, content = 200, b"{}"

                def json(self):
                    return {"values": grid}
            return R()
    sess = Sess()
    reader = si.SheetsReader("unused", "SHEETID1234567890abcdef", session=sess)
    with world["sf"]() as db:
        src = db.get(m.SheetSource, world["ids"]["source"])
        p = pl.build_plan(db, None, src, reader, now=NOW)
        assert p.counts["propose"] > 0
    assert sess.methods and set(sess.methods) == {"GET"}
    assert all(c[0] == "read" for c in world["reader"].calls if c != "inspect")


# ------------------------------------------------------------------ web
def csrf_of(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def login(c, email, role):
    c.post("/dev/login", data={"email": email, "role": role, "csrf_token": csrf_of(c.get("/dev/login").text)})
    return csrf_of(c.get("/").text)


def test_preview_page_shows_provisional_settings_and_is_access_controlled(world):
    c = TestClient(world["app"])
    csrf = login(c, "admin@x.com", "ADMIN")
    sid = world["ids"]["source"]
    assert "provisional" in c.get(f"/sources/{sid}/advanced").text
    r = c.post(f"/sources/{sid}/plan", data={"csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/plans/")
    page = c.get(r.headers["location"]).text
    assert "Nothing has been written to the sheet" in page and "provisional settings" in page
    assert "pending business confirmation" in page and "propose:" in page and "late value available:" in page
    other = TestClient(world["app"])
    csrf_o = login(other, "creator@x.com", "CREATOR")
    assert other.get(r.headers["location"]).status_code == 404
    assert other.post(f"/sources/{sid}/plan", data={"csrf_token": csrf_o}).status_code == 404
    assert c.post(f"/sources/{sid}/plan", data={}).status_code == 403                     # CSRF
    bad = c.post(f"/sources/{sid}/plan-settings", data={"csrf_token": csrf, "reach_metric": "views",
                                                        "engagement_metric": "total_interactions"})
    assert "Unknown metric definition" in bad.text
