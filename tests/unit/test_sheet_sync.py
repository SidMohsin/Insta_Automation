"""General automatic sheet sync (sheet_sync.py): one shared sheet with posts from several
accounts, different layout, discovery, lifetime/previous/change history, 7-day fill-blank,
formula protection, dry run, approval + global kill switch, read-back, retries, locks,
scheduling, RBAC and audit. Meta and Google are faked; nothing here touches a real API."""
import copy
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from insta_sync.errors import SheetsError
from insta_web import metric_history as mh
from insta_web import models as m
from insta_web import planner as pl
from insta_web import sheet_inspect as si
from insta_web import sheet_sync as ss
from insta_web import sources as src_svc
from insta_web import worker as wk
from insta_web.__main__ import migrate
from insta_web.app import create_app
from insta_web.db import make_engine, make_session_factory, utcnow
from insta_web.security import TokenCipher, generate_key
from insta_web.settings import Settings

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
SID, OTHER_SID = "SHAREDSHEET", "OTHERCLIENTSHEET"
TAB = "Posts"
HEADERS = ["Notes", "Post URL", "Brand", "Views (7 days)", "Lifetime Views (latest)", "Lifetime Interactions (latest)",
           "Views change since previous capture", "Interactions change since previous capture",
           "Lifetime captured at (UTC)", "Previous capture at (UTC)", "ER %", "Previous views"]
CHOICES = {1: "live_link", 2: "brand", 3: "views_7d", 4: "lifetime_views", 5: "lifetime_interactions",
           6: "views_change", 7: "interactions_change", 8: "lifetime_captured_at", 9: "previous_captured_at",
           11: "previous_views"}
LINKS = {
    3: "https://www.instagram.com/reel/ALPHA1/",            # account alpha (client A)
    4: "https://www.instagram.com/p/BETA22/",               # account beta  (client A)
    5: "https://www.instagram.com/reel/ALPHA1/?igsh=x",     # duplicate of row 3
    6: "not a link",
    7: "https://www.instagram.com/stories/someone/123/",    # unsupported
    8: "https://www.instagram.com/reel/GAMMA3/",            # client B's account -> other client
    9: "https://www.instagram.com/reel/NEWPOST1/",          # alpha post not indexed yet -> discovery
    10: "https://example.com/post",                        # external
}


