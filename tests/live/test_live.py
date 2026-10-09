"""LIVE integration tests - real Meta and Google calls. Run: pytest -m live
Requires a configured .env. Writes to the real spreadsheet."""
import pytest

from insta_sync.config import load_config
from insta_sync.meta_client import MetaClient
from insta_sync.sheets import SheetsClient
from insta_sync.sync import run_sync, snapshot

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def env():
    cfg = load_config()
    return cfg, MetaClient(cfg.meta_access_token, cfg.graph_version), \
        SheetsClient(cfg.sa_file, cfg.spreadsheet_id)


def test_live_meta_account(env):
    cfg, meta, _ = env
    assert meta.get_account(cfg.ig_account_id)["id"] == cfg.ig_account_id


def test_live_sync_twice_no_duplicates(env):
    cfg, meta, sheets = env
    run_sync(meta, sheets, cfg)
    s1 = snapshot(sheets)
    run_sync(meta, sheets, cfg)
    s2 = snapshot(sheets)
    for tab in s1:
        assert s2[tab]["rows"] == s1[tab]["rows"]
        assert s2[tab]["keys"] == s1[tab]["keys"]
        assert not s2[tab]["duplicate_keys"]
