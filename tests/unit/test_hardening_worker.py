"""HARDENING TESTS (worker lease, atomic run start, bounded milestone retries, strengthened
timeline). Meta is faked and time is simulated; this does NOT verify Windows scheduling
or live Meta behaviour."""
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from insta_sync.errors import MetaApiError
from insta_web import ingestion as ing
from insta_web import milestones as ms
from insta_web import models as m
from insta_web import worker as wk
from test_worker_milestones import FakeGraph, T0, cycle, h, milestone_rows, outcome, post, world  # noqa: F401


def count_runs(w, account, trigger):
    with w["sf"]() as db:
        return db.scalar(select(func.count()).select_from(m.SyncRun).where(
            m.SyncRun.account_id == w["ids"][account], m.SyncRun.trigger == trigger))


# ------------------------------------------------------------------ Scope 1: lease safety
def test_long_run_renews_lease_so_no_other_worker_can_take_it(world):
    g = world["graphs"]["tok-a"]
    g.media = [post(f"p{i}", T0) for i in range(6)]
    state = {"t": h(2)}
    clock = lambda: state["t"]  # noqa: E731 - time only moves inside the slow API calls
    intruder_results = []
    real = g.get_media_insights

    def insights(item):  # each insights call "takes" 10 minutes
        state["t"] += timedelta(minutes=10)
        with world["sf"]() as other:
            intruder_results.append(wk.acquire_lock(other, "intruder", state["t"]))
        return real(item)
    g.get_media_insights = insights
    c = wk.run_cycle(world["sf"], world["settings"], world["factory"], holder="main", clock=clock)
    assert c.status == "completed"
    assert state["t"] - h(2) > wk.LOCK_TTL          # the cycle outlived one lease period
    assert intruder_results and not any(intruder_results)


def test_lost_lease_stops_safely_and_never_overwrites_new_owner(world):
    g = world["graphs"]["tok-a"]
    g.media = [post(f"p{i}", T0) for i in range(4)]
    real = g.get_media_insights

    def insights(item):
        if item["id"] == "p1":  # another worker takes over the lease mid-run
            with world["sf"]() as other:
                other.execute(update(m.WorkerLock).values(holder="intruder", expires_at=h(100)))
                other.commit()
        return real(item)
    g.get_media_insights = insights
    c = cycle(world, h(2), holder="main")
    assert c.status == "aborted" and "Lease lost" in c.error_summary
    assert [o["outcome"] for o in c.outcomes] == ["aborted"]          # account b never started
    assert world["graphs"]["tok-b"].calls == []
    with world["sf"]() as db:
        run = db.scalar(select(m.SyncRun).where(m.SyncRun.account_id == world["ids"]["a"]))
        assert run.status == m.RUN_PARTIAL and run.media_processed == 2  # p0, p1 committed
        assert "worker lost its lease" in run.error_summary
        assert db.get(m.WorkerLock, "scheduler").holder == "intruder"     # not released/overwritten


def test_expired_lease_cannot_be_renewed_or_overwrite_newer_lease(world):
    with world["sf"]() as db:
        assert wk.acquire_lock(db, "old", h(0))
        assert not wk.heartbeat(db, "old", h(0) + wk.LOCK_TTL + timedelta(seconds=1))  # expired
        assert wk.acquire_lock(db, "new", h(0) + wk.LOCK_TTL + timedelta(seconds=2))
        assert not wk.heartbeat(db, "old", h(1))
        wk.release_lock(db, "old")
        lock = db.get(m.WorkerLock, "scheduler")
        assert lock.holder == "new"


def test_one_running_run_per_account_is_enforced_atomically(world, monkeypatch):
    with world["sf"]() as db:
        acc = db.get(m.InstagramAccount, world["ids"]["a"])
        db.add(m.SyncRun(account_id=acc.id, trigger="manual_ingest", status=m.RUN_RUNNING, started_at=h(2),
                         max_media=1, pagination_complete=False, limit_reached=False, media_discovered=0,
                         media_created=0, media_updated=0, media_processed=0, media_failed=0, snapshots_ok=0,
                         snapshots_missing=0, snapshots_unsupported=0, snapshots_error=0))
        db.commit()
        monkeypatch.setattr(ing, "account_busy", lambda *a, **k: False)  # simulate a lost race on the pre-check
        with pytest.raises(ing.AccountBusy):
            ing.run_media_ingestion(db, world["cipher"], acc, None, world["factory"], now=h(2.1))
        assert db.scalar(select(func.count()).select_from(m.SyncRun).where(
            m.SyncRun.account_id == acc.id, m.SyncRun.status == m.RUN_RUNNING)) == 1
        db.add(m.SyncRun(account_id=acc.id, trigger="x", status=m.RUN_RUNNING, started_at=h(2), max_media=1,
                         pagination_complete=False, limit_reached=False, media_discovered=0, media_created=0,
                         media_updated=0, media_processed=0, media_failed=0, snapshots_ok=0,
                         snapshots_missing=0, snapshots_unsupported=0, snapshots_error=0))
        with pytest.raises(IntegrityError):
            db.commit()


