# Fakhri HRMS (`hrms.com`) — Public Website, Live Platform-Synced Pricing & Product Pitch Blueprint

> **Living Document (v1.0)** — This document is designed to evolve over time as new modules, plans, and platform capabilities ship. It serves simultaneously as:
> 1. **The `hrms.com` Public Website Content & Architecture Spec** (auto-synced with `platform.hrms.fakhriitservices.com`).
> 2. **The Sales & Investor Pitch Deck** (full product possibilities, usability walkthroughs, and competitive differentiation).
> 3. **The UI/UX, Motion & Interactive Component Design System** (animations, smoothness, buttons, bento cards, and conversion flows).

---

## 1. Executive Pitch — What Fakhri HRMS Is & Why It Exists

Most HRMS platforms force growing companies into a painful trade-off:
- **Legacy Indian HR tools** feel like 2012 spreadsheets — clunky UI, slow payroll runs, no real biometric/face kiosk without expensive proprietary hardware, and zero lock-screen mobile urgency.
- **Enterprise suites** charge ₹150–₹400/employee/month, take 3 months to configure, and still leak or mix multi-tenant data in one giant shared database.

**Fakhri HRMS** is an **all-in-one, AI-ready, biometric-first Workforce & Payroll OS** built for real-world Indian and global teams (office, remote, and field):
- **Zero Hardware Biometric Kiosk** with live face recognition, celebration fireworks, voice greetings, and anti-spoofing.
- **Sub-millisecond Speed & True Data Isolation** — every organization gets its **own dedicated encrypted SQLite database** (WAL + memory-mapped reads), not a shared table with `WHERE company_id = ?`.
- **Android APK with Lock-Screen Voice Alerts** — shift reminders, announcements, and approvals speak directly on the employee's device.
- **4-Template Payslip Studio + QR Verification** — tamper-proof payslips any bank or landlord can verify in 1 scan.
- **Department-Scoped HR RBAC + Ask HR AI** — split Payroll, Attendance, and Leave across specialized HR staff with optional Approver OTP security.

---

## 2. Independent Next.js (Vercel) + Live Platform Sync (`platform.hrms.fakhriitservices.com` → `hrms.com`)

`hrms.com` is built as a **standalone Next.js (App Router) + TypeScript application deployed independently on Vercel**, completely decoupled from the Python HRMS VPS so public marketing traffic, SEO crawling, and rich animations add **zero load** to live tenant operations.

```mermaid
flowchart LR
  P["Platform Portal (VPS)\n(platform.hrms.fakhriitservices.com)\nPlans, Pricing, 8 Modules, Leads"] -->|"GET /api/public/plans\n(Next.js ISR 60s Revalidate)"| W["hrms.com Next.js App (Vercel)\n(SSR/ISR SEO Pages, Pricing Cards,\nFramer Motion UI, ROI Calculator)"]
  W -->|"POST /api/public/signup-trial\n(Pending Lead Submission)"| L["Platform Portal /leads Queue\n(1-Click Approve & Provision)"]
```

### Next.js Tech Stack & SEO Architecture (`hrms.com`)
- **Framework & UI:** Next.js App Router (`ISR` with `revalidate: 60`), **Tailwind CSS**, **Framer Motion** (60fps GPU scroll/tab/card animations), and **Lucide React** icons.
- **SEO & Organic Lead Engine:**
  - Server-rendered landing pages (`/`, `/features/face-kiosk`, `/features/payroll-india`, `/features/whatsapp-hr`, `/pricing`, `/compare/greythr-vs-fakhri`, `/security`) with dynamic `generateMetadata()`, OpenGraph social cards, `sitemap.xml`, `robots.txt`, and `SoftwareApplication` / `FAQPage` JSON-LD structured schema.
- **Public Sync Contract (`GET /api/public/plans` & `POST /api/public/signup-trial`):**
  - When Platform Owner updates any plan price, `per_employee_inr`, `max_employees`, `modules_json`, or `is_popular` badge in `platform.hrms.fakhriitservices.com`, `hrms.com` updates automatically within 60 seconds.
  - *"Start Free Trial"* submissions call `POST /api/public/signup-trial` and land in the Platform Portal's **Pending Trial Leads (`/leads`)** queue for 1-click approval (zero spam auto-provisioning).
  - *"Try Live Interactive Demo"* links to a pre-seeded, nightly-reset **`demo.hrms.fakhriitservices.com`** sandbox tenant (dummy org data, zero writes to `fakhri`) so prospects can explore the live app immediately.

