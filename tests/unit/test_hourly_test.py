"""TEST-ONLY hourly sheet refresh: isolation to one spreadsheet, exact seven columns (lifetime
values + change since the previous capture), 7-day columns untouched, formula/protected cells
never written, idempotent retries, unavailable metrics, negative changes, no reach change."""
import copy
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from insta_sync.errors import SheetsError
from insta_web import hourly_test as ht
from insta_web import models as m
from insta_web import sheet_inspect as si
from insta_web import worker as wk
from insta_web.__main__ import migrate
from insta_web.db import make_engine, make_session_factory
from insta_web.security import TokenCipher, generate_key
from insta_web.settings import Settings

TEST_SID = "TESTSHEET123"
OTHER_SID = "CLIENTSHEET999"
TAB = "Tracker  Monthly Calendar"
NOW = datetime(2026, 10, 15, 7, 0, tzinfo=timezone.utc)
NEW_HEADERS = ["Lifetime Views (latest)", "Lifetime Reach (latest, estimated)", "Lifetime Interactions (latest)",
               "Lifetime Captured At (UTC)", "Views Change Since Previous Capture",
               "Interactions Change Since Previous Capture", "Previous Capture At (UTC)"]
OLD_HEADERS = ["Hourly Views", "Hourly Reach", "Hourly Interactions", "Last Hourly Sync (UTC)"]
W = 36  # A..AJ


def header_row():
    h = [""] * W
    h[1], h[16], h[18], h[19], h[20] = "Brand", "Live Link", "Views Achieved(7 days ageing)", \
        "Viewers (7 days ageing)", "Engagement \n(7 days ageing)"
    h[21] = "ER% Achieved by Viewers (7 days)"
    h[29:36] = NEW_HEADERS
    return h


def base_grid():
    rows = [header_row()]
    for r, link in ((2, "https://www.instagram.com/reel/REEL1/"), (3, "https://www.instagram.com/reel/NOTOURS/"),
                    (4, "")):
        row = [""] * W
        row[0], row[16], row[21] = "TEST", link, f"=(U{r}/T{r})*100"
        rows.append(row)
    return rows


