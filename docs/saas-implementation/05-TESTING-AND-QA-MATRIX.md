# Phase 5 — Complete Testing, Regression & QA Verification Matrix

> **Goal:** Guarantee zero regressions in existing Fakhri IT Services v1 functionality and 100% security/isolation across all new SaaS panels before production deployment.

---

## 1. Automated Existing v1 Regression Gate (`HRMS_SAAS_MODE=false`)

Every existing test file in `tests/` (`36+` suites) **must pass 100%** after every phase:

```bash
pytest -q
```

Key critical suites to verify explicitly:
- `tests/test_access_control.py` — legacy HR/Employee auth & CSRF
- `tests/test_quick_search_and_db_concurrency.py` — SQLite WAL parallel read pool & `Cmd+K`
- `tests/test_payslip_templates_and_verify.py` — 4 payslip templates & QR `/verify-payslip`
- `tests/test_mobile_fcm.py` — Android APK `/api/mobile/*` & FCM HTTP v1 voice payloads
- `tests/test_face_identity.py` & `tests/test_face_login.py` — Face kiosk & login
- `tests/test_waha_whatsapp.py` & `tests/test_notifications.py` — NotificationWorker dispatch

---

## 2. New SaaS Test Suites to Add (`tests/saas/`)

| Test File | What It Verifies |
| :--- | :--- |
| `tests/test_fakhri_zero_data_loss.py` | Primary tenant `fakhri` (`is_primary=1`) preserves 100% employees, attendance, payslips, `face_collection='employees'`, and cannot be deleted/suspended from Platform Portal |
| `tests/test_platform_portal.py` | `kuldeepmaurya4296@gmail.com` login, `hrms_platform_session` isolation, Plan CRUD, `GET /api/public/plans`, Pending Trial Lead (`POST /api/public/signup-trial` + 1-click approve), Billing idempotency & Audited Support Login |
| `tests/test_saas_isolation.py` | Tenant A (`acme`) cannot read Tenant B (`beta`) DB, uploads/branding logos, FaceAPI collection, `kiosk_spoofs` lockouts, or reuse session cookies across subdomains; `initial_credentials.txt` hidden in SaaS mode |
| `tests/test_entitlements_and_rbac.py` | All 8 `require_module()` gates, 16 granular permissions, `dept_scope_json` filtering, `login_otp_mode` (`self`/`approver` + fallback), and `/api/ai-hr/query` intent RBAC |
| `tests/test_whatsapp_and_settings_lock.py` | Tenant `/settings` blocks `HRMS_SECRET_KEY`/`HRMS_FACEAPI_KEY`/`meta_access_token`; `<50` emp tenant blocks WhatsApp API; `50+` emp tenant sticky-unlocks Platform Meta Cloud API for Employees, HR & Staff; multi-tenant `NotificationWorker` round-robin fairness |
| `tests/test_saas_scale_and_dr.py` | `TenantStoragePool` opens `32` concurrent tenant DBs within memory budget (`32MB` MMAP); encrypted Supabase Storage backup & restore verification |

---

## 3. Manual End-to-End QA Sign-Off Checklist

- [ ] **Platform Login:** Sign in to `platform.hrms.fakhriitservices.com` with `kuldeepmaurya4296@gmail.com`, create a new plan, provision a test tenant `demo-co`, and verify welcome credentials.
- [ ] **Support Login Audit:** Click *"Login as Admin"* for `demo-co`, confirm `"Platform Support Session"` banner appears and `SUPPORT_LOGIN` is logged in both `master.db` and `demo-co/hrms.db`.
- [ ] **Company Admin RBAC:** Inside `demo-co`, create a Payroll Officer (`payroll.manage` only) with `Approver OTP` enabled; verify OTP reaches the approver and Payroll Officer cannot open `/settings`.
- [ ] **Fakhri IT Services Smoke Test:** Log in to `fakhri.hrms.fakhriitservices.com` as existing HR, run `/kiosk` face punch, `/payroll` preview, `/payslips`, `/api/quick-search`, and Android FCM test — confirm zero breakage.