### Public Sync Contract (`GET /api/public/plans`)
When Platform Owner updates any plan price, `per_employee_inr`, `max_employees`, `modules_json`, or `is_popular` badge in `platform.hrms.fakhriitservices.com`, `hrms.com` updates automatically:
- **Synced Fields:** `plan_slug`, `name`, `tagline`, `monthly_base_inr`, `yearly_base_inr`, `per_employee_inr`, `max_employees`, `max_kiosks`, `whatsapp_tier` (`none` | `waha_plus` | `meta_cloud_50_plus`), `modules[]`, `cta_label`, `highlight_badge`.
- **Smart Display Rules on `hrms.com`:**
  1. Monthly / Annual Billing toggle automatically recalculates savings (`Save 20%`).
  2. Interactive **Employee Count Slider (`10` to `1,000+`)** computes live total monthly cost (`base + employees * per_employee_inr`) and automatically unlocks the **`50+ Employees` Platform Meta WhatsApp Cloud API** badge when the slider crosses `50`.
  3. All 8 module tooltips and feature comparison rows map 1:1 to `app/entitlements.py` module keys.

---

## 3. Pitch Deck — Complete Possibilities & The 8 Modular Capabilities

| # | Module Key | Public Feature Name | What It Unlocks for the Customer |
| :--- | :--- | :--- | :--- |
| 1 | `core` | **Core HR, Self-Service & Passkeys** | Employee directory, org profile requests, birthdays/work anniversaries, noticeboard, `Cmd+K` instant search, WebAuthn biometric/passkey login, Company Admin 16-permission RBAC & Login OTPs. |
| 2 | `attendance` | **Smart Attendance, Shifts & Leave** | Multi-shift scheduling, holiday calendars, real-time attendance register with pagination, bulk leave approvals, regularization workflows, and automatic LOP (Loss of Pay) calculation. |
| 3 | `biometric_kiosk` | **Zero-Hardware Face Kiosk & Field GPS** | Turn any tablet/browser into a Face Recognition Kiosk with split live-camera UI, voice greetings, birthday fireworks, plus GPS geo-fenced punch-in/out for field sales & site teams. |
| 4 | `payroll` | **1-Click Payroll, Payslip Studio & Tax** | Automated attendance-to-payroll sync, retention/bonus rules, deductions, TDS/tax computation, full & final exit settlement, **4 custom Payslip Templates** (Classic, Modern, Minimal, Executive) & public QR `/verify-payslip`. |
| 5 | `loans_expenses` | **Loans, Advances & Expense Claims** | Employee salary advance/loan requests, EMI auto-deduction in payroll, receipt-backed expense claims, and multi-stage approval tracking. |
| 6 | `performance_docs` | **Appraisals, Letters & Asset Tracking** | Structured appraisal cycles, recognition scorecards, 1-click Offer/Increment/Experience letter generator (`letter_templates`), company asset inventory, and secure document vault. |
| 7 | `omnichannel_apk` | **Android APK, Lock-Screen Voice & WhatsApp** | Branded/ready Android APK (`/download/android-app`), FCM HTTP v1 **lock-screen voice alerts**, independent WAHA Plus QR WhatsApp per tenant, and **Platform Meta Cloud API for `50+` employee orgs**. |
| 8 | `ai_cloud` | **Ask HR AI, Audit Trail & Cloud Sync** | Natural-language **Ask HR AI assistant** (strictly RBAC & department-scoped), immutable compliance audit logs, and automated encrypted cloud backup sync. |

---

## 4. Why Fakhri HRMS Is Better Than Other HRMS Platforms (Competitive Moat)

| Evaluation Criteria | Legacy HRMS (greytHR / Zoho / Keka) | Generic SaaS HR Startups | **Fakhri HRMS** |
| :--- | :--- | :--- | :--- |
| **Database Isolation** | Shared multi-tenant SQL tables (`company_id` filter) | Shared tables; noisy-neighbor slowdowns | **1 Dedicated SQLite WAL DB per Company** — physical data isolation & 1-click `.db` portability |
| **Biometric Attendance** | Needs ₹15k–₹40k ZKTeco/eSSL hardware + sync agents | Basic selfie upload without live kiosk UX | **Built-in Live Face Kiosk** with voice greeting, split UI & celebration fireworks on any iPad/tablet |
| **Mobile Urgency** | Silent push notifications employees ignore | Responsive web wrapper only | **Native Android APK + Lock-Screen Voice Alerts** for shift reminders & announcements |
| **Payslip Authenticity** | Static PDF easily edited in Photoshop | 1 fixed template | **4 Studio Templates + Tamper-Proof QR Verification (`/verify-payslip`)** |
| **HR Team Governance** | Coarse Admin/HR roles | All-or-nothing HR access | **16 Granular Permissions + Department Scope + Approver Login OTP** |
| **AI Assistant (`Ask HR`)** | Paid enterprise add-on or generic FAQ bot | Often leaks salary/HR data across roles | **Intent-Guarded RBAC AI** — Payroll, Attendance & Salary strictly filtered by user permissions |
| **WhatsApp Notifications** | Complex third-party setup from Day 1 | Shared number risk | **Independent Per-Tenant WAHA Plus** + **Platform Meta Cloud API (`50+` employees)** |
| **Payroll Speed** | Slow batch queues | Manual CSV imports | **Sub-second SQLite WAL engine** — attendance, LOP, loans & tax flow directly into payroll |

