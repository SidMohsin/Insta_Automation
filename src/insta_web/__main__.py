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


def check_config(env_file=None) -> int:
    """Report every configuration problem at once. Prints names/status only, never values."""
    settings, problems = diagnose_settings(env_file)
    print(f"APP_ENV={settings.app_env} dev_login={'on' if settings.dev_login_enabled else 'off'}")
    print(f"DATABASE_URL: {'custom' if os.environ.get('DATABASE_URL') else 'default (data/app.db)'}")
    print(f"Login flow: {'Facebook Login for Business (config_id)' if settings.meta_login_config_id else 'classic Facebook Login (scope fallback)'}")
    print(f"Redirect URI: {settings.meta_redirect_uri}")
    if not problems:
        print("OK: no configuration problems found.")
        return 0
    print(f"{len(problems)} configuration problem(s):")
    for p in problems:
        print(f"  - {p}")
    return 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="insta_web")
    p.add_argument("command", choices=["migrate", "serve", "gen-key", "check-config"])
    p.add_argument("--port", type=int, default=8000)
    args = p.parse_args(argv)

    if args.command == "gen-key":
        # Prints a NEW key for you to paste into .env yourself. Nothing is written.
        from .security import generate_key
        print(generate_key())
        return 0
    if args.command == "check-config":
        return check_config()
    try:
        settings = load_settings()
    except SettingsError as e:
        print(f"CONFIG ERROR: {e}", file=sys.stderr)
        return 2

    if args.command == "migrate":
        migrate(settings.database_url)
        print("Database is at the latest migration.")
        return 0

    import uvicorn
    from .app import create_app
    # Loopback only: this slice is for local development.
    uvicorn.run(create_app(settings), host="127.0.0.1", port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
