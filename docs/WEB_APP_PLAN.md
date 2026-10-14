# Self-Service Instagram Reporting Web App — Implementation Plan

Status: **planning — awaiting approval before application-code changes.**
Baseline: commit `a9b6a3f` (Phase 0 CLI), 33 passing unit tests, clean working tree.

Legend: **(verify)** = not confirmed by documentation or not yet tested; must be proven in the
first vertical slice or before the dependent phase. "Verified" = inspected or run live in this
project.

---

## 0. Context and current state

### Business goal
An internal agency team onboards clients, brands, team members, Instagram Professional accounts
and Google Sheets through a web UI. After authorization and configuration, scheduled reporting
runs automatically. Account, client and brand counts are never hardcoded (a team member may manage
4–5 or more accounts).

### What exists today (verified)
| Module | Responsibility | Fate |
|---|---|---|
| `config.py` | Single account/token/sheet from `.env` | Kept as legacy mode |
| `meta_client.py` | Graph API (Facebook Login); token in `Authorization` header, never in URL; cursor pagination; retries; error classification; per-metric fallback | Reused unchanged |
| `normalize.py` | Response → rows; missing values never coerced to 0; deterministic row keys | Reused |
| `sheets.py` | Service-account Sheets REST; tab/header validation; `row_key` upsert; RAW writes; error mapping | Reused (tool-owned sheets only) |
| `formatting.py` | Idempotent formatting for tool-owned tabs | Reused (tool-owned sheets only) |
| `sync.py` | Pacific-aligned Meta day windows; collect; write | Reused; `write()` must never target client tabs |
| `cli.py` | `check`, `sync`, `verify`, `live-check`, `diagnose` | All kept |

Verified live earlier: Meta connectivity, Reel lifetime insights, Sheets write + read-back,
duplicate-free rerun. Account-level zeros were explicit `{"value": 0}` from Meta;
`follows_and_unfollows` is absent because Meta does not return it for accounts with < 100
followers (documented).

The roles ADMIN / STUDIO_MANAGER / CREATOR **do not exist in this repository**; they are new.

### Reference workbook (test fixture only)
`C:\Users\mohsi\Downloads\Copy of Dabur Playbook.xlsx` (read-only inspection). It is a Google
Sheets export. Never connect to or modify the original production spreadsheet. Findings that
shape the design:
- Tab names contain irregular whitespace (`Tracker  Monthly Calendar`, `JSR Report `).
- Live Link column mixes `/p/` and `/reel/` URLs (Reels often appear as `/p/`), tracking query
  strings, Drive links, "Not Live", and duplicate links across rows.
- Upload dates are free text; the month column has no year → publish dates must come from the API.
- Brand spellings differ across tabs → brand aliases are required.
- `JSR Report` R ("Views Achieved") sums tracker column T ("Viewers") — likely a formula issue to
  raise with the team.
- 3-sec hook rate, 15-sec retention and completion rate are manual columns; the latter two are
  not available through the API.

---

## A. User login and Instagram connection

### App login
- "Sign in with Google" (OIDC) restricted to the agency Google Workspace domain. No local
  passwords; offboarding happens in Workspace. Roles are stored in our DB.
- Server-side sessions: httpOnly, Secure, SameSite cookies; CSRF protection on all forms.
- First vertical slice uses a dev-only admin login enabled only when `APP_ENV=development`.

### Connecting Instagram — two official flows behind one `MetaConnector` interface

| | Facebook Login for Business (**primary**) | Business Login for Instagram (secondary) |
|---|---|---|
| Proven in this project | Yes — current permissions verified live with insights | No |
| Permissions for insights | `instagram_basic`, `instagram_manage_insights`, `pages_show_list`, `pages_read_engagement` (+ `ads_read`/`ads_management` if the user has a Business Manager role) | `instagram_business_basic`, `instagram_business_manage_insights` |
| Facebook Page required | Yes (IG account linked to a Page; user needs a task on the Page) | No |
| Accounts per consent | Assets the user designates in the flow | One account per login (implied by docs) |
| Token | User token → long-lived; or system-user token for Tech Providers ("defaults to never expire") | Long-lived 60 days; refreshable when ≥ 24 h old and unexpired; dead if unrefreshed for 60 days |
| App requirements | Business-type app; configuration ID (`config_id`) replaces `scope` | `redirect_uri` must match exactly |

