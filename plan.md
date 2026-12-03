# Fakhri HRMS - Enterprise Multi-Tenant SaaS Transformation Plan
## Comprehensive Architecture, White-Label Engine, Security Guardrails, and Master Control Center

---

## 1. Executive Summary & Core Objectives

The goal of this architectural blueprint is to transform **Fakhri HRMS** from a single-organization application into an enterprise-grade, high-performance **B2B Multi-Tenant SaaS Platform**. The platform will empower the Platform Owner to create, manage, bill, and monitor hundreds of client organizations (tenants), while each client operates inside an autonomous, 100% physically isolated, white-labeled portal with their own corporate branding, statutory legal data, employee directory, and biometric face collections.

### Core Architectural Pillars
1. **100% Physical Data Isolation (Database-per-Tenant)**:
   - Each tenant receives an independent SQLite database (`data/tenants/{slug}/hrms.db`) operating with WAL mode, 256MB MMAP, and isolated table locks.
   - Zero risk of cross-tenant data leakage (eliminates catastrophic multi-tenant bugs where a missed `WHERE tenant_id = ?` exposes confidential payroll or employee records).
2. **Autonomous White-Label Corporate Branding**:
   - **Visual Identity**: Custom Logo, Favicon, Brand Color Theme (`--brand-primary`, `--brand-secondary`, `--brand-accent`), and PWA Web Manifest (`manifest.webmanifest`).
   - **Legal & Statutory Identity**: Company Legal Name, CIN, GSTIN, PAN, TAN, EPFO Code, ESIC Code, and Registered Office Address.
   - **Document Artifacts**: Payslips, Offer Letters, Appointment Letters, Experience Certificates, and Form 16 automatically generated with client letterheads, authorized signatures, and official corporate stamps.
   - **Communications**: WhatsApp alerts (via shared WAHA or tenant credentials) and Email notifications dispatched with tenant branding, custom headers, and signatures.
3. **Dual Routing & Universal Domain Architecture**:
   - **Mode A (Path Slugs - `/t/{slug}/`)**: Instant provisioning with zero DNS delay or third-party token setup.
   - **Mode B (Subdomains & Custom Domains - `{slug}.hrms.domain.com` / `hrms.client.com`)**: Automated TLS issuance via Caddy 2 On-Demand TLS with instant backend verification.
4. **Resilient Control Plane & Resource Governance**:
   - Centralized `data/master.db` managing tenant lifecycle, subscription tiers, plan quotas, and a unified notification queue.
   - Thread-safe **LRU Tenant Connection Pool (`TenantStoragePool`)** preventing memory leaks and file descriptor exhaustion.
   - Tenant-bound cryptographic session cookies preventing cross-tenant account hijacking.
5. **Multi-Tenant Hybrid Cloud Sync (Supabase PostgreSQL Integration)**:
   - Seamless extension of the existing SQLite-to-Supabase background sync engine (`SupabaseSyncWorker`) using tenant-partitioned cloud tables with Row-Level Security (RLS).
6. **Zero Infrastructure Cost Inflation**:
   - Architected specifically for Oracle Cloud Always Free Tier (4 OCPU / 24 GB RAM Ampere A1), effortlessly hosting 1,000+ organizations and 50,000+ employees with zero monthly cloud bills.

---

## 2. Codebase Audit & System Readiness Assessment

An in-depth audit of the current Fakhri HRMS repository reveals a rich, highly modular production foundation.

### Current Architecture Inventory
| Component | Existing Implementation | Multi-Tenant Transformation Required |
| :--- | :--- | :--- |
| **Database Engine** (`app/db.py`) | Single SQLite database at `settings.db_path` (`/app/data/hrms.db`), WAL mode, MMAP 256MB, thread-local `query_only=ON` parallel read connections, `mobile_devices` & `payslip_templates` tables. | Decouple global `Storage` singleton. Introduce dynamic `TenantStoragePool` with LRU caching (preserving per-thread read connections). Create `master.db` for SaaS metadata. |
| **Dependency Injection** (`app/deps.py`) | `get_storage(request: Request)` returns `request.app.state.storage`. | Update `get_storage` to resolve tenant from `request.state.tenant_slug` via connection pool. 95% of business routes remain untouched! |
| **Biometric Face Service** (`app/face.py`) | Single collection `settings.face_collection = "employees"` against local FaceAPI (`:8000`). | Parameterize all methods with `collection_name: str`. Auto-provision tenant collection `faces_tenant_{slug}` during onboarding. |
| **Background Notifications & FCM** (`app/notify.py`, `app/fcm.py`, `app/push.py`) | Single `NotificationWorker` thread dispatching Email, WAHA WhatsApp, Web Push (VAPID), and FCM HTTP v1 lock-screen voice alerts (`mobile_devices`), plus `inbox_cleared` & Noticeboard push broadcasts. | Centralize outbound queue in `master.db.platform_notification_queue`. Single master worker thread dispatches for all tenants with custom branding & tenant-scoped device tokens. |
| **Mobile Wrapper & Native Bridge** (`mobile/`, `app/static/js/native-bridge.js`, `HrmsMessagingService.java`) | Capacitor 6 Android app (`com.fakhriitservices.hrms`) with lock-screen Android `TextToSpeech` voice, PDF/export system handler, smart Android-browser-only `/download/android-app` CTA, and GitHub Actions APK CI. | Parameterize `server.url` / deep-link routing per tenant (or tenant selector on first launch) while sharing one FCM sender or per-tenant white-label builds. |
| **Payslip Templates & Verification** (`app/routes/payslips.py`, `app/services/payslip_templates.py`, `app/pdf.py`) | Multi-template branding (logo with aspect-ratio preservation, brand color, subtitle, footer, 12 visibility toggles), configurable `{SEQ}/{FY}/{EMP}` numbering, and public `/verify-payslip`. | Already multi-template ready! Seed each new tenant's `payslip_templates` with their corporate logo and brand color automatically during onboarding. |
| **Hybrid Cloud Sync** (`app/services/sync_supabase.py`) | `SupabaseSyncWorker` thread syncs local SQLite tables to Supabase Postgres with per-row `SAVEPOINT` resilience. | Add `tenant_slug` column to Supabase tables. Apply Row-Level Security (RLS) so tenants can safely view their replica. |
| **Payroll & Salary Structure** (`app/services/payroll.py`, `app/services/exits.py`) | Month-wise salary structure applicability, PF/ESIC, professional tax, loan deductions, atomic `set_run_status`/`set_slip_status`, and retention F&F settlement. | Pre-fill employer statutory IDs (PF code, ESIC code, TAN, PAN) from tenant legal profile. |
| **Recognition & Scorecards** (`app/services/recognition.py`) | 100-pt performance scoring (Attendance, Punctuality, Hours, Leaves, Kiosk). In-memory cache. | Scope recognition cache by tenant slug (`{tenant_slug}:{period}`). |
| **Letters & Candidate Flow** (`app/routes/letters.py`, `app/pdf.py`) | PDF generation with ReportLab/FPDF2 for Offer/Appointment letters, candidate onboarding. | Bind tenant company logo, header, digital signature, and seal to PDF canvas. |
| **Gate Kiosk Scanner & Celebrations** (`app/routes/kiosk.py`, `app/static/js/kiosk.js`, `app/services/celebrations.py`) | Split-screen confirmation UI (centered photo + white details panel), Canvas fireworks + wishing banner + zero-latency `speechSynthesis` voice on birthdays/anniversaries, anti-spoofing, and offline queue. | Route kiosks to `/t/{slug}/kiosk` or `{slug}.domain.com/kiosk`. Display tenant logo and company welcome marquee. |
| **Authentication, Privacy & Quick UX** (`app/auth.py`, `app/routes/meta.py`, `app/templates/me.html`) | Scrypt password hashing, session tokens, CSRF protection, WebAuthn passkeys, `GZipMiddleware`, `Cmd+K` `/api/quick-search`, `/attendance/register` pagination, `/leave/bulk`, and Employee salary-masking eye toggle. | Bind session cookies to `tenant_slug`. Scope WebAuthn `rp_id` and `/api/quick-search` dynamically to the active tenant DB. |
| **File Storage** (`app/uploads.py`) | Stored in flat directories under `data/uploads/`. | Partition storage into `data/tenants/{slug}/uploads/{branding,avatars,punches,letters}/`. |

