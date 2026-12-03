# Fakhri HRMS (v1) — Complete System Architecture, Tech Stack, ERD & Application Flows

> **Purpose:** This document is the single-source architectural reference for **Fakhri HRMS v1**. Any engineer, reviewer, or AI agent can use it to understand the entire system topology, tech stack, database relationships (ERD), and end-to-end runtime flows without reading every file first.

---

## 1. High-Level System & Infrastructure Architecture

Fakhri HRMS runs as a lightweight, self-hosted, multi-container Docker stack designed for sub-50ms responses and zero external database dependency.

```mermaid
flowchart TB
  subgraph Clients["Client Surfaces"]
    WEB["HR & Employee Web App\n(Jinja2 SSR + Vanilla JS + PWA)"]
    KIOSK["Face Kiosk Browser/Tablet\n(/kiosk Split UI + Voice)"]
    APK["Android Mobile App\n(Capacitor Wrapper + FCM Voice)\nmobile/android/"]
  end

  subgraph Edge["Edge & TLS"]
    CADDY["Caddy 2 (TLS Reverse Proxy)\nOptional --profile tls"]
  end

  subgraph Core["Docker Internal Network"]
    API["api: FastAPI + Uvicorn (Port 8100)\n1 Worker + GZipMiddleware\napp/main.py"]
    FACE["faceapi: Biometric Engine (Port 8000)\nLoopback + Internal API Key Auth"]
    WAHA["waha: WhatsApp HTTP API (Port 3000)\nNOWEB Engine"]
  end

  subgraph Storage["Persistence & Background Workers"]
    DB[("SQLite WAL Database\n/app/data/hrms.db\n256MB MMAP + Thread-local\nquery_only=ON Readers")]
    UPLOADS[("Local File Storage\n/app/data/uploads/\nPhotos, Docs, Logos, APKs")]
    NOTIF["NotificationWorker Thread\n(app/notify.py)"]
    SYNC["SupabaseSyncWorker Thread\n(app/services/sync_supabase.py)"]
  end

  subgraph External["External Gateways (Optional)"]
    FCM["Firebase Cloud Messaging\n(HTTP v1 Lock-Screen Voice)"]
    SMTP["SMTP / Email"]
    WA_EXT["Twilio / Meta Cloud API"]
    SUPA[("Supabase PostgreSQL\nCloud Mirror")]
  end

  WEB & KIOSK & APK -->|"HTTPS"| CADDY
  CADDY -->|"HTTP :8100"| API
  API -->|"Internal HTTP + Key"| FACE
  API -->|"Internal HTTP + Key"| WAHA
  API <-->|"Read/Write + Read-Only Pool"| DB
  API <--> UPLOADS
  API --> NOTIF
  API --> SYNC
  NOTIF --> WAHA
  NOTIF --> FCM
  NOTIF --> SMTP
  NOTIF --> WA_EXT
  SYNC -->|"psycopg2"| SUPA
```

---

## 2. Complete Tech Stack

| Layer | Technology / Library | Version / Role | Where Used |
| :--- | :--- | :--- | :--- |
| **Web Framework** | **FastAPI** + **Uvicorn** | `0.143.0` / `0.54.0` ASGI server (`WORKERS=1`) | `app/main.py`, `app/routes/*` |
| **Templating & UI** | **Jinja2** + Vanilla JS + CSS | `3.1.6` SSR templates (70+ templates) + `GZipMiddleware` | `app/templates/*`, `app/static/*` |
| **Primary Database** | **SQLite 3** (WAL Mode) | Embedded ACID DB, `256MB` MMAP, `busy_timeout`, thread-local `query_only=ON` read pool | `app/db.py` (`Storage`) |
| **Cloud Mirror (Optional)** | **PostgreSQL (`psycopg2-binary`)** | `>=2.9.9` background mirror sync to Supabase | `app/services/sync_supabase.py` |
| **Authentication & Security** | **Scrypt**, HMAC Session Cookies, **WebAuthn (`webauthn`)**, OTPs | `3.0.1` Passkeys, CSRF tokens, rate-limited `login_attempts` | `app/auth.py`, `app/routes/passkeys.py` |
| **Biometric / Face Engine** | Internal **Face API** + `httpx` | `0.28.1` async/sync calls for enrollment, matching & liveness | `app/face.py`, `app/routes/kiosk.py` |
| **PDF & QR Generation** | **FPDF2** + **Pillow** | `>=2.7.9` / `13.0.0` Payslips (4 templates), Letters, QR Verification | `app/pdf.py`, `app/services/payslip_templates.py` |
| **Push & Mobile App** | **Capacitor Android**, **FCM HTTP v1 (`google-auth`)**, **Web Push (`pywebpush`)** | `>=2.29.0` / `2.5.0` Lock-screen voice alerts & PWA push | `mobile/`, `app/fcm.py`, `app/push.py` |
| **WhatsApp / Email** | **WAHA**, **Twilio**, **Meta Cloud API**, **SMTP** | Async queued outbound notifications | `app/notify.py` |
| **Config & Env** | **python-dotenv** + Typed `Settings` | `1.2.4` env + DB `app_settings` overrides | `app/config.py` |

