# Web app — local setup (onboarding slice)

Run all commands from `D:\Insta_Automation` in PowerShell. The CLI (`python -m insta_sync`)
is unchanged and keeps working with the same `.env`.

## 1. Install
```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e .
```

## 2. Configure `.env` (never commit it, never paste values into chat)
Add these lines (see `.env.example`):
```
APP_ENV=development
DEV_LOGIN_ENABLED=1
TOKEN_ENCRYPTION_KEY=<output of: python -m insta_web gen-key>
META_APP_ID=<Meta App Dashboard -> App settings -> Basic -> App ID>
META_APP_SECRET=<same page -> App secret>
META_LOGIN_CONFIG_ID=<Facebook Login for Business -> Configurations; leave empty for classic login>
META_REDIRECT_URI=http://localhost:8000/auth/meta/callback
```
Keep `TOKEN_ENCRYPTION_KEY` safe: losing or changing it makes stored Instagram connections
unreadable (they must then be reconnected).

Check (prints only whether values are present/valid, never the values):
```powershell
python -m insta_web check-config
```

## 3. Meta dashboard (test app)
1. App type: Facebook Login for Business with a `config_id` requires a **Business** type app
   (App settings -> Basic). Without it, leave `META_LOGIN_CONFIG_ID` empty; the app falls back to
   classic Facebook Login with the same four permissions.
2. Facebook Login for Business -> Configurations -> create one with permissions
   `instagram_basic`, `instagram_manage_insights`, `pages_show_list`, `pages_read_engagement`,
   token type *User access token*; copy the Configuration ID.
3. Facebook Login settings -> Valid OAuth Redirect URIs: add
   `http://localhost:8000/auth/meta/callback` exactly.
4. Your Facebook user must have a role on the app and a task on the "Social Insights Test" Page.

## 4. Run
```powershell
python -m insta_web migrate
python -m insta_web serve          # http://localhost:8000  (binds 127.0.0.1 only)
```
Open **http://localhost:8000** (use `localhost`, matching the redirect URI, so the session
cookie survives the Meta redirect).

## 5. Try the slice
1. Development login: sign in as an ADMIN (any email).
2. Clients: add a client and a brand.
3. Connect Instagram -> approve all permissions -> pick the account(s) to connect, assign
   client/brand/team member -> **Connect selected accounts**.
4. Accounts: **Test fetch** runs a read-only fetch (account details + latest media insights)
   using the stored, encrypted credential.

## 6. Media ingestion (persistent history)
Accounts -> **Media & ingestion** -> **Run media ingestion**:
1. Lists every media item with cursor pagination (`MetaClient.iter_media`) up to the safety
   limit `INGEST_MAX_MEDIA` (default 1000). Reaching the limit marks the run **partial** and
   says so; it never silently truncates.
2. Upserts the media index (`media`, unique per account + Meta media ID). Items missing from a
   **complete** scan are flagged "no longer listed"; nothing is deleted.
3. Fetches lifetime insights once per media item (metric list per product type, same as the
   CLI) and appends one `metric_snapshots` row per metric with status `ok`, `missing`,
   `unsupported` or `error`. Value is stored only for `ok`; a genuine 0 stays 0, missing stays
   empty. Every run keeps its own rows (history is never overwritten).
4. Records the run in `sync_runs` (success / partial / failed, counts, scan completeness) and
   per-item problems in `run_errors` (redacted, no tokens).

Runs synchronously in the request (no scheduler yet). **Test fetch** is unchanged: one media
item, nothing written to the media index.

### Migrations and rollback
`python -m insta_web migrate` applies `0002_media_ingestion` (additive: four new tables; existing
rows untouched). Rollback, if ever needed (drops only the ingestion tables and their data):
```powershell
python -c "from insta_web.__main__ import alembic_config; from insta_web.settings import load_settings; from alembic import command; command.downgrade(alembic_config(load_settings().database_url), '0001')"
```
Back up `data/app.db` before migrating or rolling back.