def col_index(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


class FakeBook:
    """One tab. values/formulas grids share shape; reader + writer API."""

    def __init__(self, title="Shared Test Tracker"):
        self.title = title
        self.values = [["TEST TRACKER (dummy)"], list(HEADERS)]
        for r in range(3, 12):
            row = [""] * len(HEADERS)
            row[0], row[1], row[2] = "TEST", LINKS.get(r, ""), "Brand"
            row[10] = f"=F{r}/E{r}"
            self.values.append(row)
        self.formulas = copy.deepcopy(self.values)
        for r in range(2, len(self.values)):
            self.values[r][10] = "#DIV/0!"
        self.writes, self.reads = [], 0
        self.fail_write, self.lose = None, False

    def metadata(self):
        return {"title": self.title, "tabs": [{"title": TAB, "rows": 100, "cols": 20}]}

    def read_grid(self, tab, render):
        self.reads += 1
        return copy.deepcopy(self.formulas if render == "FORMULA" else self.values)

    def inspect_tab(self, tab):
        return si.inspect_values(self.read_grid(tab, "UNFORMATTED_VALUE"), self.read_grid(tab, "FORMULA"))

    def _rc(self, cell):
        mt = re.fullmatch(r"([A-Z]+)(\d+)", cell)
        return int(mt.group(2)) - 1, col_index(mt.group(1))

    def read_cells(self, tab, cells):
        out = {}
        for c in cells:
            r, k = self._rc(c)
            v = self.values[r][k] if r < len(self.values) and k < len(self.values[r]) else ""
            f = self.formulas[r][k] if r < len(self.formulas) and k < len(self.formulas[r]) else ""
            out[c] = (None if v == "" else v, f if isinstance(f, str) and f.startswith("=") else None)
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
            while len(self.values[r]) <= k:
                self.values[r].append("")
                self.formulas[r].append("")
            self.values[r][k] = v
            self.formulas[r][k] = v

    def cell(self, a1):
        r, k = self._rc(a1)
        return self.values[r][k] if k < len(self.values[r]) else ""


class Meta:
    """Fake Graph: per-account newest-first listings and per-media lifetime insights."""

    def __init__(self):
        self.listings = {}       # ig_user_id -> [media dict]
        self.insights = {}       # ig_media_id -> {metric: value}
        self.list_calls, self.insight_calls = [], []

    def factory(self, token):
        meta = self

        class G:
            def iter_media(self, ig, limit):
                meta.list_calls.append(ig)
                return iter(meta.listings.get(ig, [])[:limit])

            def get_media_insights(self, item):
                meta.insight_calls.append(item["id"])
                vals = meta.insights.get(item["id"], {})
                return [{"name": k, "period": "lifetime", "values": [{"value": v}]} for k, v in vals.items()], []

            def get_account(self, ig):
                return {"id": ig, "username": "x"}
        return G()


@pytest.fixture
def world(tmp_path):
    url = f"sqlite:///{(tmp_path / 's.db').as_posix()}"
    migrate(url)
    sf = make_session_factory(make_engine(url))
    key = generate_key()
    cipher = TokenCipher(key)
    meta = Meta()
    book, other_book = FakeBook(), FakeBook("Other Client Test")
    ids = {}
    with sf() as db:
        admin = m.User(email="admin@x.com", role="ADMIN")
        ca, cb = m.Client(name="Client A"), m.Client(name="Client B")
        db.add_all([admin, ca, cb])
        db.flush()
        ba, bb = m.Brand(client_id=ca.id, name="Brand"), m.Brand(client_id=cb.id, name="Other")
        db.add_all([ba, bb])
        db.flush()
        conn = m.MetaConnection(owner_user_id=admin.id, fb_user_id="fb", token_ciphertext=cipher.encrypt("TOKEN"),
                                granted_permissions=[], missing_permissions=[], status=m.ACTIVE)
        db.add(conn)
        db.flush()
        accs = {}
        for name, ig, client, brand in (("alpha", "IG_A", ca, ba), ("beta", "IG_B", ca, ba), ("gamma", "IG_C", cb, bb)):
            a = m.InstagramAccount(ig_user_id=ig, ig_username=name, page_id="p", connection_id=conn.id,
                                   client_id=client.id, brand_id=brand.id, enabled=True, status=m.ACTIVE)
            db.add(a)
            db.flush()
            accs[name] = a
            db.add(m.SyncRun(account_id=a.id, trigger="scheduled_daily", status="success", max_media=1000,
                             started_at=NOW - timedelta(hours=2), pagination_complete=True))
        posts = {"ALPHA1": ("alpha", NOW - timedelta(hours=170)), "BETA22": ("beta", NOW - timedelta(hours=30)),
                 "GAMMA3": ("gamma", NOW - timedelta(hours=30))}
        for sc, (acc, published) in posts.items():
            db.add(m.Media(account_id=accs[acc].id, ig_media_id=f"M_{sc}", shortcode=sc, media_type="VIDEO",
                           media_product_type="REELS", permalink=f"https://www.instagram.com/reel/{sc}/",
                           published_at=published, first_seen_at=published + timedelta(hours=1),
                           last_seen_at=NOW, is_available=True))
        db.commit()
        ids.update(admin=admin.id, ca=ca.id, cb=cb.id, alpha=accs["alpha"].id, beta=accs["beta"].id)
        # connect + map the shared sheet (client A) through the real services
        src = src_svc.create_source(db, admin, ca.id, SID, "Shared Test Tracker", TAB, book, allow_writes=True)
        src.plan_settings, src.auto_write_7d = {"window": "7d"}, False   # most tests cover a 7-day sheet
        src_svc.confirm_mapping(db, admin, src, CHOICES)
        other = src_svc.create_source(db, admin, cb.id, OTHER_SID, "Other Client Test", TAB, other_book,
                                      allow_writes=True)
        other.plan_settings, other.auto_write_7d = {"window": "7d"}, False
        src_svc.confirm_mapping(db, admin, other, {1: "live_link", 4: "lifetime_views"})
        ids.update(src=src.id, other=other.id)
    meta.insights.update({"M_ALPHA1": {"views": 100, "reach": 80, "total_interactions": 10},
                          "M_BETA22": {"views": 200, "reach": 150, "total_interactions": 20},
                          "M_GAMMA3": {"views": 999, "reach": 999, "total_interactions": 99},
                          "M_NEWPOST1": {"views": 5, "reach": 4, "total_interactions": 1}})
    meta.listings["IG_A"] = [
        {"id": "M_NEWPOST1", "media_type": "VIDEO", "media_product_type": "REELS",
         "permalink": "https://www.instagram.com/reel/NEWPOST1/", "timestamp": "2026-10-20T10:00:00+0000"},
        {"id": "M_ALPHA1", "media_type": "VIDEO", "media_product_type": "REELS",
         "permalink": "https://www.instagram.com/reel/ALPHA1/", "timestamp": "2026-10-13T10:00:00+0000"},
        {"id": "M_UNRELATED9", "media_type": "IMAGE", "media_product_type": "FEED",
         "permalink": "https://www.instagram.com/p/UNRELATED9/", "timestamp": "2026-10-12T10:00:00+0000"}]
    meta.insights["M_UNRELATED9"] = {"views": 1}
    settings = Settings(app_env="development", dev_login_enabled=True, database_url=url, session_secret="s" * 40,
                        token_encryption_key=key, sheets_write_enabled=False)
    return {"sf": sf, "cipher": cipher, "meta": meta, "book": book, "other_book": other_book, "ids": ids,
            "settings": settings, "url": url}


def sync(w, *, now=NOW, write_enabled=False, source="src", trigger="scheduled", reader_error=None):
    settings = Settings(**{**w["settings"].__dict__, "sheets_write_enabled": write_enabled})
    books = {SID: w["book"], OTHER_SID: w["other_book"]}

    def reader(sid):
        if reader_error:
            raise reader_error
        return books[sid]
    with w["sf"]() as db:
        src = db.get(m.SheetSource, w["ids"][source])
        return ss.run_source(db, src, cipher=w["cipher"], settings=settings, graph_factory=w["meta"].factory,
                             reader_factory=reader, writer_factory=lambda sid: books[sid], trigger=trigger, now=now)


def approve(w, source="src"):
    with w["sf"]() as db:
        src = db.get(m.SheetSource, w["ids"][source])
        src.sync_mode, src.write_approved_fingerprint = "write", src.header_fingerprint
        db.commit()


def items(w, run_id):
    with w["sf"]() as db:
        return {(i.row_number, i.field): (i.outcome, i.proposed_value, i.reason)
                for i in ss.run_items(db, run_id)}


# ------------------------------------------------------------------ dry run (safe default)
def test_new_sheet_defaults_and_dry_run_writes_nothing(world):
    with world["sf"]() as db:
        src = db.get(m.SheetSource, world["ids"]["src"])
        assert (src.sync_enabled, src.sync_interval_minutes, src.sync_mode, src.lifetime_policy, src.auto_write_7d) \
            == (False, 360, "dry_run", "refresh", False)
    run = sync(world)
    assert run.mode == "dry_run" and run.status == "completed" and world["book"].writes == []
    assert any("SHEETS_WRITE_ENABLED is off" in b for b in run.blocked_reasons)
    it = items(world, run.id)
    assert it[(3, "lifetime_views")][:2] == ("would_write", "100")
    assert it[(4, "lifetime_views")][:2] == ("would_write", "200")       # second account, same sheet
    with world["sf"]() as db:
        src = db.get(m.SheetSource, world["ids"]["src"])
        assert src.last_dry_run_at is not None and src.last_dry_run_fingerprint == src.header_fingerprint
        assert src.next_sync_at.replace(tzinfo=timezone.utc) == NOW + timedelta(hours=6)


def test_row_statuses_for_bad_links_and_isolation(world):
    run = sync(world)
    it = items(world, run.id)
    assert it[(5, None)][0] == "skipped" and "only the first row" in it[(5, None)][2]
    assert it[(6, None)] [0] == "unmatched" and it[(6, None)][2] == "invalid URL"
    assert "unsupported" in it[(7, None)][2]
    assert "another client" in it[(8, None)][2]                          # never written to client A's sheet
    assert it[(10, None)][2] == "not an Instagram link"
    assert not any(k[0] == 11 for k in it)                               # blank link row ignored
    assert run.counts["rows_matched"] == 3 and run.counts["rows_unmatched"] == 4


# ------------------------------------------------------------------ discovery
def test_new_link_is_discovered_without_adding_unrelated_posts(world):
    run = sync(world)
    assert world["meta"].list_calls == ["IG_A", "IG_B"]                  # client A's accounts only (not gamma)
    assert items(world, run.id)[(9, "lifetime_views")][:2] == ("would_write", "5")
    with world["sf"]() as db:
        assert db.scalar(select(m.Media).where(m.Media.shortcode == "NEWPOST1")) is not None
        # unrelated post is indexed internally but never targeted: no item mentions it
        assert not any(i.shortcode == "UNRELATED9" for i in ss.run_items(db, run.id))
        assert db.scalar(select(m.SyncRun).where(m.SyncRun.trigger == "discovery")).max_media == 50


def test_discovery_cooldown_and_retry(world):
    world["meta"].listings["IG_A"] = []                                  # not visible yet
    run = sync(world)
    assert "not found in the newest 50 posts" in items(world, run.id)[(9, None)][2]
    calls = len(world["meta"].list_calls)
    run = sync(world, now=NOW + timedelta(minutes=5))                    # inside cooldown: no new listing
    assert len(world["meta"].list_calls) == calls and "not discovered yet" in items(world, run.id)[(9, None)][2]
    world["meta"].listings["IG_A"] = [{"id": "M_NEWPOST1", "media_type": "VIDEO", "media_product_type": "REELS",
                                       "permalink": "https://www.instagram.com/reel/NEWPOST1/",
                                       "timestamp": "2026-10-20T10:00:00+0000"}]
    run = sync(world, now=NOW + timedelta(minutes=20))                   # cooldown over: found
    assert items(world, run.id)[(9, "lifetime_views")][0] == "would_write"


# ------------------------------------------------------------------ writes, history, policies
def test_write_mode_updates_only_matched_rows_and_mapped_cells(world):
    approve(world)
    run = sync(world, write_enabled=True)
    assert run.mode == "write" and run.status == "completed"
    b = world["book"]
    assert (b.cell("E3"), b.cell("F3"), b.cell("E4"), b.cell("F4"), b.cell("E9")) == (100, 10, 200, 20, 5)
    assert b.cell("I3") == "2026-10-20 17:30 IST"                      # client timezone (12:00 UTC)
    assert b.cell("G3") == "n/a" and b.cell("J3") == "n/a"               # no earlier capture yet
    assert b.formulas[2][10] == "=F3/E3"                                 # formula column untouched
    for r in (5, 6, 7, 8, 10, 11):                                       # unmatched/duplicate/blank rows untouched
        assert all(b.cell(f"{c}{r}") == "" for c in "DEFGHIJL")
    assert world["other_book"].writes == []
    assert run.counts["verified"] > 0 and not run.counts.get("failed")


def test_previous_current_change_history_and_negative_change(world):
    approve(world)
    sync(world, write_enabled=True)
    world["meta"].insights["M_ALPHA1"] = {"views": 130, "reach": 85, "total_interactions": 8}
    later = NOW + timedelta(hours=6)
    run = sync(world, write_enabled=True, now=later)
    b = world["book"]
    assert (b.cell("E3"), b.cell("G3"), b.cell("H3"), b.cell("L3")) == (130, 30, -2, 100)
    assert b.cell("J3") == "2026-10-20 17:30 IST" and b.cell("I3") == "2026-10-20 23:30 IST"
    with world["sf"]() as db:   # history preserved: both captures still stored
        media = db.scalar(select(m.Media).where(m.Media.shortcode == "ALPHA1"))
        n = db.scalar(select(func.count()).select_from(m.MetricSnapshot).where(
            m.MetricSnapshot.media_id == media.id, m.MetricSnapshot.metric == "views"))
        assert n == 2
        p = mh.pair(db, media.id, "views")
        assert (p.previous, p.current, p.change) == (100, 130, 30)
    assert items(world, run.id)[(3, "views_change")][2].startswith("change between captures")


def test_missing_metric_never_replaces_a_valid_cell(world):
    approve(world)
    sync(world, write_enabled=True)
    world["meta"].insights["M_ALPHA1"] = {"reach": 90}                   # Meta returns no views now
    run = sync(world, write_enabled=True, now=NOW + timedelta(hours=6))
    assert world["book"].cell("E3") == 100                               # previous valid value kept
    with world["sf"]() as db:
        media = db.scalar(select(m.Media).where(m.Media.shortcode == "ALPHA1"))
        statuses = {s.status for s in db.scalars(select(m.MetricSnapshot).where(
            m.MetricSnapshot.media_id == media.id, m.MetricSnapshot.metric == "views"))}
        assert m.SNAP_MISSING in statuses                                # recorded as missing, not 0
    assert items(world, run.id)[(3, "lifetime_views")][0] == "unchanged"


def test_lifetime_fill_blank_policy_preserves_existing_cells(world):
    world["book"].values[2][4] = 42                                      # E3 typed by a person
    with world["sf"]() as db:
        db.get(m.SheetSource, world["ids"]["src"]).lifetime_policy = "fill_blank"
        db.commit()
    approve(world)
    run = sync(world, write_enabled=True)
    assert world["book"].cell("E3") == 42 and world["book"].cell("E4") == 200
    assert "only fills blank cells" in items(world, run.id)[(3, "lifetime_views")][2]


def test_seven_day_fill_blank_only_and_auto_switch(world):
    approve(world)
    run = sync(world, write_enabled=True)          # ALPHA1 is 170 h old: this capture records the milestone
    it = items(world, run.id)
    assert "automatic writing of milestone values" in it[(3, "views_7d")][2] and world["book"].cell("D3") == ""
    assert "7-day window not reached" in it[(4, "views_7d")][2]
    with world["sf"]() as db:
        db.get(m.SheetSource, world["ids"]["src"]).auto_write_7d = True
        db.commit()
    world["book"].values[3][3] = "manual"                                # D4 already filled by a person
    sync(world, write_enabled=True, now=NOW + timedelta(hours=1))
    assert world["book"].cell("D3") == 100                               # genuine 7-day value, blank cell
    assert world["book"].cell("D4") == "manual"                          # never overwritten
    world["meta"].insights["M_ALPHA1"] = {"views": 500}
    sync(world, write_enabled=True, now=NOW + timedelta(hours=7))
    assert world["book"].cell("D3") == 100                               # 7-day value is never refreshed


def test_formula_in_target_cell_is_never_written(world):
    world["book"].formulas[2][4] = "=1+1"
    world["book"].values[2][4] = 2
    approve(world)
    run = sync(world, write_enabled=True)
    assert world["book"].formulas[2][4] == "=1+1"
    assert items(world, run.id)[(3, "lifetime_views")][2] == "cell contains a formula; never written"


# ------------------------------------------------------------------ safety switches
def test_approval_never_bypasses_the_global_kill_switch(world):
    approve(world)
    run = sync(world, write_enabled=False)
    assert run.mode == "dry_run" and world["book"].writes == []


def test_header_change_blocks_and_requires_remapping(world):
    approve(world)
    world["book"].values[1][4] = "Views today"
    run = sync(world, write_enabled=True)
    assert run.status == "blocked" and "header row changed" in run.error_summary and world["book"].writes == []
    with world["sf"]() as db:
        assert db.get(m.SheetSource, world["ids"]["src"]).status == "drifted"


def test_approval_rules(world):
    with world["sf"]() as db:
        src = db.get(m.SheetSource, world["ids"]["src"])
        assert any("Run a test" in b for b in ss.approval_blockers(src, NOW))
    sync(world)
    with world["sf"]() as db:
        src = db.get(m.SheetSource, world["ids"]["src"])
        assert ss.approval_blockers(src, NOW) == []
        assert ss.approval_blockers(src, NOW + timedelta(days=8))        # stale dry run
        src.protected = True                                              # "Allow writes" off
        assert any("Writes are not allowed" in b for b in ss.approval_blockers(src, NOW))
        src.protected = False
        src.sync_mode, src.write_approved_fingerprint = "write", "OTHER"
        assert any("different header layout" in b for b in ss.write_blockers(Settings(sheets_write_enabled=True), src))


# ------------------------------------------------------------------ failures, retries, idempotency
def test_idempotent_rerun_writes_nothing(world):
    approve(world)
    sync(world, write_enabled=True)
    n = len(world["book"].writes)
    run = sync(world, write_enabled=True, now=NOW + timedelta(minutes=10))   # fresh data, same values
    assert len(world["book"].writes) == n and run.counts.get("verified", 0) == 0


def test_write_failure_then_safe_retry(world):
    approve(world)
    world["book"].fail_write = SheetsError("Google rate limit", status=429, kind="rate_limit")
    run = sync(world, write_enabled=True)
    assert run.status == "failed" and run.counts["failed"] > 0 and world["book"].cell("E3") == ""
    run = sync(world, write_enabled=True, now=NOW + timedelta(hours=6))
    assert run.status == "completed" and world["book"].cell("E3") == 100


def test_read_back_mismatch_is_reported(world):
    approve(world)
    world["book"].lose = True
    run = sync(world, write_enabled=True)
    assert run.counts.get("verify_failed", 0) > 0 and run.status in ("failed", "partial")


def test_link_changed_during_sync_is_not_written(world):
    approve(world)
    original = world["book"].read_cells

    def swap(tab, cells):
        world["book"].values[2][1] = "https://www.instagram.com/reel/BETA22/"
        world["book"].read_cells = original
        return original(tab, cells)
    world["book"].read_cells = swap
    run = sync(world, write_enabled=True)
    assert world["book"].cell("E3") == "" and "post link changed" in items(world, run.id)[(3, "lifetime_views")][2]


def test_account_needing_reconnect_is_reported_not_guessed(world):
    with world["sf"]() as db:
        db.get(m.InstagramAccount, world["ids"]["beta"]).status = m.NEEDS_REAUTH
        db.commit()
    run = sync(world)
    assert "account access unavailable" in items(world, run.id)[(4, None)][2]


# ------------------------------------------------------------------ locks
def test_lock_prevents_overlap_and_is_released_after_errors(world):
    with world["sf"]() as db:
        assert ss.acquire_lock(db, world["ids"]["src"], "other-worker", NOW)
    assert sync(world) is None                                           # busy: no run, no writes
    with world["sf"]() as db:
        ss.release_lock(db, world["ids"]["src"], "other-worker")
    run = sync(world, reader_error=RuntimeError("boom"))
    assert run.status == "failed" and "RuntimeError" in run.error_summary
    with world["sf"]() as db:
        src = db.get(m.SheetSource, world["ids"]["src"])
        assert src.sync_lock_holder is None and src.last_sync_status == "failed"
    assert sync(world).status == "completed"                             # lock was released


def test_expired_lock_is_taken_over(world):
    with world["sf"]() as db:
        assert ss.acquire_lock(db, world["ids"]["src"], "crashed", NOW - timedelta(hours=1))
    assert sync(world) is not None


# ------------------------------------------------------------------ scheduling (worker)
@pytest.mark.parametrize("interval", [360, 1440])
def test_worker_runs_each_sheet_on_its_interval(world, interval):
    with world["sf"]() as db:
        src = db.get(m.SheetSource, world["ids"]["src"])
        src.sync_enabled, src.sync_interval_minutes, src.next_sync_at = True, interval, NOW
        db.commit()
    books = {SID: world["book"], OTHER_SID: world["other_book"]}
    factories = (lambda sid: books[sid], lambda sid: books[sid])

    def cycle(at):
        wk.run_cycle(world["sf"], world["settings"], world["meta"].factory, now=at, sheets_factories=factories)
        with world["sf"]() as db:
            return db.scalar(select(func.count()).select_from(m.SheetSyncRun).where(
                m.SheetSyncRun.source_id == world["ids"]["src"]))
    assert cycle(NOW) == 1
    assert cycle(NOW + timedelta(hours=1)) == 1                          # not due yet
    assert cycle(NOW + timedelta(minutes=interval - 1)) == 1
    assert cycle(NOW + timedelta(minutes=interval)) == 2                 # due
    with world["sf"]() as db:   # the disabled other-client sheet was never synced
        assert db.scalar(select(func.count()).select_from(m.SheetSyncRun).where(
            m.SheetSyncRun.source_id == world["ids"]["other"])) == 0


def test_one_failing_sheet_does_not_stop_others(world):
    with world["sf"]() as db:
        for key in ("src", "other"):
            s = db.get(m.SheetSource, world["ids"][key])
            s.sync_enabled, s.next_sync_at = True, NOW
        db.commit()

    def reader(sid):
        if sid == SID:
            raise SheetsError("Google 503", status=503, kind="api")
        return world["other_book"]
    with world["sf"]() as db:
        res = ss.run_due(db, cipher=world["cipher"], settings=world["settings"], graph_factory=world["meta"].factory,
                         reader_factory=reader, writer_factory=lambda sid: world["other_book"], now=NOW)
    assert {r["source_id"]: r["status"] for r in res} == {world["ids"]["src"]: "failed",
                                                          world["ids"]["other"]: "completed"}


# ------------------------------------------------------------------ web: RBAC, audit, approval flow
def csrf_of(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def web(world, email, role, member_of=None):
    books = {SID: world["book"], OTHER_SID: world["other_book"]}

    def book(sid):                       # stored ids, or a full sheet URL typed into the connect form
        return books.get(sid) or books[si.parse_spreadsheet_ref(sid)]
    app = create_app(world["settings"], session_factory=world["sf"], graph_factory=world["meta"].factory,
                     sheets_reader_factory=book, sheets_writer_factory=book)
    c = TestClient(app)
    c.post("/dev/login", data={"email": email, "role": role, "csrf_token": csrf_of(c.get("/dev/login").text)})
    if member_of:
        with world["sf"]() as db:
            uid = db.scalar(select(m.User.id).where(m.User.email == email))
            db.add(m.ClientMembership(user_id=uid, client_id=world["ids"][member_of]))
            db.commit()
    return c, csrf_of(c.get("/").text)


def test_web_settings_sync_now_approval_and_audit(world):
    c, csrf = web(world, "admin@x.com", "ADMIN")
    sid = world["ids"]["src"]
    page = c.get(f"/sources/{sid}/advanced").text
    assert "Automatic sync" in page and "Runs are dry runs" in page and "SHEETS_WRITE_ENABLED is off" in page
    r = c.post(f"/sources/{sid}/approve-writes", data={"csrf_token": csrf})
    assert "cannot be approved yet" in r.text                            # no dry run yet
    r = c.post(f"/sources/{sid}/sync-settings", data={"csrf_token": csrf, "sync_enabled": "1",
                                                      "sync_interval_minutes": "1440", "lifetime_policy": "refresh"})
    assert "settings saved" in r.text
    assert "Choose a valid" in c.post(f"/sources/{sid}/sync-settings", data={
        "csrf_token": csrf, "sync_interval_minutes": "7", "lifetime_policy": "refresh"}).text
    r = c.post(f"/sources/{sid}/sync-now", data={"csrf_token": csrf})
    assert "Nothing was written to the sheet" in r.text and "would write" in r.text
    r = c.post(f"/sources/{sid}/approve-writes", data={"csrf_token": csrf})
    assert "Writes approved" in r.text and "Still blocked" in r.text   # global switch still off
    # re-confirming the mapping withdraws the approval
    r = c.post(f"/sources/{sid}/mapping", data={"csrf_token": csrf, **{f"field_{k}": v for k, v in CHOICES.items()}})
    assert "Write approval was withdrawn" in r.text
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        assert (src.sync_enabled, src.sync_interval_minutes, src.sync_mode) == (True, 1440, "dry_run")
        actions = [a for (a,) in db.execute(select(m.AuditLog.action).order_by(m.AuditLog.id))]
        for a in ("sheet.sync_settings", "sheet.sync", "sheet.write_approved", "sheet.write_revoked"):
            assert a in actions
    assert world["book"].writes == []


def test_worker_sets_up_own_client_sheet_but_never_another_clients(world):
    """Workers keep the sheets: a member of the client can configure and dry-run its sheet, but
    only a manager/admin approves writes; everything of another client stays invisible (404)."""
    c, csrf = web(world, "cr@x.com", "CREATOR", member_of="ca")
    sid = world["ids"]["src"]
    page = c.get(f"/sources/{sid}/advanced").text
    assert "Sync now" in page and "Save sync settings" in page and "ask a manager or admin to review it" in page
    assert "Approve writes for this sheet</button>" not in page
    r = c.post(f"/sources/{sid}/sync-settings", data={"csrf_token": csrf, "sync_enabled": "1",
                                                      "sync_interval_minutes": "360", "lifetime_policy": "refresh"})
    assert "settings saved" in r.text
    r = c.post(f"/sources/{sid}/sync-now", data={"csrf_token": csrf})
    assert r.status_code == 200 and "Test run" in r.text
    run_id = int(re.search(r"Test run #(\d+)", r.text).group(1))
    assert c.post(f"/sources/{sid}/approve-writes", data={"csrf_token": csrf}).status_code == 404
    mgr, mcsrf = web(world, "mgr@x.com", "STUDIO_MANAGER", member_of="ca")
    assert "Writes approved" in mgr.post(f"/sources/{sid}/approve-writes", data={"csrf_token": mcsrf}).text
    with world["sf"]() as db:
        a = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "sheet.write_approved"))
        assert a.actor_user_id == db.scalar(select(m.User.id).where(m.User.email == "mgr@x.com"))
    assert "Filling is paused" in c.post(f"/sources/{sid}/revoke-writes",
                                                          data={"csrf_token": csrf}).text   # anyone may stop writes
    other = world["ids"]["other"]
    for path in (f"/sources/{other}/sync-now", f"/sources/{other}/sync-settings", f"/sources/{other}/approve-writes",
                 f"/sources/{other}/add-columns", f"/sources/{other}/mapping"):
        assert c.post(path, data={"csrf_token": csrf}).status_code == 404
    assert c.get(f"/sources/{other}").status_code == 404
    assert c.post("/sources/validate", data={"csrf_token": csrf, "client_id": world["ids"]["cb"],
                                             "sheet": OTHER_SID}).status_code == 404
    c2, _ = web(world, "cb@x.com", "CREATOR", member_of="cb")
    assert c2.get(f"/sheet-syncs/{run_id}").status_code == 404
    assert world["book"].writes == []                                     # global switch still off


