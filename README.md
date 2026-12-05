# Fakhri HRMS

**Attendance, people and payroll for Fakhri IT Services** — a mobile-first PWA
that marks attendance by **face recognition**, keeps salary and leave records,
and runs monthly payroll. Three logins: an **HR console**, a locked-down **gate
kiosk** that can only scan, and an **employee portal** where each person sees
their own attendance, payslips and leave.

Themed with the company's own palette, pulled from
[fakhriitservices.com](https://www.fakhriitservices.com): primary **#870808**,
warm surface **#f6f4f4**, ink **#141414**, hairlines **#e8e5e3**, and their two
font families (Poppins headings, Inter body).

---

## The seven things it does

| # | Requirement | Where it lives |
|---|---|---|
| 1 | **Mark attendance by face detection + recognition** | `/kiosk` scanner → `POST /api/kiosk/scan` → Face API `/v1/identify` → check-in/check-out state machine in `app/services/attendance.py` |
| 2 | **Add a new employee and enrol their face** | Employees → Add employee (`/employees/new`), then the face-enrolment card on the profile page (camera or file upload) |
| 3 | **Bulk Employee Import with 18-Month Salary History** | `/employees` → Bulk Upload CSV dialog; auto-registers staff and archives up to 18 months past disbursed payroll with failure report download |
| 4 | **Complete Employee Profile Export (52 Fields)** | `/employees` → Export Excel (`/employees/export.xlsx` / `.csv`); comprehensive data workbook including Date of Birth, Anniversary, Statutory & Banking |
| 5 | **Add and edit everyone's monthly salary** | Salary card on the employee profile; every change is a dated revision, so past payroll months keep their old structure |
| 6 | **Apply paid leave and half days** | `/leave` — full day, multi-day, or a single half day; weekly offs and holidays are never charged; balances accrue 1.5/month from joining date |
| 7 | **Shift Master & Dynamic Attendance Form** | `/settings` & `/employees/bulk-update` — multi-shift management; PagarBook-style attendance corrections with blank same-day checkout |
| 8 | **Visual Org Hierarchy Chart & Team Reassignment** | `/employees/chart` dynamic tree & `/employees/bulk-update` batch department/shift assigner |
| 9 | **WhatsApp Messaging & Notifications via WAHA** | Attendance IN/OUT alerts, 9:30 AM HR Daily Digest, Payslips, Leave & Loan approvals, Birthday/Anniversary greetings via connected WhatsApp |
| 10 | **Loans & Salary Advances** | `/loans` & `/me/loans` — employee loan requests, EMI calculation, HR approval/rejection/disbursement, and full settlement tracking with push, email & WhatsApp alerts |
| 11 | **Trainee & Stipend Flexibility** | Trainee employment role with dynamic ₹0 stipend bank/EPFO bypass and auto-expanding payout details for paid interns/trainees |
| 12 | **Mobile-first responsive PWA & Geofencing** | Sidebar on desktop, bottom tab bar on phones, installable manifests, GPS geofenced mobile punch for remote staff (`/field`) |
| 13 | **Offline gate scans & Passkeys** | Encrypted offline scanning buffer with automatic sync, fingerprint / Face ID biometric passkey sign-in |
| 14 | **HR, Gate Kiosk & Employee Roles** | `hr` role (full management), `kiosk` role (locked-down camera scanner), and `employee` role (self-service portal) |
| 15 | **Hybrid SQLite WAL + Supabase Cloud Sync** | Local SQLite WAL engine with parallel thread-local reads and an optional mirror to Supabase PostgreSQL |
| 16 | **All Payslips Hub, Templates & Verification** | `/payslips` archive & per-template designer (live logo preview, aspect-ratio PDFs, 12 toggles, `{SEQ}/{FY}/{EMP}` numbering) + public `/verify-payslip` |
| 17 | **Capacitor Android App & Lock-Screen Voice** | `mobile/` Android APK (`com.fakhriitservices.hrms`) with FCM high-priority data push + Android TTS voice alerts and smart browser-only `/download/android-app` CTA |
| 18 | **Kiosk Celebration Fireworks & Voice** | Split confirmation screen (centered photo + white details panel), canvas fireworks, wishing banner & spoken voice on check-in/out and birthdays/anniversaries |
| 19 | **Quick Search (`Cmd+K`), Bulk Leave & Salary Privacy** | Global `Cmd+K` employee/page jump (`/api/quick-search`), `/leave/bulk` approve/reject, `/attendance/register` pagination, and default-masked salary eye toggle on `/me` & `/me/payslips` |

### Notifications, noticeboard and self-service

* **Multi-channel Outbox (Email + WhatsApp via WAHA + Push).** Every message is queued in
  SQLite and processed by asynchronous workers, so kiosk or mobile scans never lag:
  - **WhatsApp Integration (WAHA):** Built-in native WAHA (WhatsApp HTTP API) driver. Supports
    session QR linking, link status monitoring in Settings (`/settings#whatsapp`), and sends
    instant punch confirmations, morning 9:30 AM HR attendance digest, payslips (with PDF),
    leave decisions, loan approvals/rejections, and celebratory birthday/work anniversary greetings.
  - **Email:** Native SMTP delivery or console file fallback in `data/outbox/`.
  - **In-App & Web Push:** Instant push notifications to employee and HR browsers/devices.
* **Loans & Salary Advances (`/loans` & `/me/loans`):**
  - Employees can request personal loans and salary advances directly from their portal with EMI calculators.
  - HR can disburse, approve, reject, or mark loans as fully settled/closed.
  - Real-time multi-channel alerts (WhatsApp + Email + Push) notify both the applicant and HR on every event.
* **Automatic messages:** punch-in/check-out confirmation, late alerts, "leave requested" to HR,
  "leave approved/rejected" to employee, loan application alerts to HR, loan disbursement & closure confirmations,
  profile change decisions, and **payslips with PDF attached**.
* **Noticeboard** (`/announcements`) — post a notice once; it appears on the HR
  dashboard and every employee portal, and can be mailed/WhatsApped to everyone in
  the same action. Pin it, expire it, hide it.
* **Notification log** (`/notifications`) — what was sent to whom, when, why it
  failed, with "send queued now", "retry failed" and a test-message button.
* **Forgot password** (`/forgot-password`) — email OTP, 10-minute expiry, 5
  attempts, 60-second cooldown, stored hashed, and the same response whether or
  not the account exists (no user enumeration).
* **Payslip Hub, Templates, PDFs & Verification** (`/payslips`, `/verify-payslip`) —
  centralized **All Payslips Hub** with search, filters (period, department, status, template),
  sorting, and pagination; **Per-Template Manager** (`/payslips?tab=settings`) with independent
  toggles for company logo, org name, IST generated/downloaded timestamps, PF/ESI/PT, TDS,
  deduction notes/explanations, and 7-column attendance calendar; configurable **Payslip
  Numbering & Sequence** (`{SEQ}`, `{YYYY}`, `{FY}`, `{EMP}`); **Payslip Verification**
  (`/verify-payslip` + quick search on `/employees`); and A4 PDFs rendered with bundled Noto Sans
  Unicode (`₹` + Indian Lakh/Crore formatting via `app/numfmt.py`), matching `_document.html`
  line-for-line.
* **Salary Retention Funds & Deductions** (`/payroll/retention`, `/deductions`) — configurable
  monthly retention fund tracking, recurring/one-off deductions, and attendance late-fine sync.
* **Attendance & Leave Policies** (`/settings`) — configurable `missing_punch_policy` (auto
  absent/half-day LOP for past incomplete punches), `on_leave_punch_policy` (auto-reverse
  approved leave when employee punches in), and `payroll_auto_send_whatsapp` / `email` toggles.
* **Profile & bank change workflow** (`/me/profile` → `/profile-requests`) —
  employees request changes; **nothing updates until HR approves**, and every
  decision is in the audit log.

### Employee records: documents, assets, expenses, field attendance

* **Document vault** (`/documents`) — Aadhaar, PAN, offer letters, contracts and resumes
  per employee. Uploads are validated by **magic number, not file extension**, capped at
  8 MB, and stored under random names in `data/uploads/`; the original filename is only a
  label. HR verifies each file; the employee sees only their own. PDF/JPEG/PNG/WebP.
* **Asset register** (`/assets`) — laptops, phones, SIMs, ID cards and peripherals with
  tag, serial and cost. Assign to an employee, return to stock, and the full assignment
  history is kept per asset. Employees see their own holdings at `/me/assets`.
* **Expense claims** (`/me/expenses`) — employee submits an amount, date, description and
  an optional **receipt photo**; HR approves or rejects in `/expenses`. Receipts are
  private to the claimant and HR. Approved totals per status are shown on both pages.
* **Field / remote attendance** (`/me/field`, `/locations`) — HR defines allowed places
  with a radius; staff check in from a phone using browser geolocation (plus an optional
  selfie). The server measures the distance with the haversine formula and **only marks
  attendance inside the fence**; an outside attempt is recorded with its distance but does
  not mark anything. Attendance written this way is tagged `source='field'` and carries the
  location in `device_label`.

  > **Honest limit:** phone GPS can be mocked. Geo-fencing raises the effort and leaves
  > evidence (coordinates, accuracy, distance, selfie) for HR to review — it does not prove
  > presence. Do not use it as the only control for anything security-critical.

### Employee portal (`/me`) — self-service

Each employee gets their own login (username = employee code, e.g. `fits001`,
password set by HR on the employee page or in bulk with `cli.py ess`). They see
**only their own** data — every query is filtered by the employee id inside the
signed session, and there is no employee-id parameter in the URLs to tamper with:

* **`/me`** — today's status (checked in / out / on leave / not marked), this
  month's present/half/leave/absent counts, leave balance, latest payslip.
* **`/me/attendance`** — day-by-day history with in/out times, hours and notes.
* **`/me/leave`** — balance and their own requests; **applying creates a
  `pending` request** that changes nothing until HR approves it.
* **`/me/payslips`** — their own payslips, printable to PDF. Someone else's
  payslip id returns "not found", not a permission error that confirms it exists.

HR approving a request stamps it onto the attendance calendar in the same action,
so payroll stays correct without a second reconciliation step. Rejecting it
leaves attendance untouched. Employees can withdraw a pending request themselves;
an approved one needs HR (cancelling restores the days).

### …plus what a real HRMS needs

Dashboard (present / absent / late / on-leave / not-marked, 7-day trend, recent
scans, payroll estimate) · monthly **attendance register** with per-day codes and
**CSV export** (full + summary) · manual attendance corrections · half-day and
late rules · **loss-of-pay payroll** with per-employee adjustments (bonus,
salary advance, other deductions) · printable **payslips** · bank-transfer CSV ·
holiday calendar · audit log of every action · face-service health panel ·
in-app user management.

---

## Run in Local (Development)

The HRMS works standalone for HR/payroll/leave/portal testing, and connects to the Face API (`http://127.0.0.1:8000`) for face enrolment and `/kiosk` scanning.

```bash
# Terminal 1 — Start the Face API (models + recognition, personal/no-key mode)
cd ../faceapi
FACEAPI_AUTH_ENABLED=false ./.venv/bin/python3 cli.py serve --port 8000

# Terminal 2 — First-time setup (creates .venv, installs deps, builds icons, runs cli.py init & doctor)
cd ../fakhri-hrms
bash scripts/setup_local.sh

# Optional: seed demo employees & create /me portal logins
./.venv/bin/python3 cli.py seed-demo --employees 12
./.venv/bin/python3 cli.py ess --missing-only

# Start the HRMS server with Face API connected + Platform portal enabled locally
# (HRMS_FACEAPI_KEY="" matches FACEAPI_AUTH_ENABLED=false; NO_PROXY avoids local proxy issues on macOS)
NO_PROXY="127.0.0.1,localhost" HRMS_FACEAPI_KEY="" FACEAPI_SERVICE_KEY="" HRMS_PLATFORM_HOST=platform.localhost \
  ./.venv/bin/python3 cli.py serve --port 8100 --reload
```

Verify both services are connected:

```bash
./.venv/bin/python3 cli.py doctor
curl --noproxy "*" -s "http://127.0.0.1:8000/readyz"
curl --noproxy "*" -s "http://127.0.0.1:8100/api/health"
```

### Local Dummy Login Credentials

For local testing (`http://127.0.0.1:8100/login`), you can use or set these dummy accounts:

| Role | Username | Password | Panel |
|---|---|---|---|
| **HR / Admin** | `hr` | `HrDemo@1234` | `http://127.0.0.1:8100/dashboard` |
| **Gate Kiosk** | `kiosk` | `KioskDemo@1234` | `http://127.0.0.1:8100/kiosk` |
| **Employee (ESS)** | `emp` | `EmpDemo@1234` | `http://127.0.0.1:8100/me` |

To create or reset these credentials locally at any time:

```bash
./.venv/bin/python3 cli.py users password hr --password "HrDemo@1234"
./.venv/bin/python3 cli.py users add kiosk --role kiosk --device "Main Gate" --password "KioskDemo@1234"
./.venv/bin/python3 cli.py users password emp --password "EmpDemo@1234"
./.venv/bin/python3 cli.py users list
```

Other useful local CLI helpers:

```bash
./.venv/bin/python3 cli.py migrate-tenants        # run tenant DB migrations
./.venv/bin/pytest -q --tb=line                   # run full test suite
```

### Docker (local or single-server full stack)

```bash
cp .env.example .env        # set HRMS_SECRET_KEY, HRMS_DEFAULT_HR_PASSWORD, FACEAPI_SERVICE_KEY
docker compose up -d --build
docker compose logs api | grep -i login      # first-run credentials
```

`docker-compose.yml` starts `api`, `faceapi`, `waha`, and (with `--profile tls`) `caddy`.

---

## Navigating All Panels & URLs

| Panel / Area | Role Required | Local URL (`:8100`) | Live Production URL | Notes |
|---|---|---|---|---|
| **Login** | Public | `http://127.0.0.1:8100/login` | `https://hrms.fakhriitservices.com/login` | Sign in for HR, Admin, Staff, Employee, or Kiosk |
| **HR & Admin Console** | `hr` / `admin` / `staff` | `http://127.0.0.1:8100/dashboard` | `https://hrms.fakhriitservices.com/dashboard` | Shared HR + Admin dashboard, approvals, live scans |
| **Employees & Face Enrol** | `hr` / `admin` | `http://127.0.0.1:8100/employees` | `https://hrms.fakhriitservices.com/employees` | Directory, salary revisions, bulk CSV, org chart (`/employees/chart`) |
| **Attendance & Register** | `hr` / `admin` | `http://127.0.0.1:8100/attendance` | `https://hrms.fakhriitservices.com/attendance` | Daily board, `/attendance/register`, `/regularizations` |
| **Leave Management** | `hr` / `admin` | `http://127.0.0.1:8100/leave` | `https://hrms.fakhriitservices.com/leave` | Tabs: `?tab=pending`, `?tab=records`, `?tab=balances`, `?tab=holidays` |
| **Payroll & Payslips** | `hr` / `admin` | `http://127.0.0.1:8100/payroll` | `https://hrms.fakhriitservices.com/payroll` | Monthly runs, `/payslips`, `/deductions`, `/payroll/retention` |
| **Loans, Expenses, Docs, Exits** | `hr` / `admin` | `http://127.0.0.1:8100/loans` | `https://hrms.fakhriitservices.com/loans` | Also `/expenses`, `/documents`, `/assets`, `/exits`, `/profile-requests` |
| **Org Settings & Logins** | `hr` / `admin` | `http://127.0.0.1:8100/settings` | `https://hrms.fakhriitservices.com/settings` | Logins (`#logins`), shifts, holidays, WhatsApp/SMTP, rules |
| **Plan & Billing (Tenant)** | `hr` / `admin` | `http://127.0.0.1:8100/billing` | `https://hrms.fakhriitservices.com/billing` | Plan usage, Razorpay checkout, GST invoices, ZIP export |
| **Gate Kiosk Scanner** | `kiosk` / `hr` / `admin` | `http://127.0.0.1:8100/kiosk` | `https://hrms.fakhriitservices.com/kiosk` | Full-screen face scanner (requires HTTPS on phones/tablets) |
| **Employee Self-Service (ESS)** | `employee` | `http://127.0.0.1:8100/me` | `https://hrms.fakhriitservices.com/me` | `/me/attendance`, `/me/leave`, `/me/payslips`, `/me/loans`, `/me/field`, `/me/profile` |
| **Platform Super-Admin Portal** | Platform Admin | `http://platform.localhost:8100/login` *(requires `HRMS_PLATFORM_HOST=platform.localhost`)* | `https://platform.hrms.fakhriitservices.com/login` | Tenants (`/tenants`), Plans (`/plans`), Billing (`/billing`), Leads (`/leads`), Integrations (`/integrations`) |
| **Healthcheck** | Public | `http://127.0.0.1:8100/healthz?deep=1` | `https://hrms.fakhriitservices.com/healthz?deep=1` | Checks master DB, shared state, and open tenant DBs |

### Verify the whole chain (E2E)

With both HRMS and Face API running locally:

```bash
./.venv/bin/python3 scripts/verify_e2e.py \
    --hr-password '<from data/initial_credentials.txt>' \
    --kiosk-password '<from data/initial_credentials.txt>'
```

---

## Putting the scanner at the gate

This is the part that decides whether the system is actually usable, so here is
the whole recipe:

1. **Serve over HTTPS.** Browsers only hand over the camera on a secure origin.
   Either put the HRMS behind a domain with TLS (`deploy/Caddyfile` does it
   automatically) or use `http://localhost` *on the device itself* for testing.
2. On the gate phone/tablet (Android or iOS), sign in with the **kiosk** login.
3. Open the browser menu → **Add to Home screen**. It installs as *Scanner* with
   `start_url=/kiosk`, so it opens straight into the camera screen, full screen.
4. Tap **Tap to start**, allow the camera when the browser asks, and prop the
   device up — the oval guide shows where the face should be.
5. Scanning is automatic: it captures every ~1.4 s, pauses ~2.6 s after each
   result and beeps. Tapping the camera scans immediately.
6. The whole screen is just the camera plus **two** controls — **Flip** (front /
   rear camera) and **Sound** (on / muted) — and **⏏ sign out** in the top bar.
   The screen is kept awake with the Wake Lock API where supported.
7. A small dot in the bar shows scanner state: green = healthy, amber = the face
   service is unreachable (the result flash then says *Scanner offline*).

**The gate screen is deliberately anonymous.** It shows no names, no counters and
no list of who scanned before — a shared device must not let one person see
another's attendance. The result is just colour + IN/OUT + time:

| Result | Screen |
|---|---|
| Recognised, first scan of the day | green **✓ IN** 09:32 |
| Recognised, second scan | green **✓ OUT** 18:07 |
| Scanned twice in a row | amber **! Already scanned** |
| Already left for the day | amber **! Already done today** |
| On approved leave | amber **! On leave today** |
| Not enrolled / unknown face | red **✕ Not recognised** — ask HR to enrol |
| Nobody in frame | amber **! No face found** — step into the oval |
| Face API down | red **✕ Scanner offline** (HR can mark attendance meanwhile) |

By default (Settings → *Gate confirmation card* = full) a successful scan shows a
3.5 s card with the person's initials, name, code, designation, IN/OUT, time and
any late fine. Set it to *anonymous* to show only IN/OUT and the time — the scan
response then carries no employee data at all. Either way the scan is recorded
server-side (attendance row + audit log). *Gate scanner mode* picks tap-to-scan
(camera off until a tap; default) or continuous scanning.

---

## Roles and access

| | `hr` | `kiosk` | `employee` |
|---|---|---|---|
| Dashboard, employees, salaries | ✅ | ❌ (redirected to the scanner) | ❌ |
| Leave, payroll, settings, audit | ✅ | ❌ | ❌ |
| Open `/kiosk` and scan | ✅ (for testing) | ✅ | ❌ (redirected to `/me`) |
| Own attendance, payslips, leave | ✅ | ❌ | ✅ **only their own** |
| Device label on scans | “HR console” | the device label you set (`Main Gate`, `Back Gate`, …) |
| Other people's attendance on screen | full dashboard | **nothing** — the scanner shows no names, counts or history |

Sessions are signed, HTTP-only cookies: **12 hours** for HR and employees, **30
days** for the kiosk so the gate device does not need a daily sign-in.

Every state-changing request needs the session's CSRF token. Passwords are stored as salted
**scrypt** hashes; the plaintext is never written anywhere.

---

## Attendance rules (the contract payroll relies on)

* One record per employee per day.
* **First scan of the day = check-in.** After the shift start + grace
  (`shift_start` 09:30, `late_grace_minutes` 15 by default) the delay is stored
  as `late_minutes`.
* **Next scan = check-out, from 2 hours after check-in.** An earlier scan is refused
  and changes nothing (`HRMS_MIN_CHECKOUT_MINUTES`, gate and field scans only; HR
  corrections are not limited). Worked minutes are computed; working less than
  `half_day_min_minutes` (240) turns the day into a **half day** (0.5 payable).
* **Further scans the same day are refused** — a queue at the gate cannot rewrite
  anybody's hours. A scan within `HRMS_KIOSK_DEBOUNCE` seconds (45) of the last
  one is ignored entirely.
* **Leave and holidays are never overwritten** by a scan. A scan *on a weekly
  off* **is** recorded (that is comp-off evidence).
* **Any unmarked working day in the past counts as absent** — which is exactly
  what payroll charges as loss of pay. HR must close exceptions before running
  the month.
* HR can correct anything manually, and the row records `source = manual` plus
  the note, so the audit trail shows what was changed.

## Payroll logic

```
per_day      = monthly_gross / basis_days      # calendar days, or a fixed 26 (setting)
lop_days     = absent + unpaid_leave + (late_marks // marks_per_half_lop) * 0.5   # count policies only
earned_gross = monthly_gross - lop_days × per_day            (never below zero)
net_pay      = earned_gross + bonus − PF − ESI − professional tax − late fines − advance − other
```

Salary components come from the revision **in force for that month**, so a raise
applied in April does not retroactively change March. A run goes
`draft → finalized → paid`; only a draft can be recalculated, and a paid run is
frozen for good. Adjustments (bonus, advance, deduction, note) are per payslip
and are printed on the payslip.

---

## Configuration

Everything is an environment variable (or `.env`) — see [.env.example](.env.example).
The ones you will actually touch:

| Variable | Default | Meaning |
|---|---|---|
| `HRMS_FACEAPI_URL` | `http://127.0.0.1:8000` | where the Face API lives |
| `HRMS_FACEAPI_KEY` | *(empty)* | set when the Face API runs with auth enabled |
| `HRMS_FACE_COLLECTION` | `employees` | the Face API collection used for staff |
| `HRMS_FACE_REQUIRED` | `false` | `true` = the kiosk refuses to scan when the face service is down |
| `HRMS_SECRET_KEY` | auto → `data/secret_key.txt` | session signing key; set it explicitly in production |
| `HRMS_DEFAULT_HR_PASSWORD` | auto-generated | first HR password (drops into `data/initial_credentials.txt` otherwise) |
| `HRMS_DEFAULT_KIOSK_PASSWORD` | auto-generated | first gate password |
| `HRMS_TIMEZONE` → `HRMS_TZ` | `Asia/Kolkata` | the working day is a *local* concept |
| `HRMS_SECURE_COOKIES` | `false` | set `true` behind HTTPS |
| `HRMS_KIOSK_DEBOUNCE` | `45` | seconds before the same face can scan again |
| `HRMS_MIN_CHECKOUT_MINUTES` | `120` | minutes after check-in before a scan can check out |
| `HRMS_KIOSK_OFFLINE` | `true` | gate scans keep working with no network, and sync when it returns |
| `HRMS_KIOSK_OFFLINE_MAX_HOURS` | `72` | a saved scan older than this is refused at sync, and HR is told |
| `HRMS_NOTIFY_PUSH` | `true` | the bell in the app, and web push to phones and computers |
| `HRMS_NOTIFY_CELEBRATIONS` | `true` | birthday and anniversary wishes to employees, and reminders to HR |
| `HRMS_CELEBRATION_HOUR` | `9` | local hour from which each day's wishes and reminders go out |
| `HRMS_KIOSK_SHOW_NAME` | `false` | force the full confirmation card even if Settings says anonymous |

Operational settings (shift start, grace, half-day threshold, payroll basis,
leave accrual, weekly off day, late-mark penalty, currency) live in the database
and are edited at **Settings** in the UI — no restart needed.

---

## Project layout

```
hrms/
├── app/
│   ├── main.py            FastAPI application factory, middleware, router mounts
│   ├── config.py          Settings (env + DB overrides), brand palette, features
│   ├── db.py              SQLite WAL schema, settings store, audit logging, migrations
│   ├── auth.py            scrypt hashing, signed session cookies, CSRF guard, RBAC
│   ├── face.py            Face API client (YuNet detection, SFace recognition, liveness)
│   ├── notify.py          Multi-channel notifications (Push, SMTP, WAHA WhatsApp)
│   ├── pdf.py             Payslip & F&F PDF rendering with fpdf2
│   ├── push.py            VAPID Web Push delivery to browsers and mobile PWAs
│   ├── uploads.py         Magic-byte verified uploads (8 MB cap, private sandbox)
│   ├── icons.py           SVG icon components
│   ├── services/          23 business service modules:
│   │   ├── attendance.py  Face scan state machine, registers, CSV export, dashboards
│   │   ├── employees.py   Staff records, trainee/intern roles, salary revisions, face
│   │   ├── loans.py       Personal loans, salary advances, EMI, settlements
│   │   ├── leave.py       Paid/unpaid/half-day leave rules, auto-accrual, balances
│   │   ├── payroll.py     Payroll cycles, LOP formulas, deductions, tax, payslips
│   │   ├── payslip_templates.py Multi-template manager, numbering sequence, verification
│   │   ├── exits.py       Resignations, clearances, Full & Final settlements
│   │   ├── appraisal.py   Performance appraisal cycles, self & manager ratings
│   │   ├── letters.py     HR letter generation (Offer, Experience, Increment)
│   │   ├── tax.py         IT declaration proofs, regimes, Form 16 projections
│   │   ├── field.py       Geo-fenced mobile attendance & remote GPS tracking
│   │   ├── alerts.py      Automated 9:30 AM HR digests, missed punch & celebrations
│   │   ├── sync_supabase.py Cloud replica synchronization to PostgreSQL
│   │   └── ...
│   ├── routes/            25 endpoint controllers (auth, dashboard, employees, attendance,
│   │                      leave, payroll, payslips, loans, exits, appraisals, letters,
│   │                      tax, kiosk, me (ESS), inbox, passkeys, admin/settings, meta)
│   ├── templates/         72+ branded Jinja templates (responsive PWA & desktop)
│   └── static/            css/app.css · fonts/ (NotoSans) · js/ (app, kiosk, face-login, passkey, pwa) · sw.js
├── scripts/               preflight.sh, deploy_zero_downtime.sh, make_icons.py, seed_demo.py, verify_e2e.py
├── tests/                 800+ unit & integration tests across test modules
├── deploy/                Caddyfile (TLS reverse proxy)
├── cli.py                 Administrative CLI (doctor, init, serve, users, ess, seed-demo)
└── Dockerfile · docker-compose.yml · .env.example
```

---

## Tests

```bash
./.venv/bin/pytest                      # 800+ tests
./.venv/bin/python3 cli.py doctor        # environment + face service check
./.venv/bin/python3 scripts/verify_e2e.py --help
```

The suite covers password/session/CSRF behaviour, role restrictions, every page
rendering, employee validation, salary history, the full scan state machine
(check-in, late, half day, debounce, already-done, leave-blocked, week-off work,
inactive), leave rules (skip week offs, half day, cancel), payroll maths
(hand-computed month), run locking, adjustments, CSV exports, kiosk responses
(unknown face, no face, service down, orphan template) and settings changes.

---

## Brand notes

* Colours come from the live site's Tailwind tokens: `--sidebar-primary: #870808`
  and its dark variant `#a90a0a`, warm background `#f6f4f4`, ink `#141414`,
  muted `#737373`, hairlines `#e8e5e3`, plus their navy accents `#0a192f` /
  `#1c3f60` (used for the kiosk screen). Functional status colours (success /
  warning / danger) were chosen to sit beside the maroon.
* The app icon is a monogram **F** in the brand maroon, generated by
  `scripts/make_icons.py`. It is deliberately **not** a copy of the company logo.
  To use the real logo: drop a square PNG at `app/static/img/logo.png`, then
  replace the `<span class="brand-mark">F</span>` in `templates/base.html` and
  `templates/login.html` with `<img src="/static/img/logo.png" alt="">`, and
  overwrite `icon-192.png` / `icon-512.png` / `maskable-512.png`.

---

## Troubleshooting

**“Camera blocked / getUserMedia is not a function”.** The page is not on a
secure origin. Use HTTPS (or `localhost`) — this is a browser rule, not a bug.

**“Face service offline” on the kiosk.** Start the Face API and confirm
`HRMS_FACEAPI_URL` matches. Check `/settings` → Face service, or
`curl $HRMS_FACEAPI_URL/readyz`. Attendance can still be marked manually from the
HR console meanwhile.

**A kiosk scan says “Face not recognised” for someone who is enrolled.** Common
causes: enrolment photo was blurry or side-on; the gate lighting is very
different; the person changed appearance (beard, glasses). Re-enrol from a
straight-on photo taken in the same lighting as the gate. The similarity score
appears in the audit log; the threshold is 0.363 and can be tuned on the Face API
side.

**Nothing is marked for today but the scan said success.** Check the employee is
`active` (inactive employees refuse scans) and that the date is right — the
working day uses `HRMS_TZ`.

**The install prompt does not appear.** iOS Safari does not show one; use
Share → *Add to Home Screen*. Chrome/Android shows *Install app* in the menu.

**Nobody can sign in.** `./.venv/bin/python3 cli.py users list`, then
`cli.py users password hr` to set a known password.

---

## Push & Deploy

### 1. Pre-push checks & Push to GitHub (`main`)

```bash
# Run syntax check + full test suite before committing
./.venv/bin/python3 -m compileall -q app tests
./.venv/bin/pytest -q --tb=line

# Review, commit, and push
git status
git add -A
git commit -m "Describe your change"
git push origin main
```

### 2. Deploy to Production VPS (`140.245.224.173`)

```bash
# 1. SSH into the VPS and pull latest code
ssh ubuntu@140.245.224.173
cd /home/ubuntu/apps/fakhri-hrms
git pull origin main

# 2. Rebuild the API image and restart the container
# (DOCKER_BUILDKIT=0 avoids legacy buildx stalls on small 1 GB RAM VPS instances)
DOCKER_BUILDKIT=0 docker build -t fakhri-hrms:latest .
docker compose up -d api

# 3. Reload Caddy if deploy/Caddyfile changed
docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile

# 4. Run tenant database migrations before traffic hits new code
docker exec fakhri-hrms-api-1 python cli.py migrate-tenants
```

### 3. Post-deploy Verification

```bash
# Container status & startup logs (on VPS)
docker ps --format '{{.Names}}\t{{.Image}}\t{{.Status}}'
docker logs --tail 30 fakhri-hrms-api-1
curl -s http://127.0.0.1:8100/healthz?deep=1

# Public HTTPS checks (from local or anywhere)
curl -sI https://hrms.fakhriitservices.com/login | head -n 5
curl -sI https://platform.hrms.fakhriitservices.com/login | head -n 5
curl -s https://hrms.fakhriitservices.com/healthz?deep=1
```

See [docs/DEPLOY.md](docs/DEPLOY.md) for full VPS setup, TLS (`deploy/Caddyfile`), backups, strict production env vars (`HRMS_BACKUP_KEY`, `RAZORPAY_WEBHOOK_SECRET`, `HRMS_STRICT_PRODUCTION=1`), and [docs/HR_GUIDE.md](docs/HR_GUIDE.md) for the HR operating guide.

## Compliance — read before going live

Face templates are **biometric data**: special-category personal data under GDPR
Art. 9, regulated by Illinois BIPA, India's DPDP Act and similar laws.

* Get each employee's **consent** before enrolling, tell them what it is used for,
  and delete the enrolment when they leave (`Remove face enrolment`).
* HRMS stores a **numeric template keyed to the employee code**, not a photo
  gallery — but the Face API holds the embeddings, so protect that database too.
  `../faceapi/docs/SELLING.md` §6 has the regime-by-regime checklist.
* Liveness runs in **shadow mode** by default, so it only logs scores: a printed
  photo of an enrolled face is not blocked until you calibrate it on your own
  cameras and set `FACEAPI_LIVENESS_MODE=enforce`. No camera-only check stops every
  attack. Keep a human/HR fallback, and do not use this as the sole control for a
  secure door.
* Keep the security settings short and honest: your customers' obligation is
  notice + consent + retention limits, and the HRMS gives you the delete actions
  to honour them.
