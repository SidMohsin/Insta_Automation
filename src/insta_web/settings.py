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
DEFAULT_GOOGLE_REDIRECT_URI = "http://localhost:8000/auth/google/callback"
DEFAULT_INSTAGRAM_REDIRECT_URI = "http://localhost:8000/auth/instagram/callback"

# Facebook Login permissions proven live with insights in this project.
REQUIRED_META_PERMISSIONS = (
    "instagram_basic",
    "instagram_manage_insights",
    "pages_show_list",
    "pages_read_engagement",
)

# Instagram API with Instagram Login (graph.instagram.com): media list + media insights.
REQUIRED_INSTAGRAM_PERMISSIONS = (
    "instagram_business_basic",
    "instagram_business_manage_insights",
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
    # Google service-account key file (same variable the legacy CLI uses); used for Sheets.
    google_service_account_file: str = ""
    # Phase 8: Google Sheets writes are OFF unless explicitly enabled (and only to test copies).
    sheets_write_enabled: bool = False
    google_client_id: str = ""
    google_client_secret: str = field(default="", repr=False)
    google_workspace_domain: str = ""
    google_redirect_uri: str = DEFAULT_GOOGLE_REDIRECT_URI
    # Instagram Login: the *Instagram* app ID/secret shown under Instagram > API setup with
    # Instagram login in the Meta App Dashboard (not the Meta app ID). Optional.
    instagram_app_id: str = ""
    instagram_app_secret: str = field(default="", repr=False)
    instagram_redirect_uri: str = DEFAULT_INSTAGRAM_REDIRECT_URI
    # TEST ONLY: the single spreadsheet whose 'Hourly ...' columns the worker refreshes every
    # hour with the latest lifetime values. Empty = feature off. Never touches 7-day columns.
    hourly_test_sheet_id: str = ""
    # Operations. The webhook URL is a secret (anyone with it can post to the chat space).
    alert_webhook_url: str = field(default="", repr=False)
    # rclone remote for off-site backup copies, e.g. "insta-offsite:" (empty = local only).
    # Credentials live in rclone's own config file on the server, never in .env.
    offsite_backup_remote: str = ""
    offsite_backup_keep_days: int = 90

    @property
    def instagram_login_configured(self) -> bool:
        return bool(self.instagram_app_id and self.instagram_app_secret)

    def missing_instagram_settings(self) -> list[str]:
        return [n for n, v in (("INSTAGRAM_APP_ID", self.instagram_app_id),
                               ("INSTAGRAM_APP_SECRET", self.instagram_app_secret)) if not v]

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret and self.google_workspace_domain)

    def missing_google_settings(self) -> list[str]:
        return [n for n, v in (("GOOGLE_OIDC_CLIENT_ID", self.google_client_id),
                               ("GOOGLE_OIDC_CLIENT_SECRET", self.google_client_secret),
                               ("GOOGLE_WORKSPACE_DOMAIN", self.google_workspace_domain)) if not v]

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
    try:
        offsite_keep = int(os.environ.get("OFFSITE_BACKUP_KEEP_DAYS", "").strip() or "90")
        if offsite_keep < 1:
            raise ValueError
    except ValueError:
        problems.append("OFFSITE_BACKUP_KEEP_DAYS must be a positive integer.")
        offsite_keep = 90

    google = {
        "google_client_id": os.environ.get("GOOGLE_OIDC_CLIENT_ID", "").strip(),
        "google_client_secret": os.environ.get("GOOGLE_OIDC_CLIENT_SECRET", "").strip(),
        "google_workspace_domain": os.environ.get("GOOGLE_WORKSPACE_DOMAIN", "").strip().lower(),
        "google_redirect_uri": os.environ.get("GOOGLE_REDIRECT_URI", "").strip() or DEFAULT_GOOGLE_REDIRECT_URI,
    }
    if google["google_workspace_domain"] and ("@" in google["google_workspace_domain"]
                                              or "." not in google["google_workspace_domain"]):
        problems.append("GOOGLE_WORKSPACE_DOMAIN must be a domain like example.com (no @).")
    missing_google = [n for n, k in (("GOOGLE_OIDC_CLIENT_ID", "google_client_id"),
                                     ("GOOGLE_OIDC_CLIENT_SECRET", "google_client_secret"),
                                     ("GOOGLE_WORKSPACE_DOMAIN", "google_workspace_domain")) if not google[k]]
    if app_env != "development" and missing_google:
        # Fail closed: production has no other way to sign in.
        problems.append("Google sign-in is required outside development; missing: " + ", ".join(missing_google) + ".")
    explicit_redirect = os.environ.get("GOOGLE_REDIRECT_URI", "").strip()
    if app_env != "development":
        # No silent localhost fallback outside development, and never plain http there.
        if not explicit_redirect:
            problems.append("GOOGLE_REDIRECT_URI must be set explicitly outside development.")
        elif not explicit_redirect.lower().startswith("https://"):
            problems.append("GOOGLE_REDIRECT_URI must use https:// outside development.")

    instagram_redirect = os.environ.get("INSTAGRAM_REDIRECT_URI", "").strip() or DEFAULT_INSTAGRAM_REDIRECT_URI
    if app_env != "development" and os.environ.get("INSTAGRAM_APP_ID", "").strip()             and not instagram_redirect.lower().startswith("https://"):
        problems.append("INSTAGRAM_REDIRECT_URI must use https:// outside development.")

    settings = Settings(
        **google,
        instagram_app_id=os.environ.get("INSTAGRAM_APP_ID", "").strip(),
        instagram_app_secret=os.environ.get("INSTAGRAM_APP_SECRET", "").strip(),
        instagram_redirect_uri=instagram_redirect,
        hourly_test_sheet_id=os.environ.get("HOURLY_TEST_SHEET_ID", "").strip(),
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
        google_service_account_file=os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip(),
        sheets_write_enabled=_flag("SHEETS_WRITE_ENABLED"),
        alert_webhook_url=os.environ.get("ALERT_WEBHOOK_URL", "").strip(),
        offsite_backup_remote=os.environ.get("OFFSITE_BACKUP_REMOTE", "").strip(),
        offsite_backup_keep_days=offsite_keep,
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
    if settings.alert_webhook_url and not settings.alert_webhook_url.lower().startswith("https://"):
        problems.append("ALERT_WEBHOOK_URL must start with https://.")
    if settings.offsite_backup_remote and ":" not in settings.offsite_backup_remote:
        problems.append("OFFSITE_BACKUP_REMOTE must be an rclone remote such as insta-offsite: or insta-offsite:backups.")
    return settings, problems
