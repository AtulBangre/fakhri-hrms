# Phase 6 — Production Deployment, DNS/TLS & 60-Second Rollback Runbook

> **Goal:** Deploy multi-tenant SaaS cleanly on `platform.hrms.fakhriitservices.com` and `*.hrms.fakhriitservices.com` with zero downtime/data loss for Fakhri IT Services and an instant rollback path.

---

## 1. DNS & Caddy Wildcard TLS Configuration

1. **DNS `A` / `CNAME` Records:**
   - `hrms.fakhriitservices.com` → Server IP
   - `platform.hrms.fakhriitservices.com` → Server IP
   - `*.hrms.fakhriitservices.com` → Server IP (covers `fakhri.hrms.fakhriitservices.com` and all new tenants)
2. **Caddyfile Routing:**
   - `platform.hrms.fakhriitservices.com`, `*.hrms.fakhriitservices.com` → `reverse_proxy api:8100`
   - TLS via Cloudflare/DNS-01 wildcard cert; for custom enterprise domains (`hr.company.com`), use On-Demand TLS with `ask http://api:8100/internal/caddy-allow-domain` so Caddy only issues certs for domains registered in `master.db.tenants`.

---

## 2. Production `.env` Additions (Never Committed to Git)

```ini
HRMS_SAAS_MODE=true
HRMS_PLATFORM_HOST=platform.hrms.fakhriitservices.com
HRMS_BASE_DOMAIN=hrms.fakhriitservices.com

# Initial Super Admin Bootstrap (used only if master.db.platform_admins is empty)
HRMS_PLATFORM_ADMIN_EMAIL=kuldeepmaurya4296@gmail.com
HRMS_PLATFORM_ADMIN_PASSWORD=<set-securely-in-server-.env>
```

---

## 3. Staging Rehearsal & Staged Production Cutover Sequence

0. **Staging Rehearsal Gate (Mandatory Before Production):**
   - Deploy first to `platform-staging.hrms.fakhriitservices.com` + `fakhri-staging.hrms.fakhriitservices.com` using an anonymized copy of `hrms.db`.
   - Verify `bootstrap`, Platform login, `Pending Lead` → `1-click Approve`, Face Kiosk, Payroll PDF, and `60s` rollback on Staging before touching Production.

1. **Backup Current Production State:**
   ```bash
   docker compose exec api python -c "import sqlite3; sqlite3.connect('/app/data/hrms.db').backup(sqlite3.connect('/app/data/hrms_pre_saas_backup.db'))"
   ```
2. **Pull & Build New Image (Still with `HRMS_SAAS_MODE=false` first):**
   ```bash
   docker compose up -d --build api
   ```
   - Verify `/healthz` = `200 OK` and Fakhri IT Services works normally in single-tenant mode.
3. **Run Idempotent SaaS Bootstrap (`master.db` + `fakhri` primary tenant):**
   ```bash
   docker compose exec api python -m app.platform.bootstrap
   ```
   - Verifies `master.db`, seeds `kuldeepmaurya4296@gmail.com`, registers `fakhri` (`is_primary=1`, `face_collection='employees'`), and checks `PRAGMA integrity_check`.
4. **Enable SaaS Mode & Restart:**
   - Set `HRMS_SAAS_MODE=true` in `.env` and run `docker compose up -d api caddy`.
5. **Post-Cutover Smoke Checks:**
   - `https://platform.hrms.fakhriitservices.com/login` → `200 OK`
   - `https://fakhri.hrms.fakhriitservices.com/healthz` → `200 OK`
   - Existing Fakhri HR login, `/kiosk`, `/employees`, `/payroll` → all green.

---

## 4. Dual-Deployment Topology, Bandwidth & Infrastructure Cost Plan

### A. Dual-Deployment Separation
- **Vercel (`hrms.com`):** Hosts the independent **Next.js** public marketing site & SEO pages (`ISR`, zero load on HRMS VPS; syncs plans via `GET https://platform.hrms.fakhriitservices.com/api/public/plans`).
- **VPS (`platform.hrms.fakhriitservices.com` & `*.hrms.fakhriitservices.com`):** Hosts Docker Compose (`api` + `faceapi` + `waha` + `caddy`) exclusively for authenticated tenant/platform workloads.

### B. Primary Recommended VPS: Oracle Cloud Always Free (`ARM64` PAYG)
- **VM Spec:** `VM.Standard.A1.Flex` — **4 OCPUs, 24 GB RAM, 200 GB Block Volume, 10 TB/month Bandwidth**.
- **Verified Compatibility:** `faceapi` (`python:3.12-slim` + OpenCV `YuNet`/`SFace`), `api`, `waha`, and `caddy` all support `linux/arm64` natively.
- **Cost & Stability Setup:** Upgrade OCI account to **Pay-As-You-Go (PAYG)** + set a **$1 Billing Budget Alert** — staying within `<= 4 OCPU / <= 24 GB RAM / <= 200 GB / <= 10 TB` keeps VPS cost at **₹0/month** while avoiding idle VM reclamation and capacity blocks.
- **Firewall Rule:** Open ports `80` and `443` in **both** OCI VCN Security List and Ubuntu `iptables`/`nftables`.

### C. Bandwidth & Server Capacity Estimate
- **Per-Employee Traffic:** `~35–45 MB / employee / month` (with `GZipMiddleware` enabled; includes daily web/APK usage, `2–4` face kiosk frames/day, and payslip PDFs).
- **Server Sizing by Stage:**
  - **Stage 1 & 2 (1–60 Tenants / up to ~2,500 Employees):** `~25–200 GB/mo` bandwidth · Covered comfortably by **1 Oracle A1 Flex (`4 OCPU / 24 GB RAM`, ₹0/mo PAYG)** running Production + Staging.
  - **Stage 3 (100+ Tenants / 5,000+ Employees):** `~300–500 GB/mo` bandwidth · Split `faceapi` onto a dedicated inference node.

### D. Monthly Infrastructure Cost Summary
| Component | Launch & Growth (1–60 Tenants) | Scaling (100+ Tenants) |
| :--- | :--- | :--- |
| Oracle A1 Flex (`4 OCPU / 24 GB` PAYG) + Caddy SSL | **₹0 / mo** (Always Free limits) | ₹3,500 – ₹6,000 / mo (Dedicated Face node) |
| Vercel Next.js (`hrms.com`) | ₹0 (Hobby Free) | ₹0 – ₹1,700 / mo |
| Supabase (Sync + Encrypted Backups) | ₹0 (Free) – ₹2,100 / mo ($25 Pro) | ₹2,100 / mo ($25 Pro) |
| Firebase FCM (Lock-Screen Voice) | ₹0 (Free) | ₹0 (Free) |
| WhatsApp (`WAHA Plus` / `Meta 50+`) | ₹0 – ₹1,600 / mo + Meta per-msg | ₹1,600/mo + Meta per-msg (~₹0.12–₹0.15/msg) |

---

## 5. 60-Second Emergency Rollback Runbook

If any unexpected issue occurs after cutover:
1. Set `HRMS_SAAS_MODE=false` in `.env`.
2. Run `docker compose up -d api`.
3. Fakhri IT Services immediately reverts to v1 single-tenant mode against the exact same database with **zero data loss**.