# ------------------------------------------------------------------ history semantics, timing, tabs, health
def test_non_comparable_and_single_capture_history(world):
    with world["sf"]() as db:
        media = db.scalar(select(m.Media).where(m.Media.shortcode == "BETA22"))
        r1, r2 = (m.SyncRun(account_id=media.account_id, trigger="manual_ingest", status="success", max_media=1,
                            started_at=NOW, pagination_complete=False) for _ in range(2))
        db.add_all([r1, r2])
        db.flush()
        assert mh.pair(db, media.id, "views").reason == "no successful capture yet"
        db.add(m.MetricSnapshot(run_id=r1.id, account_id=media.account_id, media_id=media.id, metric="views",
                                value=50, status=m.SNAP_OK, period="day", captured_at=NOW - timedelta(hours=2)))
        db.add(m.MetricSnapshot(run_id=r2.id, account_id=media.account_id, media_id=media.id, metric="views",
                                value=60, status=m.SNAP_OK, period="lifetime", captured_at=NOW - timedelta(hours=1)))
        db.commit()
        p = mh.pair(db, media.id, "views")
        assert p.current == 60 and p.previous == 50 and p.change is None and "not comparable" in p.reason


def test_post_first_seen_too_late_never_gets_a_7_day_value(world):
    with world["sf"]() as db:
        media = db.scalar(select(m.Media).where(m.Media.shortcode == "BETA22"))
        media.published_at, media.first_seen_at = NOW - timedelta(hours=300), NOW - timedelta(hours=10)
        db.commit()
    run = sync(world)
    assert "a 7-day value cannot exist" in items(world, run.id)[(4, "views_7d")][2]


