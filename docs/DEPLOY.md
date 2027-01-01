# Deploying Fakhri HRMS

The production architecture consists of four tightly-integrated services orchestrated via Docker:

```
   Phone at the gate ─┐
   HR Console ────────┼──►  Caddy (TLS Reverse Proxy, Ports 80/443)
   Employee Portal ───┘           │
                                  ▼
                         HRMS API (FastAPI + SQLite WAL, Port 8100)
                                  │
                   ┌──────────────┴──────────────┐
                   ▼                             ▼
        Face API (YuNet + SFace)       WAHA (WhatsApp HTTP API)
             Port 8000                      Port 3000
```

| Resource | Minimum | Comfortable |
|---|---|---|
| CPU | 2 vCPU | 4 vCPU |
| RAM | 2 GB | 4 GB |
| Disk | 10 GB (models + database + backups) | 25 GB |
| Traffic | Light (~60–120 KB per scan) | — |

Everything comfortably runs on a single **€6–10/month VPS**. SQLite WAL mode ensures ultra-fast, single-file ACID operations with zero heavy database overhead.

---

## Services in Docker Compose

1. **`api`** — The core HRMS backend (Python 3.12 / FastAPI / SQLite / Uvicorn).
2. **`faceapi`** — Face detection & biometric recognition engine (YuNet + SFace ONNX models).
3. **`waha`** — WhatsApp HTTP API engine (Automated punch alerts, payslips, leave & loan notices).
4. **`caddy`** — Automated TLS reverse proxy providing valid Let's Encrypt certificates.

---

## Before you turn on face checks

Do these in order. None of them changes stored data.

1. Set `FACEAPI_SERVICE_KEY` in `.env`. `docker compose up` refuses to start without it.
2. Deploy with `HRMS_FACE_TEMPLATE_CHECK=log` and `FACEAPI_LIVENESS_MODE=shadow`.
3. Check memory with `docker stats`: two Face API workers must fit the 350 MB limit.
4. Run `scripts/face_gallery_report.py`, then set `HRMS_FACE_TEMPLATE_CHECK=enforce`.
5. Calibrate with `../faceapi/scripts/eval_recognition.py` and `eval_liveness.py`.
6. Set `FACEAPI_LIVENESS_MODE=enforce` on one gate, and optionally `HRMS_KIOSK_ACTIVE_CHALLENGE=true`.

---

## Option A — Docker Compose (recommended)

`hrms/docker-compose.yml` builds and runs **both** services, with the Face API
reachable only on the internal network.

```bash
# on the server, as a normal user with docker access
git clone <your-repo> hrms-deploy && cd hrms-deploy/hrms
cp .env.example .env
```

Edit `.env` — the minimum:

```ini
HRMS_SECRET_KEY=<openssl rand -base64 48>
HRMS_DEFAULT_HR_PASSWORD=<a strong first password>
HRMS_DEFAULT_KIOSK_PASSWORD=<a strong gate password>
HRMS_PUBLIC_BASE_URL=https://hrms.yourdomain.com
HRMS_SECURE_COOKIES=true
HRMS_FACEAPI_URL=http://faceapi:8000

# Required: shared by the HRMS and Face API. Generate with: openssl rand -base64 32
FACEAPI_SERVICE_KEY=

# WhatsApp Integration (WAHA)
WAHA_BASE_URL=http://waha:3000
WAHA_SESSION=default
HRMS_HR_WHATSAPP_PHONE=+91XXXXXXXXXX
HRMS_NOTIFY_WHATSAPP_ATTENDANCE=true
HRMS_NOTIFY_WHATSAPP_LEAVE=true
HRMS_NOTIFY_WHATSAPP_PAYSLIP=true
HRMS_NOTIFY_WHATSAPP_REMINDERS=true
HRMS_NOTIFY_WHATSAPP_CELEBRATIONS=true

# Optional and OFF by default: Supabase mirror. Enabling it REWRITES the Postgres
# mirror (truncates, deletes, upserts) and copies almost every table, including salaries.
# Passwords, keys, sign-in devices and codes are never copied. See "Supabase mirror" below.
# HRMS_SUPABASE_DB_URL=
# HRMS_SUPABASE_SYNC_ENABLED=true
# HRMS_SUPABASE_SYNC_INTERVAL=60
```

