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

## Tests
```powershell
python -m pytest            # unit tests (mocked), includes the original CLI tests
```