def test_stale_running_run_is_recovered_then_new_run_starts(world):
    with world["sf"]() as db:
        acc = db.get(m.InstagramAccount, world["ids"]["a"])
        db.add(m.SyncRun(account_id=acc.id, trigger="manual_ingest", status=m.RUN_RUNNING, started_at=h(0),
                         max_media=1, pagination_complete=False, limit_reached=False, media_discovered=0,
                         media_created=0, media_updated=0, media_processed=0, media_failed=0, snapshots_ok=0,
                         snapshots_missing=0, snapshots_unsupported=0, snapshots_error=0))
        db.commit()
        run = ing.run_media_ingestion(db, world["cipher"], acc, None, world["factory"],
                                      now=h(0) + ing.RUN_STALE_AFTER + timedelta(minutes=1))
        assert run.status == m.RUN_SUCCESS


# ------------------------------------------------------------------ Scope 2: bounded retries
def permanent_failure(world, mid):
    world["graphs"]["tok-a"].insights_error[mid] = MetaApiError("Meta API error 1/None: unavailable", code=1)


def test_permanently_failing_post_gets_at_most_six_targeted_attempts(world):
    permanent_failure(world, "p1")
    for hour in range(2, 241):
        cycle(world, h(hour))
    assert count_runs(world, "a", ing.TRIGGER_SCHEDULED_MILESTONE) == ms.MAX_TARGETED_ATTEMPTS
    assert milestone_rows(world, "p1") == []                         # nothing fabricated
    assert count_runs(world, "a", ing.TRIGGER_SCHEDULED_DAILY) >= 10  # daily snapshots continue


def test_retry_exhaustion_then_daily_recovery_gives_late_milestone(world):
    g = world["graphs"]["tok-a"]
    real = g.get_media_insights
    clock = {"h": 0}

    def insights(item):
        if clock["h"] < 200:
            raise MetaApiError("Meta API error 1/None: unavailable", code=1)
        return real(item)
    g.get_media_insights = insights
    for hour in range(2, 241):
        clock["h"] = hour
        cycle(world, h(hour))
    rows = milestone_rows(world, "p1")
    # every daily run fails until 200 h, so daily runs retry every 3 h (2, 5, ..., 197, 200);
    # targeted attempts stop after 6 failures; the daily run at 200 h captures it late
    assert rows and all(r[2] for r in rows) and all(abs(r[1] - 200) < 1e-6 for r in rows)
    assert count_runs(world, "a", ing.TRIGGER_SCHEDULED_MILESTONE) == ms.MAX_TARGETED_ATTEMPTS


def test_failing_account_is_not_fully_reingested_every_hour(world):
    world["graphs"]["tok-a"].list_error = MetaApiError("Meta API error 1/None: down", code=1)
    for hour in range(2, 26):  # 24 hourly cycles
        cycle(world, h(hour))
    daily = count_runs(world, "a", ing.TRIGGER_SCHEDULED_DAILY)
    assert daily == 8  # retried every 3 h (2, 5, ..., 23), not 24 times
    assert count_runs(world, "b", ing.TRIGGER_SCHEDULED_DAILY) == 2  # healthy account: 2 h and 25 h


def test_no_targeted_attempts_after_retry_deadline(world):
    permanent_failure(world, "p1")
    cycle(world, h(2))
    for hour in range(ms.RETRY_DEADLINE_HOURS + 1, ms.RETRY_DEADLINE_HOURS + 15):
        cycle(world, h(hour))
    assert count_runs(world, "a", ing.TRIGGER_SCHEDULED_MILESTONE) == 0
    with world["sf"]() as db:
        assert ms.due_media(db, world["ids"]["a"], h(ms.RETRY_DEADLINE_HOURS + 1)) == []


def test_rate_limits_do_not_consume_post_attempts(world):
    g = world["graphs"]["tok-a"]
    real = g.get_media_insights
    clock = {"h": 0}

    def insights(item):
        if clock["h"] < 176:
            raise MetaApiError("Meta API error 4/None: limit", code=4, kind="rate_limit")
        return real(item)
    g.get_media_insights = insights
    for hour in [2] + list(range(168, 180)):
        clock["h"] = hour
        cycle(world, h(hour))
    rows = milestone_rows(world, "p1")
    assert rows and all(abs(r[1] - 176) < 1e-6 for r in rows) and not any(r[2] for r in rows)
    with world["sf"]() as db:
        mid = db.scalar(select(m.Media.id).where(m.Media.ig_media_id == "p1"))
        assert ms.failed_targeted_attempts(db, [mid]) == {}


