# Phase 7 — CI/CD, Observability, SRE & Supabase Storage Disaster Recovery

> **Goal:** Establish automated backend CI/CD gates, tenant-aware structured observability, notification Dead-Letter Queue (DLQ) handling, and encrypted off-site backups to **Supabase Storage**.

---

## 1. Automated Backend CI/CD Pipeline (`.github/workflows/backend-ci.yml`)

Every Pull Request and push to `main` runs:
1. **Lint & Format:** `ruff check app/ tests/`
2. **Dependency Security Audit:** `pip-audit -r requirements.txt`
3. **Dual-Mode Test Matrix (`pytest -q`):**
   - Job A: `HRMS_SAAS_MODE=false` (100% of existing v1 tests must pass)
   - Job B: `HRMS_SAAS_MODE=true` (all v1 tests + `tests/test_saas_*.py` + `tests/test_fakhri_zero_data_loss.py`)
4. **Container Build Gate:** `docker build -t fakhri-hrms:ci .`

---

## 2. Structured Observability & Per-Tenant Diagnostics

- **JSON Access & Error Logs:** Emit structured logs containing:
  `{timestamp, level, request_id, tenant_slug, user_id, method, path, status, duration_ms}`
  *(Never log passwords, OTPs, session cookies, or `meta_access_token`.)*
- **Storage & Quota Alerts:** Platform Dashboard surfaces a warning badge when any tenant's `.db` + `uploads/<slug>/` exceeds `80%` of `plan.max_storage_mb`.
- **Notification Dead-Letter Queue (DLQ):** Failed Email/WhatsApp/FCM jobs retry with exponential backoff (`1m`, `5m`, `30m`, max `3` attempts), then move to `dead_letter` status visible in Platform Portal with a **1-Click Retry** button.

---

## 3. Disaster Recovery (DR) via Encrypted Supabase Storage Backups

- **RPO / RTO Targets:** `RPO <= 24 hours` (daily automated off-site backup) · `RTO <= 15 minutes` (1-command restore).
- **Daily Backup Job (`python -m app.platform.backup_offsite`):**
  1. Uses SQLite online `.backup()` API for `master.db` and every active `tenants/<slug>/hrms.db` (safe during live WAL writes).
  2. Bundles `.db` snapshots + `uploads/` into a timestamped archive, encrypts with AES-256/Fernet (`HRMS_BACKUP_KEY`), and uploads to a **private Supabase Storage bucket** (`hrms-backups/`).
  3. Retains 7 daily + 4 weekly + 3 monthly snapshots.
- **Monthly Restore Drill (Staging):** Restore the latest encrypted Supabase Storage snapshot onto `fakhri-staging.hrms.fakhriitservices.com`, run `PRAGMA integrity_check`, and verify row counts match.
