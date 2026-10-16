"""Operations: /healthz (no sign-in, no data), healthcheck exit codes, SQLite backup + retention."""
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone

import httpx
import pytest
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


# ------------------------------------------------------------------ chat alerts (webhook)
class Resp:
    def __init__(self, code):
        self.status_code = code


def test_alert_posts_text_and_never_reveals_the_webhook_url():
    sent = []
    url = "https://chat.googleapis.com/v1/spaces/X/messages?key=SECRETKEY&token=SECRETTOKEN"
    ops.send_alert(url, "hello", post=lambda u, json, timeout: sent.append((u, json)) or Resp(200))
    assert sent == [(url, {"text": "hello"})]
    with pytest.raises(RuntimeError) as e:
        ops.send_alert(url, "x", post=lambda *a, **k: Resp(403))
    assert "403" in str(e.value) and "SECRET" not in str(e.value)

    def unreachable(u, **k):
        raise httpx.ConnectError(f"cannot connect to {u}")
    with pytest.raises(RuntimeError) as e:
        ops.send_alert(url, "x", post=unreachable)
    assert "SECRET" not in str(e.value) and e.value.__cause__ is None and e.value.__suppress_context__
    with pytest.raises(ValueError):
        ops.send_alert("http://insecure.example/hook", "x", post=lambda *a, **k: Resp(200))


def test_alert_text_has_counts_only():
    t = ops.alert_text("insta-healthcheck.service", {"status": "degraded", "problems": ["2 sheet sync(s) failed"]}, "srv")
    assert "insta-healthcheck.service failed" in t and "2 sheet sync(s) failed" in t and "journalctl" in t
    assert "Alerts are working" in ops.alert_text("test", None, "srv")
    assert "unavailable" in ops.alert_text("insta-web.service", None, "srv")


def test_alert_command_reads_webhook_from_env(monkeypatch, capsys):
    from insta_web import __main__ as cli
    from insta_web import settings as st
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)          # never read the real .env
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)
    assert cli.main(["alert"]) == 1 and "not set" in capsys.readouterr().err
    sent = []
    monkeypatch.setattr(ops.httpx, "post", lambda u, json, timeout: sent.append(json) or Resp(200))
    monkeypatch.setenv("ALERT_WEBHOOK_URL", "https://hooks.example/abc")
    assert cli.main(["alert", "--unit", "test"]) == 0 and "test alert" in sent[0]["text"]
    assert "hooks.example" not in capsys.readouterr().out


# ------------------------------------------------------------------ off-site backup copies (rclone)
class Run:
    def __init__(self, codes=(0, 0), stderr=""):
        self.calls, self.codes, self.stderr = [], list(codes), stderr

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, self.codes.pop(0), "", self.stderr)


def test_offsite_copy_uploads_then_expires_old_copies(tmp_path):
    f = tmp_path / "app-20261016T023000Z.db"
    f.write_bytes(b"x")
    run = Run()
    assert ops.offsite_copy(f, "insta-offsite:backups", 90, run=run) == "insta-offsite:backups/app-20261016T023000Z.db"
    assert run.calls == [["rclone", "copyto", str(f), "insta-offsite:backups/app-20261016T023000Z.db"],
                         ["rclone", "delete", "insta-offsite:backups", "--min-age", "90d", "--include", "app-*.db"]]
    assert ops.offsite_copy(f, "insta-offsite:", 90, run=Run()) == "insta-offsite:app-20261016T023000Z.db"


def test_offsite_copy_failures_are_clear_and_redacted(tmp_path):
    f = tmp_path / "app-20261016T023000Z.db"
    f.write_bytes(b"x")
    run = Run(codes=(1,), stderr="Failed to copy: access_token=ya29.SECRETVALUE denied")
    with pytest.raises(ops.OffsiteError) as e:
        ops.offsite_copy(f, "insta-offsite:", 90, run=run)
    assert "copyto failed" in str(e.value) and "SECRETVALUE" not in str(e.value)
    assert len(run.calls) == 1                                              # nothing deleted after a failed upload

    def missing(cmd, **kw):
        raise FileNotFoundError(cmd[0])
    with pytest.raises(ops.OffsiteError, match="not installed"):
        ops.offsite_copy(f, "insta-offsite:", 90, run=missing)
    with pytest.raises(ops.OffsiteError, match="rclone remote"):
        ops.offsite_copy(f, "/local/path", 90, run=Run())


def test_backup_command_off_site_step(tmp_path, monkeypatch, capsys):
    from insta_web import __main__ as cli
    url, _ = setup(tmp_path)
    base = dict(app_env="development", database_url=url, session_secret="s" * 40)
    assert cli.backup(Settings(**base), str(tmp_path / "b"), 30) == 0
    assert "not configured" in capsys.readouterr().out
    run = Run()
    monkeypatch.setattr(ops.subprocess, "run", run)
    assert cli.backup(Settings(**base, offsite_backup_remote="insta-offsite:"), str(tmp_path / "b"), 30) == 0
    assert run.calls[0][1] == "copyto" and run.calls[1][:3] == ["rclone", "delete", "insta-offsite:"]
    monkeypatch.setattr(ops.subprocess, "run", Run(codes=(1,), stderr="quota"))
    assert cli.backup(Settings(**base, offsite_backup_remote="insta-offsite:"), str(tmp_path / "b"), 30) == 1
    assert "OFF-SITE COPY FAILED" in capsys.readouterr().err
    assert len(list((tmp_path / "b").glob("app-*.db"))) >= 1                 # local backup kept anyway
