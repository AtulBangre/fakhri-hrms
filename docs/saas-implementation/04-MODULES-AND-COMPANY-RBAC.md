# Phase 4 — 8-Module Entitlements, Company Admin 16-Permission RBAC & Ask HR AI Guard

> **Goal:** Enforce Level-1 SaaS module gating (`app/entitlements.py`) and Level-2 Company Admin staff permissions (`permissions_json`, `dept_scope_json`, `login_otp_mode`) across all 26 routers, templates, and Ask HR AI.

---

## 1. Level-1: 8-Module Entitlement Engine (`app/entitlements.py`)

```python
# Effective modules = (plan.modules | overrides.enable) - overrides.disable
# When HRMS_SAAS_MODE=false -> has_module(request, key) always returns True
```

| Module Key | Routers Gated (`Depends(require_module("<key>"))`) |
| :--- | :--- |
| `core` | `employees`, `me`, `account`, `celebrations`, `engagement`, `passkeys`, `meta` |
| `attendance` | `attendance`, `regularizations`, `leave`, `admin` (shifts/holidays) |
| `biometric_kiosk` | `kiosk`, `field`, face enrollment/login endpoints |
| `payroll` | `payroll`, `payslips`, `deductions`, `tax`, `exits` |
| `loans_expenses` | `loans`, expense routes |
| `performance_docs` | `appraisals`, `letters`, `records` (documents/assets) |
| `omnichannel_apk` | `/api/mobile/*`, FCM voice alerts, WAHA/Meta WhatsApp dispatch |
| `ai_cloud` | `ai_hr` (`/api/ai-hr/query`), `/audit`, `SupabaseSyncWorker` |

- **UI Sync:** `base.html` injects `enabled_modules` so locked sidebar items are cleanly hidden (or marked `PRO` for Company Admins).

---

## 2. Level-2: Company Admin Panel (`/settings#team`) & 16 Staff Permissions

Inside each tenant, a user with `role = 'admin'` (or `settings.manage`) manages HR & departmental staff:

| Group | Permission Keys |
| :--- | :--- |
| **People & Attendance** | `employees.view`, `employees.manage`, `attendance.view`, `attendance.manage`, `leave.manage` |
| **Payroll & Finance** | `payroll.manage`, `salary.view_edit`, `payslips.release`, `loans_expenses.manage`, `tax_exits.manage` |
| **Talent & Docs** | `appraisals.manage`, `letters_docs.manage`, `assets.manage` |
| **Engagement & Comms** | `announcements.manage` |
| **System & Security** | `audit.view`, `settings.manage` |

### Enforcement Helpers (`app/deps.py` & `app/auth.py`)
1. **`SessionUser.is_hr` Compatibility:** `is_hr` returns `True` for `role in ('hr', 'admin', 'staff')` so existing `require_hr` checks across 26 routers work seamlessly for Company Admins and Department Staff, while `require_permission(...)` + `dept_scope_json` enforce exact restrictions.
2. `require_permission(perm_key)`:
   - Allows if `role == 'admin'` or `'*' in user_permissions` or `perm_key in user_permissions`.
   - Returns HTTP `403` JSON/HTML otherwise.
2. `get_dept_scope(user)`:
   - `dept_scope_json == '[]'` → all departments.
   - Non-empty list (e.g. `["Sales", "Support"]`) → filters employee lists, attendance registers, leave queues, and payroll views to only those departments.

---

## 3. Smart Staff Login OTP Security (`off` | `self` | `approver`)

- Configured per staff user in `/settings#team`:
  - `off`: Standard password/passkey login.
  - `self`: 6-digit OTP (hashed in `otp_codes`, 5-min TTL, max 5 attempts) sent to the staff member's own email/WhatsApp.
  - `approver`: 6-digit OTP sent to the `login_otp_approver_id` (e.g., Company Owner / Finance Head) who shares it to authorize the login.
- **Fail-Safe Rule:** If `login_otp_mode == 'approver'` and the designated approver is deactivated/deleted, OTP automatically falls back to an active tenant `admin` so staff are never locked out.

---

## 4. Ask HR AI (`/api/ai-hr/query`) Security & RBAC

1. Gated by `require_module("ai_cloud")` (FAB hidden in `base.html` if `ai_cloud` is disabled).
2. Reads strictly from `Depends(get_storage)` (never cross-tenant).
3. **Per-Intent RBAC in `app/services/assistant.py`:**
   - Salary/Payroll queries require `salary.view_edit` or `payroll.manage`.
   - Attendance queries require `attendance.view`.
   - Leave queries require `leave.manage`.
   - Employee logins see **only** their own `employee_id` data.

---

## 5. Phase 4 Verification Checklist
- [ ] Disabled module returns `403` on direct URL access.
- [ ] Payroll Officer with only `payroll.manage` + `salary.view_edit` cannot access `/settings` or `/leave/approve`.
- [ ] Branch HR scoped to `["Sales"]` cannot see `Engineering` employees in `/employees` or `/api/ai-hr/query`.
- [ ] Approver OTP flow & inactive-approver admin fallback both pass.