def test_second_tab_of_same_spreadsheet_is_independent(world):
    tab2 = FakeBook()
    tab2.values[2][1] = "https://www.instagram.com/p/BETA22/"
    tab2.formulas[2][1] = tab2.values[2][1]
    with world["sf"]() as db:
        admin = db.get(m.User, world["ids"]["admin"])
        with pytest.raises(src_svc.SourceError):                         # same tab twice is refused
            src_svc.create_source(db, admin, world["ids"]["ca"], SID, "Shared", TAB, tab2, allow_writes=True)
        db.rollback()
        s2 = src_svc.create_source(db, admin, world["ids"]["ca"], SID, "Shared", "Second tab", tab2,
                                   allow_writes=True)
        s2.plan_settings = {"window": "7d"}
        src_svc.confirm_mapping(db, admin, s2, CHOICES)
        s2.sync_mode, s2.write_approved_fingerprint = "write", s2.header_fingerprint
        db.commit()
        settings = Settings(**{**world["settings"].__dict__, "sheets_write_enabled": True})
        ss.run_source(db, s2, cipher=world["cipher"], settings=settings, graph_factory=world["meta"].factory,
                      reader_factory=lambda sid: tab2, writer_factory=lambda sid: tab2, now=NOW)
    assert tab2.cell("E3") == 200 and world["book"].writes == []         # only the synced tab changed