---

## 3. Codebase Layering & Directory Structure

Fakhri HRMS follows a clean **3-Layer Modular Architecture** (`Routes → Services → Storage`):

```text
fakhri-hrms/
├── app/
│   ├── main.py                 # FastAPI app factory, lifespan, workers, GZipMiddleware, 26 routers
│   ├── config.py               # Settings dataclass + DB-backed org/policy settings catalog
│   ├── db.py                   # Storage class, 38 SQLite tables, _migrate(), WAL read/write pool
│   ├── auth.py                 # Scrypt hashing, signed cookies, CSRF, session/API auth
│   ├── deps.py                 # FastAPI Depends(): get_storage, require_hr, require_user, etc.
│   ├── face.py                 # FaceAPI HTTP client (enroll, match, liveness, delete)
│   ├── fcm.py                  # Firebase HTTP v1 push + lock-screen voice payload builder
│   ├── push.py                 # Web Push (VAPID) notifications
│   ├── notify.py               # NotificationWorker thread + Email/WAHA/Twilio/Meta dispatchers
│   ├── pdf.py                  # FPDF2 PDF builders (Payslips, Letters, Reports)
│   ├── uploads.py              # Safe file upload & path validation
│   ├── routes/                 # 26 thin HTTP/HTML/JSON routers (auth, employees, attendance,
│   │                           # leave, payroll, payslips, kiosk, me, field, loans, tax,
│   │                           # exits, appraisals, letters, celebrations, ai_hr, admin, etc.)
│   ├── services/               # Business logic & domain rules (payroll.py, attendance.py,
│   │                           # leave.py, tax.py, exits.py, alerts.py, assistant.py, etc.)
│   ├── templates/              # Jinja2 HTML templates (base.html, kiosk.html, me.html, etc.)
│   └── static/                 # CSS, JS, PWA manifest, icons
├── mobile/                     # Capacitor Android APK project (capacitor.config.json, android/)
├── docs/                       # Architecture, Deployment (DEPLOY.md), HR Guide (HR_GUIDE.md)
├── docker-compose.yml          # Multi-service stack (api, faceapi, waha, caddy)
└── Dockerfile                  # Python runtime image
```

---

## 4. Database Schema & Entity-Relationship Diagrams (ERD)

All **38 tables** live in `/app/data/hrms.db` (`app/db.py`) with `PRAGMA foreign_keys = ON`. To keep the relationships easy to read, the schema is divided into **4 logical domains**.

### 4.1. Core Identity, Auth & Organization Hierarchy

```mermaid
erDiagram
  employees ||--o| users : "has_account"
  employees ||--o{ employees : "manager_id"
  shifts ||--o{ employees : "assigned_shift"
  users ||--o{ mobile_devices : "registers_fcm"
  users ||--o{ password_tokens : "reset_tokens"
  users ||--o{ announcements : "authored_by"
  employees ||--o{ otp_codes : "receives_otp"

  employees {
    INTEGER id PK
    TEXT emp_code UK
    TEXT full_name
    TEXT email
    TEXT phone
    TEXT department
    TEXT designation
    TEXT status
    INTEGER shift_id FK
    INTEGER manager_id FK
    REAL basic_salary
    TEXT face_enrolled
  }

  users {
    INTEGER id PK
    TEXT username UK
    TEXT password_hash
    TEXT role
    INTEGER employee_id FK
    INTEGER is_active
  }

  shifts {
    INTEGER id PK
    TEXT name UK
    TEXT start_time
    TEXT end_time
    INTEGER grace_minutes
  }

  mobile_devices {
    INTEGER id PK
    INTEGER user_id FK
    TEXT fcm_token UK
    TEXT platform
    TEXT device_name
  }

  otp_codes {
    INTEGER id PK
    INTEGER employee_id FK
    TEXT code_hash
    TEXT purpose
    TEXT expires_at
  }
```

