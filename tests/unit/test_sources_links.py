"""PHASE 5/6 TESTS - read-only sheet inspection, mapping confirmation, link parsing and
matching. Google Sheets is faked (no network); grids mimic the Dabur tracker layout."""
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from insta_sync.errors import SheetsError
from insta_web import links as lk
from insta_web import models as m
from insta_web import sheet_inspect as si
from insta_web import sources as src_svc
from insta_web.__main__ import migrate
from insta_web.app import create_app
from insta_web.db import make_engine, make_session_factory
from insta_web.settings import Settings

HEADERS = ["Category", "Brand", "   Month", "Deliverable", "Uploaded date ", "Live Link", "Content Type",
           "Views Achieved(7 days ageing)", "Viewers (7 days ageing)", "Engagement \n(7 days ageing)",
           "ER% Achieved by Viewers (7 days)\n\nEngagement % = Engagement/", "Remark"]


def grid(rows):
    """values + formulas grids; column K (index 10) is a formula column like the tracker's V."""
    values = [HEADERS] + [r[:10] + ["#DIV/0!", r[10] if len(r) > 10 else ""] for r in rows]
    formulas = [HEADERS] + [r[:10] + [f"=(J{i + 2}/I{i + 2})*100", r[10] if len(r) > 10 else ""]
                            for i, r in enumerate(rows)]
    return values, formulas


ROWS = [
    ["Hair", "Amla Hair Oil", "Sep", "Reel", "4th sep", "https://www.instagram.com/p/OWNEDa1/?utm_source=ig_web_c", "BAU", "", "", ""],
    ["Hair", "Vatika", "Sep", "Reel", "", "https://www.instagram.com/reel/OTHERc1/?igsh=abc", "BAU", "", "", ""],
    ["Hair", "Amla Hair Oil", "Sep", "Reel", "", "instagram.com/reels/AMBIGx1/", "", "", "", ""],
    ["Hair", "Amla Hair Oil", "Sep", "Static", "", "https://www.instagram.com/p/UNKNOWN1/", "", "", "", ""],
    ["Hair", "Amla Hair Oil", "Sep", "Static", "", "https://drive.google.com/file/d/xyz", "", "", "", ""],
    ["Hair", "Amla Hair Oil", "Sep", "Static", "", "Not Live", "", "", "", ""],
    ["Hair", "Amla Hair Oil", "Sep", "Static", "", "https://www.instagram.com/stories/someone/123/", "", "", "", ""],
    ["Hair", "Vatika", "Sep", "Reel", "", "https://m.instagram.com/someuser/p/OWNEDa1/", "", "", "", ""],  # dup + brand mismatch
    ["Hair", "Amla Hair Oil", "Sep", "Static", "", "", "", "", "", ""],                                     # empty link: skipped
]


class FakeReader:
    def __init__(self, values, formulas, title="Copy of Dabur Playbook", tabs=("Tracker  Monthly Calendar",)):
        self.values, self.formulas, self.title, self.tabs = values, formulas, title, tabs
        self.calls = []
        self.error = None

    def metadata(self):
        self.calls.append("metadata")
        if self.error:
            raise self.error
        return {"title": self.title, "tabs": [{"title": t, "rows": 1000, "cols": 30} for t in self.tabs]}

    def inspect_tab(self, tab):
        self.calls.append(("inspect", tab))
        return si.inspect_values(self.values, self.formulas)

    def read_grid(self, tab, render):
        self.calls.append(("read", tab, render))
        return self.values if render != "FORMULA" else self.formulas


