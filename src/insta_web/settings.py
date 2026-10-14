"""Web-app settings. Read from the environment / .env; secrets are never logged.

Production is the default. The development login can only be enabled when
APP_ENV=development AND DEV_LOGIN_ENABLED=1; any other combination with
DEV_LOGIN_ENABLED=1 refuses to start.
"""
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_URL = f"sqlite:///{(PROJECT_ROOT / 'data' / 'app.db').as_posix()}"
DEFAULT_REDIRECT_URI = "http://localhost:8000/auth/meta/callback"

# Facebook Login permissions proven live with insights in this project.
REQUIRED_META_PERMISSIONS = (
    "instagram_basic",
    "instagram_manage_insights",
    "pages_show_list",
    "pages_read_engagement",
)


class SettingsError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    app_env: str = "production"
    dev_login_enabled: bool = False
    database_url: str = DEFAULT_DB_URL
    session_secret: str = field(default="", repr=False)
    token_encryption_key: str = field(default="", repr=False)
    meta_app_id: str = ""
    meta_app_secret: str = field(default="", repr=False)
    meta_login_config_id: str = ""
    meta_redirect_uri: str = DEFAULT_REDIRECT_URI
    graph_version: str = "v23.0"
    ingest_max_media: int = 1000  # safety limit per ingestion run; reaching it marks the run partial

    @property
    def is_development(self) -> bool:
        return self.app_env == "development"

    @property
    def meta_oauth_configured(self) -> bool:
        return bool(self.meta_app_id and self.meta_app_secret)

    def missing_meta_settings(self) -> list[str]:
        missing = []
        if not self.meta_app_id:
            missing.append("META_APP_ID")
        if not self.meta_app_secret:
            missing.append("META_APP_SECRET")
        return missing


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def _read_settings(env_file: Path | None) -> tuple[Settings, list[str]]:
    """Build settings and collect every startup-blocking problem (names only, no values)."""
    load_dotenv(env_file or PROJECT_ROOT / ".env")
    problems = []
    app_env = os.environ.get("APP_ENV", "production").strip().lower() or "production"
    dev_login = _flag("DEV_LOGIN_ENABLED")
    if dev_login and app_env != "development":
        problems.append("DEV_LOGIN_ENABLED=1 is only allowed with APP_ENV=development. Refusing to start.")
        dev_login = False

    session_secret = os.environ.get("SESSION_SECRET", "").strip()
    if not session_secret:
        if app_env != "development":
            problems.append("SESSION_SECRET is required outside development "
                            "(for local use set APP_ENV=development).")
        # Ephemeral per-process secret: sessions reset on restart. Never persisted.
        session_secret = secrets.token_urlsafe(32)

    raw_max = os.environ.get("INGEST_MAX_MEDIA", "").strip() or "1000"
    try:
        ingest_max_media = int(raw_max)
        if ingest_max_media < 1:
            raise ValueError
    except ValueError:
        problems.append("INGEST_MAX_MEDIA must be a positive integer.")
        ingest_max_media = 1000

    settings = Settings(
        app_env=app_env,
        dev_login_enabled=dev_login,
        database_url=os.environ.get("DATABASE_URL", "").strip() or DEFAULT_DB_URL,
        session_secret=session_secret,
        token_encryption_key=os.environ.get("TOKEN_ENCRYPTION_KEY", "").strip(),
        meta_app_id=os.environ.get("META_APP_ID", "").strip(),
        meta_app_secret=os.environ.get("META_APP_SECRET", "").strip(),
        meta_login_config_id=os.environ.get("META_LOGIN_CONFIG_ID", "").strip(),
        meta_redirect_uri=os.environ.get("META_REDIRECT_URI", "").strip() or DEFAULT_REDIRECT_URI,
        graph_version=os.environ.get("META_GRAPH_VERSION", "").strip() or "v23.0",
        ingest_max_media=ingest_max_media,
    )
    return settings, problems


def load_settings(env_file: Path | None = None) -> Settings:
    """Strict: refuses to start if any startup-blocking problem exists."""
    settings, problems = _read_settings(env_file)
    if problems:
        raise SettingsError(" ".join(problems))
    return settings


def diagnose_settings(env_file: Path | None = None) -> tuple[Settings, list[str]]:
    """All problems at once, for `check-config`: startup blockers plus missing
    Meta OAuth settings and an invalid/missing token encryption key."""
    from .security import CryptoError, TokenCipher  # local import: avoid cycle

    settings, problems = _read_settings(env_file)
    problems = list(problems)
    problems += [f"{name} is not set (required to connect Instagram)."
                 for name in settings.missing_meta_settings()]
    try:
        TokenCipher(settings.token_encryption_key)
    except CryptoError as e:
        problems.append(f"{e} (required to store Instagram credentials; "
                        "create one with: python -m insta_web gen-key).")
    return settings, problems