### 4.2. Time, Attendance, Field GPS & Leave

```mermaid
erDiagram
  employees ||--o{ attendance : "punches"
  employees ||--o{ attendance_regularizations : "requests"
  employees ||--o{ leave_requests : "applies"
  users ||--o{ leave_requests : "applied_by"
  employees ||--o{ field_checks : "gps_check"
  work_locations ||--o{ field_checks : "geofence"

  attendance {
    INTEGER id PK
    INTEGER employee_id FK
    TEXT work_date
    TEXT check_in
    TEXT check_out
    TEXT status
    TEXT source
    INTEGER late_minutes
    INTEGER overtime_minutes
  }

  attendance_regularizations {
    INTEGER id PK
    INTEGER employee_id FK
    TEXT work_date
    TEXT requested_status
    TEXT status
  }

  leave_requests {
    INTEGER id PK
    INTEGER employee_id FK
    INTEGER applied_by FK
    TEXT leave_type
    TEXT start_date
    TEXT end_date
    REAL days
    TEXT status
  }

  work_locations {
    INTEGER id PK
    TEXT name
    REAL latitude
    REAL longitude
    INTEGER radius_meters
  }

  field_checks {
    INTEGER id PK
    INTEGER employee_id FK
    INTEGER location_id FK
    TEXT check_type
    REAL latitude
    REAL longitude
  }
```

### 4.3. Payroll, Payslips, Loans, Deductions & Tax

```mermaid
erDiagram
  payroll_runs ||--o{ payslips : "generates"
  employees ||--o{ payslips : "receives"
  employees ||--o{ salary_revisions : "history"
  employees ||--o{ salary_arrears_paid : "arrears"
  employees ||--o{ employee_loans : "borrows"
  employee_loans ||--o{ loan_repayments : "emi_ledger"
  payroll_runs ||--o{ loan_repayments : "deducted_in"
  payslips ||--o{ loan_repayments : "linked_slip"
  employees ||--o{ monthly_deductions : "deductions"
  employees ||--o{ tax_profiles : "regime"
  employees ||--o{ tax_declarations : "investments"

  payroll_runs {
    INTEGER id PK
    INTEGER year
    INTEGER month
    TEXT status
    TEXT finalized_at
  }

  payslips {
    INTEGER id PK
    INTEGER run_id FK
    INTEGER employee_id FK
    REAL gross_salary
    REAL total_deductions
    REAL net_salary
    TEXT template_key
    TEXT verify_token UK
  }

  payslip_templates {
    INTEGER id PK
    TEXT key UK
    TEXT name
    TEXT config_json
  }

  employee_loans {
    INTEGER id PK
    INTEGER employee_id FK
    REAL principal_amount
    REAL monthly_emi
    REAL balance_remaining
    TEXT status
  }

  loan_repayments {
    INTEGER id PK
    INTEGER loan_id FK
    INTEGER payroll_run_id FK
    INTEGER payslip_id FK
    REAL amount
  }

  tax_profiles {
    INTEGER id PK
    INTEGER employee_id FK
    TEXT financial_year
    TEXT regime
  }
```

### 4.4. Appraisals, Letters, Documents, Assets, Exits & System Tables

```mermaid
erDiagram
  appraisal_cycles ||--o{ appraisals : "contains"
  employees ||--o{ appraisals : "evaluated"
  appraisals ||--o{ appraisal_goals : "kpis"
  employees ||--o{ generated_letters : "issued"
  employees ||--o{ documents : "vault"
  assets ||--o{ asset_assignments : "allocated"
  employees ||--o{ asset_assignments : "holds"
  employees ||--o{ expense_claims : "claims"
  employees ||--o{ employee_exits : "offboarding"
  employee_exits ||--o{ exit_checklist : "tasks"
  employees ||--o{ profile_change_requests : "self_update"

  appraisals {
    INTEGER id PK
    INTEGER cycle_id FK
    INTEGER employee_id FK
    REAL final_score
    TEXT status
  }

  generated_letters {
    INTEGER id PK
    INTEGER employee_id FK
    TEXT template_key
    TEXT title
    TEXT pdf_path
  }

  employee_exits {
    INTEGER id PK
    INTEGER employee_id FK
    TEXT last_working_day
    TEXT status
    REAL fnf_net_amount
  }
```