# ------------------------------------------------------------------ parsing
@pytest.mark.parametrize("raw,kind,sc", [
    ("https://www.instagram.com/p/Dc3kdY2zGpP/?utm_source=ig_web_copy_link", "post", "Dc3kdY2zGpP"),
    ("https://www.instagram.com/reel/DZU9CSUyY-A/?igsh=MXMweGc3ZG9", "post", "DZU9CSUyY-A"),
    ("https://www.instagram.com/reels/DZU9CSUyY-A/", "post", "DZU9CSUyY-A"),
    ("https://www.instagram.com/tv/ABCDEFG/", "post", "ABCDEFG"),
    ("https://www.instagram.com/someuser/p/Dd3pFEsTpwc/?hl=en", "post", "Dd3pFEsTpwc"),
    ("https://m.instagram.com/p/Dd3pFEsTpwc/", "post", "Dd3pFEsTpwc"),
    ("www.instagram.com/p/Dd3pFEsTpwc", "post", "Dd3pFEsTpwc"),
    ("instagram.com/reel/Dd3pFEsTpwc#frag", "post", "Dd3pFEsTpwc"),
    ("https://www.instagram.com/stories/someone/12345/", "unsupported_url", None),
    ("https://www.instagram.com/dabur_amla/", "unsupported_url", None),
    ("https://www.instagram.com/", "unsupported_url", None),
    ("https://drive.google.com/file/d/1ApKVVB7qFsibanktG", "external_link", None),
    ("https://docs.google.com/presentation/d/xyz", "external_link", None),
    ("Not Live", "not_a_url", None),
    ("Not live ", "not_a_url", None),
    ("", "not_a_url", None),
    (None, "not_a_url", None),
])
def test_parse_instagram_url(raw, kind, sc):
    p = lk.parse_instagram_url(raw)
    assert (p.kind, p.shortcode) == (kind, sc)
    if sc:
        assert p.normalized_url.endswith(f"/{sc}/") and "?" not in p.normalized_url


# ------------------------------------------------------------------ inspection (pure)
def test_inspection_detects_header_formulas_and_proposals():
    values, formulas = grid([r[:10] + [r[10] if len(r) > 10 else ""] for r in ROWS])
    res = si.inspect_values(values, formulas)
    cols = {c["letter"]: c for c in res["columns"]}
    assert res["header_row"] == 1 and res["data_rows"] == len(ROWS)
    assert cols["F"]["proposed_field"] == "live_link" and cols["F"]["confidence"] == 1.0
    assert cols["B"]["proposed_field"] == "brand"
    assert cols["I"]["proposed_field"] == "reach_7d" and cols["I"]["confidence"] == 1.0
    assert cols["J"]["proposed_field"] == "engagement_7d"
    assert cols["K"]["formula_column"] and cols["K"]["needs_confirmation"]     # ER% formula column
    assert cols["K"]["confidence"] <= 0.5                                       # "viewers" duplicate demoted


def test_header_row_detected_below_title_rows_and_fingerprint_normalized():
    values = [["Deficit report"], [], HEADERS, ["x"] * 12]
    assert si.detect_header_row(values) == 2
    a = si.header_fingerprint(["Views\n Achieved ", "Live  Link"])
    assert a == si.header_fingerprint(["views achieved", "live link"])
    assert a != si.header_fingerprint(["views achieved", "link"])


def test_reader_uses_readonly_scope_and_cannot_write():
    assert si.READONLY_SCOPES == ["https://www.googleapis.com/auth/spreadsheets.readonly"]

    class Sess:
        def __init__(self):
            self.methods = []

        def request(self, method, url, **kw):
            self.methods.append(method)

            class R:
                status_code, content = 200, b"{}"

                def json(self):
                    return {"values": [HEADERS]}
            return R()
    s = Sess()
    r = si.SheetsReader("unused", "sid", session=s)
    r.inspect_tab("Tab")
    r.metadata()
    assert set(s.methods) == {"GET"}
    for write in (r.upsert, r.ensure_tab, r.format_tab):
        with pytest.raises(SheetsError):
            write("t", [], [])


