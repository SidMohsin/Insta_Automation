"""python -m insta_web <migrate|serve|gen-key|check-config>"""
import argparse
import os
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config

from .settings import SettingsError, diagnose_settings, load_settings

MIGRATIONS = Path(__file__).parent / "migrations"


def alembic_config(database_url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def migrate(database_url: str) -> None:
    if database_url.startswith("sqlite:///"):
        Path(database_url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(alembic_config(database_url), "head")


def run_worker(settings, *, once: bool, interval_minutes: int) -> int:
    """Run worker cycles. --once: a single cycle (exit code 0 even if accounts failed;
    per-account outcomes are recorded in the database). Otherwise loop until Ctrl+C."""
    import logging
    import time

    from .db import make_engine, make_session_factory
    from .meta_connector import default_graph_factories
    from .security import install_log_redaction
    from .worker import run_cycle

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    install_log_redaction()
    sf = make_session_factory(make_engine(settings.database_url))
    factory = default_graph_factories(settings)  # Facebook or Instagram Login per connection
    while True:
        cycle = run_cycle(sf, settings, factory)
        if cycle is None:
            print("Another worker is running; this cycle was skipped.")
        else:
            print(f"Cycle {cycle.id} {cycle.status}: {cycle.accounts_processed} processed, "
                  f"{cycle.accounts_skipped} skipped, {cycle.accounts_failed} failed.")
            for o in cycle.outcomes:
                print(f"  account {o.get('account_id')} @{o.get('username', '')}: {o.get('outcome')}"
                      + (f" ({o['detail']})" if o.get("detail") else ""))
        if once:
            return 0 if cycle is None or cycle.status == "completed" else 1
        try:
            time.sleep(max(1, interval_minutes) * 60)
        except KeyboardInterrupt:
            return 0


def set_role(settings, email: str | None, role: str | None) -> int:
    """Bootstrap/maintenance: set a user's role (e.g. the first ADMIN under Google sign-in)."""
    from sqlalchemy import select

    from . import audit
    from . import models as m
    from .db import make_engine, make_session_factory
    if not email or not role:
        print("Usage: python -m insta_web set-role --email user@domain --role ADMIN", file=sys.stderr)
        return 2
    with make_session_factory(make_engine(settings.database_url))() as db:
        user = db.scalar(select(m.User).where(m.User.email == email.strip().lower()))
        if user is None:
            print(f"No user {email}. Add them first: python -m insta_web add-user --email {email} --role {role}",
                  file=sys.stderr)
            return 1
        old, user.role = user.role, role
        db.commit()
        audit.record(db, "user.set_role", actor_label="cli", entity_type="user", entity_id=user.id,
                     details={"from": old, "to": role})
    print(f"{email}: {old} -> {role}")
    return 0


def add_user(settings, email: str | None, role: str | None) -> int:
    """Bootstrap: add a person who may sign in with Google (e.g. the first ADMIN on a fresh
    server; later admins add people on the Users page). Sign-in is invite-only."""
    from sqlalchemy import select

    from . import audit
    from . import models as m
    from .db import make_engine, make_session_factory
    email = (email or "").strip().lower()
    if not role or email.count("@") != 1 or email.startswith("@") or email.endswith("@") or " " in email:
        print("Usage: python -m insta_web add-user --email person@example.com --role ADMIN", file=sys.stderr)
        return 2
    domain = settings.google_workspace_domain
    if domain and email.rsplit("@", 1)[1] != domain:
        print(f"Only @{domain} accounts can sign in (GOOGLE_WORKSPACE_DOMAIN); {email} could never log in.",
              file=sys.stderr)
        return 2
    with make_session_factory(make_engine(settings.database_url))() as db:
        if db.scalar(select(m.User).where(m.User.email == email)) is not None:
            print(f"{email} already exists; use set-role to change the role.", file=sys.stderr)
            return 1
        user = m.User(email=email, name=email.split("@")[0], role=role)
        db.add(user)
        db.commit()
        audit.record(db, "user.create", actor_label="cli", entity_type="user", entity_id=user.id,
                     details={"role": role})
    print(f"Added {email} as {role}. They can now sign in with Google using exactly this email.")
    return 0


def hourly_test_sync(settings) -> int:
    """Run only the TEST-ONLY hourly sheet refresh once, under the worker lease (no overlap
    with a scheduled cycle). Off unless HOURLY_TEST_SHEET_ID is set."""
    import logging

    from .db import make_engine, make_session_factory, utcnow
    from .meta_connector import default_graph_factories
    from .security import TokenCipher, install_log_redaction
    from .worker import acquire_lock, default_holder, release_lock, run_hourly_test

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    install_log_redaction()
    if not settings.hourly_test_sheet_id:
        print("HOURLY_TEST_SHEET_ID is not set; the hourly test sync is off.")
        return 0
    with make_session_factory(make_engine(settings.database_url))() as db:
        holder = default_holder()
        if not acquire_lock(db, holder, utcnow()):
            print("A worker cycle is running; try again in a few minutes.")
            return 1
        try:
            res = run_hourly_test(db, TokenCipher(settings.token_encryption_key), settings,
                                  default_graph_factories(settings), None, utcnow())
        finally:
            release_lock(db, holder)
    if res is None:
        print("Hourly test sync failed; see the log and the audit entry.")
        return 1
    print(f"Hourly test sync: {res.status} | sheet {res.spreadsheet_id} | tab {res.tab!r} {res.detail}")
    for r in res.rows:
        print(f"  row {r.row} {r.shortcode}: {r.status} {r.values} {r.detail}")
    return 0 if res.status in ("completed", "off") else 1


def healthcheck(settings) -> int:
    """Exit 0 when healthy, 1 otherwise (for cron/systemd alerting). Prints counts only."""
    from .db import make_engine, make_session_factory
    from .ops import health_summary
    with make_session_factory(make_engine(settings.database_url))() as db:
        s = health_summary(db)
    print(f"status: {s['status']} | migration {s.get('migration')} | last worker cycle "
          f"{s.get('worker_last_cycle_min_ago')} min ago")
    for p_ in s["problems"]:
        print(f"  problem: {p_}")
    return 0 if s["status"] == "ok" else 1


def backup(settings, dest: str, keep_days: int) -> int:
    """Local verified backup, then (if OFFSITE_BACKUP_REMOTE is set) an off-site copy.
    Exit 1 when the off-site copy fails, so systemd's OnFailure alert fires."""
    from .ops import OffsiteError, backup_sqlite, offsite_copy
    path = backup_sqlite(settings.database_url, dest, keep_days)
    print(f"Backup written and verified: {path}")
    if not settings.offsite_backup_remote:
        print("Off-site copy: not configured (OFFSITE_BACKUP_REMOTE is empty).")
        return 0
    try:
        target = offsite_copy(path, settings.offsite_backup_remote, settings.offsite_backup_keep_days)
    except OffsiteError as e:
        print(f"OFF-SITE COPY FAILED: {e}", file=sys.stderr)
        return 1
    print(f"Off-site copy written and verified by rclone: {target} "
          f"(remote copies older than {settings.offsite_backup_keep_days} days removed)")
    return 0


def send_alert_command(unit: str) -> int:
    """Post an alert to ALERT_WEBHOOK_URL (used by insta-alert@.service; `--unit test` checks the
    setup). Reads settings leniently: an alert about a broken config must still go out."""
    from .ops import alert_text, health_summary, send_alert
    from .settings import _read_settings
    settings, _ = _read_settings(None)
    if not settings.alert_webhook_url:
        print("ALERT_WEBHOOK_URL is not set; no alert was sent.", file=sys.stderr)
        return 1
    summary = None
    if unit != "test":
        try:
            from .db import make_engine, make_session_factory
            with make_session_factory(make_engine(settings.database_url))() as db:
                summary = health_summary(db)
        except Exception:  # noqa: BLE001 - still send the alert
            summary = None
    try:
        send_alert(settings.alert_webhook_url, alert_text(unit, summary))
    except (ValueError, RuntimeError) as e:
        print(f"Alert not sent: {e}", file=sys.stderr)
        return 1
    print("Alert sent.")
    return 0


def sheet_sync_once(settings, source_id: int | None) -> int:
    """Run the general sheet sync once for one connected sheet (same service as the worker and
    'Sync now'). Writes only if the sheet is approved AND SHEETS_WRITE_ENABLED is on."""
    import logging

    from . import models as m
    from . import sheet_sync
    from .db import make_engine, make_session_factory
    from .meta_connector import default_graph_factories
    from .security import TokenCipher, install_log_redaction
    from .worker import default_sheets_factories

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    install_log_redaction()
    if not source_id:
        print("Usage: python -m insta_web sheet-sync --source <id>", file=sys.stderr)
        return 2
    reader_f, writer_f = default_sheets_factories(settings)
    with make_session_factory(make_engine(settings.database_url))() as db:
        source = db.get(m.SheetSource, source_id)
        if source is None:
            print(f"No connected sheet with id {source_id}.", file=sys.stderr)
            return 2
        run = sheet_sync.run_source(db, source, cipher=TokenCipher(settings.token_encryption_key),
                                    settings=settings, graph_factory=default_graph_factories(settings),
                                    reader_factory=reader_f, writer_factory=writer_f, trigger="manual")
        if run is None:
            print("This sheet is being synchronized right now; try again shortly.")
            return 1
        print(f"Sheet sync run {run.id}: {run.status} ({run.mode}) {run.counts}")
        for reason in run.blocked_reasons or []:
            print(f"  write blocked: {reason}")
        if run.error_summary:
            print(f"  note: {run.error_summary}")
    return 0 if run.status in ("completed", "partial") else 1


def unlink_identity(settings, email: str | None) -> int:
    """Admin resolution for a reassigned/conflicting Google account: remove the user's
    Google identity link. Role and memberships are unchanged; the next Google sign-in
    with this email links whichever verified identity signs in first, so run this only
    after deciding who should own the account (deactivate or rename the user otherwise)."""
    from sqlalchemy import select

    from . import audit
    from . import models as m
    from .db import make_engine, make_session_factory
    if not email:
        print("Usage: python -m insta_web unlink-identity --email user@domain", file=sys.stderr)
        return 2
    with make_session_factory(make_engine(settings.database_url))() as db:
        user = db.scalar(select(m.User).where(m.User.email == email.strip().lower()))
        ident = user and db.scalar(select(m.UserIdentity).where(m.UserIdentity.user_id == user.id))
        if not ident:
            print(f"No linked identity for {email}.", file=sys.stderr)
            return 1
        db.delete(ident)
        db.commit()
        audit.record(db, "user.unlink_identity", actor_label="cli", entity_type="user", entity_id=user.id,
                     details={"provider": ident.provider})
    print(f"{email}: Google identity unlinked (role and memberships unchanged).")
    return 0


def check_config(env_file=None) -> int:
    """Report every configuration problem at once. Prints names/status only, never values."""
    settings, problems = diagnose_settings(env_file)
    print(f"APP_ENV={settings.app_env} dev_login={'on' if settings.dev_login_enabled else 'off'}")
    print(f"DATABASE_URL: {'custom' if os.environ.get('DATABASE_URL') else 'default (data/app.db)'}")
    print(f"Login flow: {'Facebook Login for Business (config_id)' if settings.meta_login_config_id else 'classic Facebook Login (scope fallback)'}")
    print(f"Redirect URI: {settings.meta_redirect_uri}")
    scope = ("@" + settings.google_workspace_domain + " accounts") if settings.google_workspace_domain else "any Google account"
    print(f"Google sign-in: {'configured, invite-only, ' + scope if settings.google_configured else 'not configured (missing ' + ', '.join(settings.missing_google_settings()) + ')'}")
    from .milestones import test_windows_enabled
    if test_windows_enabled():
        print("WARNING: ALLOW_TEST_WINDOWS is on (1-day test milestones). Turn it off on servers with real sheets.")
    if not problems:
        print("OK: no configuration problems found.")
        return 0
    print(f"{len(problems)} configuration problem(s):")
    for p in problems:
        print(f"  - {p}")
    return 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="insta_web")
    p.add_argument("command", choices=["migrate", "serve", "gen-key", "check-config", "worker", "set-role", "add-user",
                                       "unlink-identity",
                                       "hourly-test-sync", "sheet-sync", "healthcheck", "backup", "alert"])
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--ssl-certfile", help="serve: TLS certificate (local HTTPS for OAuth redirect URIs)")
    p.add_argument("--ssl-keyfile", help="serve: TLS private key for --ssl-certfile")
    p.add_argument("--once", action="store_true", help="worker: run one cycle and exit (for Task Scheduler)")
    p.add_argument("--interval-minutes", type=int, default=60, help="worker: minutes between cycles")
    p.add_argument("--source", type=int, help="sheet-sync: connected sheet (source) id")
    p.add_argument("--dest", default="data/backups", help="backup: destination folder")
    p.add_argument("--keep-days", type=int, default=30, help="backup: days of backups to keep")
    p.add_argument("--unit", default="test", help="alert: failed systemd unit (default: send a test alert)")
    p.add_argument("--email", help="set-role / add-user: user email")
    p.add_argument("--role", choices=["ADMIN", "STUDIO_MANAGER", "CREATOR"], help="set-role / add-user: role")
    args = p.parse_args(argv)

    if args.command == "gen-key":
        # Prints a NEW key for you to paste into .env yourself. Nothing is written.
        from .security import generate_key
        print(generate_key())
        return 0
    if args.command == "check-config":
        return check_config()
    if args.command == "alert":
        return send_alert_command(args.unit)   # must work even when the config is broken
    try:
        settings = load_settings()
    except SettingsError as e:
        print(f"CONFIG ERROR: {e}", file=sys.stderr)
        return 2

    if args.command == "migrate":
        migrate(settings.database_url)
        print("Database is at the latest migration.")
        return 0
    if args.command == "worker":
        return run_worker(settings, once=args.once, interval_minutes=args.interval_minutes)
    if args.command == "set-role":
        return set_role(settings, args.email, args.role)
    if args.command == "add-user":
        return add_user(settings, args.email, args.role)
    if args.command == "unlink-identity":
        return unlink_identity(settings, args.email)
    if args.command == "hourly-test-sync":
        return hourly_test_sync(settings)
    if args.command == "sheet-sync":
        return sheet_sync_once(settings, args.source)
    if args.command == "healthcheck":
        return healthcheck(settings)
    if args.command == "backup":
        return backup(settings, args.dest, args.keep_days)

    import uvicorn
    from .app import create_app
    # Loopback only: this slice is for local development.
    if bool(args.ssl_certfile) != bool(args.ssl_keyfile):
        print("--ssl-certfile and --ssl-keyfile must be given together.", file=sys.stderr)
        return 2
    uvicorn.run(create_app(settings), host="127.0.0.1", port=args.port,
                ssl_certfile=args.ssl_certfile, ssl_keyfile=args.ssl_keyfile)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