def col_index(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


class FakeSheet:
    """In-memory spreadsheet; reader and writer share it."""

    def __init__(self, title="Dabur Automation Test - Hourly Metrics"):
        self.title, self.grid = title, base_grid()
        self.writes, self.fail_write, self.lose = [], None, False

    # reader API
    def metadata(self):
        return {"title": self.title, "tabs": [{"title": TAB}]}

    def read_grid(self, tab, render):
        return copy.deepcopy(self.grid)

    # writer API
    def _rc(self, cell):
        mt = re.fullmatch(r"([A-Z]+)(\d+)", cell)
        return int(mt.group(2)) - 1, col_index(mt.group(1))

    def read_cells(self, tab, cells):
        out = {}
        for c in cells:
            r, k = self._rc(c)
            v = self.grid[r][k] if r < len(self.grid) and k < len(self.grid[r]) else ""
            f = v if isinstance(v, str) and v.startswith("=") else None
            out[c] = (None if v == "" else v, f)
        return out

    def write_cells(self, tab, updates):
        if self.fail_write:
            err, self.fail_write = self.fail_write, None
            raise err
        self.writes.append(dict(updates))
        if self.lose:
            return
        for c, v in updates.items():
            r, k = self._rc(c)
            self.grid[r][k] = v


class Graph:
    def __init__(self, token, values=None):
        self.values = values if values is not None else {"views": 120, "reach": 90, "total_interactions": 7}

    def get_media_insights(self, item):
        return [{"name": k, "values": [{"value": v}]} for k, v in self.values.items()], []


@pytest.fixture
def world(tmp_path):
    url = f"sqlite:///{(tmp_path / 'h.db').as_posix()}"
    migrate(url)
    sf = make_session_factory(make_engine(url))
    key = generate_key()
    cipher = TokenCipher(key)
    with sf() as db:
        u = m.User(email="a@x.com", role="ADMIN")
        c = m.Client(name="Test Client")
        db.add_all([u, c])
        db.flush()
        b = m.Brand(client_id=c.id, name="Test Brand")
        db.add(b)
        db.flush()
        conn = m.MetaConnection(owner_user_id=u.id, fb_user_id="fb", token_ciphertext=cipher.encrypt("TOKEN"),
                                granted_permissions=[], missing_permissions=[], status=m.ACTIVE)
        db.add(conn)
        db.flush()
        acc = m.InstagramAccount(ig_user_id="ig1", ig_username="mohsin_ig_", page_id="p", connection_id=conn.id,
                                 client_id=c.id, brand_id=b.id, enabled=True, status=m.ACTIVE)
        db.add(acc)
        db.flush()
        db.add(m.Media(account_id=acc.id, ig_media_id="M1", shortcode="REEL1", media_type="VIDEO",
                       media_product_type="REELS", permalink="https://www.instagram.com/reel/REEL1/",
                       published_at=NOW - timedelta(hours=3), first_seen_at=NOW - timedelta(hours=2),
                       last_seen_at=NOW, is_available=True))
        db.add(m.SyncRun(account_id=acc.id, trigger="manual_ingest", status="success", started_at=NOW,
                         max_media=1000, pagination_complete=True))
        for sid, title, test in ((TEST_SID, "Dabur Automation Test - Hourly Metrics", True),
                                 (OTHER_SID, "Client Tracker", False)):
            s = m.SheetSource(client_id=c.id, spreadsheet_id=sid, spreadsheet_title=title, tab_name=TAB,
                              header_row=1, status="mapped", protected=not test, is_test_copy=test)
            db.add(s)
            db.flush()
            db.add(m.ColumnMapping(source_id=s.id, column_index=16, column_letter="Q", header="Live Link",
                                   field="live_link"))
            for i, (letter, f) in enumerate((("S", "views_7d"), ("T", "reach_7d"), ("U", "engagement_7d"))):
                db.add(m.ColumnMapping(source_id=s.id, column_index=18 + i, column_letter=letter, header="h",
                                       field=f))
        db.commit()
    sheets = {TEST_SID: FakeSheet(), OTHER_SID: FakeSheet(title="Client Tracker")}
    settings = Settings(app_env="development", database_url=url, session_secret="s" * 40,
                        token_encryption_key=key, hourly_test_sheet_id=TEST_SID)
    return {"sf": sf, "cipher": cipher, "settings": settings, "sheets": sheets}


def run(world, graph_values=None, settings=None):
    sheets = world["sheets"]
    with world["sf"]() as db:
        return ht.run(db, world["cipher"], settings or world["settings"], lambda t: Graph(t, graph_values),
                      lambda sid: sheets[sid], lambda sid: sheets[sid], now=NOW)


def row2(world, sid=TEST_SID):
    return world["sheets"][sid].grid[1]


# ------------------------------------------------------------------ happy path + columns
def test_writes_only_the_four_hourly_cells_of_the_matched_row(world):
    res = run(world)
    assert res.status == "completed" and [(r.row, r.status) for r in res.rows] == [(2, "written")]
    assert world["sheets"][TEST_SID].writes == [{"AD2": 120, "AE2": 90, "AF2": 7, "AG2": "2026-10-15 07:00 UTC",
                                                  "AH2": "n/a", "AI2": "n/a", "AJ2": "n/a"}]  # no earlier capture
    r = row2(world)
    assert r[18] == r[19] == r[20] == ""                      # 7-day S/T/U untouched
    assert r[21] == "=(U2/T2)*100"                            # formula untouched
    assert world["sheets"][OTHER_SID].writes == []            # other spreadsheet never written
    with world["sf"]() as db:   # fresh capture stored as a normal append-only snapshot run
        run_ = db.scalar(select(m.SyncRun).where(m.SyncRun.trigger == "hourly_test"))
        assert run_ is not None and run_.status == "success"
        a = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "sheet.hourly_test_sync"))
        assert a.outcome == "ok" and a.details["spreadsheet_id"] == TEST_SID
        assert a.details["rows"] == ["row 2 REEL1 written views=120 reach=90 total_interactions=7 "
                                     "captured_at=2026-10-15 07:00 UTC views_change=n/a "
                                     "interactions_change=n/a previous_captured_at=n/a"]


def test_idempotent_retry_rewrites_only_what_changed(world):
    run(world)
    run(world)   # same values, same timestamp -> nothing re-sent
    assert len(world["sheets"][TEST_SID].writes) == 1
    world["sheets"][TEST_SID].fail_write = SheetsError("Google rate limit", status=429, kind="rate_limit")
    res = run(world, {"views": 130, "reach": 95, "total_interactions": 8})
    assert res.status == "failed" and res.rows[0].status == "failed"
    res = run(world, {"views": 130, "reach": 95, "total_interactions": 8})   # next hour: safe retry
    assert res.status == "completed" and row2(world)[29:32] == [130, 95, 8]