---

## 3. Multi-Tenancy Architecture: Database-Per-Tenant Model

For SQLite on Linux/FastAPI, the **Database-per-Tenant** architecture provides unprecedented speed, simplicity, and compliance:

```
fakhri-hrms/
├── data/
│   ├── master.db                    # SaaS Control Plane (Tenants, Plans, Subscriptions, Global Queue)
│   └── tenants/                     # Isolated Tenant Storage Root
│       ├── fakhri/                  # Tenant 1: Primary Organization (Migrated)
│       │   ├── hrms.db              # Isolated SQLite database (WAL mode, MMAP 256MB)
│       │   └── uploads/
│       │       ├── branding/        # logo.png, favicon.ico, signature.png, stamp.png
│       │       ├── avatars/         # Employee profile pictures
│       │       ├── punches/         # Biometric check-in audit photos
│       │       └── letters/         # Generated PDF letter artifacts
│       ├── acme_technologies/       # Tenant 2: Acme Technologies
│       │   ├── hrms.db
│       │   └── uploads/
│       └── ...                      # Tenant N
```

### Why Database-per-Tenant Outperforms Shared Database
1. **Mathematical Isolation**: Accidental data leaks are impossible because Tenant A's connection literally cannot access Tenant B's `.db` file.
2. **Zero Lock Contention**: In SQLite, writes take an exclusive lock on the file. With database-per-tenant, 100 organizations can write punch records at the exact same millisecond without waiting for each other.
3. **Instant Tenant Portability**: Want to export data for a client? Simply copy `hrms.db`. Want to delete a cancelled client? Run `rm -rf data/tenants/{slug}`.
4. **Independent Backup & Recovery**: If one client accidentally deletes an employee, restore only their database without rolling back the other 99 clients.

---

## 4. Master Platform Database Schema (`data/master.db`)

Managed exclusively by the Platform Owner and system middleware:

```sql
-- 1. Tenants Registry
CREATE TABLE IF NOT EXISTS tenants (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    slug                 TEXT NOT NULL UNIQUE,          -- Subdomain/Slug e.g. "acme"
    custom_domain        TEXT UNIQUE,                   -- e.g. "hrms.acmecorp.com"
    company_name         TEXT NOT NULL,
    admin_name           TEXT NOT NULL,
    admin_email          TEXT NOT NULL UNIQUE,
    admin_phone          TEXT,
    status               TEXT NOT NULL DEFAULT 'active', -- 'trial', 'active', 'suspended', 'expired'
    is_primary           INTEGER NOT NULL DEFAULT 0,    -- 1 = Fakhri IT Services (protected: cannot delete/suspend/expire)
    face_collection      TEXT NOT NULL DEFAULT '',      -- e.g. 'employees' for primary, 'faces_tenant_{slug}' for new
    plan_id              INTEGER NOT NULL REFERENCES plans(id),
    module_overrides_json TEXT NOT NULL DEFAULT '{}',    -- Per-tenant add-ons e.g. {"enable":["ai_cloud"],"disable":[]}
    trial_ends_at        TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tenants_slug ON tenants(slug);
CREATE INDEX IF NOT EXISTS idx_tenants_domain ON tenants(custom_domain);
CREATE INDEX IF NOT EXISTS idx_tenants_status ON tenants(status);

-- 2. Tenant Visual Identity & Theme
CREATE TABLE IF NOT EXISTS tenant_branding (
    tenant_id            INTEGER PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    portal_title         TEXT NOT NULL,                 -- e.g. "Acme Corp HR Portal"
    logo_filename        TEXT,                          -- Relative to tenant uploads/branding/
    favicon_filename     TEXT,
    primary_color        TEXT NOT NULL DEFAULT '#2563eb', -- Main buttons, active nav, accents
    secondary_color      TEXT NOT NULL DEFAULT '#1e40af', -- Hover states
    accent_color         TEXT NOT NULL DEFAULT '#3b82f6',
    sidebar_theme        TEXT NOT NULL DEFAULT 'light',   -- 'light', 'dark', 'brand'
    font_family          TEXT NOT NULL DEFAULT 'Inter'
);

-- 3. Tenant Corporate & Statutory Profile (Legal Letterheads & Payslips)
CREATE TABLE IF NOT EXISTS tenant_corporate_profile (
    tenant_id            INTEGER PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    legal_entity_name    TEXT NOT NULL,                 -- e.g. "Acme Technologies Private Limited"
    cin_number           TEXT,
    gstin                TEXT,
    pan                  TEXT,
    tan                  TEXT,
    epfo_code            TEXT,
    esic_code            TEXT,
    registered_address   TEXT,
    city                 TEXT,
    state                TEXT,
    pincode              TEXT,
    signatory_name       TEXT,                          -- Authorized signatory for letters/payslips
    signatory_title      TEXT,                          -- e.g. "Director / Head of HR"
    signature_image      TEXT,                          -- Digital signature transparent PNG
    company_seal_image   TEXT                           -- Official company stamp transparent PNG
);

-- 4. Subscription Plans & 8-Module Feature Tiers
CREATE TABLE IF NOT EXISTS plans (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    code                 TEXT NOT NULL UNIQUE,          -- 'starter', 'growth', 'enterprise'
    name                 TEXT NOT NULL,
    monthly_price_inr    INTEGER NOT NULL DEFAULT 0,    -- Base platform fee
    per_employee_inr     INTEGER NOT NULL DEFAULT 0,    -- Per-active-employee monthly fee
    yearly_price_inr     INTEGER NOT NULL DEFAULT 0,
    max_employees        INTEGER NOT NULL DEFAULT 25,
    max_kiosks           INTEGER NOT NULL DEFAULT 1,
    max_storage_mb       INTEGER NOT NULL DEFAULT 2048, -- 2 GB
    modules_json         TEXT NOT NULL DEFAULT '["core","attendance"]', -- Enabled module keys
    feature_custom_domain INTEGER NOT NULL DEFAULT 0,
    feature_api_access   INTEGER NOT NULL DEFAULT 0
);

-- 5. Subscriptions & Payments Ledger
CREATE TABLE IF NOT EXISTS tenant_subscriptions (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id            INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    plan_id              INTEGER NOT NULL REFERENCES plans(id),
    billing_cycle        TEXT NOT NULL DEFAULT 'monthly', -- 'monthly', 'yearly'
    amount_paid          INTEGER NOT NULL DEFAULT 0,
    starts_at            TEXT NOT NULL,
    expires_at           TEXT NOT NULL,
    auto_renew           INTEGER NOT NULL DEFAULT 1,
    payment_method       TEXT,                          -- 'razorpay', 'upi', 'manual_invoice'
    transaction_id       TEXT,
    invoice_number       TEXT UNIQUE,
    created_at           TEXT NOT NULL
);

-- 6. Centralized Notification Queue
CREATE TABLE IF NOT EXISTS platform_notification_queue (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id            INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    tenant_slug          TEXT NOT NULL,
    channel              TEXT NOT NULL,                 -- 'whatsapp', 'email', 'sms', 'push'
    recipient            TEXT NOT NULL,                 -- Mobile number or Email
    subject              TEXT,
    payload_json         TEXT NOT NULL,                 -- Structured parameters
    status               TEXT NOT NULL DEFAULT 'pending', -- 'pending', 'sent', 'failed'
    attempts             INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT,
    created_at           TEXT NOT NULL,
    sent_at              TEXT
);
CREATE INDEX IF NOT EXISTS idx_notify_queue_pending ON platform_notification_queue(status, id);

-- 7. Platform Owner Super Admins
CREATE TABLE IF NOT EXISTS platform_admins (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    email                TEXT NOT NULL UNIQUE,
    password_hash        TEXT NOT NULL,
    salt                 TEXT NOT NULL,
    name                 TEXT NOT NULL,
    created_at           TEXT NOT NULL
);
```