## 7. Background worker (scheduled ingestion + 7-day values)
Scheduled on this PC as the Task Scheduler task **`InstaReportingWorker`** (registered and
verified 2026-10-14: manual and automatic runs, result 0). It runs one cycle per hour while you
are logged on. Manual commands:

```powershell
python -m insta_web worker --once                  # one cycle, then exit
python -m insta_web worker --interval-minutes 60   # keep running, one cycle per hour (Ctrl+C stops)
```
Each cycle, per account (failures are isolated; outcomes are stored in `worker_cycles` and shown
on the Audit page):
- disabled -> skipped; needs reauth / missing permissions -> skipped (no API call);
  stored token expiry passed -> marked needs_reauth;
- no scheduled full run in the last 23 h -> full ingestion (`scheduled_daily`);
- otherwise posts whose 7-day window is open -> targeted capture (`scheduled_milestone`).

Hourly runs keep captures inside the 168-192 h window. Registered configuration (to re-create it, first check that
`Get-ScheduledTask InstaReportingWorker` returns nothing, to avoid a duplicate):
```powershell
$root = "D:\Insta_Automation"
$action = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $root `
  -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$root\scripts\run_worker.ps1`""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Hours 1) -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 50)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "InstaReportingWorker" -Action $action -Trigger $trigger -Settings $settings -Principal $principal
```
- Runs **only while you are logged on** (no password stored). Sleep/shutdown/logged-off hours
  are skipped; `StartWhenAvailable` runs one catch-up cycle afterwards. Battery is allowed (laptop).
- `IgnoreNew` + the database lease prevent overlapping cycles; a run is stopped after 50 min.
- `scripts\run_worker.ps1` writes `logs\worker-<timestamp>-stdout.log` (cycle summary) and
  `-stderr.log` (only when there were log lines/errors); logs older than 30 days are deleted.
  `logs/` is git-ignored.

**Check worker health**
```powershell
Get-ScheduledTaskInfo InstaReportingWorker        # LastRunTime, LastTaskResult (0 = ok), NextRunTime
Get-Content (Get-ChildItem D:\Insta_Automation\logs\*-stdout.log | Sort-Object LastWriteTime | Select-Object -Last 1)
```
Expected: `account ... @<name>: up_to_date` most hours, `ok` with a `scheduled_daily` run about
every 23 h. The Audit page (ADMIN) also lists recent worker cycles. Stop/start:
`Disable-ScheduledTask InstaReportingWorker` / `Enable-ScheduledTask InstaReportingWorker`.

**Check for a recorded 7-day value**
Open the account's **Media & ingestion** page: the "7-day value" column shows `at 168.x h`
(on time) or `late` with the real age; `pending` until then; "not available (first seen after
192 h)" for posts found too late. A post must be published while the worker is running hourly
and is captured between 168 h and 192 h after publication.

Overlapping cycles are refused: a database lease (30 min) is renewed before each account and
after every media item, and every renewal is checked atomically. If the lease was lost (it
expired and another worker took it), the current run stops safely (status partial/failed, data
kept), the cycle ends `aborted`, and the new owner's lease is never overwritten. A crashed
cycle's lease expires; the next cycle marks it `interrupted` and closes runs left `running`
(> 6 h). At most one run per account can be `running` (unique index), so a worker and a manual
ingestion can never run the same account at once; the loser gets "already running".
A failed daily run is retried after 3 h (not every hour); successful/partial runs after 23 h.

**Retry policy for 7-day captures:** targeted (hourly) captures for a post are attempted only
between 168 h and 216 h after publication and at most 6 times when its insights request fails
(rate limits, expired tokens and network errors do not count). After that only the daily full
ingestion keeps snapshotting the post; if one of those succeeds, a `late` 7-day value is recorded
with its real age. Effect: a post with a lasting insights error costs at most 6 extra calls, and
a post that recovers later still gets a (late) value; nothing is invented while it fails.

