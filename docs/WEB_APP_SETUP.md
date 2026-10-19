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
GOOGLE_WORKSPACE_DOMAIN=yourcompany.com   # optional: only this company domain may sign in
```
Outside development `GOOGLE_REDIRECT_URI` must be set explicitly and use https://.
Sign-in is **invite-only**: only emails an admin added (**Users → Add user**, or
`python -m insta_web add-user`) can sign in; anyone else sees "has not been added" and nothing is
created. Any verified Google account works (company or personal Gmail); with
`GOOGLE_WORKSPACE_DOMAIN` set, only that domain's accounts (`hd` claim) are allowed in addition.
Authorization-code flow with state, nonce and PKCE S256; ID-token checks allow 60 s clock skew. Users
are identified by Google's stable `sub`: the first sign-in links a verified identity to the user the
admin added (role and memberships unchanged); later sign-ins match by `sub` and follow email changes. An email already linked to a
different Google identity (e.g. a reassigned mailbox) is refused; resolve deliberately with
`python -m insta_web unlink-identity --email user@yourcompany.com`.
Add the first admin before anyone signs in:
`python -m insta_web add-user --email you@example.com --role ADMIN` (`set-role` changes it later).

Migration `0003_worker_milestones_audit` (additive: milestones, worker_lock, worker_cycles,
audit_log, meta_deletion_requests) and `0004_identity_receipts_run_guard` (additive:
user_identities, meta_callback_receipts, one-running-run-per-account index). Back up
`data/app.db` before `python -m insta_web migrate`.

## 10. Client sheets: read-only inspection and link matching (Phases 5-6)
**Sheets** page -> choose the client, paste the sheet URL -> **Check access** -> pick the tab.
- Access uses the service account with the **read-only** Google scope (`spreadsheets.readonly`);
  the tool cannot write to these sheets. Share the sheet with the service-account email (Viewer).
  New sheets are **read-only**; only a manager can turn on *Allow writes to this sheet* (section 17).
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

## 12. Guarded apply (Phase 8)
Writing is **off** unless `SHEETS_WRITE_ENABLED=1` is in `.env`, and it only works on sheets where a
manager turned on **Allow writes to this sheet** and writes were approved after a dry run (shared with
the service account as Editor). Every other sheet stays read-only.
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

## 14. Users, roles and team onboarding

### Roles
| Role | Can do | Cannot do |
|---|---|---|
| ADMIN | Everything: **Users**, every client (no membership needed), team access, account enable/disable, sheet mapping, previews, guarded apply, worker cycles, full audit log | Change their own role or deactivate themselves (ask another admin) |
| STUDIO_MANAGER | Create clients; for clients they are a member of: brands, timezone, sheet connection/mapping, **allow writes, approve writes, planning settings**, previews, guarded apply, account enable/disable, and adding/removing **CREATOR** users | Users page, other clients, managing other managers or admins, removing themselves |
| CREATOR (worker) | For clients they are a member of: connect Instagram, test fetch, ingestion, **connect and map their client's sheets, automatic sync settings, dry runs, back to dry run**, reports/Top posts/CSV, health and audit for those clients | Users, client/brand/team settings, allowing or approving writes, anything of another client (returns "Not found") |

There is no public sign-up, no password and no shared login. Production sign-in is Google and
**invite-only**: an admin adds each person's email first (company or personal Google account; set
`GOOGLE_WORKSPACE_DOMAIN` to allow only the company domain).

### One-time setup by the admin (before the first employee)
1. Configure Google sign-in (section 9): OAuth client (Web application) in Google Cloud Console, consent
   screen type **External** (or **Internal** inside the company's Workspace organization), redirect URI
   `http://localhost:8000/auth/google/callback` locally (HTTPS URL in production), then
   `GOOGLE_OIDC_CLIENT_ID`, `GOOGLE_OIDC_CLIENT_SECRET` (and optionally `GOOGLE_WORKSPACE_DOMAIN`) in
   `.env`, and restart the server.
2. Add yourself as admin **before** signing in: `python -m insta_web add-user --email you@example.com
   --role ADMIN` (or, while the development login still works locally, add yourself on **Users**).
