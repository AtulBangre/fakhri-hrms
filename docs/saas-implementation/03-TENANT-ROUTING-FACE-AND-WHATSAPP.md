# Phase 3 — Tenant Routing, FaceAPI Isolation, WhatsApp (`50+` Meta + WAHA Plus) & Secret Locking

> **Goal:** Guarantee strict runtime isolation across HTTP requests, file uploads, biometric face collections, WhatsApp messaging, and `/settings` secrets.

---

## 1. `TenantResolverMiddleware` (`app/main.py`)

1. Inspect `request.headers.get("host")` (stripped of port):
   - If `HRMS_SAAS_MODE=false` → bypass SaaS routing; attach default `fakhri` / `app.state.storage`.
   - **Exact Priority:** Check `host == PLATFORM_HOST` (`platform.hrms.fakhriitservices.com`) **before** wildcard `*.hrms.fakhriitservices.com` → set `request.state.is_platform = True`; dispatch only to `app/platform/routes.py`.
   - If `host` matches `<slug>.hrms.fakhriitservices.com` (or `tenants.custom_domain`) → lookup `tenant` in `master.db` (cached 30s). Root domain (`hrms.fakhriitservices.com`) defaults to primary tenant `fakhri`.
   - Unknown host → clean `404 Organization Not Found`.
2. **Subscription Lifecycle Check:**
   - `suspended` → show `"Account Suspended — Contact Support"` (`403`).
   - `expired` (past `expires_at` + 3-day grace window) → show `"Subscription Expired — Renew Plan"` (`402`), while preserving all `.db` data.
3. **Cookie & Path Scoping:**
   - Every tenant session cookie binds `tenant_slug` inside its signed payload; if a user visits `company-b.hrms.fakhriitservices.com` with a `company-a` cookie, auth rejects it immediately.
   - `app/uploads.py`, `app/routes/payslips.py`, and `app/services/payslip_templates.py` resolve `request.state.tenant.uploads_dir` (`/app/data/tenants/<slug>/uploads/`, including `/branding/`) and block `..` path traversal.
   - **Global State & Settings Fixes:**
     - Introduce `Depends(get_settings)` so `auth.py`, `passkeys.py` (dynamic `rp_id`/`rp_name` including custom domains), and `engagement.py` read tenant-scoped settings instead of global `app.state.settings`.
     - Key `request.app.state.kiosk_spoofs` in `app/routes/kiosk.py` by `(tenant_slug, device)` to prevent cross-tenant device lockouts.
     - Disable `initial_credentials.txt` banner/path checks in `auth_routes.py` and `admin.py` when `HRMS_SAAS_MODE=true`.
   - **Multi-Tenant Background Workers (`app/main.py`):**
     - `NotificationWorker` and `alerts.py` daily schedulers iterate safely over all active tenants in `master.db`, using each tenant's `Storage` and `org_name`.
     - **Fair Queue & Rate Limiting (Noisy-Neighbor Protection):** `NotificationWorker` dispatches round-robin across tenants (e.g., max 20 messages/tenant/cycle) so one tenant's bulk announcement never delays another tenant's Login OTPs. Heavy routes (`/payroll` PDF batch, `/api/ai-hr/query`, `/employees/export`, `/api/public/signup-trial`) enforce per-tenant token-bucket rate limits.
   - **Android APK Universal Multi-Tenant Workspace (`mobile/`):**
     - Update `mobile/capacitor.config.json`: expand `allowNavigation` from `["hrms.fakhriitservices.com"]` to `["hrms.fakhriitservices.com", "*.hrms.fakhriitservices.com"]`.
     - Replace the hardcoded single-tenant `server.url` flow with a bundled `mobile/www/index.html` **Workspace Selector** on first launch (*"Enter Company Code, e.g. `fakhri` or `acme`"* with a 1-tap `fakhri` preset), persisted locally with a *"Switch Company"* option on `/login`.
     - Once loaded inside `https://<slug>.hrms.fakhriitservices.com`, `POST /api/mobile/register` saves the device's FCM token inside **that tenant's** `mobile_devices` table — enabling one single APK to serve attendance, leave, payslips, and lock-screen voice alerts for every tenant independently.
   - **Offboarding Export:** Platform Portal provides a 1-click full offboarding export (`.db` + `uploads/` ZIP).

---

## 2. FaceAPI Collection Isolation (`app/face.py` & `app/routes/kiosk.py`)