def test_health_reports_failed_and_overdue_syncs(world):
    from insta_web import health
    with world["sf"]() as db:
        src = db.get(m.SheetSource, world["ids"]["src"])
        src.sync_enabled, src.next_sync_at = True, NOW - timedelta(hours=5)
        db.commit()
        admin = db.get(m.User, world["ids"]["admin"])
        msgs = [a.message for a in health.alerts(db, admin, now=NOW)]
        assert any("overdue" in x for x in msgs)
    sync(world, reader_error=SheetsError("Google 503", status=503, kind="api"))
    with world["sf"]() as db:
        admin = db.get(m.User, world["ids"]["admin"])
        msgs = [a.message for a in health.alerts(db, admin, now=NOW)]
        assert any("Automatic sync" in x and "failed" in x for x in msgs)


def test_media_page_shows_previous_current_change(world):
    approve(world)
    sync(world, write_enabled=True)
    world["meta"].insights["M_ALPHA1"] = {"views": 130, "reach": 85, "total_interactions": 8}
    sync(world, write_enabled=True, now=NOW + timedelta(hours=6))
    c, _ = web(world, "admin@x.com", "ADMIN")
    page = c.get(f"/accounts/{world['ids']['alpha']}/media").text
    assert "Change since previous capture" in page and "+30" in page and "-2" in page


# ------------------------------------------------------------------ add missing columns
def test_add_missing_columns_appends_headers_and_maps_them(world):
    """Sheet with only link + 7-day columns: headers are added after the last used column,
    nothing else changes, and the new columns are mapped (approval withdrawn)."""
    with world["sf"]() as db:
        admin = db.get(m.User, world["ids"]["admin"])
        src = db.get(m.SheetSource, world["ids"]["other"])                   # maps only B (link) + E
        src.sync_mode, src.write_approved_fingerprint = "write", src.header_fingerprint
        db.commit()
        before = copy.deepcopy(world["other_book"].values)
        settings = Settings(**{**world["settings"].__dict__, "sheets_write_enabled": True})
        cells = ss.add_columns(db, src, admin, ["lifetime_interactions", "views_change"], settings,
                               world["other_book"], world["other_book"])
        assert cells == ["M2", "N2"]                                       # after the last used column (L)
        b = world["other_book"]
        assert (b.cell("M2"), b.cell("N2")) == ("Lifetime Interactions (latest)", "Views Change Since Previous Capture")
        assert [row[:12] for row in b.values] == [row[:12] for row in before]   # existing cells untouched
        maps = {mp.column_letter: mp.field for mp in src_svc.mappings(db, src.id).values()}
        assert maps["M"] == "lifetime_interactions" and maps["N"] == "views_change" and maps["B"] == "live_link"
        assert db.get(m.SheetSource, src.id).status == "mapped"


def test_add_columns_needs_write_permission_and_empty_cells(world):
    with world["sf"]() as db:
        admin = db.get(m.User, world["ids"]["admin"])
        src = db.get(m.SheetSource, world["ids"]["other"])
        with pytest.raises(ss.SetupError, match="SHEETS_WRITE_ENABLED is off"):
            ss.add_columns(db, src, admin, ["lifetime_reach"], world["settings"], world["other_book"],
                           world["other_book"])
        settings = Settings(**{**world["settings"].__dict__, "sheets_write_enabled": True})
        with pytest.raises(ss.SetupError, match="writes have not been approved"):   # approval needed
            ss.add_columns(db, src, admin, ["lifetime_reach"], settings, world["other_book"], world["other_book"])
        src.sync_mode, src.write_approved_fingerprint = "write", src.header_fingerprint
        with pytest.raises(ss.SetupError, match="Already mapped"):
            ss.add_columns(db, src, admin, ["lifetime_views"], settings, world["other_book"], world["other_book"])
        src.protected = True                                              # "Allow writes" off
        with pytest.raises(ss.SetupError, match="Writes are not allowed"):
            ss.add_columns(db, src, admin, ["lifetime_reach"], settings, world["other_book"], world["other_book"])
    assert world["other_book"].writes == []


def test_add_columns_route_withdraws_approval(world):
    approve(world, "other")
    books = {SID: world["book"], OTHER_SID: world["other_book"]}
    settings = Settings(**{**world["settings"].__dict__, "sheets_write_enabled": True})
    app = create_app(settings, session_factory=world["sf"], graph_factory=world["meta"].factory,
                     sheets_reader_factory=lambda sid: books[sid], sheets_writer_factory=lambda sid: books[sid])
    c = TestClient(app)
    c.post("/dev/login", data={"email": "cb@x.com", "role": "CREATOR", "csrf_token": csrf_of(c.get("/dev/login").text)})
    with world["sf"]() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == "cb@x.com"))
        db.add(m.ClientMembership(user_id=uid, client_id=world["ids"]["cb"]))
        db.commit()
    csrf = csrf_of(c.get("/").text)
    r = c.post(f"/sources/{world['ids']['other']}/add-columns", data={"csrf_token": csrf, "add_lifetime_reach": "1"})
    assert "Added and mapped 1 column(s)" in r.text and "approve writes again" in r.text
    with world["sf"]() as db:
        assert db.get(m.SheetSource, world["ids"]["other"]).sync_mode == "dry_run"
        assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "sheet.columns_added")) is not None


def test_top_posts_page_renders_for_members_only(world):
    approve(world)
    sync(world, write_enabled=True)                                       # captures values for linked posts
    c, _ = web(world, "cr@x.com", "CREATOR", member_of="ca")
    page = c.get("/reports?view=top&sort=views_lifetime").text
    assert "Top posts" in page and "@beta" in page and "@alpha" in page and "@gamma" not in page
    table = page.split("<th>#</th>", 1)[1]
    assert table.index("@beta") < table.index("@alpha")                   # 200 views ranks above 100
    assert "Nothing to rank yet" in c.get("/reports?view=top&sort=views_7d&account_id=999").text