**Decision proposed:** keep Facebook Login, upgraded to Facebook Login for Business with a
`config_id`. Add Instagram Business Login later for accounts without a Facebook Page. The
existing `MetaClient` is reused for both (host and token source differ). The auth architecture
will not be switched until the vertical slice proves identical insights through the new flow.

Only official APIs are used. No scraping. The app never promises access to accounts or posts the
authorization cannot reach.

---

## B. One authorization vs multiple consents

- **Facebook Login for Business:** one consent can cover several Pages/IG accounts. Docs: the app
  "can only access the assets that were designated by your business client"; multiple assets are
  implied but no limit is stated **(verify)**.
  Discovery: `GET /me/accounts` (Pages where the user can perform MANAGE, CREATE_CONTENT, MODERATE
  or ADVERTISE) → `GET /{page-id}?fields=instagram_business_account`. The user then
  **explicitly selects** which IG accounts to connect; unselected accounts are not stored.
- **Business Login for Instagram:** one IG account per login (the token exchange returns a single
  `user_id`).

Separate consent is required when:
- the account is reachable only by a different Facebook/Instagram user;
- an asset was not designated in the earlier consent;
- a token expired, was revoked, or the app was deauthorized;
- required permissions change;
- (Instagram Login) every additional account.

The UI shows **Reconnect** for any connection in `needs_reauth`.

---

## C. Google Sheets connection and mapping

### Connection
- **v1 — service account + "share and validate":** user pastes the sheet URL; the app displays
  the service-account email to share with; **Validate access** performs a read-only call. This
  is the already-working path, needs no Google OAuth verification, and access is granted per
  sheet. Risk: some client Workspace policies block external sharing.
- **Later — user OAuth + Google Picker with `drive.file`.** Verified: Google classifies
  `drive.file` as non-sensitive, and it covers files the user shares with the app via the Google
  Picker API. This avoids the broad `spreadsheets` scope (assumed sensitive → verification).
  **(verify)** Sheets API access through `drive.file` for picked files.

### Mapping
1. Read-only inspection: tabs, header-row detection, header normalization (line breaks, repeated
   and trailing spaces), header fingerprint.
2. Synonym-based proposals with confidence scores.
3. Review screen: user confirms ambiguous/low-confidence mappings. Unconfirmed columns are never
   used.
