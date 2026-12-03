# Phase 2 — Independent Platform Portal (`app/platform/`) & Super Admin Auth

> **Goal:** Build the completely isolated SaaS Management Portal (`platform.hrms.fakhriitservices.com`) inside `app/platform/` without mixing routes, templates, or sessions with tenant HRMS code.

---

## 1. Independent `app/platform/` Folder Structure

```text
app/platform/
├── __init__.py
├── auth.py             # Isolated cookie 'hrms_platform_session' (separate HMAC domain)
├── deps.py             # require_platform_admin(), get_master_db()
├── routes.py           # APIRouter mounted ONLY when host == platform.*
├── billing.py          # Invoice generation, 3-day grace window, expiry transitions
├── provisioning.py     # Atomic new-tenant DB creation, initial Company Admin seeding, welcome alert
├── public_api.py       # GET /api/public/plans (feeds hrms.com website)
└── templates/
    ├── base_platform.html
    ├── login.html
    ├── dashboard.html
    ├── plans.html
    ├── tenants.html
    ├── tenant_detail.html
    └── integrations.html   # Platform-only Meta WhatsApp Cloud API & Infra Keys
```

---

## 2. Platform Super Admin Credentials & Bootstrap Security

- **Target Super Admin Account:**
  - **Email:** `kuldeepmaurya4296@gmail.com`
  - **Initial Password:** Configured via server `.env` (`HRMS_PLATFORM_ADMIN_PASSWORD`) during bootstrap (set to `Kuldeep@123` on initial deployment, then rotatable via Platform Portal `/account/password`).
- **Security Rules:**
  1. **Never commit plaintext passwords in Python or `.md` config templates in git.** `bootstrap.py` reads `HRMS_PLATFORM_ADMIN_EMAIL` and `HRMS_PLATFORM_ADMIN_PASSWORD` from environment variables, hashes with `scrypt` (`app/auth.py`), and inserts into `master.db.platform_admins` only if the table is empty.
  2. **Session Isolation:** Platform portal uses cookie `hrms_platform_session` with `HttpOnly`, `SameSite=Lax`, `Secure=True`, and a dedicated HMAC purpose tag (`platform-admin`) — a tenant cookie can never access `/platform` routes, and a platform cookie is ignored on tenant routes unless using the audited Support Login flow.
  3. **Brute-Force Protection:** Rate-limit `/login` on `platform.*` using IP + email backoff.

---

## 3. Platform Portal Capabilities & Routes

1. **Overview Dashboard (`GET /`):**
   - KPIs: Active Orgs, Monthly Recurring Revenue (₹), Total Active Employees across all tenants, Expiring Trials (next 7 days).
2. **Plans & Module Matrix (`GET/POST /plans`):**
   - Create/edit `Starter`, `Growth`, `Enterprise` plans: Base Fee (₹), Per-Employee Fee (₹), `max_employees`, `max_kiosks`, `max_storage_mb`, `whatsapp_tier`, and **8 Module Checkboxes**.
   - Automatically reflects on `hrms.com` via `GET /api/public/plans`.
3. **Tenants Directory & Provisioning (`GET/POST /tenants`):**
   - **Provision New Organization Wizard:** `org_name`, `slug` (validated `^[a-z0-9-]{3,32}$`), `plan_id`, `status` (`trial` / `active`), `admin_name`, `admin_email`, temporary password.
   - `provisioning.py` atomically creates `/app/data/tenants/<slug>/hrms.db`, runs `Storage._migrate()`, creates ONLY the new tenant's `admin` user (`permissions_json='["*"]'`) — **never** calling `ensure_default_users()` — creates `uploads/<slug>/`, and queues a welcome Email/WhatsApp.
   - **CORS for `hrms.com`:** `/api/public/*` explicitly allows `https://hrms.com` origin in CORS headers.
4. **Tenant Detail (`GET /tenants/{slug}`):**
   - **Overview & Quotas:** Active staff count vs `max_employees`, kiosks vs `max_kiosks`, `.db` size, **Download `.db` Backup**, **Suspend / Activate** (blocked for `is_primary=1`).
   - **Modules & Add-ons:** Override individual modules (`module_overrides_json`) and `whatsapp_mode`.
   - **Billing & Invoices:** Record payments (`INV-YYYY-XXXX`), extend `expires_at`, `Monthly`/`Yearly` cycle.
   - **Audited 1-Click Support Login (`POST /tenants/{slug}/impersonate`):** Issues a short-lived (15-min) single-use token scoped to that tenant, logs `SUPPORT_LOGIN` in both `master.db.platform_audit_log` and the tenant's `audit_log`, and opens the tenant's admin panel with a visible `"Platform Support Session"` banner.
5. **Platform Integrations (`GET/POST /integrations`):**
   - Future-ready **Meta WhatsApp Cloud API** configuration (`meta_waba_id`, `meta_phone_number_id`, `meta_access_token`, `meta_min_employees = 50`). Never exposed in tenant `/settings`.
   - **At-Rest Secret Encryption:** Sensitive tokens (`meta_access_token`) are encrypted with Fernet (key derived from `HRMS_SECRET_KEY`) before storing in `master.db.platform_settings`.
6. **Public Trial Leads Queue (`GET/POST /leads`):**
   - `hrms.com` *"Start Free Trial"* submits to `POST /api/public/signup-trial` (rate-limited), creating a `pending` row in `master.db.trial_leads` (never auto-provisioning without review).
   - Platform Admin clicks **1-Click Approve & Provision** (or Reject) inside `/leads`.
7. **Billing Idempotency, Expiry Reminders & Data Retention (DPDP/GDPR):**
   - `tenant_subscriptions` enforces `UNIQUE(gateway_payment_id)` + HMAC signature verification for future Razorpay/UPI & Meta delivery webhooks.
   - **Automated Expiry Reminders:** Daily billing check sends Email/Push renewal alerts to the tenant's Company Admin **7 days, 3 days, and 1 day** before `expires_at` (plus a 3-day grace banner).
   - Cancelled/offboarded tenants enter a **30-day soft-archived retention window** before permanent cryptographic purge, with an audit log record.

---

## 4. Phase 2 Verification Checklist
- [ ] Login succeeds on `platform.hrms.fakhriitservices.com` with `kuldeepmaurya4296@gmail.com`.
- [ ] Tenant session cookie is rejected (`401`/`302`) on all Platform endpoints.
- [ ] Provisioning a test tenant `acme` creates an isolated DB and leaves `fakhri` DB untouched.
- [ ] Trying to delete or suspend `fakhri` (`is_primary=1`) returns HTTP `403` / `400`.