Then:

```bash
docker compose up -d --build
docker compose logs -f api        # first run prints the created logins
curl -s localhost:8100/healthz
```

### Supabase mirror

Leave it off unless you use it for reports; the encrypted backup is the safer second copy.

* **Certificate.** Download it from Supabase (Database settings, SSL), put it in the data
  volume and set `HRMS_SUPABASE_CA_FILE=/app/data/supabase-ca.crt`. Without it the connection
  is encrypted, but the app cannot tell a fake server from the real one.
* **Where it goes.** One company: the `hrms_private` schema. SaaS: `platform_master` and one
  `tenant_<code>` schema per company. Every table has row-level security with no policy, so
  only the database owner can read it. Do not add these schemas to "Exposed schemas".
* **Old single-company copies in `public`.** Older versions mirrored into `public`, which
  Supabase serves over its web API. The app does not touch those tables, because `public` may
  also hold another app's data. After the first sync has filled `hrms_private`, check which
  tables in `public` came from the HRMS, then close them yourself, for example:

```sql
ALTER TABLE public.users ENABLE ROW LEVEL SECURITY;      -- repeat for each HRMS table
UPDATE public.users SET password_hash = NULL, salt = NULL;
```

* **Zero rows.** If the local database is missing, unreadable or has no logins, nothing is
  sent and nothing is removed from the mirror.

### HTTPS — required for the gate camera

Browsers refuse `getUserMedia` on plain HTTP (except `localhost`), so the kiosk
**must** be on HTTPS. Caddy gets a certificate automatically:

```bash
nano deploy/Caddyfile          # your domain + email; DNS A record must already point here
docker compose --profile tls up -d
curl -s https://hrms.yourdomain.com/api/health
```

The app port is published on `127.0.0.1` only by default, so visitors can reach it
through Caddy alone. If your `.env` sets `HOST_PORT=8100`, remove that line: it opens the
port to everyone. On an office network without Caddy, use `HOST_PORT=0.0.0.0:8100`.

### Firewall

```bash
ufw allow OpenSSH && ufw allow 80 && ufw allow 443 && ufw --force enable
```

---

## Option B — no Docker (venv + systemd + nginx)

### Face API

```bash
sudo useradd --system --create-home --home-dir /opt/faceapi faceapi
sudo -u faceapi git clone <your-repo>/faceapi /opt/faceapi
cd /opt/faceapi
sudo -u faceapi python3 -m venv .venv
sudo -u faceapi ./.venv/bin/pip install -r requirements.txt
sudo -u faceapi ./.venv/bin/python scripts/download_models.py
```

Run it **without** auth on localhost only — the HRMS is its only client:

```bash
# /etc/systemd/system/faceapi.service
[Service]
User=faceapi
WorkingDirectory=/opt/faceapi
Environment=FACEAPI_AUTH_ENABLED=false
Environment=FACEAPI_DATA_DIR=/var/lib/faceapi
ExecStart=/opt/faceapi/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 2
Restart=always
```

Follow `../faceapi/docs/DEPLOY.md` for the full unit if you prefer the hardened
version.

### HRMS

