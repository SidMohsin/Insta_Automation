"""MEDIA INGESTION UNIT TESTS - Meta HTTP is mocked (no network). The real MetaClient
pagination and per-metric fallback code runs against a fake HTTP session."""
import re
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import IntegrityError

from insta_sync.meta_client import MEDIA_METRICS
from insta_web import ingestion as ing
from insta_web import models as m
from insta_web.__main__ import alembic_config, migrate
from insta_web.app import create_app
from insta_web.db import make_engine, make_session_factory
from insta_web.meta_connector import GraphClient
from insta_web.security import TokenCipher, generate_key
from insta_web.settings import Settings

TOKEN = "EAAFAKEingestToken0123456789abcdefghijklmnop"
IG = "17841422786562119"
REELS_N = len(MEDIA_METRICS["REELS"])  # metrics requested per Reel (legacy list)


# ------------------------------------------------------------------ fake Meta HTTP
class Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def err(code, msg="error", status=400):
    return Resp(status, {"error": {"code": code, "message": msg}})


class FakeMeta:
    """Serves /{ig}/media pages and /{media}/insights like the Graph API."""

    def __init__(self, n_media=5, page_size=2, insights=None, list_error_after_pages=None,
                 list_error=None):
        self.media = [{"id": f"m{i}", "media_type": "VIDEO", "media_product_type": "REELS",
                       "permalink": f"https://www.instagram.com/reel/SC{i}/",
                       "timestamp": f"2026-09-{10 + i:02d}T12:00:00+0000", "caption": f"post {i}"}
                      for i in range(n_media)]
        self.page_size = page_size
        self.insights = insights or {}   # media id -> behaviour
        self.list_error_after_pages = list_error_after_pages
        self.list_error = list_error
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        path = url.split("/v23.0/", 1)[1]
        self.calls.append((path, dict(params or {})))
        assert headers["Authorization"] == f"Bearer {TOKEN}"  # token only in header
        if path == f"{IG}/media":
            return self._media_page(params)
        mid, _, tail = path.partition("/")
        if tail == "insights":
            return self._insights(mid, params["metric"].split(","))
        return Resp(200, next((x for x in self.media if x["id"] == path), {}))

    def _media_page(self, params):
        pages_served = sum(1 for p, _ in self.calls if p.endswith("/media")) - 1
        if self.list_error_after_pages is not None and pages_served >= self.list_error_after_pages:
            return self.list_error
        start = int(params.get("after", 0))
        size = min(self.page_size, int(params["limit"]))
        end = start + size
        body = {"data": self.media[start:end]}
        if end < len(self.media):
            body["paging"] = {"cursors": {"after": str(end)}, "next": "https://graph/next?access_token=X"}
        else:
            body["paging"] = {"cursors": {"after": str(end)}}
        return Resp(200, body)

    def _insights(self, mid, metrics):
        b = self.insights.get(mid, "ok")
        if isinstance(b, Resp):
            return b
        if b == "reject_views":  # batch rejected -> client retries per metric
            if len(metrics) > 1:
                return err(100, "(#100) invalid metric")
            if metrics[0] == "views":
                return err(100, "(#100) views not supported")
        data = []
        for name in metrics:
            if name == "saved":
                data.append({"name": name, "period": "lifetime", "values": [{"value": 0}]})
            elif name == "reach" and b == "reach_empty":
                data.append({"name": name, "period": "lifetime", "values": []})
            elif name == "ig_reels_video_view_total_time" and b == "omit_total_time":
                continue
            else:
                data.append({"name": name, "period": "lifetime", "values": [{"value": 100}]})
        return Resp(200, {"data": data})