3. Create the client and its brands on **Clients**.

### Onboarding an employee (admin)
1. **Users → Add user**: the exact email of the Google account they will sign in with, and the role
   (CREATOR for most employees). Without this step they cannot sign in at all.
2. **Clients → (client) → Give a team member access**: pick the employee. A studio manager can do this
   for CREATORs on their own clients.
3. Optional: when connecting an account (Connect Instagram → Connect selected accounts), set
   **Assign to** to that employee.
4. Send the employee the app URL. Nothing else is shared: no password, no token.

### Employee's first day
1. Open the app URL → **Sign in with Google** → choose the account the admin added. The first verified
   sign-in links their Google identity to the record the admin created (role and access kept).
2. **Accounts** (landing page) lists the Instagram accounts of their clients, with connection status,
   latest test fetch and last ingestion. If it says *You don't have access to any clients yet*, the
   admin has not done step 2 above.
3. Account work: **Test fetch** checks access; **Media & ingestion → Run media ingestion** lists posts
   and stores lifetime insights. 7-day values appear automatically once a post is 7 days old (hourly
   worker); they are never estimated.
4. **Connect Instagram** (only if they manage a client's Facebook Page): Facebook login, select the
   Page, then tick the account and choose client/brand on the connection page.
5. **Reports**: filter, switch Posts / Weekly / Monthly / **Top posts** (ranked by first-7-days views, engagement or
   engagement rate, or totals so far), download CSV. "Lifetime" figures are totals as of
   the latest capture; 7-day figures exist only for genuine 7-day captures.
6. **Sheets**: open a connected sheet to scan links and build a dry-run preview (no writes).
7. **Your account** (click your name, bottom left) shows role, clients and assigned accounts;
   **Sign out** is there and next to the name.

### Changing or removing access
- **Users → Deactivate**: their open sessions stop at the next request and Google sign-in is refused.
- **Clients → Remove** (next to a member): revokes that client and clears their account assignments there.
- Someone who was never added cannot sign in ("has not been added"); nothing is created for them.

### Testing roles locally
- Without Google configured, use the development login (only with `APP_ENV=development`,
  `DEV_LOGIN_ENABLED=1`, from the local machine). Pick an existing user or create one with a role,
  then sign out and sign in as another. Use a separate browser profile per role to compare. This tests
  roles and permissions, **not** Google sign-in.
- To test Google sign-in for real you need two Google accounts (admin + employee), both added, and step 1 of the
  one-time setup. Development login keeps working alongside it locally.
- Automated coverage: `tests/unit/test_rbac_users.py` (role boundaries, onboarding, deactivation) and
  `tests/unit/test_phase23.py` (Google OIDC with a fake provider).

### Connecting a client's Instagram (example: Pinecap Test)
**Easiest: Sign in with Instagram** (section 15) — no Facebook Page. The steps below are the
Facebook Login alternative for accounts managed through a Page.

Instagram insights are read through the Instagram Graph API, which is reached via **Facebook Login**:
the Instagram account must be a Professional (Business/Creator) account linked to a Facebook Page, and
the person who logs in must have a task on that Page. Instagram usernames/passwords are never used.
While the Meta app has Standard Access, only people with a role on the Meta app (administrator,
developer or tester) can complete the login. Steps:
1. Instagram app (Pinecap): Settings → Account type and tools → Professional account; then link it to a
   Facebook Page (Accounts Center / Page settings → Linked accounts → Instagram).
2. Make sure the Facebook user who will log in has full control or a task on that Page and a role on the
   Meta app (developers.facebook.com → the app → App roles → Roles; testers must accept the invite).
3. In this app as ADMIN: **Clients** has the client and brand (e.g. *Pinecap Test* / *Pinecap*).
4. **Connect Instagram** → Facebook dialog → *Edit access* / choose Pages: tick the Pinecap Page **and keep
   every Page already connected** (an unticked Page loses access) → approve all permissions.
5. Back on the connection page: tick the Pinecap account, choose *Pinecap Test / Pinecap*, assign it,
   **Connect selected accounts**. Then **Test fetch** and **Media & ingestion → Run media ingestion**.

### Test spreadsheet for a test client
`docs/templates/tracker_test_template.csv` has the Tracker header row, five rows labelled `TEST`
(brand *Pinecap Test*), the `V` formula `=(U{row}/T{row})*100`, and empty `Q` (link) and `S/T/U`
(7-day) cells. Google Sheets: **File → Import → Upload** the CSV → *Create new spreadsheet*; rename the
tab (e.g. `Tracker`), paste real Reel links in column Q, and share the file with the service-account
email (Viewer to read; Editor only when a write test is approved). Connect it on **Sheets**; a
manager then turns on *Allow writes to this sheet* on its page. `tests/unit/test_tracker_template.py` keeps the template
mapping identical to the real Tracker.

## 15. Sign in with Instagram (Instagram API with Instagram Login)

**Connect Instagram** now offers two paths. *Sign in with Instagram* (recommended) needs no Facebook
Page: the person who can log in to the Instagram Business/Creator account signs in on instagram.com
and approves access. *Facebook Login* (section 2) stays available for Page-managed accounts. Both
store one encrypted connection; everyone with access to the account's client then sees its data.

What it uses (Meta docs: Business Login for Instagram; IG Media Insights):
- Authorize: `https://www.instagram.com/oauth/authorize` with
  `scope=instagram_business_basic,instagram_business_manage_insights`, `response_type=code`, `state`.
- Code exchange: `POST https://api.instagram.com/oauth/access_token` (short-lived), then
  `GET https://graph.instagram.com/access_token?grant_type=ig_exchange_token` (long-lived, ~60 days).
- Refresh: `GET https://graph.instagram.com/refresh_access_token?grant_type=ig_refresh_token`. The hourly
  worker refreshes Instagram Login tokens when 30 days or less remain (allowed once 24 h old). A revoked
  token marks the account *needs reauth*. Facebook Login tokens still need a reconnect.
- Data: `graph.instagram.com` with the same paths as before: `/{ig-user-id}` (followers, media count),
  `/{ig-user-id}/media`, `/{media-id}/insights`. Every metric the app stores for Reels is documented for
  Instagram Login: views, reach, likes, comments, shares, saved, total_interactions,
  ig_reels_avg_watch_time, ig_reels_video_view_total_time. 7-day milestones, reports and sheet
  matching work unchanged (they key on the Instagram account ID and media shortcode).
- Not available with Instagram Login (unused by this app): ads, tagging, `total_*` Facebook-only metrics,
  insights webhooks.

Meta App Dashboard (one-time, by the Meta app admin):
1. developers.facebook.com → your app → **Add product / use case → Instagram → API setup with Instagram
   login** (use case "Manage messaging and content on Instagram").
2. Copy the **Instagram app ID** and **Instagram app secret** shown there (they differ from the Meta
   app ID/secret) into `.env`:
   ```
   INSTAGRAM_APP_ID=...
   INSTAGRAM_APP_SECRET=...
   INSTAGRAM_REDIRECT_URI=http://localhost:8000/auth/instagram/callback   # optional; this is the default
   ```
3. **Set up Instagram business login → Business login settings → OAuth redirect URIs**: add exactly the
   value of `INSTAGRAM_REDIRECT_URI` (the dashboard may add a trailing slash; the two must match).
   If the dashboard refuses `http://localhost`, use HTTPS locally: create a localhost certificate
   (e.g. `mkcert localhost`), set `INSTAGRAM_REDIRECT_URI=https://localhost:8000/auth/instagram/callback`,
   start with `python -m insta_web serve --ssl-certfile localhost.pem --ssl-keyfile localhost-key.pem`
   and open `https://localhost:8000`. Production must use the public HTTPS URL.
4. Permissions: `instagram_business_basic` and `instagram_business_manage_insights`. Standard Access is
   enough for accounts your agency owns or manages; accounts you do not own need **Advanced Access**
   through App Review (with Business Verification). Meta's docs say Standard Access covers accounts you
   "have added to your app in the App Dashboard": in **API setup with Instagram login → Generate access
   tokens → Add account**, add the Instagram account (it receives a tester invite to accept in the
   Instagram app). Exact menu names can differ by dashboard version; not yet verified live here.
5. Restart the server. `/connect` shows *Sign in with Instagram* once the ID and secret are set.

Manual OAuth test (account owner, in a normal browser; never share passwords or tokens):
1. Sign in to this app as ADMIN → **Clients**: the client and brand exist (e.g. *Pinecap Test / Pinecap*).
2. **Connect Instagram → Sign in with Instagram** → log in as the Pinecap account → **Allow**.
3. Expected: back on a connection page titled *@pinecap* (*Instagram Login connection*), one account row.
   Tick it, choose *Pinecap Test / Pinecap*, **Connect selected accounts**.
4. **Test fetch** on the dashboard, then **Media & ingestion → Run media ingestion**.
5. Error checks: choosing *Cancel* → "Instagram access was not approved"; a personal account →
   "Switch it to a Professional account"; unticking insights → "Missing required permissions".
6. Report back; the operator verifies stored media IDs, permalinks, publish/first-seen times and insights.

## 16. TEST ONLY: hourly metrics in one test spreadsheet

Purpose: watch real Instagram numbers land in a sheet every hour without waiting 7 days.
Instagram **media insights are lifetime only** (Meta: the period is fixed to `lifetime`; no time
range; data can lag up to 48 h; reach is an estimate of unique accounts). So there are three groups:
lifetime totals (these test columns), 7-day values (S/T/U, unchanged, genuine 7-day captures only),
and *changes between two captures*, which are **not** last-hour activity.

- Spreadsheet: *Automation Test - Hourly Metrics* (its ID is the `HOURLY_TEST_SHEET_ID` value in `.env`), in the
  project owner's own Google account, tab `Tracker  Monthly Calendar`: the Tracker header row, row
  formatting/validation, column widths and frozen panes from the test copy (no client values copied),
  five rows labelled `TEST`. Service account shared as Editor on this file only.
- Columns written (exact headers required; anything else blocks every write):

  | Col | Header | Value |
  |---|---|---|
  | AD | Lifetime Views (latest) | cumulative views at the latest capture |
  | AE | Lifetime Reach (latest, estimated) | cumulative unique reach (Meta estimate) |
  | AF | Lifetime Interactions (latest) | cumulative total_interactions |
  | AG | Lifetime Captured At (UTC) | when that capture was taken |
  | AH | Views Change Since Previous Capture | AD minus the most recent earlier successful views snapshot |
  | AI | Interactions Change Since Previous Capture | same for total_interactions |
  | AJ | Previous Capture At (UTC) | time of that earlier snapshot (both times if they differ) |

  `n/a` when Meta returned no value or no earlier snapshot exists (never 0). Negative changes are kept
  (Meta revised a counter). No reach change: reach is not additive. Changes reflect when Meta's counter
  moved, not when the activity happened, and the interval is whatever lies between the two captures.
  S/T/U, the V formula and the W-Y manual columns are never touched; the inspector marks AD-AJ as
  protected so they can never be mapped to 7-day fields.
- How it runs: inside the existing hourly worker (Task Scheduler `InstaReportingWorker` →
  `scripts/run_worker.ps1` → `worker --once`), after the normal cycle, under the same lease. Each run
  takes a fresh insights capture (trigger `hourly_test`, stored as normal append-only snapshots) for
  the posts linked in that sheet, then writes, reads back and audits (`sheet.hourly_test_sync`).
- Isolation: only `HOURLY_TEST_SHEET_ID`; that sheet must have writes allowed, be mapped, and
  have "test" in both its stored and live title; a changed link, a formula or a changed header blocks
  the write. Independent of `SHEETS_WRITE_ENABLED` (which stays off).
- Run once by hand: `python -m insta_web hourly-test-sync`.
- **Disable**: delete the `HOURLY_TEST_SHEET_ID=` line from `.env` (takes effect at the next run).
- Superseded by the general automatic sync (section 17), which does the same for any mapped sheet. The
  hourly test keeps working until its columns are mapped for the general sync or the variable is removed.

## 17. Automatic sheet sync (any connected sheet)

Employees connect a sheet once, map its columns, paste post links, and the worker keeps the mapped
cells of exactly those rows up to date. Posts are never appended; only rows whose link matches a
connected post of the sheet's client are touched.

### Three kinds of numbers
| Kind | What it is | Where it comes from | Sheet policy |
|---|---|---|---|
| **Lifetime** (`Lifetime views (latest)`, reach, interactions, likes, comments, shares, saves) | Cumulative total reported by Meta at the latest capture. Media insights are lifetime-only (Meta fixes the period; no time range). Data can lag up to 48 h; reach is an estimate of unique accounts | Latest successful snapshot (`metric_snapshots`, append-only) | Refreshed every sync (`refresh`) or only into blank cells (`fill_blank`) |
| **Previous / change** (`Previous capture …`, `… change since previous capture`, `Previous capture at (UTC)`) | The previous successful capture of the same post and metric, and current minus previous | Two snapshots; history is never overwritten | Same as lifetime; `n/a` when no comparable earlier capture exists |
| **Milestone: 7 or 30 days** (`Views (7 days ageing)` etc.) | The lifetime counter captured **once** when the post reaches the sheet's chosen age: **7 days** (168–192 h) or **30 days** (720–744 h), set per sheet under *Fill the "7-day" columns with the value at* (new sheets: 30 days; Dabur keeps 30-day values under its "7 days ageing" headers). Later captures are marked late and excluded by default. Meta has no historical lookup, so a post first seen after the late cutoff can never get that value | `milestones` rows (`7d` / `30d`) linking to the source snapshot | Written **once**, only into **blank** cells, only when *Write milestone values automatically* is on; never overwritten |
| **Milestone: 90 days** (optional `Views – at 90 days` etc.) | Same rule at 90 days (2160–2184 h), for sheets that want a long-term number. Unticked by default in *Add missing columns* | `milestones` rows (`90d`) | Same as above |

A change is **not** "activity in the last hour/day": it is whatever Meta's counter moved between two
captures (often 0 then a jump because of reporting lag), it can be negative (Meta revised a count),
and reach changes are not additive. A missing/unsupported metric is stored as such and never
replaces a valid value or becomes 0.

### Setup (workers set up the sheets they keep; a manager/admin allows and approves writes)
1. **Sheets**: in Google Sheets click *Share* and add the service-account email shown on the page (Copy
   button) as **Editor**, then paste the sheet link and **Check access** → pick the tab. The sheet is
   connected **read-only**. When it should be filled automatically, a **manager or admin** turns on
   **Allow writes to this sheet** on its page (off by default; turning it off withdraws any approval).
2. **Column mapping**: the header row is detected (first 15 rows); suggestions can be changed. Map the
   post-link column (required), any 7-day columns, and any lifetime / previous / change / captured-at
   columns. Formula, manual-metric and unrelated columns cannot be mapped. Column letters and order
   don't matter; a later header change marks the sheet *drifted* and stops syncing until re-confirmed.
   No lifetime/change columns yet? **Add missing columns** (Automatic sync panel) writes the standard headers
   into empty columns after the last used column and maps them; no existing cell changes (needs the same
   write permission as a sync).
3. **Automatic sync** panel: tick *Synchronize automatically*, choose the interval (every hour, 6 h
   (default), 12 h, 24 h), the lifetime policy, the **measurement age** of the milestone columns
   (7 or 30 days) and whether milestone values are written automatically (on for new sheets).
   Changing the age or the automatic-writing switch withdraws write approval; saving unchanged values
   does not. **Planning settings** (what "Viewers"/"Engagement" mean, late values, ageless columns) can
   only be changed by a manager or admin, and a change also withdraws approval.
   *Testing only:* with `ALLOW_TEST_WINDOWS=1` in `.env` the age can also be **1 day**, only on test
   sheets (stored title contains the word "test", any case), so a real milestone write can be watched
   within a day (post a new Reel, paste its link within a few hours). Never set it on a server with
   real sheets. A sheet whose saved age is not available (e.g. 1 day with test mode off) is **blocked**:
   nothing is synchronized or written, the saved value is kept, and the page asks a manager or admin to
   choose 7 or 30 days. It never silently switches to another age.
4. **Sync now** runs a **dry run** (the default mode) in the background: the run page refreshes itself
   until it finishes, then lists every row and cell with the value it *would* write and why other
   rows/cells are skipped. Nothing is written. A second click while it runs is refused (one sync per
   sheet); a sync cut off by a server restart is shown as *interrupted* and the next sync starts fresh.
5. **Approve writes for this sheet** (manager or admin only, after a successful dry run at most 7 days
   old, same header layout; workers see "ask a manager or admin"). Only sheets with **Allow writes to this sheet** on can be approved. Writes still need the
   server-wide `SHEETS_WRITE_ENABLED=1`; with it off every run stays a dry run (the page says why).
   Re-confirming the mapping withdraws the approval; **Back to dry run** withdraws it manually.

### What each sync does
Lock the sheet (one sync per sheet at a time; 30-min lock, taken over if stale) → re-check mapping and
header → read the link column (up to 2,000 rows) → match each link to this client's posts → for links
not found: list the newest 50 posts of each of this client's active accounts (at most once per account
per 15 min) and match again → refresh insights of matched posts whose latest capture is older than
55 min (only if lifetime/change columns are mapped) → decide every mapped cell → dry run, or re-read the
target cells (skip formulas, changed links, cells filled meanwhile) → write in batches → read back and
verify → record `sheet_sync_runs` / `sheet_sync_items` → schedule the next sync (interval after this run)
→ release the lock. One bad row never blocks the others; a failed write is retried next sync.

