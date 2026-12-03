# Phase 1 — `master.db`, `TenantStoragePool` & Primary Tenant (`fakhri`) Zero-Loss Setup

> **Goal:** Create the central SaaS metadata store (`master.db`), thread-safe `TenantStoragePool`, and non-destructive migration for **Fakhri IT Services** without touching a single row of existing production data.

---

## 1. Directory & File Additions

```text
app/
├── platform/
│   ├── __init__.py
│   ├── master_db.py        # MasterStorage class + schema + _migrate()
│   └── bootstrap.py        # Seeds Primary Tenant ('fakhri'), Default Plans & Super Admin
└── tenant_pool.py          # TenantStoragePool (LRU cache of Storage(db_path))
```

---

## 2. `master.db` Schema (`app/platform/master_db.py`)

Create `/app/data/master.db` with `WAL` mode and `PRAGMA foreign_keys = ON`:

1. **`platform_admins`:**
   - `id`, `email` (UNIQUE), `full_name`, `password_hash` (Scrypt), `is_active`, `totp_secret`, `last_login_at`, `created_at`
2. **`plans`:**
   - `id`, `slug` (UNIQUE: `starter`, `growth`, `enterprise`), `name`, `tagline`, `monthly_base_inr`, `yearly_base_inr`, `per_employee_inr`, `max_employees`, `max_kiosks`, `max_storage_mb`, `modules_json` (JSON list of enabled module keys), `whatsapp_tier` (`none` | `waha_plus` | `meta_cloud_50_plus`), `is_popular`, `is_active`
3. **`tenants`:**
   - `id`, `slug` (UNIQUE), `org_name`, `custom_domain`, `status` (`active` | `trial` | `suspended` | `expired`), `is_primary` (`1` for `fakhri`, `0` otherwise), `plan_id` (FK → `plans.id`), `db_path`, `uploads_dir`, `face_collection`, `module_overrides_json`, `whatsapp_mode` (`inherit` | `waha_plus` | `meta_cloud`), `trial_ends_at`, `created_at`
4. **`tenant_subscriptions`:**
   - `id`, `tenant_id` (FK), `plan_id` (FK), `invoice_number` (UNIQUE `INV-YYYY-XXXX`), `billing_cycle` (`monthly` | `yearly`), `amount_paid_inr`, `payment_method`, `starts_at`, `expires_at`, `status`, `created_at`
5. **`platform_settings`:**
   - `key` (PK), `value` — stores Platform-only integrations such as `meta_waba_id`, `meta_phone_number_id`, `meta_access_token` (encrypted/masked), `meta_min_employees` (`50`).
6. **`platform_audit_log`:**
   - `id`, `admin_email`, `action` (e.g., `PROVISION_TENANT`, `SUPPORT_LOGIN`, `UPDATE_PLAN`, `SUSPEND_TENANT`), `target_tenant_slug`, `details_json`, `ip_address`, `created_at`.
7. **`trial_leads` (from `hrms.com` Public Signup):**
   - `id`, `company_name`, `requested_slug`, `contact_name`, `email`, `phone`, `employee_count_est`, `plan_slug`, `status` (`pending` | `approved` | `rejected`), `reviewed_by`, `created_at`.

---

## 3. `TenantStoragePool` (`app/tenant_pool.py`) & Memory-Safe Tuning

- Wraps existing `Storage(db_path=...)` from `app/db.py` without changing `Storage`'s SQLite WAL / `query_only=ON` read-pool internals.
- **Connection Leak Fix:** `Storage` tracks all thread-local read connections in `self._all_read_conns` so `Storage.close()` cleanly closes both the write connection and every worker thread's read-only connection on LRU eviction (preventing `ulimit -n` leaks).
- Maintains an `OrderedDict` LRU cache (`max_open_dbs = 32`, configurable via `HRMS_POOL_MAX_DBS`) keyed by `tenant_slug`, guarded by `threading.RLock()` and reference-counting so active transactions are never evicted mid-flight.
- **Dynamic Memory-Safe MMAP (`OOM` Prevention):**
  - When `HRMS_SAAS_MODE=false` (single-tenant), keep `PRAGMA mmap_size = 268435456` (`256MB`).
  - When `HRMS_SAAS_MODE=true`, cap per-tenant `PRAGMA mmap_size = 33554432` (`32MB`, or `67108864` / `64MB` for `is_primary=1` `fakhri`) so 32 open tenant DBs fit comfortably within the `1G` container memory limit.
- **Offline Batch Schema Migrator (`python -m app.platform.migrate_tenants`):**
  - Tracks `schema_version` in `app_settings` and runs schema upgrades in staged batches (with pre-migration `.db` backup) instead of blocking live user HTTP requests on first DB open.
- When `HRMS_SAAS_MODE=false`, `deps.get_storage(request)` returns `request.app.state.storage` directly (0 overhead, 100% v1 compatible).
- When `HRMS_SAAS_MODE=true`, `deps.get_storage(request)` resolves `pool.get(request.state.tenant.db_path)`.

---

## 4. Zero-Data-Loss Primary Tenant Migration (`fakhri`)

### Step-by-Step Safe Cutover Procedure
1. **Mandatory Pre-Flight Snapshot (Before Any Migration):**
   ```bash
   cp /app/data/hrms.db /app/data/hrms.db.pre_saas_$(date +%Y%m%d_%H%M%S).bak
   tar -czf /app/data/uploads_pre_saas_$(date +%Y%m%d_%H%M%S).tar.gz /app/data/uploads/
   ```
2. **Preserve Existing Paths or Symlink Safely:**
   - Register `fakhri` in `master.db.tenants` with:
     - `slug = 'fakhri'`
     - `is_primary = 1`
     - `status = 'active'`
     - `plan_id = <enterprise_plan_id>` (all 8 modules enabled, unlimited employees/kiosks)
     - `face_collection = 'employees'` (**CRITICAL:** keeps all existing FaceAPI embeddings working with **zero re-enrollment**)
     - `db_path = '/app/data/tenants/fakhri/hrms.db'` (via atomic copy + verify `PRAGMA integrity_check` = `ok`, keeping original `.bak` untouched)
     - `uploads_dir = '/app/data/tenants/fakhri/uploads'`
3. **Backward-Compatible `users` Migration Inside `hrms.db`:**
   - `Storage._migrate()` idempotently adds `permissions_json DEFAULT '["*"]'`, `dept_scope_json DEFAULT '[]'`, `login_otp_mode DEFAULT 'off'`, `login_otp_approver_id INTEGER`.
   - All existing Fakhri IT Services `hr` users automatically receive `["*"]` (100% permissions preserved) and `role='admin'` is assigned to the primary HR owner account.

---

## 5. Phase 1 Verification Checklist
- [ ] `PRAGMA integrity_check;` returns `ok` on both `master.db` and `tenants/fakhri/hrms.db`.
- [ ] Employee count, attendance rows, payslips, and `face_enrolled` count in `fakhri` match pre-migration backup 1:1.
- [ ] Running `pytest` with `HRMS_SAAS_MODE=false` passes 100% of existing tests.