# ------------------------------------------------------------------ fixtures
@pytest.fixture
def world(tmp_path):
    url = f"sqlite:///{(tmp_path / 'app.db').as_posix()}"
    migrate(url)
    sf = make_session_factory(make_engine(url))
    key = generate_key()
    cipher = TokenCipher(key)
    with sf() as db:
        admin = m.User(email="admin@x.com", role="ADMIN")
        client = m.Client(name="Dabur")
        db.add_all([admin, client])
        db.flush()
        brand = m.Brand(client_id=client.id, name="Amla")
        db.add(brand)
        db.flush()
        conn = m.MetaConnection(owner_user_id=admin.id, fb_user_id="fb1", fb_user_name="FB",
                                token_ciphertext=cipher.encrypt(TOKEN), granted_permissions=[],
                                missing_permissions=[], status=m.ACTIVE)
        db.add(conn)
        db.flush()
        acc = m.InstagramAccount(ig_user_id=IG, ig_username="mohsin_ig_", page_id="p",
                                 connection_id=conn.id, client_id=client.id, brand_id=brand.id,
                                 enabled=True, status=m.ACTIVE)
        db.add(acc)
        db.commit()
        ids = {"admin": admin.id, "client": client.id, "account": acc.id}
    fake = {"meta": FakeMeta()}
    factory = lambda token: GraphClient(token, "v23.0", session=fake["meta"], backoff=0)
    settings = Settings(app_env="development", dev_login_enabled=True, database_url=url,
                        session_secret="s" * 40, token_encryption_key=key,
                        meta_app_id="1", meta_app_secret="x", ingest_max_media=1000)
    return {"sf": sf, "cipher": cipher, "ids": ids, "fake": fake, "factory": factory,
            "settings": settings, "url": url, "db_path": tmp_path / "app.db"}


def ingest(w, max_media=1000, now=None):
    with w["sf"]() as db:
        acc = db.get(m.InstagramAccount, w["ids"]["account"])
        user = db.get(m.User, w["ids"]["admin"])
        run = ing.run_media_ingestion(db, w["cipher"], acc, user, w["factory"],
                                      max_media=max_media, now=now)
        return run.id


def get_run(w, run_id):
    with w["sf"]() as db:
        return db.get(m.SyncRun, run_id)


def count(w, model, *where):
    with w["sf"]() as db:
        return db.scalar(select(func.count()).select_from(model).where(*where))


def snaps(w, run_id, media_ig_id):
    with w["sf"]() as db:
        mid = db.scalar(select(m.Media.id).where(m.Media.ig_media_id == media_ig_id))
        return {s.metric: (s.status, s.value, s.detail) for s in db.scalars(
            select(m.MetricSnapshot).where(m.MetricSnapshot.run_id == run_id,
                                           m.MetricSnapshot.media_id == mid))}


# ------------------------------------------------------------------ 1-4 pagination, ingestion, idempotency, limits
def test_pagination_follows_cursors_across_pages(world):
    meta = FakeMeta(n_media=5, page_size=2)
    g = GraphClient(TOKEN, "v23.0", session=meta, backoff=0)
    listing = ing.list_media(g, IG, 1000)
    assert [x["id"] for x in listing.items] == ["m0", "m1", "m2", "m3", "m4"]
    assert listing.complete and not listing.limit_reached and listing.error is None
    afters = [p.get("after") for path, p in meta.calls if path.endswith("/media")]
    assert afters == [None, "2", "4"]  # cursor-based, never the token-bearing next URL


def test_initial_ingestion_stores_all_media_and_snapshots(world):
    run = get_run(world, ingest(world))
    assert run.status == m.RUN_SUCCESS and run.pagination_complete and not run.limit_reached
    assert (run.media_discovered, run.media_created, run.media_updated, run.media_processed) == (5, 5, 0, 5)
    assert count(world, m.Media) == 5
    per_media = REELS_N
    assert run.snapshots_ok == 5 * per_media and count(world, m.MetricSnapshot) == 5 * per_media
    with world["sf"]() as db:
        x = db.scalar(select(m.Media).where(m.Media.ig_media_id == "m0"))
        assert x.shortcode == "SC0" and x.media_product_type == "REELS" and x.caption == "post 0"
        assert x.published_at.replace(tzinfo=timezone.utc) == datetime(2026, 9, 10, 12, tzinfo=timezone.utc)