4. Per-column write policy: `fill_if_empty` (default) | `managed` (only cells whose current value
   equals the tool's last written value per the write ledger) | `never`.
5. Formula cells are never written (detected by reading formulas, not just values).
6. A changed header fingerprint stops that tab and reports it.
7. Production sources are read-only by default; writes require an approved dry-run diff.
8. The tool never creates, resizes or formats tabs in a client workbook unless explicitly
   configured.

---

## D. Required changes

### Backend
- FastAPI (existing project is Python; existing modules are imported directly).
- New packages: `app/` (routes, templates), `domain/`, `connectors/meta` (OAuth + discovery,
  wrapping `MetaClient`), `connectors/google`, `jobs/` (scheduler + worker), `adapters/`
  (sheet inspection, mapping, plan/apply), `security/` (encryption, RBAC, audit).
- Separate worker process with a DB-backed job table (row locking, retries, one job per account,
  failure isolation). No Redis initially.

### Frontend
- Server-rendered Jinja2 + HTMX. No secrets or tokens in browser code. A SPA can be added later
  if the UI grows.

### Database
- Postgres in production, SQLite for local development; SQLAlchemy + Alembic migrations.
- All timestamps stored as UTC; `value` is NULL unless `status = ok` (genuine 0 = `ok` + 0).

| Table | Purpose / key constraints |
|---|---|
| `users`, `roles`, `client_memberships` | App users; role per user; tenant isolation by client membership |
| `clients`, `brands`, `brand_aliases` | Unique `(client_id, alias_normalized)` |
| `team_members` | Assignees (may map to `users`) |
| `meta_connections` | One row per completed consent: encrypted token, expiry, granted scopes, status, connected_by |
| `ig_accounts` | `ig_user_id` UNIQUE; client, brand, assignee, timezone, enabled, connection_id, status, last_ok_at, last_error |
| `sheet_sources` | Spreadsheet ID, tab, client, `protected`, header fingerprint, validation status |
| `column_mappings` | Source → column → metric, write policy, confidence, confirmed_by/at |
| `media` | `media_id` PK; account; shortcode; permalink; type; product type; `published_at`; first/last seen; deleted flag. Unique `(account, shortcode)` |
| `metric_snapshots` | subject (media/account), metric, value NULL-able, status (ok/missing/unsupported/error), detail, `window_kind` (lifetime/day/instant), `captured_at`, `age_hours`, run_id. **Implemented (migration 0002):** unique `(run_id, subject_type, media_id, metric)` — append-only per run, so history is never overwritten and retries within a run cannot duplicate; collapsing to one value per day is left to reporting. Media-level only so far; window start/end columns arrive with account-level metrics |
| `milestones` | 7-day values derived from snapshots: snapshot_id, age_hours, `is_late` |
| `post_links` | source, tab, current row, raw/normalized URL, shortcode, url_kind, brand_in_sheet, occurrence_index. Unique `(source, tab, normalized_url, occurrence_index)` |
| `link_matches` | Current match status, account, media_id, brand_mismatch, detail, run_id |
| `sync_runs`, `run_errors` | Per-run and per-account/stage errors (no secrets) |
| `write_ledger` | Planned/applied/skipped/conflict cell writes with old/new value and policy |
| `audit_log` | Connect, reconnect, disable, mapping confirmation, write approval |

Metric kinds: **lifetime** (media totals; a daily snapshot is "total as of date", never a daily
gain), **day** (account metrics over Meta's Pacific-time day windows), **instant**
(`followers_count`; growth = difference between snapshots).

### Access control
- ADMIN: everything. STUDIO_MANAGER: manage clients they are members of and team assignments.
  CREATOR: connect/view accounts only for assigned clients/brands.
- Every query is scoped by client membership in a shared query helper; tests assert
  cross-tenant reads fail.

### Secure token storage
- AES-GCM encryption per token; data key from environment variable initially, cloud KMS in
  production; key versioning for rotation.
- DB stores ciphertext, expiry, granted scopes and status only.
- Tokens never reach the browser, URLs (existing header-only rule retained) or logs (redacted).
- Token refresh job; Meta **deauthorize** and **data-deletion** callbacks (required by Meta).
- Audit log for all credential and write-approval actions.

---

## E. Preserving the working integration
- `src/insta_sync` remains a library; `MetaClient`, `normalize`, `sheets`, `formatting` reused.
- All CLI commands and `.env`-only mode continue to work.
- Optional `import-legacy` command copies the `.env` account into the DB as a connection (token
  migration only on explicit request).
- All 33 existing unit tests must pass unchanged in every phase; new tests live in new files.
- Current `Daily_Account` / `Media` tabs become the first master-report output (tool-owned sheet).

---

## Post-link matching and unmatched handling
1. **Parse:** hosts `instagram.com`, `www.`, `m.`; paths `/p/{sc}`, `/reel/{sc}`, `/reels/{sc}`,
   `/tv/{sc}`, `/{username}/p/{sc}`; strip query and fragment. Classify `not_a_url` ("Not Live",
   blank), `external_link` (Drive etc.), `unsupported_url` (stories, profiles, highlights),
   `malformed`.
2. **Media index:** per enabled account, cache media with shortcodes parsed from permalinks; full
   scan first, then incremental paging until a known media item. Index marked complete/partial.
   Matching does not rely on decoding shortcodes into Graph media IDs (assumed different ID
   spaces).
3. **Lookup across all authorized accounts:**
   - 1 hit → `matched` (brand compared via aliases; mismatch flagged, never reassigned;
     cross-client hits flagged);
   - 0 hits, all indexes complete → `not_found_in_authorized_accounts` (third-party creators,
     unauthorized accounts, collab posts owned by others);
   - 0 hits, some index partial/failed → `index_incomplete` (retried, not reported as not found);
   - ≥ 2 hits → `ambiguous_match` (never auto-assigned).
4. **After match:** permission errors (codes 10/200) → `api_permission_error`; deleted/unreadable
   media → `inaccessible_post`; individual missing metrics → snapshot `status = missing`.
5. **Overrides:** UI-managed overrides (ignore, pin to media ID), audited.
6. **Report:** source spreadsheet, tab, row, URL, shortcode, matched account, media ID, status.
7. **Not in v1:** oEmbed (owner not confirmed in docs; private/age-restricted unsupported) and
   Business Discovery (needs username; public `like_count`/`comments_count`/`view_count` only;
   never insights).

## Master reporting view (tool-owned sheet and/or in-app tables)
Every row carries client, brand, account, IG username and assigned team member.

| Table | Grain | Key columns |
|---|---|---|
| Accounts | account | ig_user_id, enabled, status, last_success_utc, last_error |
| Media | media | media_id, shortcode, permalink, type, product type, content type (from matched source), published at (local + UTC) |
| Media_Latest | media | views, reach, likes, comments, shares, saved, total_interactions, avg watch time, skip rate, captured_at, age_days, missing_metrics |
| Media_7Day | media | same metrics at 7-day capture, capture_age_hours, late |
| Account_Daily | account × day × metric | value, status, window |
| Post_Links / Link_Issues | source link | match report / non-matched subset with suggested action |
| Sync_Runs / Sync_Errors | run / error | time, account, stage, kind, message |
| Weekly_Summary / Monthly_Summary | period × client × brand × account | counts, totals, averages, posts_with_missing_data |

Blank = missing; `0` = genuine zero. Full snapshot history stays in the DB.

## Automation rules
- Daily per-account sync jobs; failures isolated per account; retries with backoff; actionable
  error reports.
- **7-day value:** first snapshot at ≥ 168 h after publication. Captured at ≥ 192 h → `late`,
  stored with actual age, shown separately, never labelled as a plain 7-day value. Posts first
  seen after 192 h get only "lifetime as of date". Lifetime totals fetched today are never
  presented as historical 7-day metrics.
- **Daily snapshot selection (decided, implemented in `milestones.daily_values`):** last `ok`
  snapshot per local calendar day (IANA timezone, DST-aware); day change = difference between
  consecutive available days; days without an `ok` snapshot have no value.
- **7-day retry policy (implemented):** targeted captures only within 168-216 h and at most 6
  failed attempts per post (account-wide errors excluded); later recovery via the daily run is
  recorded as `late` with its real age. Failed daily runs are retried after 3 h.
- Weekly/monthly summaries generated from stored data.
- Scheduler: the web deployment runs the worker; for local operation Windows Task Scheduler
  ("run as soon as possible after a missed start") is acceptable, but a powered-off PC causes late
  captures — an always-on host is recommended for production.

---

## F. Smallest safe vertical slice (first implementation)

**Scope:** "Connect Instagram" via Facebook Login for Business → discovery → account selection →
encrypted storage → test fetch through the stored token. **No Google Sheets writes.**

1. Minimal FastAPI app with dev-only admin login (`APP_ENV=development`).
2. Create client and brand.
3. Connect Instagram: `state`-validated Facebook Login for Business, code → long-lived token,
   verify granted permissions via `/me/permissions`.
4. Discover Pages → IG accounts; user selects accounts and assigns client/brand/team member.
5. Test fetch: account details and latest media insights through the stored token using the
   existing `MetaClient`; store snapshots in SQLite; display them.

**Unit tests (mocked):**
- `state` missing/mismatched/expired is rejected.
- Denied or partial consent produces a clear error listing missing permissions.
- Encryption round-trip; database contains ciphertext only.
- Discovery parsing: Pages without IG account; account already connected elsewhere.
- RBAC: CREATOR cannot see another client's accounts.
- Error code 190 → `needs_reauth`; codes 10/200 → missing-permission report.
- All 33 existing tests still pass.

**Live test (test app, "Social Insights Test" Page, `mohsin_ig_` only):**
- Connect from localhost; discovery returns IG account `17841422786562119`.
- Test Reel insights via stored token equal `insta_sync diagnose`/`sync` values for the same
  metrics.

**Acceptance criteria:**
- Insights match the existing CLI.
- No token in logs, HTML or URLs (searched).
- No plaintext token in the database.
- Removing the app in Facebook settings → next fetch marks the connection `needs_reauth`; UI
  shows **Reconnect**.

## Implementation phases (dependency order)
| # | Phase | Tests | Acceptance |
|---|---|---|---|
| 1 | Vertical slice (above) | Above | Above |
| 2 | Google sign-in (domain-restricted), RBAC, client memberships, audit log | Cross-tenant access denied; domain restriction; CSRF | No cross-client data visible in any route |
| 3 | Account management UI: assign, disable, reconnect; token refresh job; deauthorize/data-deletion callbacks | Expiry/refresh timing; 190 handling; disabled accounts skipped | Expired connection surfaces Reconnect; others keep syncing |
| 4 | Media index + snapshots + 7-day milestones; worker with per-account isolation | NULL vs 0; 167 h/168 h/192 h boundaries; Pacific windows; lifetime never summed as daily gains; same-day rerun idempotent | Simulated 10-day timeline yields one milestone per post with correct age/late flag |
| 5 | Sheet source connect (service account) + validate access + read-only inspection + mapping review UI | Header normalization; low-confidence requires confirmation; fingerprint drift stops tab | Dabur **Google Sheets copy** inspected with no writes |
| 6 | Link parsing + matching + match report UI | All workbook URL variants; 0/1/≥2 hits; partial index; brand mismatch; overrides | Every link gets exactly one status; nothing assigned to a non-owning account |
| 7 | Dry-run planner + preview UI | Formula cells never planned; manual-edit conflicts; fill-if-empty; dry-run makes zero write calls | Preview lists exact cells |
| 8 | Guarded apply with ledger (test copy only) | Re-apply no-op; protected source refused | Formulas and manual columns identical before/after on the test copy; ledger = read-back |
| 9 | Master reporting view + weekly/monthly summaries + alerts | Summary math against fixed snapshots | Filters by client/brand/account/team member/content type/date work |
| 10 | Production deployment (HTTPS, Postgres, KMS) and gradual onboarding | Smoke tests | Each new account passes a check and a reviewed dry-run before first apply |

Live tests always target only designated test accounts and the test spreadsheet copy.

---

## G. Blockers, external dependencies and open decisions

### External access and platform dependencies
1. **Access to non-owned accounts (largest risk).** Docs: Advanced Access via App Review for
   accounts "you don't own or manage"; Business Verification when serving users without a role on
   the app or its business. **(verify)** with a real client account whether a team member with an
   app role and Page tasks works under Standard Access. App Review takes weeks and needs a
   screencast, privacy policy and data-deletion URL.
2. **System-user tokens** (never-expiring by default) are for Tech Providers; require an app
   associated with a business portfolio and client onboarding via Login for Business
   **(verify eligibility)**.
3. **Meta app type:** Facebook Login for Business with `config_id` requires a Business-type app
   **(verify current test app type)**.
4. **Page linkage:** Facebook Login requires each IG account linked to a Page and a Page task for
   the connecting user; accounts without a Page need Instagram Business Login.
5. **Hosting:** production OAuth needs a public HTTPS domain with exact redirect URIs; development
   uses localhost.
6. **Google:** service-account sharing depends on each client's Workspace policy; user OAuth +
   Picker needs a consent screen (Internal user type may avoid verification **(verify)**);
   app sign-in needs the agency Workspace domain.
7. **Metrics requiring live verification:** `reels_skip_rate`; `follows_and_unfollows` on an
   account with ≥ 100 followers; carousel parent insights; `views` on static posts; whether collab
   posts appear in the collaborator's media list. Not available via API: 15-sec retention,
   completion rate, 3-second views.

### Open business decisions
1. Approve FastAPI + server-rendered UI + Postgres (prod) / SQLite (dev).
2. Approve Facebook Login for Business as the primary connection flow.
3. Agency Google Workspace domain for sign-in (e.g. `moksha.in`?).
4. Is the Meta test app a Business-type app?
5. Source of the ADMIN / STUDIO_MANAGER / CREATOR roles if they exist in another codebase.
6. Engagement definition: `total_interactions` vs likes + comments + shares + saves.
7. Does "Viewers" = `reach`? Should JSR "Views Achieved" sum Views instead of Viewers?
8. Hook rate: `1 − reels_skip_rate` as a labelled derived value, or keep manual?
9. 7-day late tolerance (proposed 192 h).
10. Month attribution: actual publish date (client timezone) vs planning month in the client sheet.
11. Client sheets: write into their cells (fill-if-empty) or master view only with client-side
    lookups? Is overwriting manual values ever permitted?
12. Master view visibility across clients (confidentiality) — single master vs per-client.
13. Owner of the master sheet and the source of the team-member roster.
14. Alert channel (email, Slack, in-app) and production hosting choice.
15. Collab/UGC posts owned by creators: report as `not_found` only, or add Business Discovery
    public counts later.

---

## Safety rules (apply to all phases)
- Never modify the original Dabur workbook or write to production spreadsheets during
  development; use only the explicitly authorized test copy.
- Never request, print or log secrets; never commit `.env` or `credentials/`.
- No live API calls or spreadsheet writes without explicit approval for that phase.
- Preserve all existing tests and CLI behaviour.