# ------------------------------------------------------------------ "Allow writes to this sheet"
def test_connected_sheets_are_read_only_even_if_old_test_copy_field_is_posted(world):
    c, csrf = web(world, "cr@x.com", "CREATOR", member_of="ca")
    r = c.post("/sources", data={"csrf_token": csrf, "client_id": world["ids"]["ca"], "title": "Shared",
                                 "spreadsheet_id": f"https://docs.google.com/spreadsheets/d/{SID}/edit",
                                 "tab": "Second tab", "is_test_copy": "1"})
    assert r.status_code == 200 and "Step 1: check the columns" in r.text          # simple page, step 1
    sid2 = int(re.search(r'action="/sources/(\d+)/use-suggested"', r.text).group(1))
    assert "read-only (never written)" in c.get(f"/sources/{sid2}/advanced").text
    with world["sf"]() as db:
        src = db.scalar(select(m.SheetSource).where(m.SheetSource.tab_name == "Second tab"))
        assert src.protected and not src.writes_allowed
        legacy = db.get(m.SheetSource, world["ids"]["src"])
        legacy.is_test_copy, legacy.protected = True, True               # old label grants nothing
        assert any("Writes are not allowed" in b for b in ss.write_blockers(Settings(sheets_write_enabled=True), legacy))


def test_only_managers_allow_writes_and_turning_off_withdraws_approval(world):
    sid = world["ids"]["src"]
    with world["sf"]() as db:
        db.get(m.SheetSource, sid).protected = True                      # start read-only
        db.commit()
    cr, csrf = web(world, "cr@x.com", "CREATOR", member_of="ca")
    page = cr.get(f"/sources/{sid}/advanced").text
    assert "Allow writes to this sheet" in page and "Ask a manager" in page and 'name="allow"' not in page
    assert cr.post(f"/sources/{sid}/allow-writes", data={"csrf_token": csrf, "allow": "1"}).status_code == 404
    mgr, mcsrf = web(world, "mgr@x.com", "STUDIO_MANAGER", member_of="ca")
    r = mgr.post(f"/sources/{sid}/allow-writes", data={"csrf_token": mcsrf, "allow": "1"})
    assert "Writes are allowed for this sheet" in r.text
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        assert src.writes_allowed and src.sync_mode == "dry_run"          # allowing approves nothing
        assert any("writes have not been approved" in b for b in ss.write_blockers(Settings(sheets_write_enabled=True), src))
    sync(world)                                                          # dry run, then approval
    assert cr.post(f"/sources/{sid}/approve-writes", data={"csrf_token": csrf}).status_code == 404
    assert "Writes approved" in mgr.post(f"/sources/{sid}/approve-writes", data={"csrf_token": mcsrf}).text
    r = mgr.post(f"/sources/{sid}/allow-writes", data={"csrf_token": mcsrf, "allow": "0"})
    assert "no longer allowed" in r.text
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        assert not src.writes_allowed and src.sync_mode == "dry_run" and src.write_approved_fingerprint is None
        actions = [a for (a,) in db.execute(select(m.AuditLog.action).order_by(m.AuditLog.id))]
        assert actions.index("sheet.writes_allowed") < actions.index("sheet.write_approved") \
            < actions.index("sheet.write_revoked") < actions.index("sheet.writes_disallowed")
    run = sync(world, write_enabled=True)
    assert run.mode == "dry_run" and world["book"].writes == []          # nothing written once off


# ------------------------------------------------------------------ Sync now in the background
def test_sync_now_runs_in_background_and_refuses_duplicates(world):
    c, csrf = web(world, "admin@x.com", "ADMIN")
    sid = world["ids"]["src"]
    with world["sf"]() as db:                                            # a sync already holds the sheet
        assert ss.acquire_lock(db, sid, "worker", utcnow())
    r = c.post(f"/sources/{sid}/sync-now", data={"csrf_token": csrf})
    assert "being synchronized right now" in r.text
    with world["sf"]() as db:
        assert db.scalar(select(m.SheetSyncRun.id).where(m.SheetSyncRun.source_id == sid)) is None
        ss.release_lock(db, sid, "worker")
    r = c.post(f"/sources/{sid}/sync-now", data={"csrf_token": csrf})   # TestClient runs the task inline
    assert "Sync started" in r.text and "Nothing was written to the sheet" in r.text
    with world["sf"]() as db:
        run = db.scalar(select(m.SheetSyncRun).where(m.SheetSyncRun.source_id == sid))
        src = db.get(m.SheetSource, sid)
        assert run.status == "completed" and run.trigger == "manual" and src.sync_lock_holder is None


def test_interrupted_run_is_reported_not_left_running(world):
    sid = world["ids"]["src"]
    with world["sf"]() as db:
        started = ss.start_run(db, db.get(m.SheetSource, sid), trigger="manual", now=utcnow() - timedelta(hours=1))
    c, _ = web(world, "admin@x.com", "ADMIN")
    page = c.get(f"/sheet-syncs/{started.run_id}").text                  # process died: lock expired
    assert "stopped without finishing" in page and 'http-equiv="refresh"' not in page
    assert sync(world, now=utcnow()).status == "completed"               # next sync takes over
    with world["sf"]() as db:
        old = db.get(m.SheetSyncRun, started.run_id)
        assert old.status == "failed" and old.error_summary == ss.INTERRUPTED


def test_running_page_refreshes_itself(world):
    sid = world["ids"]["src"]
    with world["sf"]() as db:
        started = ss.start_run(db, db.get(m.SheetSource, sid), trigger="manual")
    c, _ = web(world, "admin@x.com", "ADMIN")
    page = c.get(f"/sheet-syncs/{started.run_id}").text
    assert "Running in the background" in page and 'http-equiv="refresh"' in page


@pytest.mark.parametrize("missing", ["global switch", "approval", "header fingerprint", "allow writes", "mapping"])
def test_allow_writes_never_bypasses_any_other_gate(world, missing):
    """Allow writes is necessary, never sufficient: drop any one gate and the sync stays a dry
    run that writes nothing (the same rules guard manual apply and Add missing columns)."""
    sync(world)                                                          # successful dry run
    approve(world)
    with world["sf"]() as db:
        src = db.get(m.SheetSource, world["ids"]["src"])
        assert src.writes_allowed
        if missing == "approval":
            src.sync_mode, src.write_approved_fingerprint = "dry_run", None
        elif missing == "header fingerprint":
            src.write_approved_fingerprint = "approved-for-an-older-header"
        elif missing == "allow writes":
            src.protected = True
        elif missing == "mapping":
            src.status = "drifted"
        db.commit()
        blockers = ss.write_blockers(Settings(sheets_write_enabled=missing != "global switch"), src)
        assert len(blockers) == 1                                        # exactly the dropped gate
    run = sync(world, write_enabled=missing != "global switch")
    assert run.mode == "dry_run" and world["book"].writes == []


def test_all_gates_open_writes_positive_control(world):
    sync(world)
    approve(world)
    run = sync(world, write_enabled=True)
    assert run.mode == "write" and world["book"].writes                  # the gates above are real