Row statuses you will see: *invalid URL*, *not an Instagram link*, *unsupported Instagram link*,
*same post as an earlier row*, *post belongs to an account of another client*, *ambiguous*, *not
discovered yet* (retried after the cooldown), *not found in the newest 50 posts* (older, collab or
third-party post), *account access unavailable (reconnect Instagram)*.

### Worker and schedules
The hourly worker (`worker --once`, Task Scheduler `InstaReportingWorker` today) does, in order:
collection (daily full ingestion; 7-day captures between 168 and 216 h), the TEST-ONLY hourly sheet
(section 16) if configured, then every enabled sheet whose next sync is due. The sheet interval is
when the sheet is written; it is not how often Meta is asked (collection has its own schedule) and not
the 7-day window. Run one sheet by hand: `python -m insta_web sheet-sync --source <id>` (same service as
the worker and *Sync now*). For an always-on deployment run the same worker hourly on the server
(systemd timer or the `worker` loop) next to the web app; nothing else is required.

### Diagnosing
- Sheet page: last/next sync, mode, why writes are blocked, last run counts. Run page: every row/cell
  with before / value / read-back / outcome / reason, filterable by outcome.
- Health: failed/blocked/partial syncs and syncs overdue by more than 2 h (worker not running).
- Audit: `sheet.sync`, `sheet.sync_settings`, `sheet.write_approved`, `sheet.write_revoked`.
- Media page: per post, change since the previous capture with both capture times.

### Safe end-to-end test (isolated test sheet only)
1. Keep `SHEETS_WRITE_ENABLED` off. Open the test sheet (*Automation Test - Hourly Metrics*) in Sheets.
2. To try lifetime columns without touching the hourly test, add new headers in empty columns (e.g.
   `Total Views`, `Change in views`, `Captured at`) and re-inspect + map them; or map the existing AD:AJ
   headers, which hands those columns from the hourly test to the general sync (the hourly test then
   refuses to write that sheet; unset `HOURLY_TEST_SHEET_ID` to retire it).
3. Enable automatic sync (every hour) → **Sync now** → review the dry-run page.
4. Paste a link of a `@mohsin_ig_` post into a new TEST row → **Sync now** → the row matches (discovery
   runs automatically if the post was never indexed).
5. Only with explicit approval: approve writes, set `SHEETS_WRITE_ENABLED=1`, restart, **Sync now**,
   compare the run page with the sheet, then remove the switch again.

## Tests
```powershell
python -m pytest            # unit tests (mocked), includes the original CLI tests
```
