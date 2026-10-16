# Deployment and operations

The app is one Python package (`insta_web`) with two processes: the **website** and an hourly
**worker** (collection + automatic sheet syncs). Production needs an always-on host; the
laptop setup (Task Scheduler) stops whenever the laptop sleeps.

## Smallest production setup
One small Linux server (1 vCPU, 1 GB RAM, 20 GB disk is plenty), the existing SQLite database,
Caddy for HTTPS, systemd for processes and timers. Files are in `deploy/`.

SQLite is adequate here: one web process + one worker, WAL mode and a 30 s lock wait (set
automatically), worker lease and per-sheet locks prevent overlapping jobs. Move to Postgres only
for several servers (needs a driver and a test run; untested today).

### Inputs needed (cannot be invented)
| Input | Where it goes |
|---|---|
| Server (SSH access) and a domain, e.g. `reporting.yourcompany.com` (DNS A record) | `deploy/Caddyfile` |
| Google sign-in client (Web application, any Google Cloud project; consent screen **External**, or **Internal** inside the company's Workspace organization) with redirect `https://<domain>/auth/google/callback`. Sign-in is invite-only; `GOOGLE_WORKSPACE_DOMAIN` is optional | `GOOGLE_OIDC_*`, `GOOGLE_WORKSPACE_DOMAIN`, `GOOGLE_REDIRECT_URI` |
| Meta app redirect URIs: Facebook Login `https://<domain>/auth/meta/callback`; Instagram Login `https://<domain>/auth/instagram/callback`; deauthorize/data-deletion callbacks `https://<domain>/meta/deauthorize`, `https://<domain>/meta/data-deletion` | Meta App Dashboard + `.env` |
| App Review / Advanced Access + Business Verification, only for Instagram accounts the agency does not own or manage | Meta |
| Google Chat space for alerts, with an incoming webhook (Workspace admin must allow webhooks) | `ALERT_WEBHOOK_URL` |
| Company Google **Shared Drive** for off-site backups, with the service account added as Content manager | `OFFSITE_BACKUP_REMOTE` (via rclone) |

### Install (Ubuntu/Debian, as root)
```bash
adduser --system --group --home /srv/insta insta
apt install -y python3-venv sqlite3 git caddy rclone   # Ubuntu 24.04+: rclone 1.60 or newer
sudo -u insta git clone https://github.com/SidMohsin/Insta_Automation /srv/insta/app
cd /srv/insta/app && sudo -u insta python3 -m venv .venv
sudo -u insta .venv/bin/pip install -e .   # installs every runtime dependency (listed in pyproject.toml)
mkdir -p /srv/insta/data /srv/insta/backups /srv/insta/credentials && chown -R insta: /srv/insta
cp deploy/env.production.example .env   # fill in; chmod 600 .env; chown insta .env
# service-account JSON -> /srv/insta/credentials/service-account.json (chmod 600)
# Production starts with a FRESH, empty database (decided): do not copy the laptop's data/app.db.
# Generate a new TOKEN_ENCRYPTION_KEY; Instagram accounts are reconnected on the server.
sudo -u insta .venv/bin/python -m insta_web migrate
sudo -u insta .venv/bin/python -m insta_web check-config        # must report no problems
cp deploy/systemd/* /etc/systemd/system/ && systemctl daemon-reload
systemctl enable --now insta-web insta-worker.timer insta-backup.timer insta-healthcheck.timer
cp deploy/Caddyfile /etc/caddy/Caddyfile   # set the domain; then: systemctl reload caddy
```
Then add the first admin before anyone signs in (sign-in is invite-only):
`sudo -u insta .venv/bin/python -m insta_web add-user --email you@example.com --role ADMIN`, sign in with Google,
add users on **Users**, give client access, reconnect Instagram (production redirect URIs).
Send each employee [EMPLOYEE_GUIDE.md](EMPLOYEE_GUIDE.md) (first-time setup, in plain words).

### Run / stop / restart / logs
```bash
systemctl status insta-web            # website
systemctl restart insta-web           # after an update: git pull; .venv/bin/pip install -e .; migrate
systemctl list-timers 'insta-*'       # worker hourly, backup daily, health every 15 min
systemctl start insta-worker          # one worker cycle now
journalctl -u insta-web -u insta-worker -n 200
curl -s https://<domain>/healthz      # {"status":"ok",...}; 503 when degraded (no sign-in needed)
```
Stop everything: `systemctl stop insta-web insta-worker.timer insta-backup.timer insta-healthcheck.timer`.

### Backups and restore
- Daily `python -m insta_web backup` (SQLite backup API + integrity check, 30 days kept) to
  `/srv/insta/backups`, then, when `OFFSITE_BACKUP_REMOTE` is set, an off-site copy with rclone
  (rclone checks size and checksum after upload; off-site copies older than
  `OFFSITE_BACKUP_KEEP_DAYS`, default 90, are deleted). A failed off-site copy makes the backup unit
  fail, which sends an alert; the local backup is kept either way.
- Restore: `systemctl stop insta-web insta-worker.timer`; copy `app-<time>.db` to
  `/srv/insta/data/app.db` (remove any `app.db-wal`/`app.db-shm`); `python -m insta_web migrate`;
  start again. Test a restore monthly (download one off-site copy: `rclone copy insta-offsite:app-<time>.db .`).

#### Off-site destination: a company Google Shared Drive (set up once)
Why a **Shared Drive**: Google service accounts have no Drive storage of their own, so they cannot
own files in anyone's My Drive; in a Shared Drive the files belong to the company. It reuses the
existing service-account key already on the server, so there is no new password or key to manage.
1. Workspace admin: create a Shared Drive, e.g. *Instagram Reporting backups*. Members: only the
   admins who may restore, plus the service-account email as **Content manager** (so it can delete
   expired copies). Backups contain user emails, client names and post statistics (Instagram tokens
   inside are encrypted with `TOKEN_ENCRYPTION_KEY`, which is NOT in the backup): keep the drive small.
   If your Workspace plan has no Shared Drives, use another rclone destination (e.g. OCI Object Storage).
2. In the Google Cloud project of the service account, enable the **Google Drive API**.
3. Copy the Shared Drive's ID: open it in the browser; it is the last part of the URL
   (`https://drive.google.com/drive/folders/<ID>`).
4. On the server (the key file stays where it is; nothing is pasted anywhere else):
   ```bash
   sudo -u insta rclone config create insta-offsite drive scope=drive team_drive=<ID> \
        service_account_file=/srv/insta/credentials/service-account.json
   sudo -u insta rclone lsd insta-offsite:          # must list the drive without errors
   ```
   rclone keeps this in `/srv/insta/.config/rclone/rclone.conf` (no secret in it, only the key path).
5. `.env`: `OFFSITE_BACKUP_REMOTE=insta-offsite:` then run one backup and check it arrived:
   `systemctl start insta-backup && journalctl -u insta-backup -n 20` and `sudo -u insta rclone ls insta-offsite:`.

### Alerts
`insta-healthcheck.timer` runs `python -m insta_web healthcheck` every 15 minutes; it fails when no
worker cycle completed for 2 h, a sheet sync failed/blocked/overdue, or an Instagram account needs
reconnecting. That failure (and a failed backup) starts `insta-alert@`, which posts a short message
to a Google Chat space: which unit failed and the health problems (counts only, no client data).
Set up once:
1. Google Chat (in a browser) → create a space, e.g. *Instagram Reporting alerts*, with the admins.
2. Space name → **Apps & integrations** → **Add webhooks** → name it → **Save** → copy the link.
   (No *Add webhooks* button = the Workspace admin has disabled webhooks; ask them to allow it.)
3. Put the link in `.env` as `ALERT_WEBHOOK_URL=...` on the server only. The link contains a key:
   never paste it into chat, email, tickets or the repository. (A Slack incoming-webhook URL also works.)
4. Test: `sudo -u insta /srv/insta/app/.venv/bin/python -m insta_web alert --unit test` → the space
   receives "test alert. Alerts are working."; `check-config` also validates the URL format.
Optionally point an external uptime monitor at `/healthz`.

### Write safety in production
- `SHEETS_WRITE_ENABLED=0` until the pilot is signed off. With it off every sync is a dry run.
- A sheet is only ever written when all of these hold: a **manager or admin** turned on
  **Allow writes to this sheet** on its page (off for every newly connected sheet), a manager or
  admin **approved** writes after a successful dry run with the same header layout, and the server
  switch is on. Anyone with access can send a sheet back to dry run; turning *Allow writes* off
  withdraws the approval at once. Every change is in the audit log.
- Emergency stop: set `SHEETS_WRITE_ENABLED=0` (or remove it) and `systemctl restart insta-web`;
  the worker reads `.env` at each run.

## Current local setup (this Windows laptop)
- Website: `.venv\Scripts\python -m insta_web serve --port 8443 --ssl-certfile data/certs/localhost.pem --ssl-keyfile data/certs/localhost-key.pem` → https://localhost:8443 (development login).
- Worker: Task Scheduler `InstaReportingWorker` hourly → `scripts\run_worker.ps1` (logs in `logs\`).
- Stop the website: find the PID with `Get-NetTCPConnection -State Listen -LocalPort 8443` and
  `Stop-Process -Id <pid>`. Pause the worker: `Disable-ScheduledTask -TaskName InstaReportingWorker`.
- Backup now: `.venv\Scripts\python -m insta_web backup` (→ `data\backups`). Health: `... healthcheck`.