# ------------------------------------------------------------------ 7 / 30 / 90-day milestones (per-sheet age)
def age_post(w, shortcode, hours):
    """Make a post `hours` old at NOW, first seen one hour after publishing (stored media row and the
    fake Instagram listing, which discovery reads publish times from)."""
    for items_ in w["meta"].listings.values():
        for it in items_:
            if it["id"] == f"M_{shortcode}":
                it["timestamp"] = (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    with w["sf"]() as db:
        media = db.scalar(select(m.Media).where(m.Media.shortcode == shortcode))
        media.published_at = NOW - timedelta(hours=hours)
        media.first_seen_at = media.published_at + timedelta(hours=1)
        db.commit()


def set_window(w, window, auto=True):
    with w["sf"]() as db:
        src = db.get(m.SheetSource, w["ids"]["src"])
        src.plan_settings, src.auto_write_7d = {"window": window}, auto
        db.commit()


def test_new_sheets_default_to_30_days_written_automatically(world):
    with world["sf"]() as db:
        admin = db.get(m.User, world["ids"]["admin"])
        src = src_svc.create_source(db, admin, world["ids"]["ca"], SID, "Shared", "Fresh tab", FakeBook())
        assert pl.effective_settings(src)["window"] == "30d" and src.auto_write_7d and not src.writes_allowed


def test_30_day_sheet_writes_the_30_day_value_once(world):
    age_post(world, "ALPHA1", 725)                                       # 30 days + 5 h
    age_post(world, "BETA22", 170)                                       # 7 days: not 30 yet
    set_window(world, "30d")
    sync(world)
    approve(world)
    run = sync(world, write_enabled=True, now=NOW + timedelta(minutes=5))
    it = items(world, run.id)
    assert world["book"].cell("D3") == 100 and "30-day value" in it[(3, "views_7d")][2]
    assert world["book"].cell("D4") == "" and "30-day window not reached" in it[(4, "views_7d")][2]
    with world["sf"]() as db:
        rows = db.execute(select(m.Milestone.milestone, m.Milestone.is_late).join(m.Media)
                          .where(m.Media.shortcode == "ALPHA1")).all()
        assert set(rows) == {("7d", True), ("30d", False)}               # the 7-day one is late (unused)
    world["meta"].insights["M_ALPHA1"] = {"views": 999, "reach": 1, "total_interactions": 1}
    sync(world, write_enabled=True, now=NOW + timedelta(hours=3))
    assert world["book"].cell("D3") == 100                               # written once, never refreshed


def test_7_day_sheet_never_uses_the_30_day_value(world):
    age_post(world, "ALPHA1", 725)
    set_window(world, "7d")
    sync(world)
    approve(world)
    run = sync(world, write_enabled=True, now=NOW + timedelta(minutes=5))
    assert world["book"].cell("D3") == ""                                # its 7-day capture is late: excluded
    assert "late value available" in items(world, run.id)[(3, "views_7d")][2]


def add_90_day_column(w):
    """Append a 'Views – at 90 days' column and map it (re-inspect + confirm, like the web flow)."""
    book = w["book"]
    for grid in (book.values, book.formulas):
        for r, row in enumerate(grid):
            row.append("Views – at 90 days" if r == 1 else "")
    with w["sf"]() as db:
        src = db.get(m.SheetSource, w["ids"]["src"])
        src_svc.inspect_source(db, src, book)
        src_svc.confirm_mapping(db, db.get(m.User, w["ids"]["admin"]), src, {**CHOICES, len(HEADERS): "views_90d"})
    return si.col_letter(len(HEADERS) + 1)


def test_90_day_column_is_written_once_at_90_days(world):
    col = add_90_day_column(world)
    age_post(world, "ALPHA1", 2165)                                      # 90 days + 5 h
    age_post(world, "BETA22", 725)                                       # 30 days: no 90-day value yet
    set_window(world, "30d")
    sync(world)
    approve(world)
    run = sync(world, write_enabled=True, now=NOW + timedelta(minutes=5))
    it = items(world, run.id)
    assert world["book"].cell(f"{col}3") == 100 and "90-day value" in it[(3, "views_90d")][2]
    assert world["book"].cell(f"{col}4") == "" and "90-day window not reached" in it[(4, "views_90d")][2]
    assert world["book"].cell("D4") == 200                               # its 30-day value, same run


def test_changing_the_age_withdraws_approval_and_1_day_needs_test_mode(world, monkeypatch):
    c, csrf = web(world, "admin@x.com", "ADMIN")
    sid = world["ids"]["src"]
    sync(world)
    approve(world)
    form = {"csrf_token": csrf, "sync_interval_minutes": "360", "lifetime_policy": "refresh", "auto_write_7d": "1"}
    assert "1 day (testing only)" not in c.get(f"/sources/{sid}").text
    r = c.post(f"/sources/{sid}/sync-settings", data={**form, "value_window": "1d"})
    assert "Choose a valid measurement age" in r.text
    r = c.post(f"/sources/{sid}/sync-settings", data={**form, "value_window": "30d"})
    assert "Write approval was withdrawn (measurement age changed)" in r.text
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        assert pl.effective_settings(src)["window"] == "30d" and src.sync_mode == "dry_run"
        assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "sheet.write_revoked")).details["reason"] \
            == "measurement age changed"
    r = c.post(f"/sources/{sid}/plan-settings", data={"csrf_token": csrf, "reach_metric": "reach",
                                                      "engagement_metric": "total_interactions"})
    with world["sf"]() as db:                                            # other settings form keeps the age
        assert pl.effective_settings(db.get(m.SheetSource, sid))["window"] == "30d"
    monkeypatch.setenv("ALLOW_TEST_WINDOWS", "1")
    assert "1 day (testing only)" in c.get(f"/sources/{sid}").text
    assert "Write approval was withdrawn" not in c.post(f"/sources/{sid}/sync-settings",
                                                        data={**form, "value_window": "1d"}).text  # not approved now


def test_1_day_test_window_end_to_end(world, monkeypatch):
    monkeypatch.setenv("ALLOW_TEST_WINDOWS", "1")
    age_post(world, "BETA22", 26)                                        # a day old, seen at 1 h
    set_window(world, "1d")
    sync(world)
    approve(world)
    run = sync(world, write_enabled=True, now=NOW + timedelta(minutes=5))
    assert world["book"].cell("D4") == 200 and "1-day value" in items(world, run.id)[(4, "views_7d")][2]
    monkeypatch.delenv("ALLOW_TEST_WINDOWS")                             # test mode off: never another age
    run = sync(world, write_enabled=True, now=NOW + timedelta(hours=2))
    assert run.status == "blocked" and "1-day test age" in run.error_summary
    with world["sf"]() as db:
        assert db.get(m.SheetSource, world["ids"]["src"]).plan_settings["window"] == "1d"   # kept as saved


def test_worker_targets_each_window_once(world, monkeypatch):
    from insta_web import milestones as ms
    with world["sf"]() as db:
        acc = db.scalar(select(m.InstagramAccount).where(m.InstagramAccount.ig_username == "alpha")).id
    for hours, due in ((100, False), (170, True), (300, False), (725, True), (800, False), (2165, True)):
        age_post(world, "ALPHA1", hours)
        with world["sf"]() as db:
            assert bool(ms.due_media(db, acc, NOW)) is due, hours
    age_post(world, "ALPHA1", 725)
    sync(world)                                                          # this capture records the 30-day value
    with world["sf"]() as db:
        assert ms.due_media(db, acc, NOW) == []                          # recorded: not targeted again
    age_post(world, "ALPHA1", 26)
    with world["sf"]() as db:
        db.execute(m.Milestone.__table__.delete())
        db.commit()
        assert ms.due_media(db, acc, NOW) == []                          # 1 day: only in test mode
        monkeypatch.setenv("ALLOW_TEST_WINDOWS", "1")
        assert len(ms.due_media(db, acc, NOW)) == 1



# ------------------------------------------------------------------ B1: approval follows the settings it was given for
def approved_sheet(w):
    """Allowed, dry-run and approved (writes still need the server switch)."""
    sync(w)
    approve(w)
    with w["sf"]() as db:
        assert db.get(m.SheetSource, w["ids"]["src"]).sync_mode == "write"


def approval_state(w):
    with w["sf"]() as db:
        src = db.get(m.SheetSource, w["ids"]["src"])
        reasons = [a.details.get("reason") for a in db.scalars(select(m.AuditLog).where(
            m.AuditLog.action == "sheet.write_revoked").order_by(m.AuditLog.id))]
        return src.sync_mode, src.write_approved_fingerprint is not None, reasons


PLAN_FORM = {"reach_metric": "reach", "engagement_metric": "total_interactions"}