---

## 5. Core Architectural Components & Enhancements

### 5.1. Thread-Safe LRU Tenant Connection Pool (`app/tenant_pool.py`)
To prevent opening hundreds of file descriptors while supporting high-concurrency requests:
* **Capacity**: Maintains up to 32 (or 64) concurrently open tenant `Storage` instances.
* **LRU Eviction**: Inactive tenants are automatically evicted after 20 minutes of inactivity; their SQLite connections are checkpointed (`PRAGMA wal_checkpoint(PASSIVE)`) and closed cleanly.
* **Per-Tenant Locks**: Each tenant instance has its own `threading.RLock()`. Tenant operations execute in parallel across CPU cores.

```python
class TenantStoragePool:
    def __init__(self, settings: Settings, max_open: int = 32):
        self.settings = settings
        self.max_open = max_open
        self._pool: OrderedDict[str, Storage] = OrderedDict()
        self._lock = threading.Lock()

    def get_storage_for_tenant(self, slug: str) -> Storage:
        with self._lock:
            if slug in self._pool:
                self._pool.move_to_end(slug)
                return self._pool[slug]
            
            # Evict LRU connection if full
            if len(self._pool) >= self.max_open:
                old_slug, old_storage = self._pool.popitem(last=False)
                try:
                    old_storage.close()
                except Exception as e:
                    logger.warning("Error closing tenant storage %s: %s", old_slug, e)

            tenant_db_path = self.settings.data_dir / "tenants" / slug / "hrms.db"
            if not tenant_db_path.exists():
                raise TenantNotFoundException(f"Tenant database not found for {slug}")

            tenant_settings = self.settings.clone_for_tenant(slug)
            storage = Storage(tenant_settings)
            self._pool[slug] = storage
            return storage
```

### 5.2. Dual Routing & Tenant Resolution Middleware (`app/middleware/tenant.py`)
Resolves tenant context before request reaches route handlers:
1. **Subdomain Detection**: `acme.hrms.fakhriitservices.com` -> slug is `"acme"`.
2. **Custom Domain Detection**: `hrms.acmecorp.com` -> query `master.db` by `custom_domain`.
3. **Path Slug Detection**: `/t/acme/dashboard` -> slug is `"acme"`.
4. **Super Admin / Platform Owner**: `owner.hrms...` or `/super-admin` -> bypasses tenant resolution.

```python
class TenantResolutionMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # 1. Check path slug: /t/{slug}/...
        path_parts = request.url.path.strip("/").split("/")
        if len(path_parts) >= 2 and path_parts[0] == "t":
            slug = path_parts[1]
            request.state.tenant_slug = slug
            request.state.routing_mode = "path"
        else:
            # 2. Check host header: subdomain or custom domain
            host = request.headers.get("host", "").split(":")[0].lower()
            slug = master_db.lookup_slug_by_host(host)
            request.state.tenant_slug = slug or "default"
            request.state.routing_mode = "domain"

        # Check tenant suspension status
        if request.state.tenant_slug != "default":
            tenant = master_db.get_tenant(request.state.tenant_slug)
            if tenant and tenant["status"] == "suspended":
                return render_tenant_suspended_page(request, tenant)

        response = await call_next(request)
        return response
```

### 5.3. Tenant-Bound Cryptographic Sessions (`app/auth.py`)
Prevents cross-tenant token replay attacks:
* When HR or employee logs in, the session token cryptographically seals `tenant_slug`:
  ```python
  session_payload = {
      "user_id": user["id"],
      "role": user["role"],
      "tenant_slug": request.state.tenant_slug,
      "exp": int(time.time()) + 86400 * 14
  }
  ```
* In `current_user` dependency:
  ```python
  if session.tenant_slug != request.state.tenant_slug:
      # Attempted cross-tenant access -> reject and wipe cookie
      return None
  ```
* Cookies are scoped to the path or subdomain:
  ```python
  cookie_path = f"/t/{slug}/" if routing_mode == "path" else "/"
  response.set_cookie(key=f"hrms_session_{slug}", value=token, path=cookie_path, httponly=True, samesite="lax", secure=True)
  ```

### 5.4. Dynamic Multi-Collection Face API (`app/face.py`)
Face vectors are partitioned completely at the vector search layer:
* Face collections are named `faces_tenant_{slug}`.
* Cross-tenant face matches are mathematically impossible.
* When a tenant is deleted, their collection is purged via `DELETE /collections/faces_tenant_{slug}`.

```python
def enroll_employee_face(self, employee_id: int, image_bytes: bytes, tenant_slug: str) -> dict:
    collection = f"faces_tenant_{tenant_slug}"
    return self._call_faceapi("/enroll", collection=collection, employee_id=employee_id, image=image_bytes)
```

### 5.5. Centralized Asynchronous Notification Worker (`app/notify_master.py`)
Solves the background thread explosion problem:
* Instead of running 100 threads for 100 tenants, a **single master worker thread** monitors `master.db.platform_notification_queue`.
* When an item is dequeued:
  1. Worker fetches tenant's branding (`company_name`, `signature`) from `master.db`.
  2. Formats WhatsApp message or Email with tenant branding.
  3. Dispatches via shared WAHA instance or tenant-configured credentials.
  4. Marks status `sent` or increments `attempts`.
* Zero CPU overhead, zero thread bloat, 100% reliable.

### 5.6. Hybrid Cloud Sync with Supabase (Multi-Tenant Extension)
The existing `SupabaseSyncWorker` (`app/services/sync_supabase.py`) is enhanced for SaaS:
1. **Tenant Column Tagging**: Every synced Postgres table includes `tenant_slug TEXT NOT NULL`.
2. **PostgreSQL Row-Level Security (RLS)**:
   ```sql
   ALTER TABLE employees ENABLE ROW LEVEL SECURITY;
   CREATE POLICY tenant_isolation_policy ON employees
       USING (tenant_slug = current_setting('app.current_tenant', true));
   ```
3. **Master Sync Dashboard**: Platform Owner can query aggregated analytics across all tenants in real time from Supabase Studio.

### 5.7. Automated Cross-Tenant Schema Migration Engine
As the application evolves, schema updates must apply seamlessly to all tenant databases:
* A CLI migration tool iterates over all active tenant `.db` files:
  ```bash
  python cli.py migrate-all-tenants
  ```
* Each tenant database runs `storage._migrate()` inside a transaction with pre-migration backup snapshots.

---

## 6. White-Label Branding & Document Engine

Each tenant experiences an impeccably branded portal with zero reference to other organizations:

```
                  ┌──────────────────────────────────────────────┐
                  │           TENANT WHITE-LABEL STACK           │
                  └──────────────────────────────────────────────┘
                                         │
        ┌────────────────────────────────┼────────────────────────────────┐
        ▼                                ▼                                ▼
[ Visual Identity ]            [ Statutory & Legal ]           [ Communications ]
• Custom Logo & Favicon        • Legal Entity Name & CIN       • Tenant-signed WhatsApp
• Primary & Secondary Colors   • GSTIN, PAN, TAN               • Custom Email Header/Sender
• Dynamic CSS Variables        • EPFO & ESIC Codes             • Branded Alerts
• Custom PWA App Manifest      • Digital Signature & Stamp     • Kiosk Screen Branding
```

### 6.1. Dynamic CSS Variables & Theming (`base.html`, `kiosk.html`)
In `app/templates/base.html`:
```html
<style>
  :root {
    --brand-primary: {{ branding.primary_color or '#b91c1c' }};
    --brand-primary-hover: {{ branding.secondary_color or '#991b1b' }};
    --brand-accent: {{ branding.accent_color or '#ef4444' }};
  }
</style>
```
* **Sidebar & App Header**: Displays tenant logo and name.
* **Kiosk Terminal**: Gate display welcomes employees with `"Welcome to {company_name}"` and client branding.
* **PWA Web Manifest**: `/t/{slug}/manifest.webmanifest` delivers custom icons and tenant app title for homescreen installation.

### 6.2. Document Artifacts Engine (PDF)
* **Payslips (`app/services/payroll.py`, `app/pdf.py`)**:
  - Employer details: Legal entity name, registered office address, CIN, GSTIN.
  - Statutory: EPFO code, ESIC code, TAN, PAN.
  - Sign-off: Transparent digital signature image + authorized signatory designation + transparent company stamp.
* **Offer & Appointment Letters (`app/routes/letters.py`)**:
  - Candidate and employee letters generated on tenant's official letterhead with company seal.
* **Form 16 & Tax Documents (`app/routes/tax.py`)**:
  - Pre-fills employer tax credentials directly from `tenant_corporate_profile`.

---

## 6.5. 8-Module Entitlement & Pricing Engine (`app/entitlements.py`)

To support clean tier-based and add-on pricing without duplicating route logic, every feature in the application is grouped into **8 modular entitlements**:

| Module Key | Display Name | Covered Routes / Services | Default Tier |
| :--- | :--- | :--- | :--- |
| `core` | **Core HR & Employee Portal** | `/employees`, `/me`, `/profile-requests`, `/celebrations`, `/announcements`, `Cmd+K`, Passkeys | All Plans (Mandatory) |
| `attendance` | **Attendance, Shifts & Leave** | `/attendance`, `/attendance/register`, `/attendance/regularizations`, `/attendance/lop`, `/leave`, `/settings` (Shifts/Holidays) | Starter+ |
| `biometric_kiosk` | **Face Kiosk & Field GPS** | `/kiosk`, `/api/kiosk/*`, `/api/auth/face-*`, `/me/field`, `/locations`, Fireworks & Kiosk Voice | Growth / Add-on |
| `payroll` | **Payroll, Payslip Studio & Tax** | `/payroll`, `/payslips`, `/verify-payslip`, `/payroll/retention`, `/deductions`, `/tax`, `/exits` | Growth / Core Paid |
| `loans_expenses` | **Loans, Advances & Expenses** | `/loans`, `/me/loans`, `/expenses`, `/me/expenses` | Pro / Add-on |
| `performance_docs` | **Performance, Letters & Assets** | `/appraisals`, `/letters`, `/documents`, `/assets`, Recognition Scorecards | Pro / Add-on |
| `omnichannel_apk` | **WhatsApp, Mobile APK & Voice** | WAHA WhatsApp driver, `/api/mobile/*`, `app/fcm.py` Lock-Screen Voice, `/download/android-app` | Premium Add-on |
| `ai_cloud` | **AI HR, Audit & Cloud Sync** | `/api/ai-hr/query`, `/audit`, `SupabaseSyncWorker` | Enterprise |

### Enforcement & Backward Compatibility
1. **Single-Tenant Safety (`HRMS_SAAS_MODE=false`):** When running in single-tenant mode (current production), `has_module(request, key)` unconditionally returns `True` — **zero risk of breaking any existing route or test**.
2. **Route-Level Guard:** Every module router attaches `Depends(require_module("<key>"))` so disabled modules return a clean `"Upgrade Plan"` HTML/JSON `403` even if accessed directly via URL (never relying only on hiding sidebar links).
3. **UI Navigation:** `base.html` receives `enabled_modules` in template context and hides locked sidebar/quick-action links cleanly (or shows a subtle `PRO` lock badge).
4. **Effective Entitlement Resolution:** `effective_modules = (set(plan.modules) | set(tenant_overrides.enable)) - set(tenant_overrides.disable)`.

---

## 6.6. Company Admin Panel, 16 Staff Permissions (RBAC) & Smart SaaS Rules

For larger organizations with multiple HR/department sub-teams (e.g., separate Payroll Officer, Attendance Manager, Leave Approver), each tenant has a **Company Admin** (`admin` role) who configures per-staff permissions, department scope, and optional login OTP security.

### Tenant `users` Schema Extension (`hrms.db`)
```sql
-- Added cleanly via _migrate() without breaking existing single-tenant users:
ALTER TABLE users ADD COLUMN permissions_json TEXT NOT NULL DEFAULT '["*"]';
ALTER TABLE users ADD COLUMN dept_scope_json  TEXT NOT NULL DEFAULT '[]';      -- [] = All departments
ALTER TABLE users ADD COLUMN login_otp_mode   TEXT NOT NULL DEFAULT 'off';     -- 'off' | 'self' | 'approver'
ALTER TABLE users ADD COLUMN login_otp_approver_id INTEGER REFERENCES users(id);
```

### The 16 Granular Staff Permissions (5 Groups)
| Group | Permission Key | What It Grants | Parent Module |
| :--- | :--- | :--- | :--- |
| **People** | `people.view` | View Employees directory, Org Chart & Celebrations | `core` |
| **People** | `people.manage` | Add/Edit employees, Bulk CSV import, Face enrolment, Profile requests | `core` |
| **People** | `people.exits` | Manage Resignations, Exits & F&F Settlement | `payroll` |
| **Attendance** | `attendance.view` | View Daily Board, Monthly Register & LOP Ledger | `attendance` |
| **Attendance** | `attendance.edit` | Mark/Edit attendance & Approve/Reject Regularizations | `attendance` |
| **Attendance** | `leave.manage` | Approve/Reject/Bulk-decide Leave & Manage Holidays | `attendance` |
| **Attendance** | `kiosk.operate` | Access Gate Kiosk Scanner (`/kiosk`) & Field Locations | `biometric_kiosk` |
| **Payroll** | `salary.view_edit` | View & Revise employee salary structures | `payroll` |
| **Payroll** | `payroll.manage` | Run, Finalise, Hold/Release Payroll, Deductions & Retention Funds | `payroll` |
| **Payroll** | `payslips.manage` | All Payslips Hub, Per-Template Designer & Numbering | `payroll` |
| **Payroll** | `finance.manage` | Manage Loans/Advances, Expense Claims & Income Tax/TDS | `loans_expenses` / `payroll` |
| **Records** | `records.manage` | Documents/KYC Vault, HR Letters & Assets | `performance_docs` |
| **Records** | `performance.manage` | Appraisals & Recognition Scorecards | `performance_docs` |
| **System** | `communicate.manage` | Noticeboard Announcements & Notification Log | `core` |
| **System** | `settings.manage` | Company Settings, Shifts, WhatsApp Link & Staff Permissions | `core` |
| **System** | `audit.view` | View System Audit Log (`/audit`) | `ai_cloud` / `core` |

