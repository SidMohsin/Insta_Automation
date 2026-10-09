import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .errors import ConfigError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SA_FILE = (
    r"D:\Insta_Automation\credentials\google-service-account-json"
    r"\social-insights-integration-3c9902680e94.json"
)
PLACEHOLDER_MARKERS = ("PASTE_", "YOUR_")


def parse_spreadsheet_id(value: str) -> str:
    """Accept a bare ID or a full docs.google.com/spreadsheets/d/<id>/... URL."""
    value = value.strip()
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", value)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{20,}", value):
        return value
    raise ConfigError("GOOGLE_SPREADSHEET_ID is not a valid spreadsheet ID or URL")


@dataclass(frozen=True)
class Config:
    meta_access_token: str
    graph_version: str
    ig_account_id: str
    test_media_id: str | None
    sa_file: str
    spreadsheet_id: str
    media_limit: int
    account_days: int

    def __repr__(self):  # never leak the token
        return f"Config(ig_account_id={self.ig_account_id}, graph_version={self.graph_version})"


def _clean(name: str) -> str | None:
    v = os.environ.get(name, "").strip()
    if not v or any(v.startswith(p) for p in PLACEHOLDER_MARKERS):
        return None
    return v


def load_config(env_file: Path | None = None) -> Config:
    load_dotenv(env_file or PROJECT_ROOT / ".env")
    missing = []
    token = _clean("META_ACCESS_TOKEN")
    if not token:
        missing.append("META_ACCESS_TOKEN")
    account = _clean("INSTAGRAM_ACCOUNT_ID")
    if not account:
        missing.append("INSTAGRAM_ACCOUNT_ID")
    sheet = _clean("GOOGLE_SPREADSHEET_ID")
    if not sheet:
        missing.append("GOOGLE_SPREADSHEET_ID")
    if missing:
        raise ConfigError("Missing/placeholder values in .env: " + ", ".join(missing))

    sa_file = _clean("GOOGLE_SERVICE_ACCOUNT_FILE") or DEFAULT_SA_FILE
    if not Path(sa_file).is_file():
        raise ConfigError(f"Google service-account file not found: {sa_file}")

    try:
        media_limit = int(os.environ.get("SYNC_MEDIA_LIMIT", "5"))
        account_days = int(os.environ.get("SYNC_ACCOUNT_DAYS", "3"))
    except ValueError as e:
        raise ConfigError("SYNC_MEDIA_LIMIT / SYNC_ACCOUNT_DAYS must be integers") from e

    return Config(
        meta_access_token=token,
        graph_version=_clean("META_GRAPH_VERSION") or "v23.0",
        ig_account_id=account,
        test_media_id=_clean("INSTAGRAM_TEST_MEDIA_ID"),
        sa_file=sa_file,
        spreadsheet_id=parse_spreadsheet_id(sheet),
        media_limit=max(0, media_limit),
        account_days=max(1, account_days),
    )