def test_unavailable_metric_is_written_as_na_not_a_number(world):
    res = run(world, {"views": 120, "total_interactions": 7})   # Meta returned no reach
    assert res.rows[0].values["reach"] == "n/a" and row2(world)[30] == "n/a"
    assert row2(world)[29] == 120


def test_read_back_mismatch_is_reported(world):
    world["sheets"][TEST_SID].lose = True
    res = run(world)
    assert res.status == "failed" and "read-back differs" in res.rows[0].detail


# ------------------------------------------------------------------ isolation guards
def test_off_unless_flag_set(world):
    s = Settings(database_url="x", token_encryption_key=world["settings"].token_encryption_key)
    assert run(world, settings=s).status == "off"
    assert all(not sh.writes for sh in world["sheets"].values())


@pytest.mark.parametrize("change,reason", [
    (lambda s: setattr(s, "is_test_copy", False), "not connected as a test copy"),
    (lambda s: setattr(s, "protected", True), "not connected as a test copy"),
    (lambda s: setattr(s, "status", "drifted"), "not 'mapped'"),
    (lambda s: setattr(s, "spreadsheet_title", "Dabur Tracker"), "title does not contain 'test'"),
])
def test_refuses_non_test_spreadsheets(world, change, reason):
    with world["sf"]() as db:
        change(db.scalar(select(m.SheetSource).where(m.SheetSource.spreadsheet_id == TEST_SID)))
        db.commit()
    res = run(world)
    assert res.status == "blocked" and reason in res.detail
    assert all(not sh.writes for sh in world["sheets"].values())


def test_flag_pointing_at_a_client_sheet_is_refused(world):
    s = Settings(database_url="x", token_encryption_key=world["settings"].token_encryption_key,
                 hourly_test_sheet_id=OTHER_SID)
    res = run(world, settings=s)
    assert res.status == "blocked" and not world["sheets"][OTHER_SID].writes


def test_live_title_must_say_test(world):
    world["sheets"][TEST_SID].title = "Renamed Tracker"
    assert "live spreadsheet title" in run(world).detail and not world["sheets"][TEST_SID].writes


def test_missing_or_changed_hourly_headers_block(world):
    world["sheets"][TEST_SID].grid[0][30] = "Hourly Viewers"
    res = run(world)
    assert res.status == "blocked" and "lifetime reach (latest, estimated)" in res.detail
    assert not world["sheets"][TEST_SID].writes


def test_formula_in_hourly_cell_and_changed_link_are_never_overwritten(world):
    world["sheets"][TEST_SID].grid[1][29] = "=1+1"
    res = run(world)
    assert res.rows[0].status == "skipped" and "formula" in res.rows[0].detail
    assert world["sheets"][TEST_SID].grid[1][29] == "=1+1" and not world["sheets"][TEST_SID].writes


def test_hourly_headers_are_general_field_aliases_and_never_shared(world):
    """The seven test headers are exact aliases of the general lifetime/change fields. Once a
    sheet maps them (general sync owns those columns), the hourly test refuses to write."""
    ins = si.inspect_values([header_row()], [header_row()])
    cols = {c["letter"]: c for c in ins["columns"]}
    expected = {"AD": "lifetime_views", "AE": "lifetime_reach", "AF": "lifetime_interactions",
                "AG": "lifetime_captured_at", "AH": "views_change", "AI": "interactions_change",
                "AJ": "previous_captured_at"}
    for letter, f in expected.items():
        assert cols[letter]["proposed_field"] == f and cols[letter]["confidence"] == 1.0
        assert cols[letter]["protected_reason"] is None
    with world["sf"]() as db:
        src = db.scalar(select(m.SheetSource).where(m.SheetSource.spreadsheet_id == TEST_SID))
        db.add(m.ColumnMapping(source_id=src.id, column_index=29, column_letter="AD", header="Lifetime Views (latest)",
                               field="lifetime_views", write_policy="managed"))
        db.commit()
    res = run(world)
    assert res.status == "blocked" and "also a mapped column" in res.detail
    assert world["sheets"][TEST_SID].writes == []