**7-day rule:** first capture at >= 168 h after publication; >= 192 h is stored as `late` with its
real age; posts first seen at >= 192 h never get a 7-day value. Values link to the source
snapshot, so missing/unsupported metrics stay missing.

**Daily values (reporting helper):** last `ok` snapshot per local calendar day (IANA timezone,
DST-aware); change = difference between consecutive available days; never a sum of lifetime totals.

## 8. Account controls, audit log, Meta callbacks
- Dashboard: ADMIN/STUDIO_MANAGER with access to the client can **Disable/Enable** an account.
  Disabled accounts are never fetched (manual, test or worker). Reconnecting does not re-enable them.
- **Audit** page: ADMIN sees all events; others see events for their clients only. Details are
  redacted; tokens, secrets, codes, state and nonces are never stored.
- Token expiry: Meta long-lived user tokens (~60 days) cannot be renewed server-side; the dashboard
  warns 14 days ahead and the worker marks expired connections `needs_reauth`. Use **Reconnect**.
- Meta callbacks (Facebook Login settings of the Meta app; need a public HTTPS URL in production):
  `POST /meta/deauthorize` and `POST /meta/data-deletion` (both verify the HMAC-SHA256
  `signed_request` with `META_APP_SECRET`); status page `/meta/data-deletion/status/<code>`.
  - Data deletion (format confirmed in Meta's documentation): `issued_at` required, rejected if
    older than 24 h or > 5 min in the future. Removes the person's token, name and permissions and
    replaces their app-scoped user id with an irreversible hash. Repeats are idempotent (same
    confirmation code). Client Instagram accounts, media and metric history are kept.
  - Deauthorize (format NOT confirmed against official Meta docs; same signed_request assumed):
    `issued_at` checked only when present. Removes the stored token; the user id is kept so the
    person can reconnect.
  - Every processed request is recorded by hash; replaying the same request changes nothing.

## 9. Google sign-in (production login)
Required outside development (production refuses to start without it). In Google Cloud Console
create an OAuth client (Web application) with redirect URI
`http://localhost:8000/auth/google/callback` (or your HTTPS URL), then in `.env`:
```
GOOGLE_OIDC_CLIENT_ID=...
GOOGLE_OIDC_CLIENT_SECRET=...
GOOGLE_WORKSPACE_DOMAIN=yourcompany.com
```
Outside development `GOOGLE_REDIRECT_URI` must be set explicitly and use https://.
Only verified accounts of that Workspace domain (`hd` claim) can sign in (authorization-code
flow with state, nonce and PKCE S256; ID-token checks allow 60 s clock skew). Users are
identified by Google's stable `sub`: the first sign-in links a verified identity to an existing
user with the same email (role and memberships unchanged) or creates a CREATOR with no client
access; later sign-ins match by `sub` and follow email changes. An email already linked to a
different Google identity (e.g. a reassigned mailbox) is refused; resolve deliberately with
`python -m insta_web unlink-identity --email user@yourcompany.com`.
Make the first admin after their first sign-in:
`python -m insta_web set-role --email you@yourcompany.com --role ADMIN`.

Migration `0003_worker_milestones_audit` (additive: milestones, worker_lock, worker_cycles,
audit_log, meta_deletion_requests) and `0004_identity_receipts_run_guard` (additive:
user_identities, meta_callback_receipts, one-running-run-per-account index). Back up
`data/app.db` before `python -m insta_web migrate`.

## 10. Client sheets: read-only inspection and link matching (Phases 5-6)
**Sheets** page -> choose the client, paste the sheet URL -> **Check access** -> pick the tab.
- Access uses the service account with the **read-only** Google scope (`spreadsheets.readonly`);
  the tool cannot write to these sheets. Share the sheet with the service-account email (Viewer).
  New sheets are **protected** unless explicitly marked as a test copy.
- Inspection finds the header row, flags formula columns and proposes a field per column
  (post link, brand, content type, date, 7-day metrics). Nothing is used until **Confirm mapping**;
  formula columns can never receive values; a post-link column is required.
- If the header row changes later, the source becomes `drifted` and scanning stops until the
  mapping is confirmed again.
- **Scan links** reads the link column and gives every link one status: `matched` (post of a
  connected account of this client), `other_client`, `ambiguous`, `index_incomplete`, `not_found`,
  `unsupported_url`, `external_link`, `not_a_url`; duplicates and brand mismatches are flagged.
  A post is only ever linked to the account that owns it. Run media ingestion first so posts are indexed.
- Migration `0005_sheet_sources_links` (additive).

## 11. Dry-run preview (Phase 7, no writes)
On a mapped sheet: **Build dry-run preview**. The planner reads the sheet (read-only), re-checks the
header and mapping, matches links, and stores a reviewable plan; it makes **no write calls**.
- 7-day columns get values **only from a post's 7-day capture** (>= 168 h), never today's totals.
  No capture -> blank with the reason (window not reached, first seen after 192 h, not captured).
- Late captures (>= 192 h) are excluded and shown as `late value available` unless the sheet
  setting "Include late 7-day values" is on.
- Missing/unsupported metrics stay blank. Any non-blank cell (`0`, `0.0`, `NA`, text) is kept;
  a different value is shown as a conflict. Formula cells and protected columns are never targets.
- Duplicate links: only the first row is planned; later rows are flagged. Unmatched links and
  non-post links are listed with their status.
- Provisional per-sheet settings (pending team confirmation): Viewers = `reach`;
  Engagement = `total_interactions` (or likes + comments + shares + saves); late values excluded;
  columns without a stated age not planned.
- Migration `0006_write_plans` (additive). Applying a plan is Phase 8 (not implemented).

## 12. Guarded apply (Phase 8, test copies only)
Writing is **off** unless `SHEETS_WRITE_ENABLED=1` is in `.env`, and it only works on sheets connected
as a **test copy** (shared with the service account as Editor). Client sheets stay protected.
On a preview: tick "I reviewed all N proposed cells" -> **Apply**. The apply:
- refuses stale previews (> 24 h), changed headers/mappings, or a different number of proposals;
- re-reads every target cell and its row's link first: cells filled, edited, turned into formulas,
  or rows whose post changed since the preview are skipped, never overwritten;
- records each cell in the **write ledger** before writing, writes raw values in one batch, then
  reads them back (`verified` / `verify_failed`);
- can be re-run safely: already verified cells are not written again; failed or interrupted
  writes are retried (a value that already landed is recognised as `already_present`).
Migration `0007_apply_ledger` (additive).

## 13. Reports, summaries and health (Phase 9, read-only)
- **Reports** page: one row per post with client, brand, account, assignee, content type, publish
  date (client timezone), the genuine 7-day values (on time / late / none + reason) and the latest
  lifetime values labelled "as of <time>". Filters: client, brand, account, team member, content
  type, publish-date range. **CSV** downloads (posts, weekly, monthly) use the same filters and
  permissions; cells starting with `= + - @` are prefixed with `'` (formula-injection safe).
- **Weekly/Monthly** summaries per client/brand/account: posts published, 7-day totals and
  averages from **on-time** 7-day values only, explicit counts of late-only and missing 7-day
  values, and lifetime totals as of the latest capture shown separately (never as gains).
  Weeks start on Monday; periods use the post's publish date in the **client's timezone**.
- Engagement = Instagram `total_interactions` (provisional, labelled in the UI).
- **Clients** have a reporting timezone (IANA name, default `Asia/Kolkata`; editable on the
  Clients page by ADMIN/STUDIO_MANAGER). Migration `0008_client_timezone` (additive).
- **Health** page: accounts needing reconnection, tokens expired/expiring (14 days), no
  completed worker cycle for 2 h (ADMIN only), failed ingestion runs (24 h), sheets with changed
  headers or read errors, and apply runs with failures/conflicts (7 days).

## Tests
```powershell
python -m pytest            # unit tests (mocked), includes the original CLI tests
```