def test_real_zero_and_missing_preserved_after_retries(world):
    g = world["graphs"]["tok-a"]
    real = g.get_media_insights
    fails = {"n": 2}

    def insights(item):
        if fails["n"]:
            fails["n"] -= 1
            raise MetaApiError("Meta API error 1/None: temporary", code=1)
        return real(item)
    cycle(world, h(2))
    g.get_media_insights = insights
    for hour in (168, 169, 170):
        cycle(world, h(hour))
    by_metric = {r[0]: (r[3], r[4]) for r in milestone_rows(world, "p1")}
    assert by_metric["saved"] == (m.SNAP_OK, 0.0) and by_metric["reach"] == (m.SNAP_MISSING, None)
    with world["sf"]() as db:  # history: two all-error runs kept, one ok run
        mid = db.scalar(select(m.Media.id).where(m.Media.ig_media_id == "p1"))
        statuses = db.execute(select(m.MetricSnapshot.run_id, m.MetricSnapshot.status)
                              .where(m.MetricSnapshot.media_id == mid, m.MetricSnapshot.metric == "views")).all()
        assert [s for _, s in statuses].count(m.SNAP_ERROR) == 2


# ------------------------------------------------------------------ Scope 6: strengthened timeline
class TimedGraph(FakeGraph):
    """Lists only media published by the simulated now; optional failure windows."""

    def __init__(self, media, now_ref, fail_windows=None):
        super().__init__(media)
        self.now_ref = now_ref
        self.fail_windows = fail_windows or {}  # media id -> (from_hour, to_hour)

    def iter_media(self, ig, limit):
        self.calls.append(("list", ig))
        visible = [x for x in self.media if x["_published"] <= self.now_ref["now"]]
        yield from visible[:limit]

    def get_media_insights(self, item):
        win = self.fail_windows.get(item["id"])
        if win and win[0] <= self.now_ref["hour"] < win[1]:
            raise MetaApiError("Meta API error 1/None: unavailable", code=1)
        return super().get_media_insights(item)


def timed_post(mid, hours):
    p = post(mid, h(hours))
    p["_published"] = h(hours)
    return p


def test_ten_day_timeline_two_accounts_multiple_posts(world):
    now_ref = {"now": h(0), "hour": 0}
    world["graphs"]["tok-a"] = TimedGraph([timed_post("p1", 0), timed_post("p2", 50),
                                           timed_post("p3", 230), timed_post("pold", -300)], now_ref)
    world["graphs"]["tok-b"] = TimedGraph([timed_post("q1", 0), timed_post("q2", 20), timed_post("q3", 100)],
                                          now_ref, fail_windows={"q2": (188, 230)})
    for hour in range(2, 241):
        now_ref["now"], now_ref["hour"] = h(hour), hour
        assert cycle(world, h(hour)).status == "completed"

    def one_capture(mid):
        rows = milestone_rows(world, mid)
        assert len(rows) == 9 and len({r[0] for r in rows}) == 9      # every metric once
        ages, lates = {r[1] for r in rows}, {r[2] for r in rows}
        assert len(ages) == 1 and len(lates) == 1                      # one logical capture
        with world["sf"]() as db:
            media_id = db.scalar(select(m.Media.id).where(m.Media.ig_media_id == mid))
            assert len(set(db.scalars(select(m.Milestone.run_id).where(m.Milestone.media_id == media_id)))) == 1
        return ages.pop(), lates.pop()

    age, late = one_capture("p1")
    assert 168 <= age < 169 and not late
    age, late = one_capture("p2")             # published mid-timeline (50 h), discovered at 71 h
    assert 168 <= age < 169 and not late
    age, late = one_capture("q1")             # account B
    assert 168 <= age < 169 and not late
    age, late = one_capture("q2")             # failing 188-230 h: 6 targeted attempts, then daily at 232 h
    assert abs(age - 212) < 1e-6 and late
    for mid in ("p3", "q3"):                  # window not reached within 240 h
        assert milestone_rows(world, mid) == []
    assert milestone_rows(world, "pold") == []  # first seen after 192 h: never
    with world["sf"]() as db:
        q2 = db.scalar(select(m.Media.id).where(m.Media.ig_media_id == "q2"))
        assert ms.failed_targeted_attempts(db, [q2]) == {q2: ms.MAX_TARGETED_ATTEMPTS}