# ------------------------------------------------------------------ DB fixtures
@pytest.fixture
def world(tmp_path):
    url = f"sqlite:///{(tmp_path / 's.db').as_posix()}"
    migrate(url)
    sf = make_session_factory(make_engine(url))
    with sf() as db:
        admin = m.User(email="admin@x.com", role="ADMIN")
        ca, cb, cc = m.Client(name="Dabur"), m.Client(name="Other"), m.Client(name="NoScan")
        db.add_all([admin, ca, cb, cc])
        db.flush()
        ba, bb, bc = m.Brand(client_id=ca.id, name="Amla Hair Oil"), m.Brand(client_id=cb.id, name="X"), \
            m.Brand(client_id=cc.id, name="Y")
        db.add_all([ba, bb, bc])
        db.flush()
        conn = m.MetaConnection(owner_user_id=admin.id, fb_user_id="f", fb_user_name="F", token_ciphertext=b"x",
                                granted_permissions=[], missing_permissions=[], status=m.ACTIVE)
        db.add(conn)
        db.flush()
        accs = {}
        for key, client, brand in (("a", ca, ba), ("a2", ca, ba), ("b", cb, bb), ("c", cc, bc)):
            acc = m.InstagramAccount(ig_user_id=f"ig-{key}", ig_username=key, page_id="p", connection_id=conn.id,
                                     client_id=client.id, brand_id=brand.id, enabled=True, status=m.ACTIVE)
            db.add(acc)
            db.flush()
            accs[key] = acc
        for key, sc in (("a", "OWNEDa1"), ("b", "OTHERc1"), ("a", "AMBIGx1"), ("a2", "AMBIGx1")):
            db.add(m.Media(account_id=accs[key].id, ig_media_id=f"mid-{key}-{sc}", shortcode=sc))
        for key in ("a", "a2", "b"):  # complete scans; client NoScan's account has none
            db.add(m.SyncRun(account_id=accs[key].id, trigger="manual_ingest", status=m.RUN_SUCCESS,
                             max_media=1, pagination_complete=True, limit_reached=False, media_discovered=0,
                             media_created=0, media_updated=0, media_processed=0, media_failed=0,
                             snapshots_ok=0, snapshots_missing=0, snapshots_unsupported=0, snapshots_error=0))
        db.commit()
        ids = {"admin": admin.id, "dabur": ca.id, "other": cb.id, "noscan": cc.id,
               **{f"acc_{k}": v.id for k, v in accs.items()}}
    values, formulas = grid(ROWS)
    reader = FakeReader(values, formulas)
    settings = Settings(app_env="development", dev_login_enabled=True, database_url=url, session_secret="s" * 40)
    app = create_app(settings, session_factory=sf, sheets_reader_factory=lambda sid: reader)
    return {"sf": sf, "ids": ids, "reader": reader, "app": app}


def admin(w):
    with w["sf"]() as db:
        return db.get(m.User, w["ids"]["admin"])


def make_source(w, client="dabur"):
    with w["sf"]() as db:
        src = src_svc.create_source(db, admin(w), w["ids"][client], "SHEETID1234567890abcdef", "Copy",
                                    "Tracker  Monthly Calendar", w["reader"])
        src.plan_settings = {"window": "7d"}     # these tests cover 7-day sheets
        db.commit()
        return src.id


def confirm(w, source_id, choices):
    with w["sf"]() as db:
        src = db.get(m.SheetSource, source_id)
        return src_svc.confirm_mapping(db, admin(w), src, choices)


STD = {1: "brand", 5: "live_link", 7: "views_7d", 8: "reach_7d", 9: "engagement_7d"}


# ------------------------------------------------------------------ mapping rules
def test_mapping_requires_link_unique_fields_and_no_formula_targets(world):
    sid = make_source(world)
    for bad, msg in (({1: "brand"}, "required"), ({5: "live_link", 6: "live_link"}, "only one column"),
                     ({5: "live_link", 10: "reach_7d"}, "formulas")):
        with pytest.raises(src_svc.SourceError, match=msg):
            confirm(world, sid, bad)
    rows = confirm(world, sid, STD)
    assert {r.field: r.write_policy for r in rows}["views_7d"] == "fill_if_empty"
    assert {r.field: r.write_policy for r in rows}["live_link"] == "never"


def test_header_change_marks_drifted_and_blocks_scan(world):
    sid = make_source(world)
    confirm(world, sid, STD)
    world["reader"].values[0] = list(HEADERS[:5]) + ["Post URL"] + list(HEADERS[6:])
    world["reader"].formulas[0] = world["reader"].values[0]
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        with pytest.raises(src_svc.SourceError, match="header row changed"):
            src_svc.scan_links(db, admin(world), src, world["reader"])
        assert db.get(m.SheetSource, sid).status == "drifted"
        src_svc.inspect_source(db, src, world["reader"])
        assert src.status == "drifted"