def test_repeated_ingestion_no_duplicate_media_and_keeps_history(world):
    r1 = ingest(world)
    first = snaps(world, r1, "m0")
    r2 = ingest(world)
    assert count(world, m.Media) == 5
    run2 = get_run(world, r2)
    assert (run2.media_created, run2.media_updated) == (0, 5)
    assert count(world, m.MetricSnapshot) == 2 * 5 * REELS_N  # one set per run, nothing overwritten
    assert snaps(world, r1, "m0") == first


def test_safety_limit_is_partial_and_distinct_from_cursor_exhaustion(world):
    run = get_run(world, ingest(world, max_media=3))
    assert run.limit_reached and not run.pagination_complete and run.status == m.RUN_PARTIAL
    assert "safety limit of 3" in run.error_summary
    assert count(world, m.Media) == 3
    exact = get_run(world, ingest(world, max_media=5))  # exactly all media: complete, not limited
    assert exact.pagination_complete and not exact.limit_reached and exact.status == m.RUN_SUCCESS


def test_empty_account_is_a_successful_complete_run(world):
    world["fake"]["meta"] = FakeMeta(n_media=0)
    run = get_run(world, ingest(world))
    assert run.status == m.RUN_SUCCESS and run.pagination_complete and run.media_discovered == 0


def test_unlisted_media_flagged_only_after_complete_scan(world):
    ingest(world)
    world["fake"]["meta"] = FakeMeta(n_media=3)          # m3, m4 no longer listed
    ingest(world, max_media=2)                            # partial scan: must not flag anything
    with world["sf"]() as db:
        assert all(x.is_available for x in db.scalars(select(m.Media)))
    ingest(world)                                         # complete scan
    with world["sf"]() as db:
        flags = {x.ig_media_id: x.is_available for x in db.scalars(select(m.Media))}
    assert flags == {"m0": True, "m1": True, "m2": True, "m3": False, "m4": False}
    assert count(world, m.Media) == 5                     # never deleted


# ------------------------------------------------------------------ 5-8 snapshots
def test_snapshot_timestamps_and_age(world):
    rid = ingest(world)
    with world["sf"]() as db:
        s = db.scalar(select(m.MetricSnapshot).join(m.Media, m.Media.id == m.MetricSnapshot.media_id)
                      .where(m.Media.ig_media_id == "m0", m.MetricSnapshot.run_id == rid).limit(1))
        captured = s.captured_at.replace(tzinfo=timezone.utc) if s.captured_at.tzinfo is None else s.captured_at
        published = datetime(2026, 9, 10, 12, tzinfo=timezone.utc)
        assert s.age_hours == pytest.approx((captured - published).total_seconds() / 3600, abs=0.01)
        assert s.window_kind == "lifetime" and s.period == "lifetime" and s.subject_type == "media"


def test_zero_value_is_ok_and_empty_value_is_missing(world):
    world["fake"]["meta"] = FakeMeta(n_media=1, insights={"m0": "reach_empty"})
    rid = ingest(world)
    s = snaps(world, rid, "m0")
    assert s["saved"][:2] == (m.SNAP_OK, 0.0)       # genuine zero
    assert s["reach"][:2] == (m.SNAP_MISSING, None)  # no value -> missing, never 0


def test_unsupported_and_omitted_metrics_are_not_zero(world):
    world["fake"]["meta"] = FakeMeta(n_media=2, insights={"m0": "reject_views", "m1": "omit_total_time"})
    rid = ingest(world)
    s0, s1 = snaps(world, rid, "m0"), snaps(world, rid, "m1")
    assert s0["views"][:2] == (m.SNAP_UNSUPPORTED, None) and "views not supported" in s0["views"][2]
    assert s0["reach"][:2] == (m.SNAP_OK, 100.0)
    assert s1["ig_reels_video_view_total_time"][:2] == (m.SNAP_MISSING, None)
    run = get_run(world, rid)
    assert run.status == m.RUN_SUCCESS and run.snapshots_unsupported == 1 and run.snapshots_missing == 1