> **Standalone System & Audit Tables (`app/db.py`):** `holidays`, `audit_log`, `notifications`, `app_settings`, `login_attempts`, `letter_templates`, `password_tokens`.

---

## 5. End-to-End Application Flows

### 5.1. HTTP Request & Auth Lifecycle
```mermaid
sequenceDiagram
  participant C as Browser / APK
  participant F as FastAPI (app/main.py)
  participant D as Auth & Deps (app/auth.py, deps.py)
  participant R as Route (app/routes/*)
  participant S as Service (app/services/*)
  participant DB as SQLite WAL (app/db.py)

  C->>F: HTTP Request + Session Cookie / Bearer / Passkey
  F->>D: Verify HMAC Session & CSRF (if POST/PUT/DELETE)
  D->>DB: Read user + active employee (query_only=ON pool)
  D-->>R: Inject current_user & Storage
  R->>S: Call domain business logic
  S->>DB: Execute atomic transaction (WAL write lock)
  DB-->>S: Commit & return rows
  S-->>R: Domain result
  R-->>C: Jinja2 HTML (GZip) or JSON response
```

### 5.2. Face Kiosk Attendance → Alerts → Mobile Voice Flow
1. Employee stands in front of `/kiosk` tablet → browser captures camera frame + liveness check (`app/routes/kiosk.py`).
2. `app/face.py` sends frame to `faceapi:8000/v1/match` with internal `X-API-Key`.
3. On match, `app/services/attendance.py` records `check_in` or `check_out` in `attendance` (evaluating `shifts` grace minutes & late/OT calculation).
4. Kiosk UI plays celebratory voice greeting (and fireworks if birthday/anniversary).
5. `app/notify.py` queues WhatsApp / Email / Push notifications into `notifications` table.
6. `NotificationWorker` background thread dispatches via **WAHA** (`waha:3000`) and **FCM HTTP v1** (`app/fcm.py`) for Android lock-screen voice alerts.

### 5.3. Monthly Payroll → QR Payslip → Distribution Flow
1. HR opens `/payroll` and initiates a run for `(year, month)`.
2. `app/services/payroll.py` aggregates:
   - `employees.basic_salary` & `salary_revisions`
   - `attendance` + `leave_requests` → **LOP days**
   - `employee_loans` → active **EMI deductions** (`loan_repayments`)
   - `monthly_deductions` + `tax_profiles`/`tax_declarations` → **TDS**
3. Creates `payroll_runs` + `payslips` rows with unique `verify_token` UUIDs.
4. On finalization, `app/pdf.py` + `app/services/payslip_templates.py` render the selected **Payslip Studio template** with a scannable QR code pointing to `/verify-payslip?token=...`.
5. If enabled, `NotificationWorker` distributes PDFs via Email, WhatsApp, and Push.

### 5.4. Ask HR AI Assistant Flow (`app/routes/ai_hr.py` + `app/services/assistant.py`)
1. Authenticated user triggers `Cmd+K` or the floating **Ask HR** widget (`POST /api/ai-hr/query`).
2. `assistant.py` classifies intent (attendance summary, leave balance, payroll/salary, policy, holidays) and enforces role boundaries (HR sees org-wide data; employees see only their own records).
3. Queries `Storage` directly (no external LLM leakage of raw DB) and returns structured natural-language answers + deep links.

---

## 6. Developer Quick-Start & Extension Rules

1. **Adding a New Feature:**
   - **Schema:** Add tables/columns idempotently in `app/db.py` inside `_migrate()` (never drop existing columns).
   - **Service:** Put all SQL queries and business calculations in `app/services/<domain>.py`.
   - **Route:** Keep `app/routes/<domain>.py` thin; use `Depends(require_hr)` or `Depends(require_user)` from `app/deps.py`.
   - **Notifications:** Always call `notify.queue_*` — never block HTTP request threads with external SMTP/HTTP calls.
2. **Running Locally:**
   ```bash
   uvicorn app.main:app --reload --port 8100
   ```
   Or full stack with Face API + WAHA:
   ```bash
   docker compose up -d --build
   ```