### Smart SaaS Rules (Zero-Leak & Zero-Lockout Guarantees)
1. **Plan-Filtered Permission Picker:** In the Company Admin's Staff Setup UI, only permissions whose `Parent Module` is active in the tenant's `effective_modules` are shown. (If a tenant's plan excludes `payroll`, the Company Admin never sees payroll checkboxes.)
2. **Intersection Enforcement (`Effective Access = Plan Modules ∩ User Permissions`):** Both `require_module(...)` and `require_permission(...)` run on every protected route; downgrading a tenant's plan immediately revokes access even if a user previously held that permission.
3. **Department Data Scoping:** When `dept_scope_json` is non-empty, list queries (`/employees`, `/attendance`, `/leave`, `/payroll`) automatically filter to the assigned department(s).
4. **Last-Admin Lockout Guard:** The system blocks deleting, deactivating, or removing `settings.manage` from the last active `admin` user of a tenant.
5. **Single-Tenant Backward Compatibility:** Legacy `hr` logins with `permissions_json = '["*"]'` (and `HRMS_SAAS_MODE=false`) retain full access with zero breaking changes.
6. **Approver OTP Fail-Safe:** When `login_otp_mode = 'approver'`, if the designated approver user is inactive or deleted, the OTP automatically routes to an active tenant `admin` so staff are never locked out.
7. **Ask HR AI (`/api/ai-hr/query`) Intent & RBAC Guard:**
   - Gated by the `ai_cloud` module (the floating `Ask HR` FAB in `base.html` is hidden when `ai_cloud` is disabled in the tenant's plan).
   - Reads strictly from tenant-scoped `Depends(get_storage)` — zero cross-tenant leakage.
   - Enforces **per-intent RBAC** so HR staff cannot bypass permissions via AI chat (e.g., Salary/Payroll queries require `salary.view_edit`/`payroll.manage`; Attendance queries require `attendance.view`; Leave queries require `leave.manage`), and applies `dept_scope_json` + strict `employee_id` isolation for employee logins.
8. **Server-Level Secret Locking (Tenant `/settings` Guard):**
   - Infrastructure and platform-wide secrets (`HRMS_SECRET_KEY`, `HRMS_FIREBASE_CREDENTIALS`, `HRMS_FACEAPI_KEY`, `supabase_db_url`) stay strictly **Platform-Owner-only** (`master.db` / server `.env`).
   - When `HRMS_SAAS_MODE=true`, tenant `/settings` must hide and server-side reject any attempt to view or overwrite these server-level keys, while keeping all company-level settings (`org_name`, shifts, holidays, leave policies, `payslip_templates`, `letter_templates`, branding logos/signatures) 100% tenant-editable inside that tenant's isolated SQLite DB and `uploads/<tenant_slug>/` folder.
9. **Multi-Tenant WhatsApp Isolation, Platform Meta API & `50+` Employee Gating:**
   - **Independent Per-Tenant WhatsApp Login & Flow (WAHA Plus):** Free `waha` Core supports only a single `default` session. When a tenant uses independent QR-based WhatsApp login, **WAHA Plus** runs an isolated session keyed by `session = tenant_slug` while keeping all notification toggles (`notify_whatsapp_*`, `hr_whatsapp_phone`) inside that tenant's own SQLite DB — so Company A's WhatsApp session and flow stay 100% separate from Company B.
   - **Platform-Only Meta Cloud API (Future-Ready):** Official **Meta WhatsApp Cloud API** credentials (`meta_phone_number_id`, `meta_access_token`, `meta_waba_id`, approved template mappings) are configured **exclusively inside the Platform Portal (`platform.hrms.fakhriitservices.com`)** and are never exposed in tenant `/settings`.
   - **`50+` Employee Gating & All-Role Routing:** WhatsApp API access is gated for tenants with **`50+` employees** (or `50+` / `omnichannel_apk`-eligible plans). For eligible `50+` employee tenants, notifications dispatched via the Platform-integrated Meta Cloud API cover **every role in that tenant — Employees, HR, and other Staff** (attendance, leave, payslips, reminders, announcements, `hr_whatsapp_phone`, and staff login OTPs) with tenant `org_name` branding, while `<50` employee tenants default to Push (FCM/Web Push) and Email.

---

## 7. Platform Owner Control Center (Super Admin Portal)

Accessible at `owner.hrms.fakhriitservices.com` or `/super-admin`.

```
┌──────────────────────────────────────────────────────────────────────────────────┐
│ FAKHRI HRMS — PLATFORM OWNER CONTROL CENTER                                      │
├──────────────────────────────────────────────────────────────────────────────────┤
│ Organizations: 42 Active  │ Total Staff: 1,840  │ Kiosks: 58  │ MRR: ₹1,42,000   │
├──────────────────────────────────────────────────────────────────────────────────┤
│ [+ Provision New Organization]   [Export Global Snapshot]   [Plan Settings]      │
├──────────────────────────────────────────────────────────────────────────────────┤
│ TENANTS DIRECTORY                                                                │
│ ──────────────────────────────────────────────────────────────────────────────── │
│ Organization    │ Plan      │ Staff / Quota │ Status │ Monthly Fee │ Actions     │
│ Acme Corp       │ Growth    │ 64 / 100      │ Active │ ₹4,999      │ Manage ⚙️   │
│ Tata Logistics  │ Enterprise│ 240 / 500     │ Active │ ₹14,999     │ Manage ⚙️   │
│ Fakhri IT (Orig)│ Enterprise│ 38 / 100      │ Active │ Internal    │ Manage ⚙️   │
│ Apex Retail     │ Starter   │ 24 / 25       │ Trial  │ ₹0 (3d left)│ Extend ⏱️   │
└──────────────────────────────────────────────────────────────────────────────────┘
```

### Super Admin Capabilities
1. **Automated 1-Click Tenant Provisioner (<800ms)**:
   - Form Inputs: Company Name, Slug, Plan Tier, Admin Email, Admin Phone, Initial Password.
   - Automation Routine:
     1. Creates folder: `data/tenants/{slug}/uploads/{branding,avatars,punches,letters}`.
     2. Instantiates `hrms.db` and applies full schema, seed leave types, shifts, and holidays.
     3. Creates HR Admin account with scrypt credentials.
     4. Provisions Face API collection `faces_tenant_{slug}`.
     5. Seeds default branding colors and company details.
     6. Sends automated Welcome WhatsApp/Email with credentials.
2. **Quota Enforcement Middleware**:
   - Blocks adding staff beyond plan limit (`storage.count_active_employees() >= plan.max_employees`).
   - Blocks registering unauthorized gate kiosk terminals beyond `plan.max_kiosks`.
3. **Tenant Lifecycle & Commercial Controls**:
   - **Instant Suspend / Reactivate**: Toggles access; suspended tenants see a polite "Subscription Suspended" page.
   - **1-Click Backup & Database Export**: Download raw `.db` snapshot for offboarding or compliance audit.

---

## 8. Zero-Downtime Migration for Existing Live Installation

To transition the existing production installation ("Fakhri IT Services") without losing a single punch or record:

1. **Phase 1: Automated Storage Re-homing & Bootstrap (`python -m app.platform.bootstrap`):**
   - Initializes `data/master.db` with schema, default plans, and Super Admin (`kuldeepmaurya4296@gmail.com`).
   - Copies & verifies `data/hrms.db` → `data/tenants/fakhri/hrms.db` and `data/uploads/` → `data/tenants/fakhri/uploads/` (keeping pre-migration `.bak` intact).
   - Inserts `fakhri` as the protected primary enterprise tenant (`is_primary = 1`) in `master.db`.
   - Preserves `face_collection = 'employees'` unchanged so zero employees need biometric re-enrollment.
2. **Phase 2: Subdomain Routing & Universal Root Fallback:**
   - In `TenantResolutionMiddleware`, requests to `<slug>.hrms.fakhriitservices.com` (or `custom_domain`) resolve the matching tenant; requests hitting root domain (`hrms.fakhriitservices.com`) automatically default to primary tenant `fakhri`.
   - **Zero broken bookmarks, zero disrupted kiosk tablets!**

### 8.1. Production Safety & Implementation Security Guardrails
To ensure the running single-tenant production app (`hrms.fakhriitservices.com`) experiences **zero downtime and zero regressions** while implementing this plan:
1. **Feature-Flagged Rollout (`HRMS_SAAS_MODE=false` default):** All multi-tenant resolution, pool routing, and entitlement checks sit behind `settings.saas_mode`. Every existing pytest suite must continue passing with `saas_mode=False` after each PR.
2. **Tenant-Bound Session & CSRF Tokens:** Session cookies and CSRF tokens must embed `tenant_slug` (`verify_session()` rejects tokens whose `tenant_slug != request.state.tenant_slug`), preventing cross-tenant cookie replay.
3. **Upload Path Sandboxing:** `app/uploads.py` must resolve `data/tenants/{slug}/uploads/...` and verify `.resolve().is_relative_to(tenant_upload_root)` to block path traversal.
4. **Safe Connection Pool Eviction:** `TenantStoragePool` must never close a `Storage` instance while an active request or `storage.transaction()` holds a reference (reference-counted under `threading.RLock`).
5. **Copy-Verify-Cutover Migration:** `cli.py migrate-to-multitenant` must **copy** (never move/delete) `hrms.db` and `uploads/`, run `PRAGMA integrity_check` + row-count verification, and keep the pre-migration snapshot for instant 1-command rollback.
6. **Pre-SaaS Codebase Hardening (Audit Fixes):**
   - **Payslip Branding Path Isolation:** `app/routes/payslips.py` and `app/services/payslip_templates.py` must resolve `tenant.uploads_dir / "branding"` instead of global `settings.data_dir / "uploads" / "branding"`.
   - **Multi-Tenant Background Workers:** `NotificationWorker`, `SupabaseSyncWorker`, and `alerts.py` daily jobs must iterate across all active tenants in `master.db` with per-tenant `Storage` and rate limits.
   - **Kiosk Spoof Key Scoping:** `app/routes/kiosk.py` `kiosk_spoofs` map must be keyed by `(tenant_slug, device)` so a lockout in one company never affects another.
   - **Tenant-Aware `get_settings(request)` & Guards:** Replace direct `request.app.state.settings` reads in `auth.py`, `passkeys.py` (`rp_id`/`rp_name` for custom domains), `engagement.py`, and disable `initial_credentials.txt` banner checks (`auth_routes.py`, `admin.py`) when `HRMS_SAAS_MODE=true`.
   - **WhatsApp `50+` Sticky Unlock & APK Workspace Picker:** Once a tenant reaches `50+` active employees (or enables a `50+` plan), `whatsapp_meta_unlocked` stays sticky (no flapping at 49/50); `mobile/` APK includes a first-launch workspace selector (`fakhri` preset by default) + Platform Portal provides 1-click full `.db` + `uploads/` ZIP offboarding export.

### 8.2. Protected Primary Tenant (`fakhri`) & Full Platform Access
1. **Default / Primary Tenant Guarantees (`is_primary = 1` — Fakhri IT Services):**
   - **Zero Data Loss Migration:** `cli.py migrate-to-multitenant` uses `sqlite3.Connection.backup()` (safe even while WAL has active writes) to copy `data/hrms.db` → `data/tenants/fakhri/hrms.db`, copies `data/uploads/` → `data/tenants/fakhri/uploads/`, and verifies exact table row counts (`employees`, `attendance`, `payslips`, `leave_requests`, `mobile_devices`) before activating SaaS mode.
   - **Permanent 100% Permissions & Modules:** Seeded on an internal **Enterprise Unlimited** plan (`modules_json = all 8 modules`, `expires_at = NULL`, billing-exempt). Existing `hr` users keep `permissions_json = '["*"]'` and gain `admin` privileges.
   - **Immutable Delete / Deactivate Lock:** Platform Owner API & UI **hard-block (`403`)** any attempt to suspend, deactivate, expire, downgrade modules, or delete a tenant with `is_primary = 1`.
   - **Zero Face Re-Enrolment:** `fakhri.face_collection` stays `"employees"` so every enrolled employee continues scanning at `/kiosk` immediately without re-enrolment.
   - **Root Domain Continuity:** `https://hrms.fakhriitservices.com` (and the Android APK `com.fakhriitservices.hrms`) resolves directly to `fakhri` with zero URL/bookmark changes.
2. **Complete Tenant Access from Platform Portal (`platform.hrms.fakhriitservices.com`):**
   - **Full Control:** View live staff/kiosk/attendance counts, edit plan & 8-module overrides, download `.db` backup, reset tenant admin password, and inspect health/sync status.
   - **Audited 1-Click Support Login ("Open Tenant Portal"):** Platform Owner can launch an isolated, time-limited (15 min) impersonation session into any tenant's portal (including `fakhri`) without needing the client's password — every entry is recorded in both `master.db` and the tenant's `audit_log`.

---

## 9. Phased Implementation Roadmap

```
Phase 1: Master Control Plane & Tenant Storage Pool (Foundation)
Phase 2: Tenant Resolution Middleware & Visual Identity Injection
Phase 3: Centralized Notification Queue & Multi-Tenant Face API
Phase 4: Document Engine (Payslips, Letters, Form 16) & Quota Enforcement
Phase 5: Platform Owner Control Center, Automated Migrations & TLS
```

| Phase | Core Deliverables | Timeframe |
| :--- | :--- | :--- |
| **Phase 1: Foundation** | • Create `app/master_db.py` & initialize `data/master.db`.<br>• Refactor `app/db.py` to support dynamic paths.<br>• Build `TenantStoragePool` with LRU connection eviction.<br>• Write unit tests for tenant storage isolation. | 2 Days |
| **Phase 2: Routing & UI** | • Implement `TenantResolutionMiddleware` (Path Slugs + Subdomains).<br>• Update `app/deps.py` (`get_storage`, `get_settings_dep`).<br>• Inject dynamic branding colors and logos in `base.html` and `kiosk.html`.<br>• Partition file uploads in `app/uploads.py`. | 2 Days |
| **Phase 3: Queue & Biometrics** | • Implement `platform_notification_queue` in `master.db`.<br>• Build centralized `PlatformNotificationWorker` for branded alerts.<br>• Refactor `app/face.py` to use `faces_tenant_{slug}`.<br>• Update session cookies to bind `tenant_slug`. | 2 Days |
| **Phase 4: Docs & Quotas** | • Bind tenant corporate profile (CIN, GST, Stamp, Sign) to PDF engine.<br>• Implement quota middleware (employee and kiosk limits).<br>• Adapt Supabase sync with `tenant_slug` tagging and RLS policies. | 1.5 Days |
| **Phase 5: Owner Portal & Go-Live** | • Build Super Admin Control Center (`/super-admin`).<br>• Build automated 1-click tenant provisioner.<br>• Create `cli.py migrate-all-tenants` and migration script.<br>• Configure Caddy On-Demand TLS and run regression tests. | 2 Days |

---

## 10. Summary of Architectural Advantages

1. **Extreme Performance**: SQLite WAL mode + MMAP delivers sub-millisecond query execution (<0.2ms) for every tenant without shared database contention.
2. **Absolute Privacy & Mathematical Security**: Physical database separation guarantees complete compliance with GDPR and corporate security audits.
3. **Zero Hosting Cost**: Runs smoothly within Oracle Cloud Always Free Tier (4 OCPU / 24 GB RAM) for up to 1,000+ organizations.
4. **95% Code Reuse**: By using FastAPI's dependency injection (`storage = Depends(get_storage)`), all 28 business services (Payroll, Attendance, Leaves, Recognition, Appraisals) continue to work without rewriting core logic.

---

## 11. Independent SaaS Architecture, Platform Domain, Billing Flow & UI Guide

### 11.1. Independent Folder Structure (`app/platform/` — Zero Codebase Mix-up)
All multi-tenant SaaS management, billing, and super-admin code lives inside a **dedicated, isolated package** (`app/platform/`) and dedicated templates (`app/templates/platform/`), keeping existing HRMS business logic clean:

```text
app/
├── platform/                      # Isolated SaaS Control Plane
│   ├── __init__.py
│   ├── master_db.py               # SQLite wrapper for data/master.db
│   ├── auth.py                    # Isolated platform_admins auth + hrms_platform_session cookie
│   ├── tenant_pool.py             # Reference-counted LRU TenantStoragePool
│   ├── middleware.py              # Host/slug TenantResolutionMiddleware + platform host guard
│   ├── entitlements.py            # 8-module registry + require_module() + require_permission()
│   ├── provisioner.py             # <800ms 1-click tenant DB, uploads, admin & FaceAPI setup
│   ├── billing.py                 # Plans, subscriptions, invoices, expiry & quota checks
│   └── routes.py                  # All Platform Owner Portal routes (platform.hrms.fakhriitservices.com)
└── templates/
    └── platform/                  # Dedicated UI templates (separate from tenant base.html)
        ├── base_platform.html
        ├── login.html
        ├── dashboard.html         # MRR, active/trial tenants, storage & scan telemetry
        ├── tenants.html           # Directory + 1-click Provision modal
        ├── tenant_detail.html     # Module overrides, billing ledger, .db backup, suspend
        ├── plans.html             # 8-module pricing matrix & quotas editor
        └── billing.html           # Invoices, renewals & payment history
```

### 11.2. Exact Codebase Touchpoint Map
Only the infrastructure glue files below need thin hooks (guarded by `HRMS_SAAS_MODE=true`), leaving 95%+ of the existing codebase untouched:

| Existing File | Minimal Change Required | Untouched Modules |
| :--- | :--- | :--- |
| `app/main.py` | Mount `platform.routes` + `TenantResolutionMiddleware` when `saas_mode=True`; start `MasterDB` | All 28 business services (`payroll.py`, `attendance.py`, `leave.py`, `tax.py`, `exits.py`, `loans.py`, `recognition.py`, `celebrations.py`) |
| `app/deps.py` | `get_storage(request)` returns `request.state.storage` (falls back to `app.state.storage` when `saas_mode=False`); inject `enabled_modules` into templates | All business route files (`payroll.py`, `payslips.py`, `attendance.py`, `leave.py`, `employees.py`, `me.py`, `kiosk.py`) except adding `Depends(require_module(...))` |
| `app/auth.py` | Embed `tenant_slug` in session & CSRF tokens; add `permissions_json`, `dept_scope_json`, `login_otp_mode` checks | `mobile/` Capacitor Android app (`server.url` works with subdomains) |
| `app/face.py` | Accept `collection_name` per tenant (`faces_tenant_{slug}`) | `app/pdf.py` layout math (only consumes tenant branding dict) |
| `app/uploads.py` | Resolve upload root from `request.state.uploads_dir` with `is_relative_to()` sandboxing | `tests/` existing suites (continue passing with `HRMS_SAAS_MODE=false`) |
| `app/templates/base.html` | Hide locked sidebar links using `enabled_modules` & user `permissions` | Core CSS design system & responsive components |
| `deploy/Caddyfile` | Add `platform.hrms.fakhriitservices.com` reverse proxy block + wildcard/on-demand TLS for client domains | Existing `hrms.fakhriitservices.com` & `face.fakhriitservices.com` blocks |

---

### 11.3. `platform.hrms.fakhriitservices.com` Hosting & Auth Isolation
1. **Caddy Routing (`deploy/Caddyfile`):**
   ```caddy
   platform.hrms.fakhriitservices.com {
       encode zstd gzip
       reverse_proxy api:8100 {
           header_up X-Real-IP {remote_host}
       }
   }
   ```
2. **Host Guard (`app/platform/middleware.py`):**
   - Requests arriving with `Host == "platform.hrms.fakhriitservices.com"` route **only** to `app/platform/routes.py` (`/login`, `/`, `/tenants`, `/plans`, `/billing`).
   - Tenant hosts (`hrms.fakhriitservices.com`, `*.hrms.fakhriitservices.com`) **never** expose platform routes (returning `404`).
3. **Platform Admin Credentials:**
   - Stored in `data/master.db` (`platform_admins` table), completely separate from any tenant's `users` table.
   - First-run bootstrap reads `HRMS_PLATFORM_ADMIN_EMAIL` and `HRMS_PLATFORM_ADMIN_PASSWORD` from `.env` (or generates a strong random password once to `data/platform_initial_credentials.txt`).
   - Uses a dedicated `HttpOnly`, `Secure`, `SameSite=Lax` cookie named `hrms_platform_session` (cannot be used on tenant portals and vice-versa).

---

### 11.4. Plans, Billing & 2-Level Permission Lifecycle

```mermaid
flowchart TD
  P1["1. Platform Owner creates Plans\n(Starter / Growth / Enterprise + 8 Modules)"] --> P2["2. Provision Tenant\n(Slug, Admin Email, Plan, Trial/Paid)"]
  P2 --> P3["3. Tenant Billing Ledger\n(Invoice #, Monthly/Yearly, UPI/Razorpay/Manual)"]
  P3 -->|"Active / Trial Valid"| P4["4. Level 1 Entitlement\n(Plan Modules ± Tenant Overrides)"]
  P3 -->|"Expired / Suspended"| P5["Graceful 'Subscription Expired' Screen\n(Data preserved, logins paused)"]
  P4 --> P6["5. Company Admin Portal (/settings#team)\nAssigns 16 Staff Permissions (Filtered by Level 1)"]
  P6 --> P7["6. Route + UI Enforcement\n(require_module ∩ require_permission + Dept Scope)"]
```

* **Billing & Quota Rules (`app/platform/billing.py`):**
  * **Auto-Invoice Generation:** Records `invoice_number` (`INV-YYYY-XXXX`), `billing_cycle`, `amount_paid`, `starts_at`, and `expires_at` in `tenant_subscriptions`.
  * **Grace Period:** Configurable 3-day grace window after `expires_at` showing a yellow renewal banner to Company Admins before transitioning tenant `status` to `expired`.
  * **Quota Guards:** `employees.create_employee()` checks `active_count < plan.max_employees`; kiosk device creation checks `kiosk_count < plan.max_kiosks`.

---

### 11.5. Complete UI Guide

#### A. Platform Owner Portal (`platform.hrms.fakhriitservices.com`)
1. **Login (`/login`):** Clean dark/maroon branded card for Super Admin email + password (+ optional 2FA OTP).
2. **Overview Dashboard (`/`):** 4 KPI cards (*Active Organizations*, *MRR (₹)*, *Total Employees Across Tenants*, *Expiring Trials*), plus quick-action bar (*+ Provision Organization*, *Manage Plans*).
3. **Plans & Module Matrix (`/plans`):**
   - Table/cards for `Starter`, `Growth`, `Enterprise` with Base Fee (₹), Per-Employee Fee (₹), Max Staff, Max Kiosks, Storage Cap, and **8 Module Checkboxes** (`core`, `attendance`, `biometric_kiosk`, `payroll`, `loans_expenses`, `performance_docs`, `omnichannel_apk`, `ai_cloud`).
4. **Tenants Directory (`/tenants`) & Tenant Detail (`/tenants/{id}`):**
   - Search/filter by status (`active`, `trial`, `suspended`, `expired`).
   - **Tenant Detail Tabs:**
     - *Overview & Quotas:* Staff used (`39 / 100`), Kiosks used (`1 / 2`), DB size (`4.2 MB`), **Download `.db` Backup**, **Suspend / Activate** button.
     - *Modules & Add-ons:* Shows Plan's included modules + toggle switches to grant/revoke individual add-on modules (`module_overrides_json`).
     - *Billing & Invoices:* Subscription history table + **Record Payment / Renew Plan** modal (`Monthly` / `Yearly`, `UPI` / `Razorpay` / `Bank Transfer`).
5. **Platform Integrations (`/integrations` — Meta WhatsApp Cloud API & Infra):**
   - **Meta WhatsApp Cloud API Card (Future-Ready):** Configure centralized `WABA ID`, `Phone Number ID`, `Access Token`, `50+ Employees` auto-eligibility threshold, and test dispatch — routes WhatsApp notifications for all eligible `50+` employee tenants (Employees, HR, and Staff) without exposing API keys in tenant `/settings`.

#### B. Company Admin Staff & Permissions UI (Inside Tenant `/settings#team`)
* Accessible only to users with `role = 'admin'` (or `settings.manage`).
* **Add / Edit Staff User Drawer:**
  1. Name, Email/Username, Role (`Company Admin` or `HR / Department Staff`).
  2. **Department Scope:** `All Departments` or multi-select specific departments.
  3. **Permissions Matrix (5 Groups, 16 Checkboxes):** Dynamically displays **only** permissions belonging to modules enabled in the company's active SaaS plan.
  4. **Login OTP Security:** `Off (Default)` · `Self OTP (User Email/WhatsApp)` · `Approver OTP (Dropdown to pick Admin or Designated Member)`.

---

## 12. Public Website (`hrms.com` — Next.js on Vercel) & Trial Leads Flow

- **Decoupled Marketing & SEO Stack:** `hrms.com` is built as an independent **Next.js (App Router) + Tailwind CSS + Framer Motion** app deployed on **Vercel**, keeping public SEO/marketing traffic completely off the HRMS VPS (`website-and-pitch-deck.md`).
- **Live Plan Sync (`GET /api/public/plans`):** Next.js `ISR` (`60s` revalidate) pulls live plans, `per_employee_inr`, 8 modules, and `50+` Meta WhatsApp unlock thresholds directly from `platform.hrms.fakhriitservices.com` (with explicit CORS for `https://hrms.com`).
- **Pending Trial Leads (`POST /api/public/signup-trial`):** Public *"Start Free Trial"* submissions land in `master.db.trial_leads` (`/leads` in Platform Portal) for **1-click Approve & Provision** (zero spam auto-provisioning).
- **Live Sandbox (`demo.hrms.fakhriitservices.com`):** *"Try Live Interactive Demo"* routes to a pre-seeded, nightly-reset demo tenant (zero writes to `fakhri`).

---

## 13. Universal Android APK, Meta Template Registry & Runtime Isolation Fixes

- **One Universal Android APK (`mobile/`):**
  - `mobile/capacitor.config.json` expands `allowNavigation` to `["hrms.fakhriitservices.com", "*.hrms.fakhriitservices.com"]`.
  - Bundled `mobile/www/index.html` provides a first-launch **Company Workspace Selector** (default preset `fakhri`, with *"Switch Company"* on `/login`), so employees of any tenant log in to `https://<slug>.hrms.fakhriitservices.com` and register FCM voice tokens inside their own tenant's `mobile_devices` table.
- **Meta Cloud API Template Registry (`50+` Employees):**
  - Pre-approved Meta templates mapped in `app/notify.py`: `hrms_login_otp`, `hrms_punch_alert`, `hrms_leave_decision`, `hrms_payslip_ready`, `hrms_shift_reminder`, `hrms_announcement` (`{{1}}` = `org_name`).
  - `_last_waha_alive_check` in `app/notify.py` is keyed per `session` (`dict[str, float]`).
- **Role, DB & QR Isolation Guarantees:**
  - `SessionUser.is_hr` covers `role in ('hr', 'admin', 'staff')` while `require_permission` + `dept_scope_json` enforce granular access.
  - `app/pdf.py` embeds the active tenant's full origin (`https://<slug>.hrms.fakhriitservices.com/verify-payslip?token=...`) in payslip QR codes.
  - `Storage` tracks and closes all thread-local `_read_conns` on LRU eviction and caps `PRAGMA mmap_size` to `32MB` (`64MB` for `fakhri`) in SaaS mode to prevent OOM.
  - Automated **7-day, 3-day, and 1-day** subscription expiry reminders notify Company Admins before the 3-day grace period.

---

## 14. Production Infrastructure (Oracle Always Free ARM64), Bandwidth & SRE

- **Primary Compute (`₹0/mo` PAYG):** **Oracle Cloud `VM.Standard.A1.Flex` (`4 OCPU / 24 GB RAM / 200 GB Block Volume / 10 TB Bandwidth`, ARM64)** upgraded to **Pay-As-You-Go** with a **$1 Billing Alert** (keeps VPS cost `₹0` within Always Free limits while preventing idle reclamation). `faceapi` (`python:3.12-slim` + OpenCV `YuNet`/`SFace`), `api`, `waha`, and `caddy` are all `linux/arm64` compatible.
- **Firewall & TLS:** Open ports `80/443` in both OCI VCN Security List and Ubuntu `iptables`; Caddy uses Cloudflare wildcard TLS + `/internal/caddy-allow-domain` `ask` endpoint for custom enterprise domains.
- **Bandwidth & Capacity:** `~35–45 MB / employee / month` (`GZipMiddleware` enabled); 1 Oracle A1 Flex comfortably handles **Stage 1 & 2 (1–60 tenants / ~2,500 employees)** including Staging (`platform-staging.` + `fakhri-staging.`).
- **Observability, CI/CD & DR:**
  - `.github/workflows/backend-ci.yml` (`ruff`, `pip-audit`, dual-mode `pytest` matrix `HRMS_SAAS_MODE=false|true`, Docker build).
  - Structured JSON logs (`request_id`, `tenant_slug`, `user_id`, `duration_ms`), Notification DLQ with retry, and **daily encrypted Supabase Storage backups** (`RPO <= 24h`, `RTO <= 15m`).

---

## 15. Execution Status & Reference Playbooks

- **Completed:** **Phase 1** (`app/config.py`, `app/db.py`, `app/tenant_pool.py`, `app/platform/master_db.py`, `app/platform/bootstrap.py`, `tests/test_phase1_master_and_pool.py` — `29/29` tests passing).
- **Ready for Execution (Phases 2–7):**
  - [00-INDEX-AND-ARCHITECTURE.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/docs/saas-implementation/00-INDEX-AND-ARCHITECTURE.md) (Master Roadmap)
  - [ARCHITECTURE.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/docs/ARCHITECTURE.md) (v1 System & ERD Reference)
  - [website-and-pitch-deck.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/website-and-pitch-deck.md) (`hrms.com` Next.js + Pitch Deck)
