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
| Google Workspace domain; OAuth client (Web, consent screen **Internal**) with redirect `https://<domain>/auth/google/callback` | `GOOGLE_OIDC_*`, `GOOGLE_WORKSPACE_DOMAIN`, `GOOGLE_REDIRECT_URI` |
| Meta app redirect URIs: Facebook Login `https://<domain>/auth/meta/callback`; Instagram Login `https://<domain>/auth/instagram/callback`; deauthorize/data-deletion callbacks `https://<domain>/meta/deauthorize`, `https://<domain>/meta/data-deletion` | Meta App Dashboard + `.env` |
| App Review / Advanced Access + Business Verification, only for Instagram accounts the agency does not own or manage | Meta |
| Alert recipient (email or chat webhook) | `deploy/systemd/insta-alert@.service` |

### Install (Ubuntu/Debian, as root)
```bash
adduser --system --group --home /srv/insta insta
apt install -y python3-venv sqlite3 git caddy mailutils
sudo -u insta git clone https://github.com/SidMohsin/Insta_Automation /srv/insta/app
cd /srv/insta/app && sudo -u insta python3 -m venv .venv && sudo -u insta .venv/bin/pip install -e .
mkdir -p /srv/insta/data /srv/insta/backups /srv/insta/credentials && chown -R insta: /srv/insta
cp deploy/env.production.example .env   # fill in; chmod 600 .env; chown insta .env
# service-account JSON -> /srv/insta/credentials/service-account.json (chmod 600)
# To keep existing data: copy a verified backup to /srv/insta/data/app.db and keep the SAME
# TOKEN_ENCRYPTION_KEY (stored Instagram tokens are encrypted with it).
sudo -u insta .venv/bin/python -m insta_web migrate
sudo -u insta .venv/bin/python -m insta_web check-config        # must report no problems
cp deploy/systemd/* /etc/systemd/system/ && systemctl daemon-reload
systemctl enable --now insta-web insta-worker.timer insta-backup.timer insta-healthcheck.timer
cp deploy/Caddyfile /etc/caddy/Caddyfile   # set the domain; then: systemctl reload caddy
```
Then: sign in with Google, `python -m insta_web set-role --email you@domain --role ADMIN` once,
add users on **Users**, give client access, reconnect Instagram (production redirect URIs).

### Run / stop / restart / logs
```bash
systemctl status insta-web            # website
systemctl restart insta-web           # after an update (git pull; pip install -e .; migrate)
systemctl list-timers 'insta-*'       # worker hourly, backup daily, health every 15 min
systemctl start insta-worker          # one worker cycle now
journalctl -u insta-web -u insta-worker -n 200
curl -s https://<domain>/healthz      # {"status":"ok",...}; 503 when degraded (no sign-in needed)
```
Stop everything: `systemctl stop insta-web insta-worker.timer insta-backup.timer insta-healthcheck.timer`.

### Backups and restore
- Daily `python -m insta_web backup` (SQLite backup API + integrity check, 30 days kept) to
  `/srv/insta/backups`. Copy that folder off-server (e.g. nightly rsync/rclone to cloud storage).
- Restore: `systemctl stop insta-web insta-worker.timer`; copy `app-<time>.db` to
  `/srv/insta/data/app.db` (remove any `app.db-wal`/`app.db-shm`); `python -m insta_web migrate`;
  start again. Test a restore monthly.

### Alerts
`insta-healthcheck.timer` runs `python -m insta_web healthcheck` every 15 minutes; it fails when no
worker cycle completed for 2 h, a sheet sync failed/blocked/overdue, or an Instagram account needs
reconnecting, and `insta-alert@` sends the last log lines. Point an external uptime monitor at
`/healthz`.

### Write safety in production
- `SHEETS_WRITE_ENABLED=0` until the pilot is signed off. With it off every sync is a dry run.
- A sheet is only ever written when it is connected as a **test copy**, its writes are
  **approved** (after a successful dry run, same header layout), and the switch is on. In this
  release real client sheets cannot be approved; enabling them is a separate decision and code change.
- Emergency stop: set `SHEETS_WRITE_ENABLED=0` (or remove it) and `systemctl restart insta-web`;
  the worker reads `.env` at each run.

## Current local setup (this Windows laptop)
- Website: `.venv\Scripts\python -m insta_web serve --port 8443 --ssl-certfile data/certs/localhost.pem --ssl-keyfile data/certs/localhost-key.pem` → https://localhost:8443 (development login).
- Worker: Task Scheduler `InstaReportingWorker` hourly → `scripts\run_worker.ps1` (logs in `logs\`).
- Stop the website: find the PID with `Get-NetTCPConnection -State Listen -LocalPort 8443` and
  `Stop-Process -Id <pid>`. Pause the worker: `Disable-ScheduledTask -TaskName InstaReportingWorker`.
- Backup now: `.venv\Scripts\python -m insta_web backup` (→ `data\backups`). Health: `... healthcheck`.