```bash
sudo useradd --system --create-home --home-dir /opt/hrms hrms
sudo -u hrms git clone <your-repo>/hrms /opt/hrms
cd /opt/hrms
sudo -u hrms python3 -m venv .venv
sudo -u hrms ./.venv/bin/pip install -r requirements.txt
sudo -u hrms ./.venv/bin/python cli.py make-icons

sudo mkdir -p /var/lib/hrms /etc/hrms
sudo chown hrms:hrms /var/lib/hrms
sudo install -m 600 /dev/null /etc/hrms/hrms.env
sudo tee /etc/hrms/hrms.env >/dev/null <<'EOF'
HRMS_DATA_DIR=/var/lib/hrms
HRMS_FACEAPI_URL=http://127.0.0.1:8000
HRMS_PUBLIC_BASE_URL=https://hrms.yourdomain.com
HRMS_SECURE_COOKIES=true
HRMS_TZ=Asia/Kolkata
HRMS_SECRET_KEY=CHANGE_ME
HRMS_DEFAULT_HR_PASSWORD=CHANGE_ME
HRMS_DEFAULT_KIOSK_PASSWORD=CHANGE_ME
EOF

sudo cp deploy/hrms.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now faceapi hrms
sudo systemctl status hrms
sudo -u hrms /opt/hrms/.venv/bin/python cli.py doctor
```

Reverse proxy with TLS — copy `deploy/nginx.conf` from the *faceapi* project (it
is the same shape) or use Caddy with the Caddyfile in this repo, swapping
`api:8100` for `127.0.0.1:8100`.

---

## First-run checklist

1. `curl -s https://hrms.yourdomain.com/api/health` → `"status":"ok"` and
   `face_service.ok: true`.
2. Sign in as `hr`, go to **Settings → Users**, and **change the HR password**.
3. Keep the `gate` kiosk login (or create one per gate with a device label like
   `Back Gate` — the label is recorded on every scan).
4. Delete `data/initial_credentials.txt` from the server once the passwords are
   changed.
5. Set the real rules in **Settings**: shift start, grace minutes, half-day
   threshold, payroll basis (calendar or 26), leave accrual, weekly off day,
   late-mark penalty.
6. Add holidays for the year (Settings or the Leave page).
7. Add employees, then enrol each face on their profile page.
8. Install the kiosk PWA on the gate device (see README → *Putting the scanner at
   the gate*) and do one test scan with a real person.
9. Run one **payroll month in draft**, compare a payslip against the previous
   month's manual calculation, then finalise.

---

## Backups

Two files matter: `hrms.db` (people, salaries, attendance, leave, payroll) and
the Face API's `faceapi.db` (the biometric templates). Back both up, encrypted.

```bash
# consistent SQLite backup without stopping the service
docker compose exec api python - <<'PY'
import sqlite3
src = sqlite3.connect("/app/data/hrms.db"); dst = sqlite3.connect("/app/data/backup.db")
src.backup(dst); print("backup written")
PY
docker compose cp api:/app/data/backup.db ./hrms-$(date +%F).db

# the face templates too
docker compose exec faceapi python - <<'PY'
import sqlite3
src = sqlite3.connect("/app/data/faceapi.db"); dst = sqlite3.connect("/app/data/backup.db")
src.backup(dst); print("backup written")
PY
docker compose cp faceapi:/app/data/backup.db ./faceapi-$(date +%F).db
```

Nightly cron (keeps 30 days, ships off-box):

```cron
30 2 * * * cd /home/deploy/hrms-deploy/hrms && docker compose exec -T api python -c "import sqlite3;sqlite3.connect('/app/data/backup.db').close()" >/dev/null 2>&1; docker compose cp api:/app/data/hrms.db /backups/hrms-$(date +\%F).db && find /backups -name 'hrms-*.db' -mtime +30 -delete
```

Restore: stop the service, put the file back at `data/hrms.db`, start again —
there are no migrations to run.

**Treat backups as sensitive personal data**: they contain salaries and
biometric links. Encrypt at rest and set a retention period.

---

## Monitoring

```yaml
# prometheus.yml — the Face API exposes metrics; the HRMS exposes health
scrape_configs:
  - job_name: faceapi
    metrics_path: /metrics
    static_configs: [{ targets: ["faceapi.internal:8000"] }]
```

Alert on:

* `GET /healthz` failing for 2 minutes (HRMS down)
* `GET /api/health` reporting `face_service.ok == false` (the gate becomes blind)
* disk free < 20 %
* a jump in 5xx in the nginx/Caddy access log
* (optional) `faceapi_requests_total{status="503"}` — the face service running out
  of workers during the morning rush

