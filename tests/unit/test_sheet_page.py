"""The simple sheet page: plain status, one-click columns, one-click manager approval.
The write gates are unchanged; these tests check the page never bypasses them."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from insta_web import models as m
from insta_web import sheet_inspect as si
from insta_web import sheet_ux as ux
from insta_web import sources as src_svc
from insta_web.settings import Settings
from test_sheet_sync import FakeBook, SID, approve, sync, web, world  # noqa: F401

# The real Dabur tracker's header row (as inspected on 19 Oct): several columns only weakly
# resemble a field ("Calendar Link", "Asset Link", "Uploaded date", "Content Type").
DABUR = ["Category", "Brand", "", "Deliverable", "Assigned On", "Completion Date", "To be Shared with the client",
         "Date of Uploading ", "Date Assigned ", "Assigned To", "Status", "QC ", "Concept Name/Number ",
         "Calendar Link/ Concept Link ", "Asset Link\nCreative team to fill", "Uploaded date ", "Live Link",
         "Content Type", "Views Achieved(7 days ageing)", "Viewers (7 days ageing)", "Engagement \n(7 days ageing)",
         "ER% Achieved by Viewers (7 days)", "3 Sec Hook Rate% Achieved (7 days ageing))",
         "15 Sec Retention Rate% (1 month ageing)", "Completion Rate", "Insight", "Remark"]


def test_suggestions_keep_only_confident_columns_on_the_dabur_layout():
    row = [""] * len(DABUR)
    row[16] = "https://www.instagram.com/reel/X1/"
    ins = si.inspect_values([DABUR, row], [DABUR, row])
    choices = ux.suggested_choices(ins)
    by_letter = {c["letter"]: choices.get(c["index"]) for c in ins["columns"]}
    assert by_letter["Q"] == "live_link" and by_letter["S"] == "views_7d"
    assert by_letter["T"] == "reach_7d" and by_letter["U"] == "engagement_7d"
    for weak in ("N", "O", "P", "R"):                                  # weak guesses are left out
        assert by_letter[weak] is None
    for manual in ("V", "W", "X", "Y"):                                # protected manual metrics
        assert by_letter[manual] is None
    assert len(set(choices.values())) == len(choices)                  # one column per field
    summary = ux.column_summary(choices, ins, "30d")
    assert [c["letter"] for c in summary["link"]] == ["Q"]
    assert [c["letter"] for c in summary["milestone"]] == ["S", "T", "U"] and summary["window_label"] == "30 days"
    assert {"V", "W", "X", "Y"} <= {c["letter"] for c in summary["protected"]}


def new_sheet(w, title="Fresh Test Sheet"):
    with w["sf"]() as db:
        src = src_svc.create_source(db, db.get(m.User, w["ids"]["admin"]), w["ids"]["ca"], SID, title, "Fresh",
                                    w["book"])
        return src.id


def test_simple_page_walks_through_the_steps_and_never_bypasses_the_gates(world):
    sid = new_sheet(world)
    cr, csrf = web(world, "cr@x.com", "CREATOR", member_of="ca")
    page = cr.get(f"/sources/{sid}").text
    assert "Step 1: check the columns" in page and "Use these columns" in page and "Advanced" in page
    assert "Reads post links from" in page
    r = cr.post(f"/sources/{sid}/use-suggested", data={"csrf_token": csrf})
    assert "Columns saved" in r.text and "Step 3: run a test" in r.text
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        assert src.status == "mapped" and "live_link" in src_svc.mappings(db, sid)
    # a worker can test but not approve; the approval route refuses them outright
    assert cr.post(f"/sources/{sid}/start-filling", data={"csrf_token": csrf}).status_code == 404
    mgr, mcsrf = web(world, "mgr@x.com", "STUDIO_MANAGER", member_of="ca")
    r = mgr.post(f"/sources/{sid}/start-filling", data={"csrf_token": mcsrf})
    assert "be turned on yet" in r.text and "Run a test first" in r.text        # needs a test run first
    with world["sf"]() as db:
        assert not db.get(m.SheetSource, sid).writes_allowed
    r = cr.post(f"/sources/{sid}/sync-now", data={"csrf_token": csrf})          # the test run
    assert "Nothing was written to the sheet" in r.text
    page = cr.get(f"/sources/{sid}").text
    assert "waiting for a manager" in page and "Send them this page" in page
    r = mgr.post(f"/sources/{sid}/start-filling", data={"csrf_token": mcsrf})
    assert "filling starts when writing is switched on" in r.text               # server switch still off
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        assert src.writes_allowed and src.sync_mode == "write" and src.sync_enabled
        assert src.write_approved_fingerprint == src.header_fingerprint
        actions = {a for (a,) in db.execute(select(m.AuditLog.action).where(m.AuditLog.entity_id == sid))}
        assert {"sheet.writes_allowed", "sheet.write_approved"} <= actions
    assert world["book"].writes == []                                          # nothing written anywhere


def test_status_text_for_each_state(world):
    sid = new_sheet(world)
    off, on = Settings(sheets_write_enabled=False), Settings(sheets_write_enabled=True)
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        assert ux.sheet_state(off, src)["key"] == "columns"
        src_svc.confirm_mapping(db, db.get(m.User, world["ids"]["admin"]), src, ux.suggested_choices(src.inspection))
        assert ux.sheet_state(off, src)["key"] == "test"
        src.last_dry_run_at, src.last_dry_run_fingerprint = datetime.now(timezone.utc), src.header_fingerprint
        assert ux.sheet_state(off, src)["key"] == "approval"
        src.protected, src.sync_mode, src.write_approved_fingerprint = False, "write", src.header_fingerprint
        assert ux.sheet_state(off, src)["key"] == "server_off" and ux.sheet_state(on, src)["key"] == "on"
        src.status = "drifted"
        assert ux.sheet_state(on, src)["key"] == "columns"
        src.status, src.plan_settings = "mapped", {"window": "1d"}             # unavailable age: blocked
        assert ux.sheet_state(on, src)["key"] == "blocked"


def test_times_are_shown_in_the_clients_timezone():
    t = datetime(2026, 10, 21, 10, 0, tzinfo=timezone.utc)
    assert ux.local_time(t, "Asia/Kolkata") == "21 Oct, 3:30 PM IST"
    assert ux.local_time(t, "Not/AZone").endswith("UTC") and ux.local_time(None) == ""


def test_home_shows_getting_started_and_sheet_status(world):
    c, _ = web(world, "admin@x.com", "ADMIN")
    page = c.get("/").text
    assert "Getting started" in page and "Turn on filling for a sheet" in page
    assert "Your sheets" in page and "Shared Test Tracker" in page


def test_new_client_gets_a_brand_and_brandless_clients_are_explained(world):
    c, csrf = web(world, "admin@x.com", "ADMIN")
    c.post("/clients", data={"csrf_token": csrf, "name": "Dabur", "timezone": "Asia/Kolkata"})
    with world["sf"]() as db:
        client = db.scalar(select(m.Client).where(m.Client.name == "Dabur"))
        assert [b.name for b in client.brands] == ["Dabur"]
        bare = m.Client(name="No Brand Yet")
        db.add(bare)
        conn = m.MetaConnection(owner_user_id=world["ids"]["admin"], fb_user_id="scoped-1", provider="instagram",
                                token_ciphertext=world["cipher"].encrypt("T"), granted_permissions=[],
                                missing_permissions=[], status=m.ACTIVE)
        db.add(conn)
        db.flush()
        db.add(m.DiscoveredAccount(connection_id=conn.id, ig_user_id="IG_NEW", ig_username="new", page_id="",
                                   page_name="Instagram Login (no Facebook Page)"))
        db.commit()
        cid = conn.id
    page = c.get(f"/connections/{cid}").text
    assert "No Brand Yet: add a brand on the Clients page first" in page
    assert ">Dabur</option>" in page                                     # brand named like the client