def test_planning_settings_are_manager_only_and_a_change_withdraws_approval(world):
    sid = world["ids"]["src"]
    approved_sheet(world)
    cr, csrf = web(world, "cr@x.com", "CREATOR", member_of="ca")
    assert "Only a manager or admin can change these settings" in cr.get(f"/sources/{sid}/advanced").text
    r = cr.post(f"/sources/{sid}/plan-settings", data={"csrf_token": csrf, **PLAN_FORM,
                                                       "engagement_metric": "sum_basic"})
    assert r.status_code == 404 and approval_state(world)[:2] == ("write", True)   # direct request refused
    mgr, mcsrf = web(world, "mgr@x.com", "STUDIO_MANAGER", member_of="ca")
    r = mgr.post(f"/sources/{sid}/plan-settings", data={"csrf_token": mcsrf, **PLAN_FORM})
    assert "Planning settings unchanged" in r.text and approval_state(world) == ("write", True, [])
    r = mgr.post(f"/sources/{sid}/plan-settings", data={"csrf_token": mcsrf, **PLAN_FORM, "include_late": "1"})
    assert "Write approval was withdrawn" in r.text
    assert approval_state(world) == ("dry_run", False, ["planning settings changed"])
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        assert src.plan_settings["window"] == "7d" and src.plan_settings["include_late"] is True   # age kept
        a = db.scalar(select(m.AuditLog).where(m.AuditLog.action == "source.plan_settings"))
        assert "'include_late': True" in a.details["to"] and "'include_late': False" in a.details["from"]


def test_auto_write_change_withdraws_approval_but_unchanged_saves_do_not(world):
    sid = world["ids"]["src"]
    with world["sf"]() as db:
        db.get(m.SheetSource, sid).auto_write_7d = True
        db.commit()
    approved_sheet(world)
    c, csrf = web(world, "cr@x.com", "CREATOR", member_of="ca")
    same = {"csrf_token": csrf, "sync_interval_minutes": "720", "lifetime_policy": "refresh",
            "auto_write_7d": "1", "value_window": "7d"}
    r = c.post(f"/sources/{sid}/sync-settings", data=same)            # interval only: approval kept
    assert "withdrawn" not in r.text and approval_state(world) == ("write", True, [])
    r = c.post(f"/sources/{sid}/sync-settings", data={k: v for k, v in same.items() if k != "auto_write_7d"})
    assert "Write approval was withdrawn (automatic milestone writing changed)" in r.text
    assert approval_state(world) == ("dry_run", False, ["automatic milestone writing changed"])


@pytest.mark.parametrize("saved", ["1d", "5d", "90d"])
def test_unavailable_saved_window_blocks_everything_and_is_kept(world, saved):
    sid = world["ids"]["src"]
    approved_sheet(world)
    with world["sf"]() as db:                              # e.g. 1 day saved while test mode is off
        src = db.get(m.SheetSource, sid)
        src.plan_settings = {"window": saved}
        db.commit()
        problem = pl.window_problem(src)
        assert problem and any(problem == b for b in ss.write_blockers(Settings(sheets_write_enabled=True), src))
        assert problem in ss.approval_blockers(src, NOW)
        with pytest.raises(pl.PlanError, match="Nothing is synchronized"):
            pl.build_plan(db, None, src, world["book"])                          # manual preview
    reads_before = world["book"].reads
    run = sync(world, write_enabled=True)                                        # manual/scheduled sync
    assert run.status == "blocked" and run.mode == "dry_run" and "Nothing is synchronized" in run.error_summary
    with world["sf"]() as db:
        assert ss.run_items(db, run.id) == []                                    # not even planned
    assert world["book"].writes == [] and world["book"].reads == reads_before   # sheet not even read
    c, csrf = web(world, "admin@x.com", "ADMIN")
    page = c.get(f"/sources/{sid}/advanced").text
    assert "Synchronization is blocked" in page and "(not available here)" in page
    form = {"csrf_token": csrf, "sync_interval_minutes": "360", "lifetime_policy": "refresh", "value_window": saved}
    c.post(f"/sources/{sid}/sync-settings", data=form)                           # unrelated save: age untouched
    with world["sf"]() as db:
        assert db.get(m.SheetSource, sid).plan_settings["window"] == saved
    c.post(f"/sources/{sid}/sync-settings", data={**form, "value_window": "30d"})  # explicit resolution
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        assert src.plan_settings["window"] == "30d" and pl.window_problem(src) is None


def test_manual_apply_is_blocked_by_an_unavailable_window(world):
    from insta_web import applier as ap
    with world["sf"]() as db:
        src = db.get(m.SheetSource, world["ids"]["src"])
        src.plan_settings = {"window": "1d"}
        plan = m.WritePlan(source_id=src.id, created_by_user_id=None, header_fingerprint=src.header_fingerprint,
                           status="preview", counts={}, settings={}, created_at=NOW)
        assert any("1-day test age" in b for b in ap.blockers(Settings(sheets_write_enabled=True), src, plan, now=NOW))


@pytest.mark.parametrize("title,allowed", [("Shared Test Tracker", True), ("DABUR TEST copy", True),
                                           ("test", True), ("Dabur Tracker", False), ("Latest Reels", False),
                                           ("Contest entries", False), ("Testing sheet", False)])
def test_1_day_only_on_test_sheets_even_in_test_mode(world, monkeypatch, title, allowed):
    monkeypatch.setenv("ALLOW_TEST_WINDOWS", "1")
    sid = world["ids"]["src"]
    with world["sf"]() as db:
        db.get(m.SheetSource, sid).spreadsheet_title = title
        db.commit()
    c, csrf = web(world, "admin@x.com", "ADMIN")
    assert ("1 day (testing only)" in c.get(f"/sources/{sid}").text) is allowed
    r = c.post(f"/sources/{sid}/sync-settings", data={"csrf_token": csrf, "sync_interval_minutes": "360",
                                                      "lifetime_policy": "refresh", "value_window": "1d"})
    with world["sf"]() as db:
        src = db.get(m.SheetSource, sid)
        assert ((src.plan_settings or {}).get("window") == "1d") is allowed     # direct request refused
        if not allowed:
            assert "Choose a valid measurement age" in r.text


def test_worker_never_writes_1_day_values_to_a_non_test_sheet(world, monkeypatch):
    """Even if a 1-day age reached a real sheet (e.g. set directly in the database), the
    scheduled worker path blocks the sheet instead of writing test values."""
    monkeypatch.setenv("ALLOW_TEST_WINDOWS", "1")
    age_post(world, "BETA22", 26)
    with world["sf"]() as db:
        src = db.get(m.SheetSource, world["ids"]["src"])
        src.spreadsheet_title, src.plan_settings, src.auto_write_7d = "Dabur Tracker", {"window": "1d"}, True
        src.sync_enabled, src.next_sync_at = True, NOW - timedelta(minutes=1)
        src.sync_mode, src.write_approved_fingerprint = "write", src.header_fingerprint   # even if approved
        db.commit()
        out = ss.run_due(db, cipher=world["cipher"], settings=Settings(**{**world["settings"].__dict__,
                                                                         "sheets_write_enabled": True}),
                         graph_factory=world["meta"].factory, reader_factory=lambda sid: world["book"],
                         writer_factory=lambda sid: world["book"], now=NOW)
    assert [o["status"] for o in out if o["source_id"] == world["ids"]["src"]] == ["blocked"]
    assert world["book"].writes == []


def test_existing_and_new_sheet_defaults_are_unchanged(world):
    with world["sf"]() as db:
        legacy = db.get(m.SheetSource, world["ids"]["src"])
        legacy.plan_settings = None                                     # like local sheet #3: nothing saved
        assert pl.effective_settings(legacy)["window"] == "7d" and pl.window_problem(legacy) is None
        fresh = src_svc.create_source(db, db.get(m.User, world["ids"]["admin"]), world["ids"]["ca"], SID,
                                      "Shared", "New tab", FakeBook())
        assert pl.effective_settings(fresh)["window"] == "30d" and not fresh.writes_allowed