Watch the morning rush yourself on the first week: the kiosk page shows
*inside now*, *late* and *not marked* counters that HR can glance at from the
dashboard.

---

## Scaling and tuning

| Symptom | Fix |
|---|---|
| Scans queue in the morning | the Face API is the bottleneck: raise its `--workers` (≈ vCPU) and check `FACEAPI_MAX_IMAGE_SIDE` (the kiosk sends ~720 px frames already) |
| HR pages slow | raise HRMS `--workers`; SQLite writes are serialised but tiny. Safe with several workers: each runs the notification sender, but a message is claimed atomically before sending, so nothing goes out twice |
| Register/payroll page slow with 300+ employees | it renders a full month matrix; use the CSV export and the department filter |
| More than one HRMS instance | you must move state to Postgres — `app/db.py` is the only file that talks SQL; sessions are already stateless |
| Face service on another host | set `HRMS_FACEAPI_URL` and, if it is public, `FACEAPI_AUTH_ENABLED=true` plus `HRMS_FACEAPI_KEY` (create one with `faceapi/cli.py keys create --plan personal`) |

---

## SaaS production checklist

Run through this before every SaaS release. With `HRMS_STRICT_PRODUCTION=1` the app
refuses to start when the unsafe settings below are detected; without it, it logs
`PRODUCTION CHECK:` warnings at start-up.

**Required environment**

| Variable | Why |
|---|---|
| `HRMS_SAAS_MODE=1`, `HRMS_BASE_DOMAIN`, `HRMS_PLATFORM_HOST` | Tenant routing |
| `HRMS_SECRET_KEY` | Root secret. Separate keys are derived from it for sessions, platform tokens, stored secrets and the sign-in directory. Never change it after launch. |
| `HRMS_BACKUP_KEY` | Dedicated backup key, kept offline in a password manager. Backups stay readable even if the server (and `HRMS_SECRET_KEY`) is lost. |
| `HRMS_DAILY_BACKUP_HOUR`, `HRMS_BACKUP_COPY_DIR` | Daily checked backup at this UTC hour, plus a copy in a folder outside this server. Off until the hour is set. |
| `HRMS_SECURE_COOKIES` | On by default in SaaS mode. Leave it on. |
| `HRMS_STRICT_PRODUCTION=1` | Refuse to start with an unsafe configuration. |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET` | Self-serve billing. Point the Razorpay webhook (`payment.captured`, `order.paid`) at `https://<platform host>/webhooks/razorpay`. |
| `HRMS_SMTP_*` | Trial confirmation, welcome and renewal emails. |
| `HRMS_PUBLIC_CORS_ORIGINS` | Marketing site origins allowed to call `/api/public/*` (comma separated). |
| `HRMS_TURNSTILE_SITE_KEY`, `HRMS_TURNSTILE_SECRET` | Optional Cloudflare Turnstile captcha on trial sign-up. |

**Business settings** (Platform → Integrations): supplier legal name, GSTIN, state
code, SAC, GST rate, invoice prefix and whether trials are approved automatically.
Invoices are numbered `PREFIX/2026-27/0001` per financial year.

**Workers and proxy**

- Rate limits, lockouts, single-use tokens and short-lived values live in
  `data/shared_state.db`, so `WORKERS` above 1 is safe on one host.
- Uvicorn runs with `--proxy-headers`; set `FORWARDED_ALLOW_IPS` to the proxy's
  address only. The app never reads `X-Forwarded-For` itself.

**Tenant lifecycle**

`trial`/`active` → (end date + 3 days grace) → `past_due`: read-only, kiosk keeps
recording, billing and export open → (30 more days) → `expired`: billing and export
only. Paying on the tenant's **Plan & billing** page restores access at once.

**Backups** (Platform → Account → Run backup, or a nightly cron calling
`app.platform.backup_offsite.run_tenant_backups`)