---

## 5. Usability Stories — Designed for Every Role in the Company

1. **For the Founder / Company Admin:**
   - Setup company logo, cinema-grade payslip template, shifts, and policies in under 15 minutes.
   - Delegate securely: give the *Payroll Officer* `payroll.manage` without exposing `settings.manage`; restrict *Branch HR* to only `Sales` & `Operations` departments; require **Approver OTP** before sensitive staff logins.
2. **For HR & Payroll Teams:**
   - `Cmd+K` jumps to any employee, payslip, or setting in 100ms.
   - Bulk-approve leaves, run monthly payroll with auto-synced LOP + loan EMIs, and release QR-verified payslips + official letters in one workflow.
3. **For Employees & Field Staff:**
   - **Salary Privacy Eye Toggle** on `/me` hides compensation figures in public spaces.
   - **Passkey / Biometric WebAuthn login** — zero password fatigue.
   - Walk past the office tablet for a 1-second Face Kiosk punch-in, or check in from the field with GPS verification.

---

## 6. Public Website Information Architecture (`hrms.com`)

1. **Sticky Glassmorphic Topbar:** Logo · `Modules` (Mega-menu) · `Why Fakhri` · `Pricing` · `Live Demo` · `Login` · Primary CTA (`Start Free Trial`).
2. **Hero Section (Above the Fold):**
   - Headline: *"The Workforce OS Built for Speed, Face Kiosk & Zero-Leak Security."*
   - Subheadline: *"Attendance, Face Recognition, 1-Click Payroll, QR Payslips, Android Voice APK & Ask HR AI — each company in its own isolated database."*
   - Dual CTAs: **`Start 14-Day Free Trial`** (Primary) + **`Book Live Walkthrough`** (Secondary).
   - Interactive **Live Product Stage**: Tabbed preview switcher (`Dashboard` · `Face Kiosk` · `Payslip Studio` · `Ask HR AI`) with subtle floating KPI badges.
3. **Trusted Metrics & Architecture Strip:** `<50ms` Query Speed · `100%` Isolated Tenant DB · `16` Granular HR Permissions · `4` Payslip Templates.
4. **Interactive 8-Module Bento Grid:** Clickable/hoverable cards with micro-previews for each of the 8 modules.
5. **"How It Works" Interactive Role Switcher:** Toggle between `Company Admin`, `HR / Payroll`, `Employee`, and `Field / Kiosk` to see tailored workflows.
6. **Platform-Synced Pricing & ROI Calculator:** Monthly/Yearly toggle, Employee Count Slider (`10–1000+`), dynamic `50+ Meta WhatsApp API` unlock indicator, and full comparison table.
7. **Security & Isolation Trust Section:** Visual diagram showing Dedicated Tenant DBs, Passkeys, Approver OTP, QR Payslip Verification, and Platform-locked secrets.
8. **Comparison Matrix ("Fakhri HRMS vs Legacy HR"):** Clean visual checkmarks & speed/cost highlights.
9. **Interactive FAQ Accordion + Final High-Conversion CTA Banner + Footer.**

---

## 7. Best-in-Class UI Design, Motion & Interactive Component Spec

### 7.1. Visual Identity & Color System
- **Theme Strategy:** Crisp **Light-first executive SaaS** (`#FAF9F7` warm alabaster canvas, `#FFFFFF` elevated cards) paired with **Obsidian-Maroon Dark Contrast Sections** (`#140C0E` / `#1D1114`) for the Hero Stage, Security Architecture, and Footer — echoing Fakhri's signature **Deep Maroon (`#7C1D2E` / `#9E2A3B`)** brand DNA.
- **Accent & Semantic Tokens:**
  - Primary Brand: `#8B1E32` → hover `#A3243B` (subtle radial glow `rgba(139, 30, 50, 0.18)`).
  - Success / Verified: `#0F9D58` (QR Verified, Active Plan, `50+` WhatsApp Unlocked).
  - AI / Cloud Accent: `#4F46E5` → `#7C3AED` subtle gradient for `Ask HR AI` badges only.
  - Borders: `1px solid rgba(17, 24, 39, 0.08)` on light; `1px solid rgba(255, 255, 255, 0.10)` on dark.
