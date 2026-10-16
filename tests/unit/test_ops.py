"""Operations: /healthz (no sign-in, no data), healthcheck exit codes, SQLite backup + retention."""
import sqlite3
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from insta_web import models as m
from insta_web import ops
from insta_web.__main__ import migrate
from insta_web.app import create_app
from insta_web.db import make_engine, make_session_factory
from insta_web.settings import Settings

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)


def setup(tmp_path):
    url = f"sqlite:///{(tmp_path / 'o.db').as_posix()}"
    migrate(url)
    return url, make_session_factory(make_engine(url))


def test_health_summary_and_healthz(tmp_path):
    url, sf = setup(tmp_path)
    with sf() as db:
        s = ops.health_summary(db, NOW)
        assert s["status"] == "degraded" and "never completed" in s["problems"][0]
        db.add(m.WorkerCycle(holder="h", status="completed", started_at=NOW - timedelta(minutes=30), outcomes=[],
                             accounts_considered=0, accounts_processed=0, accounts_skipped=0, accounts_failed=0))
        db.commit()
        assert ops.health_summary(db, NOW)["status"] == "ok"
        assert "no completed worker cycle" in ops.health_summary(db, NOW + timedelta(hours=3))["problems"][0]
    app = create_app(Settings(app_env="development", database_url=url, session_secret="s" * 40), session_factory=sf)
    r = TestClient(app).get("/healthz")                     # no sign-in needed
    assert r.status_code in (200, 503) and set(r.json()) >= {"status", "problems", "migration"}
    assert "@" not in r.text and "token" not in r.text.lower()


def test_backup_is_consistent_and_old_backups_expire(tmp_path):
    url, sf = setup(tmp_path)
    with sf() as db:
        db.add(m.User(email="a@x.com", role="ADMIN"))
        db.commit()
    dest = tmp_path / "backups"
    old = ops.backup_sqlite(url, dest, keep_days=30, now=NOW - timedelta(days=40))
    new = ops.backup_sqlite(url, dest, keep_days=30, now=NOW)
    assert not old.exists() and new.exists()                # retention: 40-day-old copy removed
    d = sqlite3.connect(new)
    assert d.execute("select email from users").fetchone()[0] == "a@x.com"
    assert d.execute("pragma integrity_check").fetchone()[0] == "ok"