- Writes `data/backups/runs/<timestamp>/master.fkhr` and one
  `tenants/<slug>.fkhr` per organisation (AES-256-GCM). The newest 7 runs are kept.
- Restore one organisation:
  `python -c "from app.platform.backup_offsite import restore_tenant_snapshot as r; r('tenants/acme.fkhr', 'restore/acme', '<HRMS_SECRET_KEY>')"`
  then stop the app, replace `data/tenants/acme/` with the restored folder, start it.
- Test a restore every month.

**Data protection (DPDP Act)**

- Tenants download all their data from **Plan & billing → Your data**.
- A closure request starts a 30-day cooling-off period; afterwards the platform admin
  uses **Delete data permanently** on the tenant page, then removes the face
  collection on the face service host. Invoices are kept, as GST law requires.
- Tenants choose platform support access (full, read-only or off) in Settings;
  every support sign-in is audited and emailed to their admins.
- Publish the Terms of Service, Privacy Policy and Data Processing Agreement
  (prepared with your legal adviser) and link them from the sign-up page.

---

## Hardening checklist

- [ ] `HRMS_SECRET_KEY` set from a secret manager (not the generated file)
- [ ] `HRMS_SECURE_COOKIES=true` and TLS everywhere; HSTS on
- [ ] first-run passwords changed; `data/initial_credentials.txt` deleted
- [ ] kiosk login per gate with a device label; disable any unused logins
- [ ] the face service **not** reachable from the internet
- [ ] `/api/health` visible only to your monitoring (proxy rule) if you prefer
- [ ] uploads capped at the proxy (`client_max_body_size` ≥ 20 MB)
- [ ] nightly encrypted backups + a restore you have actually tested
- [ ] audit log reviewed monthly (`/audit`) — it captures logins and every change
- [ ] written consent + retention policy for employees, and the delete actions
      used when someone leaves (`Remove face enrolment`, then deactivate)
- [ ] a documented fallback for when cameras or the face service fail: HR marks
      attendance manually from `/attendance`

## Updating (Zero-Downtime Blue-Green)

```bash
git pull origin main
bash scripts/preflight.sh
bash scripts/deploy_zero_downtime.sh
```

`preflight.sh` verifies `.env` secrets (`FACEAPI_SERVICE_KEY`, `HRMS_WAHA_API_KEY`) and port
bindings before touching any container. `deploy_zero_downtime.sh` builds a standby container,
checks `/api/health` (`"database":"ok"`), swaps Caddy upstream traffic with zero dropped
requests, recreates the primary container, and cleans up.

*(Manual fallback: `docker compose up -d --build` or `systemctl restart hrms`.)*

No migrations: `app/db.py` creates missing tables and seeds new settings on
startup. Take a backup before jumping many versions.

---

## Firebase Cloud Messaging (FCM) & Android APK Setup

1. **Firebase Project & Android Config:**
   - Register Android app `com.fakhriitservices.hrms` in Firebase Console and place `google-services.json` at `mobile/android/app/google-services.json`.
   - Enable **Firebase Cloud Messaging API** (`fcm.googleapis.com`) in Google Cloud Console for the project.
   - Pushing changes under `mobile/` triggers `.github/workflows/android-apk.yml`, which builds `app-debug.apk` and publishes it to the `android-latest` GitHub Release (served via `/download/android-app`).
2. **Server Credentials:**
   - Generate a Firebase Admin SDK private key JSON and copy it into the `api` container at `/app/data/firebase-service-account.json` (`chmod 600`, owned by `hrms:hrms`):
     ```bash
     docker compose cp firebase-service-account.json api:/app/data/firebase-service-account.json
     docker compose restart api
     ```
   - `docker-compose.yml` sets `HRMS_FIREBASE_CREDENTIALS=/app/data/firebase-service-account.json` by default. Never commit service-account JSON files to git (`.gitignore` excludes `*firebase-adminsdk*.json`).