- **Typography:**
  - Display / Headings: `Plus Jakarta Sans` (700/800, tight tracking `-0.03em`).
  - Body UI: `Inter` (400/500/600, `1.6` line-height).
  - Numbers / Pricing / KPIs: `tabular-nums` so slider price updates never jitter horizontally.

### 7.2. Smoothness & Animation Guidelines (60fps GPU-Only)
All animations animate **only `transform` and `opacity`** (never `width`, `height`, `top`, or `left`), and respect `@media (prefers-reduced-motion: reduce)`:
- **Scroll-Reveal Choreography:** IntersectionObserver triggers `.reveal-up` (`translateY(20px) → 0`, `opacity: 0 → 1`, `550ms cubic-bezier(0.22, 1, 0.36, 1)`) with `60ms` stagger across bento cards.
- **Smooth Anchor & Scroll Behavior:** `scroll-behavior: smooth` with sticky-header offset (`scroll-margin-top: 84px`), plus a thin `2px` top scroll-progress bar in brand maroon.
- **Interactive Tab Indicator (Sliding Pill):** Role Switcher and Hero Product Stage use a spring-eased sliding pill (`280ms cubic-bezier(0.34, 1.56, 0.64, 1)`) rather than jarring instant tab swaps.
- **Number Counter & Price Tween:** When toggling Monthly/Yearly or dragging the Employee Slider, prices smoothly interpolate (`requestAnimationFrame` 250ms ease-out).

### 7.3. Interactive UI Cards & Buttons
- **Bento Feature Cards:**
  - Subtle cursor-tracked spotlight radial gradient (`rgba(139, 30, 50, 0.06)`) on hover.
  - `translateY(-4px)` elevation + border tint shift + mini animated UI snippet inside each card (e.g., live scanning pulse on Face Kiosk card, eye-mask toggle demo on Employee Portal card, chat bubble typing preview on Ask HR AI card).
  - Clicking **"Explore Module →"** opens a smooth slide-over detail drawer or expands an inline preview without leaving the page.
- **Primary & Secondary Buttons:**
  - **Primary CTA (`Start Free Trial`):** Linear maroon gradient (`#8B1E32` → `#6E1425`), inner top highlight (`inset 0 1px 0 rgba(255,255,255,0.22)`), hover lift `translateY(-2px)` + soft shadow expansion, and active press `scale(0.98)` tactile feedback.
  - **Secondary CTA (`Watch Interactive Demo`):** Frosted glass pill (`backdrop-filter: blur(10px)`), crisp `1px` border, animated play-icon micro-nudge (`translateX(2px)`) on hover.
  - **Pricing Tier Cards:** Center "Most Popular" card features a subtle animated conic-gradient border shimmer (`4s linear infinite`, paused on reduced motion) and elevated shadow.
- **Interactive Security & Payslip Mini-Widgets (Conversion Boosters):**
  - **QR Payslip Verifier Preview:** Visitors can click *"Simulate QR Scan"* to see the instant green `VERIFIED AUTHENTIC` badge animation.
  - **Employee Count Slider (`10`–`1000`):** Live-calculates monthly/annual investment and highlights exact modules included from `platform.hrms.fakhriitservices.com`.

### 7.4. Responsive & Performance Targets
- **Core Web Vitals:** `LCP < 1.5s`, `CLS = 0`, `INP < 100ms`.
- **Mobile Experience:** Bento cards collapse cleanly to 1-column swipeable/stacked cards; sticky bottom mobile CTA bar (`Start Free Trial` + `WhatsApp Us`) appears after scrolling past the hero.

---

## 8. Maintenance & Update Checklist (Time-to-Time Evolution)
Whenever a new capability is added to `fakhri-hrms` or `platform.hrms.fakhriitservices.com`:
- [ ] Add/update its module row in **Section 3 (8 Modular Capabilities)**.
- [ ] Verify `GET /api/public/plans` schema in **Section 2** reflects any new pricing/quota fields.
- [ ] Add a corresponding interactive mini-preview card or comparison row in **Section 4 & Section 7.3**.
- [ ] Keep **WhatsApp `50+` Meta Cloud API** and **Independent Tenant DB Isolation** messaging aligned with `plan.md`.