def test_same_run_retry_does_not_duplicate_observations(world):
    rid = ingest(world)
    before = count(world, m.MetricSnapshot)
    with world["sf"]() as db:
        run = db.get(m.SyncRun, rid)
        media = db.scalar(select(m.Media).where(m.Media.ig_media_id == "m0"))
        ing.store_snapshots(db, run, media, {"reach": (m.SNAP_OK, 5.0, "lifetime", None)},
                            datetime.now(timezone.utc))
        db.commit()
        assert count(world, m.MetricSnapshot) == before          # updated in place
        db.add(m.MetricSnapshot(run_id=rid, account_id=media.account_id, subject_type="media",
                                media_id=media.id, metric="reach", status=m.SNAP_OK, value=1,
                                window_kind="lifetime", captured_at=datetime.now(timezone.utc)))
        with pytest.raises(IntegrityError):                       # DB constraint backs it up
            db.commit()


# ------------------------------------------------------------------ 9-10 failures and run status
def test_failed_media_insights_do_not_erase_other_observations(world):
    world["fake"]["meta"] = FakeMeta(n_media=3, insights={"m1": err(1, "An unknown error occurred")})
    rid = ingest(world)
    run = get_run(world, rid)
    assert run.status == m.RUN_PARTIAL and run.media_failed == 1 and run.media_processed == 3
    assert all(v[0] == m.SNAP_OK for v in snaps(world, rid, "m0").values())
    assert all(v[0] == m.SNAP_ERROR and v[1] is None for v in snaps(world, rid, "m1").values())
    assert all(v[0] == m.SNAP_OK for v in snaps(world, rid, "m2").values())
    with world["sf"]() as db:
        errs = list(db.scalars(select(m.RunError).where(m.RunError.run_id == rid)))
        assert [(e.stage, e.code) for e in errs] == [("insights", 1)]


def test_rate_limit_aborts_but_keeps_committed_data(world):
    world["fake"]["meta"] = FakeMeta(n_media=4, insights={"m2": err(4, "Application request limit reached")})
    rid = ingest(world)
    run = get_run(world, rid)
    assert run.status == m.RUN_PARTIAL and run.media_processed == 2
    assert "Stopped early (rate_limit); 2 media item(s) not processed" in run.error_summary
    assert snaps(world, rid, "m0") and snaps(world, rid, "m1") and not snaps(world, rid, "m2")
    assert count(world, m.Media) == 4  # media index committed before insights


def test_invalid_token_during_listing_fails_run_and_marks_reauth(world):
    world["fake"]["meta"] = FakeMeta(list_error_after_pages=0,
                                     list_error=err(190, "Error validating access token", status=401))
    run = get_run(world, ingest(world))
    assert run.status == m.RUN_FAILED and count(world, m.Media) == 0
    with world["sf"]() as db:
        acc = db.get(m.InstagramAccount, world["ids"]["account"])
        assert acc.status == m.NEEDS_REAUTH and acc.connection.status == m.NEEDS_REAUTH
        e = db.scalar(select(m.RunError).where(m.RunError.run_id == run.id))
        assert (e.stage, e.kind, e.code) == ("list_media", "invalid_token", 190)


def test_listing_error_mid_pagination_keeps_listed_media_and_is_partial(world):
    world["fake"]["meta"] = FakeMeta(n_media=5, page_size=2, list_error_after_pages=1,
                                     list_error=err(1, "temporary"))
    run = get_run(world, ingest(world))
    assert run.status == m.RUN_PARTIAL and not run.pagination_complete and not run.limit_reached
    assert count(world, m.Media) == 2 and run.media_processed == 2


def test_all_media_failing_is_a_failed_run(world):
    world["fake"]["meta"] = FakeMeta(n_media=2, insights={"m0": err(1), "m1": err(1)})
    run = get_run(world, ingest(world))
    assert run.status == m.RUN_FAILED and run.media_failed == 2 and count(world, m.Media) == 2


def test_needs_reauth_connection_fails_without_calling_meta(world):
    with world["sf"]() as db:
        db.get(m.InstagramAccount, world["ids"]["account"]).connection.status = m.NEEDS_REAUTH
        db.commit()
    run = get_run(world, ingest(world))
    assert run.status == m.RUN_FAILED and world["fake"]["meta"].calls == []


