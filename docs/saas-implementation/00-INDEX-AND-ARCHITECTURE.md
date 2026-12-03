# Fakhri HRMS — Multi-Tenant SaaS Implementation Playbook (Master Index)

> **Source Blueprint:** [plan.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/plan.md) · **v1 Architecture:** [ARCHITECTURE.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/docs/ARCHITECTURE.md)
> **Golden Rule:** Zero data loss and zero breakage for **Fakhri IT Services** (`fakhri.hrms.fakhriitservices.com`). Every phase is gated behind `HRMS_SAAS_MODE=false|true` and verified by automated `pytest` suites before moving to the next phase.

---

## 1. Execution Order (Step-by-Step Phases)

| Step | Document | Scope | Exit Gate (Must Pass Before Next Step) |
| :--- | :--- | :--- | :--- |
| **Phase 1** | [01-MASTER-DB-AND-PRIMARY-TENANT.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/docs/saas-implementation/01-MASTER-DB-AND-PRIMARY-TENANT.md) | `master.db` schema, `TenantStoragePool`, and **Fakhri IT Services** primary tenant (`is_primary=1`) zero-loss migration | Existing `hrms.db` intact; `master.db` boots & seeds `fakhri` primary tenant |
| **Phase 2** | [02-PLATFORM-PORTAL-AND-AUTH.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/docs/saas-implementation/02-PLATFORM-PORTAL-AND-AUTH.md) | Independent `app/platform/` portal (`platform.hrms.fakhriitservices.com`), Super Admin (`kuldeepmaurya4296@gmail.com`), Plans, Billing & Platform Meta API | Platform login, tenant provisioning, plan CRUD & support-login audit verified |
| **Phase 3** | [03-TENANT-ROUTING-FACE-AND-WHATSAPP.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/docs/saas-implementation/03-TENANT-ROUTING-FACE-AND-WHATSAPP.md) | `TenantResolverMiddleware`, `uploads/<slug>/` isolation, FaceAPI collection isolation, WAHA Plus + `50+` Meta Cloud API & `/settings` secret lock | Zero cross-tenant leakage across DB, uploads, FaceAPI & WhatsApp |
| **Phase 4** | [04-MODULES-AND-COMPANY-RBAC.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/docs/saas-implementation/04-MODULES-AND-COMPANY-RBAC.md) | `app/entitlements.py` (8 modules), Company Admin 16-permission RBAC, `dept_scope_json`, Login OTP (`self`/`approver`) & Ask HR AI RBAC | All 8 module gates, 16 RBAC permissions & Ask HR intent filters pass |
| **Phase 5** | [05-TESTING-AND-QA-MATRIX.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/docs/saas-implementation/05-TESTING-AND-QA-MATRIX.md) | Full v1 regression (`36+` test files) + new SaaS isolation, memory/load & RBAC suites | `100%` pytest pass in both `HRMS_SAAS_MODE=false` and `true` |
| **Phase 6** | [06-DEPLOYMENT-AND-ROLLBACK.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/docs/saas-implementation/06-DEPLOYMENT-AND-ROLLBACK.md) | Staging rehearsal, Caddy wildcard TLS, Docker Compose, `.env` secrets & 60s rollback | Staging + Prod healthchecks green on `platform.` and `fakhri.` |
| **Phase 7** | [07-CICD-OBSERVABILITY-AND-SRE.md](file:///Users/fakhridesigning/Desktop/Devlopment/fakhri-hrms/docs/saas-implementation/07-CICD-OBSERVABILITY-AND-SRE.md) | Backend CI/CD (`ruff`, `pip-audit`, `pytest`), JSON logs, DLQ & Supabase Storage DR | CI green on every PR; daily encrypted backup & restore drill verified |

---

## 2. Target SaaS Architecture Overview

```mermaid
flowchart TB
  subgraph Edge["Caddy Wildcard TLS"]
    P_HOST["platform.hrms.fakhriitservices.com"]
    T_HOST["<tenant>.hrms.fakhriitservices.com\n(fakhri.* = Primary Tenant)"]
  end

  subgraph App["FastAPI Single Process (app/main.py)"]
    RES["TenantResolverMiddleware\n(Host -> platform | tenant_slug)"]
    PLAT["app/platform/ (Independent Package)\nCookie: hrms_platform_session"]
    TEN["Existing HRMS Routes (26 Routers)\nCookie: hrms_session + require_module + require_permission"]
    POOL["TenantStoragePool (LRU SQLite WAL)"]
  end

  subgraph Data["Isolated Storage (/app/data/)"]
    MDB[("master.db\nAdmins, Plans, Tenants,\nSubscriptions, Platform Settings")]
    FDB[("tenants/fakhri/hrms.db\n(100% Preserved Production Data)")]
    CDB[("tenants/<slug>/hrms.db\n(Per-Tenant Dedicated DB)")]
  end

  P_HOST --> RES --> PLAT --> MDB
  T_HOST --> RES --> TEN --> POOL
  POOL --> FDB & CDB
```

---

## 3. Non-Negotiable Safety Guardrails

1. **`HRMS_SAAS_MODE=false` Default Until Cutover:** While developing Phases 1–4, `HRMS_SAAS_MODE=false` keeps v1 single-tenant behavior 100% untouched.
2. **Primary Tenant Immutability (`fakhri`):** `is_primary = 1` cannot be deleted, suspended, or downgraded; keeps `face_collection = 'employees'` so zero employees need face re-enrollment.
3. **No Plaintext Secrets in Git:** Platform Admin credentials (`kuldeepmaurya4296@gmail.com`) are hashed with **Scrypt** (`app/auth.py`) during DB bootstrap via `.env` (`HRMS_PLATFORM_ADMIN_EMAIL` / `HRMS_PLATFORM_ADMIN_PASSWORD`) — never committed in source files.
4. **Server Secrets Locked Out of Tenant `/settings`:** `HRMS_SECRET_KEY`, `HRMS_FIREBASE_CREDENTIALS`, `HRMS_FACEAPI_KEY`, `supabase_db_url`, and Platform `Meta Cloud API` keys are never visible or writable from any tenant panel.
