"""WORKER + 7-DAY MILESTONE TESTS - Meta is faked (no network); time is simulated with a
fixed clock passed to the worker/ingestion. These do NOT prove live scheduling."""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from insta_sync.errors import MetaApiError
from insta_web import ingestion as ing
from insta_web import milestones as ms
from insta_web import models as m
from insta_web import worker as wk
from insta_web.__main__ import migrate
from insta_web.db import make_engine, make_session_factory
from insta_web.security import TokenCipher, generate_key
from insta_web.settings import Settings

T0 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)  # publish time of the main test post


def h(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


class FakeGraph:
    """Duck-typed graph: the only two calls ingestion makes."""

    def __init__(self, media=None):
        self.media = media or []
        self.list_error = None
        self.insights_error = {}  # media id -> exception
        self.calls = []

    def iter_media(self, ig, limit):
        self.calls.append(("list", ig))
        if self.list_error:
            raise self.list_error
        yield from self.media[:limit]

    def get_media_insights(self, item):
        self.calls.append(("insights", item["id"]))
        err = self.insights_error.get(item["id"])
        if err:
            raise err
        return ([{"name": "views", "period": "lifetime", "values": [{"value": 355}]},
                 {"name": "saved", "period": "lifetime", "values": [{"value": 0}]},
                 {"name": "reach", "period": "lifetime", "values": []}],
                ["shares: (#100) shares not supported"])


def post(mid, published):
    return {"id": mid, "media_type": "VIDEO", "media_product_type": "REELS",
            "permalink": f"https://www.instagram.com/reel/{mid}/",
            "timestamp": published.strftime("%Y-%m-%dT%H:%M:%S+0000")}


@pytest.fixture
def world(tmp_path):
    url = f"sqlite:///{(tmp_path / 'w.db').as_posix()}"
    migrate(url)
    sf = make_session_factory(make_engine(url))
    key = generate_key()
    cipher = TokenCipher(key)
    graphs = {"tok-a": FakeGraph([post("p1", T0)]), "tok-b": FakeGraph([post("q1", T0)])}
    with sf() as db:
        admin = m.User(email="admin@x.com", role="ADMIN")
        client = m.Client(name="C")
        db.add_all([admin, client])
        db.flush()
        brand = m.Brand(client_id=client.id, name="B")
        db.add(brand)
        db.flush()
        ids = {}
        for name, tok in (("a", "tok-a"), ("b", "tok-b")):
            conn = m.MetaConnection(owner_user_id=admin.id, fb_user_id=f"fb-{name}", fb_user_name=name,
                                    token_ciphertext=cipher.encrypt(tok), granted_permissions=[],
                                    missing_permissions=[], status=m.ACTIVE)
            db.add(conn)
            db.flush()
            acc = m.InstagramAccount(ig_user_id=f"ig-{name}", ig_username=name, page_id="p", connection_id=conn.id,
                                     client_id=client.id, brand_id=brand.id, enabled=True, status=m.ACTIVE)
            db.add(acc)
            db.flush()
            ids[name] = acc.id
        db.commit()
    settings = Settings(app_env="development", database_url=url, session_secret="s" * 40,
                        token_encryption_key=key, ingest_max_media=1000)
    return {"sf": sf, "cipher": cipher, "graphs": graphs, "ids": ids, "settings": settings,
            "factory": lambda token: graphs[token]}


def cycle(w, at, holder="test-worker"):
    return wk.run_cycle(w["sf"], w["settings"], w["factory"], holder=holder, now=at)


def outcome(c, name, w):
    return next(o for o in c.outcomes if o["account_id"] == w["ids"][name])


def q(w, stmt):
    with w["sf"]() as db:
        return db.scalar(stmt)


def milestone_rows(w, ig_media_id):
    with w["sf"]() as db:
        mid = db.scalar(select(m.Media.id).where(m.Media.ig_media_id == ig_media_id))
        return [(r.metric, r.age_hours, r.is_late, r.snapshot.status, r.snapshot.value)
                for r in db.scalars(select(m.Milestone).where(m.Milestone.media_id == mid))]


# ------------------------------------------------------------------ boundaries (pure)
@pytest.mark.parametrize("seen_h,cap_h,expected", [
    (1, 167, (False, False)),
    (1, 167.99, (False, False)),
    (1, 168, (True, False)),
    (1, 191.99, (True, False)),
    (1, 192, (True, True)),
    (1, 250, (True, True)),
    (191.9, 200, (True, True)),   # seen just before the cutoff, captured late
    (192, 200, (False, False)),   # first seen at 192 h: never a 7-day milestone
    (400, 400, (False, False)),
])
def test_milestone_eligibility_boundaries(seen_h, cap_h, expected):
    assert ms.milestone_eligibility(T0, h(seen_h), h(cap_h)) == expected


def test_no_publish_time_never_eligible():
    assert ms.milestone_eligibility(None, h(1), h(170)) == (False, False)


# ------------------------------------------------------------------ simulated 10-day timeline
def test_ten_day_hourly_timeline_yields_one_on_time_milestone(world):
    for hour in range(2, 241):  # hourly worker cycles from 2 h to 240 h after publication
        c = cycle(world, h(hour))
        assert c.status == "completed"
    rows = milestone_rows(world, "p1")
    assert len({r[0] for r in rows}) == len(rows) == 9            # one row per metric, one milestone
    ages = {r[1] for r in rows}
    assert len(ages) == 1 and 168 <= ages.pop() < 169              # captured in the first eligible hour
    assert not any(r[2] for r in rows)                              # not late
    by_metric = {r[0]: (r[3], r[4]) for r in rows}
    assert by_metric["views"] == (m.SNAP_OK, 355.0)
    assert by_metric["saved"] == (m.SNAP_OK, 0.0)                  # real zero stays zero
    assert by_metric["reach"] == (m.SNAP_MISSING, None)            # missing stays missing
    assert by_metric["shares"] == (m.SNAP_UNSUPPORTED, None)       # unsupported stays unsupported
    # full ingestion roughly daily, plus exactly one targeted capture per account
    with world["sf"]() as db:
        acc = world["ids"]["a"]
        daily = db.scalar(select(func.count()).select_from(m.SyncRun).where(
            m.SyncRun.account_id == acc, m.SyncRun.trigger == ing.TRIGGER_SCHEDULED_DAILY))
        targeted = db.scalar(select(func.count()).select_from(m.SyncRun).where(
            m.SyncRun.account_id == acc, m.SyncRun.trigger == ing.TRIGGER_SCHEDULED_MILESTONE))
    assert 10 <= daily <= 11 and targeted <= 1


def test_worker_down_during_window_gives_late_milestone_with_real_age(world):
    cycle(world, h(2))           # discovered at 2 h
    cycle(world, h(150))         # nothing due yet
    assert milestone_rows(world, "p1") == []
    cycle(world, h(200.5))       # worker was down 150 h -> 200.5 h
    rows = milestone_rows(world, "p1")
    assert rows and all(r[2] for r in rows) and all(abs(r[1] - 200.5) < 1e-6 for r in rows)


def test_post_discovered_after_192h_never_gets_milestone(world):
    world["graphs"]["tok-a"].media = [post("old", T0 - timedelta(hours=300))]
    cycle(world, h(0))
    for hour in (24, 48, 200):
        cycle(world, h(hour))
    assert milestone_rows(world, "old") == []
    with world["sf"]() as db:
        assert ms.due_media(db, world["ids"]["a"], h(200)) == []


def test_milestone_idempotent_across_retries_and_reruns(world):
    cycle(world, h(2))
    cycle(world, h(170))
    first = milestone_rows(world, "p1")
    for hour in (171, 172, 190, 200, 300):
        cycle(world, h(hour))
    with world["sf"]() as db:  # also a manual full run after the milestone
        acc = db.get(m.InstagramAccount, world["ids"]["a"])
        ing.run_media_ingestion(db, world["cipher"], acc, None, world["factory"], now=h(305))
    assert milestone_rows(world, "p1") == first


def test_failed_insights_at_168h_retries_and_captures_next_cycle(world):
    cycle(world, h(2))
    world["graphs"]["tok-a"].insights_error["p1"] = MetaApiError("Meta API error 1/None: temporary", code=1)
    cycle(world, h(168.5))
    assert milestone_rows(world, "p1") == []                # all-error snapshots never become a milestone
    world["graphs"]["tok-a"].insights_error.clear()
    cycle(world, h(169.5))
    rows = milestone_rows(world, "p1")
    assert rows and abs(rows[0][1] - 169.5) < 1e-6 and not rows[0][2]


def test_unique_constraint_blocks_second_milestone(world):
    cycle(world, h(2))
    cycle(world, h(170))
    with world["sf"]() as db:
        mid = db.scalar(select(m.Media.id).where(m.Media.ig_media_id == "p1"))
        run = db.scalar(select(m.SyncRun).order_by(m.SyncRun.id.desc()))
        media = db.get(m.Media, mid)
        assert ms.record_if_due(db, run, media, h(171)) == 0  # existence check
        snap = db.scalar(select(m.MetricSnapshot).where(m.MetricSnapshot.media_id == mid))
        db.add(m.Milestone(media_id=mid, milestone=m.MILESTONE_7D, metric=snap.metric, snapshot_id=snap.id,
                           run_id=run.id, captured_at=h(171), age_hours=171, is_late=False))
        from sqlalchemy.exc import IntegrityError
        with pytest.raises(IntegrityError):
            db.commit()


# ------------------------------------------------------------------ worker isolation and account handling
def test_error_190_on_one_account_does_not_stop_others(world):
    world["graphs"]["tok-a"].list_error = MetaApiError("Meta API error 190/463: expired", code=190,
                                                       kind="invalid_token")
    c = cycle(world, h(2))
    assert outcome(c, "a", world)["outcome"] == "failed" and outcome(c, "a", world)["detail"] == "needs_reauth"
    assert outcome(c, "b", world)["outcome"] == "ok"
    with world["sf"]() as db:
        acc = db.get(m.InstagramAccount, world["ids"]["a"])
        assert acc.status == m.NEEDS_REAUTH and acc.connection.status == m.NEEDS_REAUTH
    c2 = cycle(world, h(3))  # next cycle: no API call for the reauth account
    calls_before = len(world["graphs"]["tok-a"].calls)
    assert outcome(c2, "a", world)["outcome"] == "skipped_needs_reauth"
    assert len(world["graphs"]["tok-a"].calls) == calls_before


def test_disabled_account_is_skipped_and_recorded(world):
    with world["sf"]() as db:
        db.get(m.InstagramAccount, world["ids"]["a"]).enabled = False
        db.commit()
    c = cycle(world, h(2))
    assert outcome(c, "a", world)["outcome"] == "skipped_disabled"
    assert world["graphs"]["tok-a"].calls == []
    assert c.accounts_skipped == 1 and c.accounts_processed == 1


def test_rate_limit_recorded_and_other_accounts_continue(world):
    world["graphs"]["tok-a"].insights_error["p1"] = MetaApiError("Meta API error 4/None: limit", code=4,
                                                                 kind="rate_limit")
    c = cycle(world, h(2))
    a = outcome(c, "a", world)
    assert a["outcome"] in ("partial", "failed") and a["detail"] == "rate_limited"
    assert outcome(c, "b", world)["outcome"] == "ok"


def test_unexpected_exception_in_one_account_is_isolated(world, monkeypatch):
    cycle(world, h(2))
    real = wk.last_scheduled_full_run

    def boom(db, account_id):  # always reached for an enabled, authorized, idle account
        if account_id == world["ids"]["a"]:
            raise RuntimeError("bug")
        return real(db, account_id)
    monkeypatch.setattr(wk, "last_scheduled_full_run", boom)
    c = cycle(world, h(170))
    assert outcome(c, "a", world)["outcome"] == "failed" and "RuntimeError" in outcome(c, "a", world)["detail"]
    assert outcome(c, "b", world)["outcome"] == "ok" and milestone_rows(world, "q1")
    assert c.status == "completed"


def test_expired_token_marks_needs_reauth_without_api_call(world):
    with world["sf"]() as db:
        db.get(m.InstagramAccount, world["ids"]["a"]).connection.token_expires_at = h(1)
        db.commit()
    c = cycle(world, h(2))
    assert outcome(c, "a", world)["outcome"] == "failed" and outcome(c, "a", world)["detail"] == "token_expired"
    assert outcome(c, "b", world)["outcome"] == "ok"
    assert world["graphs"]["tok-a"].calls == []
    with world["sf"]() as db:
        assert db.get(m.InstagramAccount, world["ids"]["a"]).status == m.NEEDS_REAUTH
        assert db.scalar(select(m.AuditLog).where(m.AuditLog.action == "account.token_expired")) is not None


# ------------------------------------------------------------------ overlap and interruption
def test_overlapping_cycle_is_refused_while_lease_is_held(world):
    with world["sf"]() as db:
        assert wk.acquire_lock(db, "other-worker", h(2))
    assert cycle(world, h(2.1)) is None                       # lease still valid
    assert world["graphs"]["tok-a"].calls == []
    c = cycle(world, h(2) + wk.LOCK_TTL + timedelta(minutes=1))  # stale lease is taken over
    assert c is not None and c.status == "completed"


def test_lock_released_after_cycle(world):
    cycle(world, h(2))
    with world["sf"]() as db:
        assert db.get(m.WorkerLock, "scheduler").holder is None


def test_interrupted_runs_and_cycles_are_recovered(world):
    with world["sf"]() as db:
        db.add(m.WorkerCycle(holder="dead-worker", status="running", started_at=h(1), outcomes=[],
                             accounts_considered=0, accounts_processed=0, accounts_skipped=0, accounts_failed=0))
        stale = m.SyncRun(account_id=world["ids"]["a"], trigger="scheduled_daily", status=m.RUN_RUNNING,
                          started_at=h(1), max_media=10, pagination_complete=False, limit_reached=False,
                          media_discovered=0, media_created=0, media_updated=0, media_processed=0, media_failed=0,
                          snapshots_ok=0, snapshots_missing=0, snapshots_unsupported=0, snapshots_error=0)
        db.add(stale)
        db.commit()
        stale_id = stale.id
    c = cycle(world, h(1) + ing.RUN_STALE_AFTER + timedelta(minutes=5))
    with world["sf"]() as db:
        assert db.get(m.SyncRun, stale_id).status == m.RUN_FAILED
        assert "Interrupted" in db.get(m.SyncRun, stale_id).error_summary
        assert db.scalar(select(m.WorkerCycle.status).where(m.WorkerCycle.holder == "dead-worker")) == "interrupted"
    assert outcome(c, "a", world)["outcome"] == "ok"


def test_running_run_makes_account_busy_for_worker_and_manual(world):
    with world["sf"]() as db:
        db.add(m.SyncRun(account_id=world["ids"]["a"], trigger="manual_ingest", status=m.RUN_RUNNING,
                         started_at=h(2), max_media=10, pagination_complete=False, limit_reached=False,
                         media_discovered=0, media_created=0, media_updated=0, media_processed=0, media_failed=0,
                         snapshots_ok=0, snapshots_missing=0, snapshots_unsupported=0, snapshots_error=0))
        db.commit()
    c = cycle(world, h(2.5))
    assert outcome(c, "a", world)["outcome"] == "skipped_busy"
    with world["sf"]() as db:
        acc = db.get(m.InstagramAccount, world["ids"]["a"])
        with pytest.raises(ing.AccountBusy):
            ing.run_media_ingestion(db, world["cipher"], acc, None, world["factory"], now=h(2.6))


def test_manual_ingestion_still_works_and_counts_as_history(world):
    with world["sf"]() as db:
        acc = db.get(m.InstagramAccount, world["ids"]["b"])
        run = ing.run_media_ingestion(db, world["cipher"], acc, None, world["factory"], now=h(5))
        assert run.status == m.RUN_SUCCESS and run.trigger == ing.TRIGGER_MANUAL


# ------------------------------------------------------------------ daily selection and DST
def _snap(db, run_id, media, metric, at, value, status=m.SNAP_OK):
    db.add(m.MetricSnapshot(run_id=run_id, account_id=media.account_id, subject_type="media", media_id=media.id,
                            metric=metric, value=value, status=status, window_kind="lifetime", captured_at=at))


def test_daily_values_last_ok_per_local_day_across_dst_end(world):
    cycle(world, h(2))
    with world["sf"]() as db:
        media = db.scalar(select(m.Media).where(m.Media.ig_media_id == "p1"))
        runs = []
        for i in range(6):
            r = m.SyncRun(account_id=media.account_id, trigger="manual_ingest", status=m.RUN_SUCCESS,
                          started_at=h(0), max_media=1, pagination_complete=True, limit_reached=False,
                          media_discovered=1, media_created=0, media_updated=1, media_processed=1, media_failed=0,
                          snapshots_ok=1, snapshots_missing=0, snapshots_unsupported=0, snapshots_error=0)
            db.add(r)
            db.flush()
            runs.append(r.id)
        utc = timezone.utc
        # 2026-11-01 is the US DST end: 01:30 local happens twice (08:30Z PDT and 09:30Z PST)
        _snap(db, runs[0], media, "x", datetime(2026, 10, 31, 20, 0, tzinfo=utc), 100)   # Oct 31 13:00 PDT
        _snap(db, runs[1], media, "x", datetime(2026, 11, 1, 8, 30, tzinfo=utc), 110)    # Nov 1 01:30 PDT
        _snap(db, runs[2], media, "x", datetime(2026, 11, 1, 9, 30, tzinfo=utc), 120)    # Nov 1 01:30 PST
        _snap(db, runs[3], media, "x", datetime(2026, 11, 2, 7, 30, tzinfo=utc), 150)    # Nov 1 23:30 PST
        _snap(db, runs[4], media, "x", datetime(2026, 11, 2, 8, 30, tzinfo=utc), None, m.SNAP_MISSING)  # Nov 2
        _snap(db, runs[5], media, "x", datetime(2026, 11, 4, 9, 0, tzinfo=utc), 190)     # Nov 4 01:00 PST
        db.commit()
        la = ms.daily_values(db, media.id, "x", "America/Los_Angeles")
        assert la == {date(2026, 10, 31): 100, date(2026, 11, 1): 150, date(2026, 11, 4): 190}
        assert ms.daily_changes(la) == {date(2026, 11, 1): 50, date(2026, 11, 4): 40}  # no summing, no gap fill
        utc_days = ms.daily_values(db, media.id, "x", "UTC")
        assert utc_days[date(2026, 11, 1)] == 120 and utc_days[date(2026, 11, 2)] == 150