# ------------------------------------------------------------------ matching
def test_every_link_gets_exactly_one_status_and_ownership_is_never_borrowed(world):
    sid = make_source(world)
    confirm(world, sid, STD)
    with world["sf"]() as db:
        scan = src_svc.scan_links(db, admin(world), db.get(m.SheetSource, sid), world["reader"])
        rows = {r.row_number: r for r in src_svc.scan_links_rows(db, scan.id)}
    expect = {2: "matched", 3: "other_client", 4: "ambiguous", 5: "not_found", 6: "external_link",
              7: "not_a_url", 8: "unsupported_url", 9: "matched"}
    assert {k: v.status for k, v in rows.items()} == expect           # empty link row 10 skipped
    assert all(r.status in lk.STATUSES for r in rows.values())
    assert scan.counts["total"] == 8 and scan.counts["matched"] == 2 and scan.counts["duplicates"] == 1
    for r in rows.values():                                            # only matched rows carry an owner
        assert (r.account_id is not None) == (r.status == "matched")
        if r.account_id:
            assert r.account_id == world["ids"]["acc_a"]
    assert rows[3].media_id is None and rows[3].account_id is None     # other client's post never linked
    assert rows[9].duplicate and rows[9].brand_mismatch and "row 2" in rows[9].detail


def test_index_incomplete_vs_not_found(world):
    with world["sf"]() as db:
        src = src_svc.create_source(db, admin(world), world["ids"]["noscan"], "OTHERSHEET1234567890ab", "T",
                                    "Tracker  Monthly Calendar", world["reader"])
        src.plan_settings = {"window": "7d"}
        src_svc.confirm_mapping(db, admin(world), src, STD)
        scan = src_svc.scan_links(db, admin(world), src, world["reader"])
        rows = {r.row_number: r.status for r in src_svc.scan_links_rows(db, scan.id)}
    assert rows[5] == "index_incomplete" and rows[2] == "other_client"


