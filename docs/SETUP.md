# Phase 0 setup (Windows PowerShell)

Meta Graph API -> Instagram account + Reel insights -> Google Sheets, safely re-runnable.

## 1. Environment
```powershell
cd D:\Insta_Automation
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e .
```
If activation is blocked: `Set-ExecutionPolicy -Scope Process Bypass`.

## 2. Configure `.env`
```powershell
Copy-Item .env.example .env
notepad .env
```
Set these two values (the rest are pre-filled):

- `META_ACCESS_TOKEN` - a NEW token from Graph API Explorer (do not reuse the one shown earlier;
  revoke it). Needs `instagram_basic`, `instagram_manage_insights`, `pages_show_list`,
  `pages_read_engagement`. Tokens from the Explorer are short-lived (~1 hour).
- `GOOGLE_SPREADSHEET_ID` - from the sheet URL
  `https://docs.google.com/spreadsheets/d/`**`<THIS_PART>`**`/edit`. You can paste the whole URL.

The sheet must be shared (Editor) with the service-account email:
`social-insights-writer@social-insights-integration.iam.gserviceaccount.com`.

`.env` and `credentials/` are git-ignored.

## 3. Unit tests (mocked HTTP - do not prove the live integration)
```powershell
python -m pytest
```

## 4. Live checks (real Meta + Google calls)
```powershell
python -m insta_sync check        # auth only: reads the IG account, lists sheet tabs
python -m insta_sync sync         # fetch + upsert into Daily_Account and Media, then read back
python -m insta_sync verify       # row counts + duplicate-key check of the sheet
python -m insta_sync live-check   # sync TWICE and compare row counts/keys (dedup proof)
python -m pytest -m live          # the same as live tests
```

## 5. Verify the sheet by hand
Open the sheet: tabs `Daily_Account` and `Media` exist. Compare the Reel row values
(`views`, `reach`, `likes`, `comments`, `shares`, `saved`) with Instagram Insights. Run
`python -m insta_sync sync` again - row counts must not change; only `fetched_at` updates.

## Notes
- Row keys: daily = `account|date|metric|period`, media = `account|media|metric|period`.
- Account insights use `period=day`, `metric_type=total_value`, one metric per request, one day
  per request (last `SYNC_ACCOUNT_DAYS` complete days). Days are US Pacific calendar days,
  matching Meta's own daily buckets (observed `end_time` = 07:00 UTC during PDT). The `date`
  column is the Pacific date. The `followers_count` snapshot row is dated with today's Pacific date.
- A `0` in `metric_value` means Meta explicitly returned 0. Check raw responses with
  `python -m insta_sync diagnose` (single day vs last 28 days for reach/views; no secrets printed).
- Each sync re-applies formatting (bold frozen header, column widths, fixed row heights, wrapped
  captions, clickable permalinks). It never changes values, headers or rows.
- Metrics Meta returns no value for are logged as warnings, never written as 0.
- Account-level daily `views` differs from Reel lifetime `views` by design.
- Graph API version: `META_GRAPH_VERSION` (default v23.0).
