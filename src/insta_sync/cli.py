"""CLI:  python -m insta_sync <check|sync|verify|live-check>"""
import argparse
import sys

from .config import load_config
from .errors import ConfigError, MetaApiError, SheetsError, SyncError
from .meta_client import MetaClient
from .sheets import SheetsClient
from .sync import DAILY_TAB, MEDIA_TAB, run_sync, snapshot

HINTS = {
    "invalid_token": "META_ACCESS_TOKEN is invalid or expired. Generate a new one in Graph API Explorer.",
    "permission": "Token lacks a permission. Needs instagram_basic, instagram_manage_insights, "
                  "pages_show_list, pages_read_engagement - and the account must be reachable by the token.",
    "rate_limit": "Meta rate limit hit. Wait and retry later.",
    "invalid_param": "Meta rejected a request parameter (metric not valid for this account/media).",
    "network": "Network problem reaching the API.",
    "api_disabled": "Enable the Google Sheets API in the service account's Google Cloud project.",
    "not_found": "Check GOOGLE_SPREADSHEET_ID and share the sheet with the service-account email.",
    "header_mismatch": "A tab already has different headers; rename or fix it manually.",
}


def _build(cfg):
    meta = MetaClient(cfg.meta_access_token, cfg.graph_version)
    sheets = SheetsClient(cfg.sa_file, cfg.spreadsheet_id)
    return meta, sheets


def _print_sync(res):
    print(f"Instagram: @{res['account']}")
    print(f"Fetched rows: daily={res['fetched']['daily']} media={res['fetched']['media']}")
    for tab, r in res["written"].items():
        print(f"  {tab}: updated={r['updated']} inserted={r['inserted']} "
              f"existing_duplicate_keys={len(r['existing_duplicate_keys'])}")
    for w in res["warnings"]:
        print(f"  WARN {w}")
    print("Media metrics fetched:")
    for r in res["media_rows"]:
        print(f"  {r['media_id']} {r['media_product_type']:<6} {r['metric_name']:<34} = {r['metric_value']}")


def _counts(snap):
    return {t: s["rows"] for t, s in snap.items()}


def cmd_check(cfg):
    meta, sheets = _build(cfg)
    acct = meta.get_account(cfg.ig_account_id)
    print(f"Meta OK: @{acct.get('username')} followers={acct.get('followers_count')}")
    print(f"Sheets OK: tabs={sheets.tab_titles()}")


def cmd_sync(cfg):
    meta, sheets = _build(cfg)
    _print_sync(run_sync(meta, sheets, cfg))
    snap = snapshot(sheets)
    print("Sheet read-back:", _counts(snap), "duplicate keys:",
          {t: len(s["duplicate_keys"]) for t, s in snap.items()})


def cmd_verify(cfg):
    _, sheets = _build(cfg)
    snap = snapshot(sheets)
    bad = False
    for t, s in snap.items():
        print(f"{t}: rows={s['rows']} duplicate_keys={len(s['duplicate_keys'])}")
        bad |= bool(s["duplicate_keys"])
    return 1 if bad else 0


def cmd_live_check(cfg):
    """Sync twice and prove the second run creates no new rows or duplicates."""
    meta, sheets = _build(cfg)
    before = snapshot(sheets)
    print("== Before:", _counts(before))
    print("\n== Run 1")
    _print_sync(run_sync(meta, sheets, cfg))
    after1 = snapshot(sheets)
    print("Row counts after run 1:", _counts(after1))
    print("\n== Run 2 (same command again)")
    res2 = run_sync(meta, sheets, cfg)
    after2 = snapshot(sheets)
    print("Row counts after run 2:", _counts(after2))
    for tab, r in res2["written"].items():
        print(f"  {tab}: updated={r['updated']} inserted={r['inserted']}")

    ok = True
    for tab in (DAILY_TAB, MEDIA_TAB):
        new_keys = after2[tab]["keys"] - after1[tab]["keys"]
        lost = after1[tab]["keys"] - after2[tab]["keys"]
        dups = after2[tab]["duplicate_keys"]
        same = after1[tab]["rows"] == after2[tab]["rows"] and not new_keys and not lost
        print(f"  {tab}: same_count={after1[tab]['rows'] == after2[tab]['rows']} "
              f"new_keys={len(new_keys)} lost_keys={len(lost)} duplicate_keys={len(dups)}")
        ok &= same and not dups
    print("\nDEDUP CHECK:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def cmd_diagnose(cfg):
    """Print raw (token-free) Meta responses to explain account-level values."""
    import json
    from datetime import datetime, timedelta, timezone

    from .sync import report_days

    meta = MetaClient(cfg.meta_access_token, cfg.graph_version)
    print("account fields:", json.dumps(meta.get_account(cfg.ig_account_id)))
    label, since, until = report_days(1)[0]
    now = datetime.now(timezone.utc)
    windows = {
        f"1 day {label} (Pacific)": (since, until),
        "last 28 days": (int((now - timedelta(days=28)).timestamp()), int(now.timestamp())),
    }
    for metric in ("reach", "views"):
        for label, (since, until) in windows.items():
            try:
                body = meta.get_account_metric(cfg.ig_account_id, metric, since, until)
                print(f"{metric} [{label}]:", json.dumps(body.get("data")))
            except MetaApiError as e:
                print(f"{metric} [{label}]: ERROR {e}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="insta_sync")
    p.add_argument("command", choices=["check", "sync", "verify", "live-check", "diagnose"])
    args = p.parse_args(argv)
    try:
        cfg = load_config()
        cmds = {"check": cmd_check, "sync": cmd_sync, "verify": cmd_verify,
                "live-check": cmd_live_check, "diagnose": cmd_diagnose}
        return cmds[args.command](cfg) or 0
    except ConfigError as e:
        print(f"CONFIG ERROR: {e}", file=sys.stderr)
        return 2
    except (MetaApiError, SheetsError) as e:
        print(f"ERROR [{e.kind}]: {e}", file=sys.stderr)
        if e.kind in HINTS:
            print(f"HINT: {HINTS[e.kind]}", file=sys.stderr)
        return 3
    except SyncError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 3