# ------------------------------------------------------------------ worker integration
def test_worker_cycle_runs_hourly_test_and_failures_never_break_it(world):
    sheets = world["sheets"]
    factories = (lambda sid: sheets[sid], lambda sid: sheets[sid])
    cycle = wk.run_cycle(world["sf"], world["settings"], lambda t: Graph(t), now=NOW, sheets_factories=factories)
    assert cycle.status == "completed" and sheets[TEST_SID].writes

    def boom(sid):
        raise RuntimeError("unexpected")
    cycle = wk.run_cycle(world["sf"], world["settings"], lambda t: Graph(t), now=NOW + timedelta(hours=1),
                         sheets_factories=(boom, boom))
    assert cycle.status == "completed"
    with world["sf"]() as db:
        failed = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "sheet.hourly_test_sync",
                                                    m.AuditLog.outcome == "failed"))
        assert failed.details == {"spreadsheet_id": TEST_SID, "error": "RuntimeError"}


# ------------------------------------------------------------------ change since previous capture
def add_capture(world, at, values, statuses=None):
    """An earlier capture (any trigger) stored the normal way: one run + snapshots."""
    statuses = statuses or {}
    with world["sf"]() as db:
        media = db.scalar(select(m.Media).where(m.Media.shortcode == "REEL1"))
        run_ = m.SyncRun(account_id=media.account_id, trigger="scheduled_daily", status="success",
                         started_at=at, max_media=1000, pagination_complete=True)
        db.add(run_)
        db.flush()
        for metric, value in values.items():
            st = statuses.get(metric, m.SNAP_OK)
            db.add(m.MetricSnapshot(run_id=run_.id, account_id=media.account_id, media_id=media.id, metric=metric,
                                    value=value if st == m.SNAP_OK else None, status=st, period="lifetime",
                                    captured_at=at))
        db.commit()


def written(world):
    return dict(zip(["AD", "AE", "AF", "AG", "AH", "AI", "AJ"], row2(world)[29:36]))


def test_change_uses_most_recent_earlier_capture_and_keeps_negatives(world):
    add_capture(world, NOW - timedelta(hours=5), {"views": 50, "reach": 40, "total_interactions": 1})
    add_capture(world, NOW - timedelta(hours=2), {"views": 100, "reach": 80, "total_interactions": 9})
    run(world)   # current: views 120, reach 90, interactions 7
    assert written(world) == {"AD": 120, "AE": 90, "AF": 7, "AG": "2026-10-15 07:00 UTC",
                              "AH": 20, "AI": -2, "AJ": "2026-10-15 05:00 UTC"}   # 2 h interval, revision kept


def test_no_reach_change_column_exists():
    assert "reach_change" not in si.HOURLY_TEST_HEADERS.values()
    assert not any("reach" in h and "change" in h for h in si.HOURLY_TEST_HEADERS)
    assert not any("last hour" in h or "hourly" in h for h in si.HOURLY_TEST_HEADERS)


def test_missing_previous_value_for_one_metric_is_na_and_times_are_explicit(world):
    add_capture(world, NOW - timedelta(hours=1), {"views": 110, "total_interactions": None},
                statuses={"total_interactions": m.SNAP_MISSING})
    run(world)
    w = written(world)
    assert w["AH"] == 10 and w["AI"] == "n/a" and w["AJ"] == "2026-10-15 06:00 UTC"


def test_previous_captures_at_different_times_are_both_shown(world):
    add_capture(world, NOW - timedelta(hours=3), {"total_interactions": 5})
    add_capture(world, NOW - timedelta(hours=1), {"views": 110})
    run(world)
    w = written(world)
    assert (w["AH"], w["AI"]) == (10, 2)
    assert w["AJ"] == "views 2026-10-15 06:00 UTC; interactions 2026-10-15 04:00 UTC"


def test_missing_current_value_gives_na_lifetime_and_change(world):
    add_capture(world, NOW - timedelta(hours=1), {"views": 100, "reach": 80, "total_interactions": 5})
    run(world, {"reach": 90, "total_interactions": 7})   # Meta returned no views this time
    w = written(world)
    assert w["AD"] == "n/a" and w["AH"] == "n/a" and w["AI"] == 2


def test_old_four_column_headers_block_every_write(world):
    world["sheets"][TEST_SID].grid[0][29:36] = OLD_HEADERS + ["", "", ""]
    res = run(world)
    assert res.status == "blocked" and "missing from the header row" in res.detail
    assert world["sheets"][TEST_SID].writes == []