# ------------------------------------------------------------------ web
def csrf_of(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def login(c, email, role):
    c.post("/dev/login", data={"email": email, "role": role, "csrf_token": csrf_of(c.get("/dev/login").text)})
    return csrf_of(c.get("/").text)


def test_web_flow_connect_map_scan_read_only(world):
    c = TestClient(world["app"])
    csrf = login(c, "admin@x.com", "ADMIN")
    page = c.post("/sources/validate", data={"csrf_token": csrf, "client_id": world["ids"]["dabur"],
                                             "sheet": "https://docs.google.com/spreadsheets/d/SHEETID1234567890abcdef/edit"})
    assert "Access OK: Copy of Dabur Playbook" in page.text and "Tracker  Monthly Calendar" in page.text
    r = c.post("/sources", data={"csrf_token": csrf, "client_id": world["ids"]["dabur"],
                                 "spreadsheet_id": "SHEETID1234567890abcdef", "title": "Copy",
                                 "tab": "Tracker  Monthly Calendar"}, follow_redirects=False)
    sid = int(r.headers["location"].rsplit("/", 1)[1])
    page = c.get(f"/sources/{sid}/advanced").text
    assert "read-only (never written)" in page and "Live Link" in page and "formula" in page
    data = {"csrf_token": csrf, **{f"field_{k}": v for k, v in STD.items()}}
    c.post(f"/sources/{sid}/mapping", data=data)
    c.post(f"/sources/{sid}/scan", data={"csrf_token": csrf})
    page = c.get(f"/sources/{sid}/advanced").text
    assert "matched: 2" in page and "other client: 1" in page and "@a" in page
    assert all(call == "metadata" or call[0] in ("inspect", "read") for call in world["reader"].calls)


def test_web_access_errors_and_isolation(world):
    sid = make_source(world)
    c = TestClient(world["app"])
    csrf = login(c, "creator@x.com", "CREATOR")
    assert c.get(f"/sources/{sid}").status_code == 404                  # not a member of the client
    assert c.post(f"/sources/{sid}/scan", data={"csrf_token": csrf}).status_code == 404
    assert c.post("/sources/validate", data={"csrf_token": csrf, "client_id": world["ids"]["dabur"],
                                             "sheet": "SHEETID1234567890abcdef"}).status_code == 404
    assert "Copy" not in c.get("/sources").text
    a = TestClient(world["app"])
    csrf_a = login(a, "admin@x.com", "ADMIN")
    assert a.post(f"/sources/{sid}/scan", data={}).status_code == 403    # CSRF
    world["reader"].error = SheetsError("caller does not have permission", status=403, kind="permission")
    r = a.post("/sources/validate", data={"csrf_token": csrf_a, "client_id": world["ids"]["dabur"],
                                          "sheet": "SHEETID1234567890abcdef"})
    assert "Share the sheet with the service account" in r.text


# ------------------------------------------------------------------ measurement-age-aware mapping
# Real Tracker headers P..Y (exact text, including the original line breaks and spacing).
TRACKER = ["Uploaded date ", "Live Link", "Content Type", "Views Achieved(7 days ageing)",
           "Viewers (7 days ageing)", "Engagement \n(7 days ageing)",
           "ER% Achieved by Viewers (7 days)\n\nEngagement % = Engagement/Viewers",
           "3 Sec Hook Rate% Achieved (7 days ageing))", "15 Sec Retention Rate% (1 month ageing)",
           "Completion Rate"]


def tracker_columns():
    row = ["9th Sep", "https://www.instagram.com/p/X1/", "BAU", 1371, 667, 32, "#DIV/0!", 0.35, 0.0, 0.12]
    frow = row[:6] + ["=(F2/E2)*100"] + row[7:]
    res = si.inspect_values([TRACKER, row], [TRACKER, frow])
    return {c["header"]: c for c in res["columns"]}


def test_explicit_7_day_headers_are_suggested():
    cols = tracker_columns()
    assert cols["Views Achieved(7 days ageing)"]["proposed_field"] == "views_7d"
    assert cols["Viewers (7 days ageing)"]["proposed_field"] == "reach_7d"
    assert cols["Engagement \n(7 days ageing)"]["proposed_field"] == "engagement_7d"
    for h in ("Views Achieved(7 days ageing)", "Viewers (7 days ageing)", "Engagement \n(7 days ageing)"):
        assert cols[h]["age"] == "7d" and cols[h]["confidence"] >= si.CONFIRM_THRESHOLD and not cols[h]["note"]


@pytest.mark.parametrize("header", ["Views", "Reach", "Engagement", "Views Achieved", "Total interactions",
                                    "Likes", "Saves"])
def test_generic_metric_headers_are_never_auto_mapped_to_7_day(header):
    res = si.inspect_values([[header], [100]], [[header], [100]])
    c = res["columns"][0]
    assert c["proposed_field"] == "ignore" and c["confidence"] == 0.0
    assert c["needs_confirmation"] and "no measurement age" in c["note"]


@pytest.mark.parametrize("header,age", [("Views (1 month ageing)", "1m"), ("Reach after 30 days", "30d"),
                                        ("Engagement (14 days)", "14d"), ("Views 1 week", "7d"),
                                        ("Views (3 months)", "3m"), ("   Month", None), ("Views", None),
                                        ("3 Sec Hook Rate% Achieved (7 days ageing))", "7d")])
def test_measurement_age_detection(header, age):
    assert si.detect_age(header) == age


def test_one_month_column_accepted_only_on_30_day_sheets(world):
    """A "1 month" column may hold the sheet's milestone value only when the sheet is measured
    at 30 days; on a 7-day sheet it is refused. A "2 months" column never fits."""
    res = si.inspect_values([["Live Link", "Views (1 month ageing)", "Views (2 months)"],
                             ["https://www.instagram.com/p/X1/", 10, 5]],
                            [["Live Link", "Views (1 month ageing)", "Views (2 months)"],
                             ["https://www.instagram.com/p/X1/", 10, 5]])
    c, c2 = res["columns"][1], res["columns"][2]
    assert c["age"] == "1m" and c["proposed_field"] == "views_7d"
    assert c2["proposed_field"] == "ignore" and "2m measurement age" in c2["note"]
    sid = make_source(world)                                               # 7-day sheet
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        src.inspection = res
        db.commit()
        with pytest.raises(src_svc.SourceError, match="1m measurement age"):
            src_svc.confirm_mapping(db, admin(world), src, {0: "live_link", 1: "views_7d"})
        src.plan_settings = {"window": "30d"}
        db.commit()
        assert src_svc.confirm_mapping(db, admin(world), src, {0: "live_link", 1: "views_7d"})
        with pytest.raises(src_svc.SourceError, match="2m measurement age"):
            src_svc.confirm_mapping(db, admin(world), src, {0: "live_link", 2: "views_7d"})


def test_manual_columns_w_x_y_and_formula_v_are_protected():
    cols = tracker_columns()
    for h in ("3 Sec Hook Rate% Achieved (7 days ageing))", "15 Sec Retention Rate% (1 month ageing)",
              "Completion Rate"):
        assert cols[h]["proposed_field"] == "ignore" and "manual metric" in cols[h]["protected_reason"]
    er = cols["ER% Achieved by Viewers (7 days)\n\nEngagement % = Engagement/Viewers"]
    assert er["formula_column"] and er["protected_reason"] and er["proposed_field"] == "ignore"
    assert cols["15 Sec Retention Rate% (1 month ageing)"]["age"] == "1m"


def test_protected_columns_rejected_even_when_chosen_explicitly(world):
    row = ["9th Sep", "https://www.instagram.com/p/X1/", "BAU", 1, 1, 1, "#DIV/0!", 0.35, 0.0, 0.12]
    res = si.inspect_values([TRACKER, row], [TRACKER, row[:6] + ["=(F2/E2)*100"] + row[7:]])
    sid = make_source(world)
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        src.inspection = res
        db.commit()
        for idx, field_ in ((7, "views_7d"), (8, "reach_7d"), (9, "engagement_7d"), (9, "brand")):
            with pytest.raises(src_svc.SourceError, match="protected"):
                src_svc.confirm_mapping(db, admin(world), src, {1: "live_link", idx: field_})
        with pytest.raises(src_svc.SourceError, match="formulas"):            # V: formula + metric
            src_svc.confirm_mapping(db, admin(world), src, {1: "live_link", 6: "engagement_7d"})
        ok = src_svc.confirm_mapping(db, admin(world), src, {1: "live_link", 3: "views_7d", 4: "reach_7d",
                                                             5: "engagement_7d"})
        assert {r.column_letter: r.field for r in ok} == {"B": "live_link", "D": "views_7d", "E": "reach_7d",
                                                          "F": "engagement_7d"}


def test_generic_header_can_be_chosen_explicitly_with_warning(world):
    res = si.inspect_values([["Live Link", "Views"], ["https://www.instagram.com/p/X1/", 5]],
                            [["Live Link", "Views"], ["https://www.instagram.com/p/X1/", 5]])
    sid = make_source(world)
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        src.inspection = res
        db.commit()
        rows = src_svc.confirm_mapping(db, admin(world), src, {0: "live_link", 1: "views_7d"})
        assert {r.field for r in rows} == {"live_link", "views_7d"}
        assert next(r for r in rows if r.field == "views_7d").confidence == 0.0   # recorded as unsuggested


def test_mapping_page_shows_protection_and_ambiguity(world):
    world["reader"].values = [["Live Link", "Views", "Completion Rate"], ["https://www.instagram.com/p/X1/", 5, 0.1]]
    world["reader"].formulas = world["reader"].values
    sid = make_source(world)
    c = TestClient(world["app"])
    login(c, "admin@x.com", "ADMIN")
    page = c.get(f"/sources/{sid}/advanced").text
    assert "protected: manual metric" in page and "states no measurement age" in page
    assert 'name="field_2" disabled' in page


@pytest.mark.parametrize("header,protected", [("Completion Date\n", False), ("Completion date", False),
                                              ("Completion Rate", True), ("Completion %", True),
                                              ("Video completion rate", True),
                                              ("15 Sec Retention Rate% (1 month ageing)", True)])
def test_completion_date_is_not_a_manual_metric(header, protected):
    assert bool(si.manual_metric_reason(header)) is protected