- Every call in `app/face.py` (`enroll`, `match`, `delete`, `liveness`) passes `collection = tenant.face_collection`:
  - **Primary Tenant (`fakhri`):** `face_collection = 'employees'` (100% backward-compatible with existing enrolled staff).
  - **All New Tenants (`acme`, etc.):** `face_collection = 'tenant_' + tenant.slug`.
- **Mandatory Collection Guard:** In `HRMS_SAAS_MODE=true`, `app/face.py` methods require an explicit `collection` (no silent `'employees'` default), injected via `Depends(get_face_collection)` so `/kiosk` and `/api/auth/face-login` can never leak across tenants.
- **QR Payslip Tenant URL:** `app/pdf.py` embeds the active tenant's full origin (`https://<slug>.hrms.fakhriitservices.com/verify-payslip?token=...`) inside payslip QR codes.
- **Result:** Employees in Company A can never match or leak into Company B's `/kiosk` or `/api/auth/face-*`.

---

## 3. Dual-Mode WhatsApp Isolation & `50+` Employee Meta API Rule (`app/notify.py`)

| Tenant Tier / Condition | WhatsApp Provider Used | Recipient Coverage | Where Configured |
| :--- | :--- | :--- | :--- |
| **`< 50` Employees** (Starter / Basic) | Disabled by default (uses **FCM Push + Web Push + Email**) | N/A | Plan quota in `master.db` |
| **Independent Tenant QR Login** (Add-on / WAHA Plus) | **WAHA Plus** (`session = tenant.slug`) | Tenant's own WhatsApp number | Tenant `/settings` (QR scan only; API key hidden) |
| **`50+` Employees** (or Meta-enabled Plan) | **Platform-Integrated Meta Cloud API** | **All roles:** Employees, HR & Staff (`hr_whatsapp_phone`, OTPs, Attendance, Leave, Payslips, Announcements) | **Platform Portal `/integrations` ONLY** (branded with tenant `org_name`) |

- **Implementation Rule in `app/notify.py`:**
  - `NotificationWorker` iterates active tenants (or processes `master.db` outbound queue with `tenant_slug`), loads that tenant's `Storage` + `notify_whatsapp_*` settings, and routes via `meta` (Platform keys, when `active_employees >= 50` or `whatsapp_meta_unlocked == 1` or `whatsapp_mode == 'meta_cloud'`) or `waha` (`session=tenant.slug`).
  - **Per-Session WAHA Cooldown:** Replace module-global `_last_waha_alive_check: float` in `app/notify.py` with `dict[str, float]` keyed by `session_name` (`tenant_slug`) so Tenant A's health check never suppresses Tenant B's check.
  - **Sticky `50+` Unlock (No Flapping):** Once a tenant crosses `50` active employees, set `whatsapp_meta_unlocked = 1` in `master.db.tenants` so a temporary drop to `49` does not abruptly break notifications unless manually revoked by the Platform Owner.
  - **Meta Cloud API Pre-Approved Template Registry:** Unlike WAHA free-form text, Meta Cloud API requires pre-approved templates. `app/notify.py` maps internal event types to registered Meta templates (`{{1}}` = `org_name`, `{{2}}..{{4}}` = recipient/date/amount):
    - `hrms_login_otp` (Authentication), `hrms_punch_alert`, `hrms_leave_decision`, `hrms_payslip_ready`, `hrms_shift_reminder`, `hrms_announcement` (Utility).

---

## 4. Server-Level Secret Locking in Tenant `/settings`

When `HRMS_SAAS_MODE=true`, `app/routes/admin.py` (`/settings`) **filters out and rejects** (`403`) any read or update for infrastructure keys:
- `HRMS_SECRET_KEY`, `HRMS_FIREBASE_CREDENTIALS`, `HRMS_FACEAPI_KEY`, `supabase_db_url`, `waha_api_key`, `meta_access_token`, `meta_phone_number_id`, `meta_waba_id`.

Meanwhile, **100% of company-level settings** remain fully self-service per tenant:
- `org_name`, `org_logo`, `favicon`, shifts, holidays, leave policies, `payslip_templates` (4 templates), `letter_templates`, `notify_whatsapp_*` toggles, and `hr_whatsapp_phone`.

---

## 5. Phase 3 Verification Checklist
- [ ] `company-a` session cookie fails on `company-b` host.
- [ ] `fakhri` `/kiosk` matches existing faces using `employees` collection; `acme` uses `tenant_acme`.
- [ ] Tenant `/settings` does not render or accept `HRMS_FACEAPI_KEY` or `meta_access_token`.
- [ ] `<50` employee tenant blocks WhatsApp API dispatch; `50+` employee tenant routes through Platform Meta Cloud API for Employees, HR & Staff.