def test_run_never_stays_running_on_unexpected_error(world, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(ing, "store_snapshots", boom)
    run = get_run(world, ingest(world))
    assert run.status == m.RUN_FAILED and run.finished_at is not None
    assert count(world, m.Media) == 5  # index committed before the crash


def test_errors_and_snapshots_never_contain_token(world):
    world["fake"]["meta"] = FakeMeta(n_media=1, insights={"m0": err(1, f"bad access_token={TOKEN}")})
    ingest(world)
    assert TOKEN.encode() not in world["db_path"].read_bytes()


# ------------------------------------------------------------------ 11 migration on an existing database
def test_migration_0002_on_existing_database_preserves_rows(tmp_path):
    url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    cfg = alembic_config(url)
    command.upgrade(cfg, "0001")
    sf = make_session_factory(make_engine(url))
    cipher = TokenCipher(generate_key())
    with sf() as db:  # raw inserts against the 0001 schema
        # 0001-era user columns only (0011 adds the password columns)
        db.execute(sa.table("users", sa.column("id"), sa.column("email"), sa.column("name"), sa.column("role"),
                            sa.column("is_active"), sa.column("created_at"))
                   .insert().values(id=1, email="a@x.com", name="a", role="ADMIN", is_active=True,
                                    created_at=datetime.now(timezone.utc)))
        # 0001-era columns only (later migrations add columns, e.g. clients.timezone in 0008)
        db.execute(sa.table("clients", sa.column("id"), sa.column("name"), sa.column("created_at"))
                   .insert().values(id=1, name="C", created_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")))
        db.execute(m.Brand.__table__.insert().values(id=1, client_id=1, name="B"))
        now_s = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
        db.execute(sa.table("meta_connections", *(sa.column(c) for c in (  # 0001-era columns (0009 adds provider)
            "id", "owner_user_id", "fb_user_id", "fb_user_name", "token_ciphertext", "granted_permissions",
            "missing_permissions", "status", "created_at", "updated_at"))).insert().values(
            id=1, owner_user_id=1, fb_user_id="f", fb_user_name="F", token_ciphertext=cipher.encrypt(TOKEN),
            granted_permissions="[]", missing_permissions="[]", status="active", created_at=now_s, updated_at=now_s))
        db.execute(m.InstagramAccount.__table__.insert().values(
            id=1, ig_user_id=IG, ig_username="u", page_id="p", connection_id=1, client_id=1, brand_id=1,
            enabled=True, status="active", connected_at=datetime.now(timezone.utc)))
        db.execute(m.AccountTestResult.__table__.insert().values(
            id=1, account_id=1, ok=True, payload={"x": 1}, fetched_at=datetime.now(timezone.utc)))
        db.commit()
    blob_before = sf().execute(select(m.MetaConnection.token_ciphertext)).scalar()

    command.upgrade(cfg, "head")
    insp = inspect(make_engine(url))
    assert {"media", "metric_snapshots", "sync_runs", "run_errors"} <= set(insp.get_table_names())
    with sf() as db:
        assert db.scalar(select(func.count()).select_from(m.InstagramAccount)) == 1
        assert db.scalar(select(func.count()).select_from(m.AccountTestResult)) == 1
        assert db.execute(select(m.MetaConnection.token_ciphertext)).scalar() == blob_before
        assert cipher.decrypt(blob_before) == TOKEN
        # existing connections become Facebook Login connections (migration 0009 default)
        assert db.execute(select(m.MetaConnection.provider)).scalar() == m.PROVIDER_FACEBOOK

    command.downgrade(cfg, "0001")  # rollback removes only the new tables
    names = set(inspect(make_engine(url)).get_table_names())
    assert "media" not in names and {"users", "instagram_accounts", "meta_connections"} <= names
    with sf() as db:
        assert db.scalar(select(func.count()).select_from(m.InstagramAccount)) == 1


# ------------------------------------------------------------------ 12-13 web: access control + Test fetch
def csrf_of(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def login(c, email, role):
    page = c.get("/dev/login")
    c.post("/dev/login", data={"email": email, "role": role, "csrf_token": csrf_of(page.text)})
    return csrf_of(c.get("/").text)


def web(world):
    return create_app(world["settings"], session_factory=world["sf"], graph_factory=world["factory"])


def test_ingest_and_media_pages_enforce_client_membership(world):
    app = web(world)
    acc_id = world["ids"]["account"]
    admin = TestClient(app)
    csrf = login(admin, "admin@x.com", "ADMIN")
    r = admin.post(f"/accounts/{acc_id}/ingest", data={"csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/accounts/{acc_id}/media"
    page = admin.get(f"/accounts/{acc_id}/media").text
    assert "Ingestion success" in page and "5 media stored" in page and "m0" in page

    other = TestClient(app)
    csrf_o = login(other, "creator@x.com", "CREATOR")
    assert other.get(f"/accounts/{acc_id}/media").status_code == 404
    assert other.post(f"/accounts/{acc_id}/ingest", data={"csrf_token": csrf_o}).status_code == 404
    runs_before = count(world, m.SyncRun)
    assert "m0" not in other.get("/").text and count(world, m.SyncRun) == runs_before
    assert other.post(f"/accounts/{acc_id}/ingest", data={}).status_code == 403  # CSRF still enforced

    with world["sf"]() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == "creator@x.com"))
        db.add(m.ClientMembership(user_id=uid, client_id=world["ids"]["client"]))
        db.commit()
    assert other.get(f"/accounts/{acc_id}/media").status_code == 200


def test_test_fetch_still_works_and_stays_bounded(world):
    app = web(world)
    c = TestClient(app)
    csrf = login(c, "admin@x.com", "ADMIN")
    acc_id = world["ids"]["account"]
    t = c.post(f"/accounts/{acc_id}/test", data={"csrf_token": csrf}, headers={"HX-Request": "true"})
    assert t.status_code == 200 and "saved: <strong>0</strong>" in t.text
    media_calls = [p for p, _ in world["fake"]["meta"].calls if p.endswith("/media")]
    assert len(media_calls) == 1  # one page, one item: never a full historical scan
    assert count(world, m.Media) == 0 and count(world, m.SyncRun) == 0
    assert "No media ingestion yet" in c.get("/").text


# ------------------------------------------------------------------ metric display formatting
from insta_web.app import format_metric


@pytest.mark.parametrize("value,expected", [
    (2518185.0, "2,518,185"),
    (2518185, "2,518,185"),
    (355.0, "355"),
    (0.0, "0"),
    (0, "0"),
    (7796.0, "7,796"),
    (12.5, "12.5"),
    (0.125, "0.125"),
    (1234.56789, "1,234.5679"),
    (-3.0, "-3"),
    (None, ""),
])
def test_format_metric(value, expected):
    assert format_metric(value) == expected


def test_media_page_formats_stored_values(world):
    ingest(world)
    with world["sf"]() as db:  # set real-shaped stored values on the single run's rows
        rows = {s.metric: s for s in db.scalars(select(m.MetricSnapshot).join(
            m.Media, m.Media.id == m.MetricSnapshot.media_id).where(m.Media.ig_media_id == "m0"))}
        rows["ig_reels_video_view_total_time"].value = 2518185.0
        rows["views"].value = 355.0
        rows["saved"].value = 0.0
        rows["ig_reels_avg_watch_time"].value = 12.5
        rows["reach"].status, rows["reach"].value = m.SNAP_MISSING, None
        db.commit()
    c = TestClient(web(world))
    login(c, "admin@x.com", "ADMIN")
    page = c.get(f"/accounts/{world['ids']['account']}/media").text
    assert "ig_reels_video_view_total_time: <strong>2,518,185</strong>" in page
    assert "views: <strong>355</strong>" in page
    assert "saved: <strong>0</strong>" in page
    assert "ig_reels_avg_watch_time: <strong>12.5</strong>" in page
    assert 'reach: <span class="muted"' in page and ">missing</span>" in page  # unchanged behaviour
    assert "e+06" not in page
