# HR operating guide

Everything the HR team needs, in the order you will actually do it.
Written for the person using the system, not for a developer.

> **रोज़ का काम (quick version):**
> सुबह — Dashboard खोलिए, "Present today" और "Not marked" देखिए।
> नया employee — Employees → Add employee → profile पर face capture।
> छुट्टी — Leave → employee चुनिए → date → Apply।
> महीने के अंत में — Attendance register check → Payroll → Generate → Finalise → Mark as paid।

---

## 1. Signing in

| Who | Where | What they can do |
|---|---|---|
| **HR** | `https://hrms.yourdomain.com/dashboard` | everything |
| **Gate** (kiosk login) | `https://hrms.yourdomain.com/kiosk` | mark attendance by face only |

On a phone you can install both as apps: open the site in Chrome (Android) →
menu → **Install app**; on iPhone use Safari → Share → **Add to Home Screen**.
The gate device installs as *Scanner* and opens straight into the camera.

Change the initial passwords immediately: **Settings → Logins → Manage → Set
password**. Do not share the HR login with the gate staff.

---

## 2. Adding an employee

**Employees → ➕ Add employee**

1. **Required:** full name, employee code (it suggests `FITS004`), date of
   joining and monthly gross / stipend.
2. **Employment Type:** Choose between `Full-time`, `Contract`, `Intern`, or `Trainee`:
   - Selecting **Trainee** or **Intern** switches the gross pay label to **Monthly Stipend (₹)**.
   - **Unpaid Trainees / Volunteers (₹0 Stipend):** If Stipend is set to `0`, the Bank Details and EPFO/ESIC sections automatically collapse into *"Unpaid Trainee Mode"*, bypassing mandatory bank details.
   - **Paid Trainees / Interns (> ₹0):** If Stipend is greater than `0`, the banking section expands dynamically so payout details can be recorded.
   - All monetary fields accept precise amounts (e.g. `12345.50` or `15000`) without requiring `.00` or `.0`.
3. Department, designation, email, phone, and — if you track
   them — basic / HRA / PF / ESI / professional tax.
4. **Personal & bank details** (optional, can be added later): address,
   emergency contact, PAN, Aadhaar, bank, account number, IFSC. PAN and IFSC
   formats are checked; for Aadhaar only the **last 4 digits are kept**
   (`XXXX-XXXX-1234`) — upload the card itself as a document.
5. **KYC documents** (optional): Aadhaar, PAN, resume and a photo or offer
   letter — or tick **Skip for now** and let the employee upload them from
   their profile. A rejected file never loses the form; it is reported after saving.
6. **Portal login** (ticked by default): the username is the employee code in
   lower case; they can also sign in with their email address. With an email on
   file they receive a one-time **"Set my password"** link (valid 72 hours);
   without one you see the username and password **once** — hand them over in person.
7. **Save** — then enrol their face from the employee page.

### Enrolling their face

On the employee page, **Face enrolment** card:

1. Tap **Start camera**, allow camera access (the browser asks once).
2. Ask the person to look straight at the camera, no cap or mask, decent light.
3. Tap **Capture & enrol face**. You will see *Face enrolled (detection score
   0.91)* — anything below ~0.85 means retake.
4. No camera on your laptop? Use **Enrol from file** and pick a photo.

Their first scan at the gate is then recognised. **Ask the person first** — you
need their consent, and you should be able to tell them what the template is used
for and that it is deleted when they leave.

**One face, one employee.** Before enrolling, HRMS searches every enrolled face.
If the photo matches somebody else you see *"This face is already registered to
Name (CODE)"* and nothing is saved — this stops one person punching for another.
Re-enrolling the *same* employee is always allowed. Genuine identical twins are the
only legitimate clash; contact support rather than working around it. Faces are
only enrolled by HR, never by employees themselves, so every enrolment is witnessed.

To replace a bad enrolment, capture again (the old template is removed
automatically). To stop someone scanning without deleting their records, use
**Remove face enrolment**, or **Mark inactive** if they have left.

---

## 2b. Bulk onboarding staff with historical payroll (Bulk CSV Upload)

Instead of manually adding employees one-by-one, you can onboard dozens or hundreds of staff members simultaneously with their complete past disbursed salary history:

1. Go to **Employees** (`/employees`) and click **Bulk Upload CSV**.
2. Click **Download Sample CSV Template** to get the standard format.
3. Fill in the spreadsheet:
   - **Identity & Contact:** `name`, `code`, `email`, `phone`, `date_of_birth`, `anniversary`, `joined_on`.
   - **Job Profile:** `department`, `designation`, `employment_type` (`full_time`/`intern`/`contract`), `status`.
   - **Statutory & Banking:** `monthly_gross`, `pan`, `aadhaar`, `bank_name`, `account_number`, `ifsc`.
   - **Past 18 Months Salary:** Columns formatted as `salary_YYYY_MM` (e.g. `salary_2025_04`, `salary_2026_09`). If a salary was paid for that month, enter the net or gross disbursed amount. Months left blank are skipped safely.
4. Select the `.csv` file and click **Process & Import Employees**.
5. The system validates all rows and shows a summary:
   - **Total Processed**, **Successfully Imported**, and **Failed Rows**.
   - If any rows fail (e.g., duplicate code or invalid date format), click **Download Failed Rows CSV** to see the exact reason for each failure, fix them, and re-upload.

---

## 2c. Exporting Employee Master to Excel (.xlsx / .csv)

To generate a complete, unedited backup or compliance report of all company employees:

1. Go to **Employees** (`/employees`).
2. Click **Export Excel** in the top action bar.
3. The server immediately generates and streams an official OpenXML workbook (`employees_all_details_YYYY-MM-DD.xlsx`):
   - **52 Complete Attributes:** Identity, Date of Birth, Work Anniversary, Department, Designation, Joining Date, Current Gross, Statutory Split (Basic, HRA, PF, ESI, Professional Tax), Bank Details, Emergency Contacts, Shifts, Face Enrolment status, Leave Balances (PL, SL, CL), and Portal Credentials.
   - Preserves all active filters (e.g. if you filter by "Engineering" department, only Engineering staff are exported).
   - A UTF-8 with BOM `.csv` version is also available at `/employees/export.csv`.

---

## 2d. Organization Hierarchy & Team Reassignment

1. **Visual Org Chart** (`/employees/chart`):
   - View your entire reporting chain visually: Managing Director $\rightarrow$ Department Leads $\rightarrow$ Team Members.
   - Click to expand or collapse nodes, and see active headcount per manager.
2. **Bulk Employee Update** (`/employees/bulk-update`):
   - Batch reassign multiple employees to a new **Department** or a new **Shift** in one click.
   - Tick the checkmark next to staff members, select the new target shift or department, and click **Apply Updates**.

---

## 3. The daily attendance rhythm

### HR (2 minutes each morning)

Open the **Dashboard**:

* **Present today / attendance %** — how many are in.
* **Absent** and **not marked** — chase these. "Not marked" at 11 am usually
  means a forgotten scan or someone on leave that was never recorded.
* **Face enrolment pending** — anyone without a face cannot scan; enrol them.
* **Today's scans** — the last few people through the gate, with gate label.

Use **Daily board** to see everyone for a date, with in/out times, worked hours,
late minutes and the source (`face`, `manual`, `leave`). Change the date at the
top to look at any day.

### Correcting a mistake (PagarBook-Style Attendance Editor)

**Daily board or Employee Detail → ✏️ Fix / Edit**:

* *Forgot to scan / HR entry* → Employee + date + Present + check-in/out times.
* **Same-Day Blank Checkout:** If you edit attendance for **today** (an ongoing working day), the Check-out field stays **completely blank** until the employee actually punches out or you enter a manual departure time. It does not pre-fill fictitious end times.
* **Dynamic Form Dropdowns:**
  * Selecting **Absent** or **Leave** automatically clears and locks Check-in and Check-out inputs to prevent invalid working hours.
  * Selecting **Half day** activates the Leave Deduction selector so a 0.5-day leave can be cleanly deducted from their balance.
* *Wiping an entry* → Use **Clear** on that row to remove accidental records.

Every manual change is stamped `manual` and written to the audit log, so you can
always see who changed what.

### The gate device

The gate login shows the camera and nothing else: no counters, no list of who
scanned before. Training is one line: *tap the screen, look at the camera, wait for
the green tick.*

**Scan mode** (Settings → Gate scanner mode):
* **Tap** (default) — the camera is off until someone taps the screen, which saves
  the tablet's battery. After a tap it shows *Verifying identity…*, tries up to
  three frames (about 3 seconds), shows the result and switches the camera off.
* **Continuous** — the camera stays on and scans every ~1.4 s. Use it for the
  morning rush when a queue forms.

**Confirmation** (Settings → Gate confirmation card):
* **Full** (default) — a full-screen card for 3.5 seconds: green tick, **IN** or
  **OUT**, initials, name, code, designation, department, time and date, and a
  pill such as *Late 31 min · ₹50 fine*. Tap the card to dismiss it early.
* **Anonymous** — only the green tick, IN/OUT and the time; the name is never sent
  to the gate device.

The first scan of the day is IN, the second is OUT, any later scan says *Already
done today*.

* Green **✓ IN** — they are marked in. Nothing else to do.
* Green **✓ OUT** — they are marked out.
* Amber **! Already scanned** — they are standing in front of the camera too
  long; ask them to step aside for a moment.
* Amber **! No face found** — step into the oval, better light, remove the mask.
* Red **✕ Not recognised** — either they are not enrolled, or the enrolment photo
  was poor. Re-enrol them from the HR console.
* Red **✕ Scanner offline** — call the administrator; HR can still mark
  attendance manually meanwhile.
* The small dot in the top bar shows the scanner state (green = healthy,
  amber = face service unreachable).

The two round buttons are all the controls: **Flip** (front / rear camera) and
**Sound** (beep on / muted). **⏏** in the top bar signs the gate device out.

> Employees who sign in with their own login and open the gate page get a
> *Not allowed* (403) page: the scanner belongs to the gate device and HR only.

---

## 4. Leave and half days

**Leave → Apply leave for an employee**

| Field | Notes |
|---|---|
| Employee | pick from the list |
| Leave type | **Paid / Sick / Casual** — paid, and they reduce the leave balance. **Unpaid** — reduces that month's salary (loss of pay). |
| From / To | the same date for one day; a range for many |
| **Half day** | tick for a single 0.5-day (bank work, doctor in the morning) |
| Reason | short note, appears in the record |

Click **Apply leave**. The attendance calendar is updated immediately, and
weekly offs or holidays inside the range are **skipped** — the confirmation tells
you exactly which dates were skipped and which were charged. Only charged days
reduce the balance; a day the person actually worked is never charged.

* **Leave balance** (bottom table): accrued = months of service × 1.5 (adjustable
  in Settings) − paid leave taken. Unpaid leave is shown separately and does not
  touch the balance.
* **Paid, sick and casual leave cannot exceed what is available** (earned and
  unused, minus requests still waiting). Tick *Allow beyond the leave balance*
  to override — the override is recorded in the audit log.
* **Overlapping leave is refused** — cancel or edit the existing leave first.
* **Half day**: the person works one half. If they scan at the gate that day the
  scan times are kept and the day stays a *paid* half day.
* To undo: **Cancel** on the leave row. Only the days that leave created are
  removed; a worked day it was laid over goes back to present.
* Overwriting a leave day by hand (or approving a correction for it) asks you to
  confirm first, and then gives that day back to the balance.
* **Holidays**: add them here (or in Settings) so they are not counted as working
  days anywhere.

---

## 4b. Approving leave that employees request themselves

Employees can request leave from their own login (`/me/leave`). Those arrive as
**pending** and change nothing until you decide:

1. Open **Leave** — a highlighted card at the top lists everything waiting,
   with the person, type, dates and reason.
2. **Approve** → the days are written into the attendance calendar immediately
   (weekly offs and holidays inside the range are skipped, and the confirmation
   tells you which dates were skipped). Payroll will treat them as paid leave.
3. **Reject** → nothing is written; the employee sees "rejected" on their page.

An employee can withdraw their own request while it is pending. Once approved,
only HR can cancel it — that also restores the attendance days.

### Giving someone their portal login

**Employees → (person) → Employee portal → Create portal login.** The username is
their employee code in lower case (`FITS001` → `fits001`). The form shows a
suggested password — copy it before you click, because it is never shown again.
Share it privately; they can change it later, and you can reset it any time from
the same card (or disable the login when someone leaves).

Bulk option for a whole team, from the server:
`./.venv/bin/python3 cli.py ess --missing-only`

### What employees can see

Only their own record: today's status, their month, their payslips and their
leave balance. They cannot see anybody else's attendance, the payroll screen, or
the gate scanner.

## 4c. Noticeboard, emails and payslip dispatch

**Post a notice** — *Noticeboard* in the sidebar. Write the title and message, pick a tone
(info / success / warning / urgent), choose who sees it (everyone / employees / HR), and
tick **Email everyone** if you want it in their inbox too. It appears immediately on the
HR dashboard and on every employee's portal. Pin important ones; set *Hide after* to make
it expire by itself.

**See what was sent** — *Notifications*. Every message is listed with its state:
*waiting* (queued), *sent*, or *failed* with the reason. Three useful buttons:
**Send queued now**, **Retry failed**, and **Send a test** to check your SMTP details.

**Email payslips** — *Payroll → pick the month*. A payslip can only be emailed once the
run is **finalised** (draft figures can still change). Then press **✉️ Email payslips**:
one email per employee with the **PDF attached**, skipping anyone with no email address.
Each row also has a **PDF** button for a single download.

> Delivery note: until your SMTP details are entered, every "email" is written to
> `data/outbox/` on the server instead of being sent — handy for testing. Ask your
> administrator to configure `HRMS_SMTP_*` for real delivery.

## 4d. Approving profile and bank-detail changes

Employees can request changes to their phone, email, address, emergency contact and
**bank details** from their own portal. These arrive in **Profile changes**:

1. Review the *current* value against the *requested* value.
2. **Approve** → the employee record is updated on the spot, and the employee is emailed.
3. **Reject** → nothing changes; the employee sees the rejection.

Bank details never change silently — every approval records who did it and when, which is
exactly what you want if a salary transfer is ever disputed.

## 4e. Documents, assets and expense claims

**Document vault** — *Documents*. Pick the employee, the document type (Aadhaar, PAN, offer
letter, contract, resume, other), attach the file and upload. Press **Verify** once you have
checked it. Employees can upload their own from *My documents*; you see everything.
Only PDF/JPG/PNG/WebP up to 8 MB are accepted — the server checks the file's contents, not
its name, so a renamed `.exe` is refused. **Delete** removes the file from disk as well as
the record; do that when someone leaves.

**Assets** — *Assets*. Add each item with a tag (`FITS-LAP-001`), name, category, serial
and cost. **Assign** it to a person; a second assignment is refused until it is returned.
Use the tag link to see the full assignment history. Employees see their own at *My assets*.

**Expense claims** — employees submit from *My expenses* with an optional receipt photo.
They arrive under *Expense claims*: **Approve** or **Reject**. Approved totals are shown at
the top so you know what to reimburse. Pay approved claims with the next payroll run.

## 4f. Field staff attendance (GPS)

**Who may mark attendance from a phone** — Settings → *Employee self-punch*:

| Mode | Meaning |
|---|---|
| **Disabled** (default) | gate kiosk only; the *Field attendance* menu is hidden |
| **Geofence only** | from a phone, but only inside a field location's radius |
| **Always allowed** | from a phone, anywhere; the location is still recorded when the phone shares it, otherwise the punch is labelled *Remote* |

Override it for one person on their **Edit** page (*Where can they mark attendance?*):
e.g. keep the company on *Disabled* and set your two field technicians to *Geofence only*.
*Use company setting* follows the global mode.

> Upgrading from an older version? The default is now **Disabled**, so field staff
> lose phone attendance until you choose *Geofence only* globally or per person.

With *Geofence only*:

1. **Set up the places** — *Field locations*. Add each site with a radius (200–300 m is
   sensible; too tight and GPS drift blocks honest people). "Use my current position" fills
   the coordinates from your own phone or laptop.
2. **The employee** opens *Field attendance* on their phone, allows location access, picks
   check-in or check-out, optionally adds a selfie, and presses **Mark attendance**.
3. **The server** measures the distance. Inside the radius → attendance is marked and tagged
   as a field check. Outside → nothing is marked, and the attempt is logged with the distance.
4. **Review** — the *Field locations* page lists today's checks with distance and result.

> Geo-fencing is a convenience control, not proof of presence: a phone's location can be
> faked. Every check stores coordinates, accuracy, distance and selfie so you can review
> anything suspicious.

## 5. Payroll

**Payroll → pick the month → Generate payroll**

Before you generate, close the month's exceptions: every unmarked working day in
the past becomes **absent**, which is charged as loss of pay. Check the
**Monthly register** first — that grid is the whole month at a glance
(P present · ½ half day · L leave · A absent · W week off · H holiday).
The payroll page also lists every **unmarked working day** per employee (with
links to the daily board) until the run is finalised.

* **Generate payroll** computes one payslip per active employee:
  `per day = monthly gross ÷ basis days` (calendar days, or a fixed 26 — set in
  Settings), then `earned gross = gross × days employed ÷ days in month − LOP days × per day`.
  * **LOP days** = absent + unpaid leave + ½ for every half day without paid leave
    + the late-mark penalty (only in the *count* late policies, see below).
  * **Late arrival fines** — the month's fines are a separate deduction line on the
    payslip, PDF and bank CSV, never more than the month's pay can carry.
  * **Joined or left mid-month** — only the days from joining to the last working
    day are paid (the register shows the other days as `–`).
  * **A raise that starts mid-month** is paid at the old rate up to the day
    before and at the new rate from that day.
  * **PF / ESI** follow the wages actually earned: either the amounts on the
    salary structure, pro-rated, or — with *PF / ESI: Calculate* — 12 % of basic
    (₹15,000 ceiling) and 0.75 % ESI while gross is within ₹21,000.
  * **Approved expense claims** are added to the next payslip as a reimbursement
    and are marked paid when the run is finalised (or use *Mark paid* on the claim).
  * Net pay is rounded to the rupee.
* **A month that has not started cannot be generated.** The running month can be
  drafted (it shows *Provisional*), but it can only be finalised from its last day
  — change *Finalise payroll from day* in Settings if you pay earlier.
* **Adjust** any payslip for **bonus / incentive**, **salary advance recovered**,
  **other deduction** and **income tax (TDS)**, plus a note that prints on the
  payslip. Net pay updates immediately and can never go below zero.
  **Recalculate draft** keeps these adjustments; tick *Reset adjustments* to start clean.
* Once a month is **finalised**, its attendance, leave and holidays are locked.
  Reopen the run to correct anything. Employees only see finalised payslips.
* **TDS** is filled in automatically from the employee's tax profile — see 5b.
* **Finalise** locks the numbers (no more recalculation) — do this once HR and
  the accountant agree.
* **Mark as paid** freezes the run for good. If you find a mistake after
  finalising but before paying, use **Reopen**. Only a draft run can be deleted.
* **⬇️ Bank CSV** exports one row per employee — the file an accountant or the
  bank upload needs.
* Each row has a **Payslip** link: a clean printable page (print or *Save as
  PDF*) with earnings, deductions, net pay and signature lines.

Repeat every month. Past runs stay in the list with their status, so you always
know which months are done.

## 5b. Income tax (TDS) and Form 16

**Income tax / TDS** in the sidebar lists every active employee for the
financial year: regime, declared investments, projected tax, confirmed TDS and
what payroll has deducted so far.

1. Employees open **My tax**, pick the old or new regime, enter rent, and
   declare 80C / 80CCD(1B) / 80D / 80TTA / 80E / 24(b) amounts with a proof.
2. You **Verify** or **Reject** each declaration (from the register, or the
   employee's tax page).
3. Open an employee and **Confirm TDS** with your CA's annual figure, or use
   **Import CA's TDS schedule** with one `code,annual_tds[,taxable_income]`
   line per employee. Write amounts as `150000` or quote them (`"1,50,000"`).
   You see a preview first; the sheet is applied all-or-nothing.
4. Every payroll run then deducts *(confirmed − already deducted this FY) ÷
   months left*, so a figure confirmed mid-year is still fully recovered by March.
5. **Form 16** (Part B annexure) prints from the employee's tax page — and from
   the employee's own **My tax** page — once TDS is confirmed.

The slab calculation shown on screen is a projection only; payroll and Form 16
use the confirmed figure.

## 5c. All Payslips Hub, Templates, Numbering & Verification

* **All Payslips (`/payslips`):** Search, filter (period, department, status, template), sort,
  and paginate across every generated payslip in the company.
* **Payslip Settings & Templates (`/payslips?tab=settings`):**
  - Create, edit, duplicate, or delete multiple payslip templates and mark one as **Default**
    (all new payroll runs automatically use the Default template).
  - Each template independently controls: **Company Logo** upload, **Show logo / org name**,
    **Generated & Downloaded IST timestamps**, **PF / ESI / PT** visibility, **TDS** visibility,
    **Deduction notes & breakdown explanations**, **Attendance summary & 7-column calendar**
    (`P/A/½/L/W/H/F` legend), and **Verification code**.
  - **Payslip Numbering & Sequence:** Configure custom number formats using `{SEQ}`, `{SEQ:4}`,
    `{YYYY}`, `{YY}`, `{MM}`, `{FY}`, `{EMP}` and control the next sequence number.
* **Verify Payslip (`/verify-payslip`):** Enter any Payslip No. (also accessible via the
  **Verify Payslip** quick-search button on `/employees`) to verify authenticity (`Valid ·
  Finalized`, `Draft`, `On Hold`, or `Not Found`) without exposing salary figures.
* **Retention Funds (`/payroll/retention`) & Deductions (`/deductions`):** Track salary
  retention fund balances and sync attendance late fines into monthly deductions.

---

## 6. Settings you will want to change in week one

**Settings → Attendance & payroll rules** (each row saves independently):

| Setting | What it does |
|---|---|
| Organisation name | shown in the header and on payslips |
| Shift start | scans after start + grace are marked **late** |
| Late grace (minutes) | how late is still "on time" (default 15) |
| Half-day threshold (minutes) | worked less than this on a full day → half day (default 240 = 4 h) |
| Payroll basis | calendar days in the month, or a fixed **26** |
| Paid leave accrual / month | 1.5 days by default; drives the leave balance |
| Notice period (days) | default notice for resignations; shortfall is recovered in the F&F unless waived |
| Weekly off days | tick every day that is always off — e.g. Sat + Sun for a 5-day week (default Sunday) |
| Alternate Saturdays off | e.g. `2,4` for 2nd & 4th Saturday off (only when Saturday is otherwise working) |
| Late policy | **Tiered fines** (default) · **Late-mark count** (the old "every N late marks = ½ day") · **Both** · **None** |
| Late slab 1 / 2 (minutes, ₹) | up to 15 min past grace → ₹50; anything later → ₹100 (defaults) |
| Automatic half day after (minutes) | counted from **shift start**: 60 → arriving at 10:30 or later on a 09:30 shift is a half day with no fine. 0 = off |
| Late marks per half-day LOP | used by the *count* and *both* policies: every N late marks costs half a day. **0 disables it.** |
| Gate scanner mode / confirmation card | see *The gate device* |
| Employee self-punch | see *Field staff attendance* |
| Missing punch policy | `absent` (1.0 LOP, default), `half_day_lop` (0.5 LOP), or `none` for past days with missing IN/OUT |
| On-leave punch policy | `auto_reverse` (default) auto-cancels/adjusts approved leave if the employee punches in |
| Payslip auto-send (WhatsApp / Email) | `no` (default) or `yes` — controls automatic dispatch when payroll is finalised |
| Currency symbol | used on payroll screens and payslips |

With the defaults and a 09:30 shift: 09:44 on time · 09:52 ₹50 · 10:10 ₹100 ·
10:31 half day. Fines and half days apply at the gate, on field punches and when
HR enters a check-in time by hand. Changing the policy does not touch finalised
months; a draft month picks it up on **Recalculate draft**.

Also on this page: **Logins** (add one per gate, change passwords, disable),
**Holidays**, **Email delivery** (with a *Send test email* button to check
SMTP), and the **Face service** panel that tells you whether face recognition
is reachable. The dashboard shows a live green/red dot for the face service and
for each gate kiosk (offline after ~75 s without a check-in).

---

## 6b. Logins and security

* After **5 wrong passwords in 10 minutes** a username is locked for 10 minutes.
* Disabling a login, changing its password, or marking the employee **inactive**
  signs that person out everywhere immediately. *Sign out everywhere* (Settings →
  Logins → Manage) does the same on demand. Gate devices stay signed in for 7 days.
* Give every HR login an **email address** (Settings → Logins → Manage): leave,
  correction, profile-change and resignation alerts go to all of them.
* An employee who is on a finalised payslip cannot be deleted — mark them
  inactive instead. Deleting removes their files and face template.

## 7. Everyone leaves eventually — exits and full & final

**Exits & F&F** in the sidebar handles the whole exit.

1. The employee resigns from **Resignation** in their portal (or you use
   **Record an exit** for terminations, retirements or paper resignations).
2. Open the exit, confirm the **last working day** and notice period, and tick
   **Waive notice shortfall** if you agree to an early release. Accepting creates a
   clearance checklist (assets, ID card, system access, knowledge transfer, exit
   interview, no-dues).
3. The **Full & final statement** updates live while they serve notice:
   salary up to the last day (unless that month's payroll already paid it),
   leave encashment, gratuity (from 4 years 240 days of service), approved
   expense claims, less PF/ESI/PT, unserved notice and unreturned assets. Add
   other earnings or deductions under **Adjust settlement**.
4. Tick every checklist item, then **Settle F&F**. The figures are frozen, the
   employee is marked inactive and their portal login is closed. Print the
   **Statement** for signatures.
5. Remove their face enrolment from the employee page. Use **Delete employee
   permanently** only when you are sure — it removes all their history.

## 7b. Attendance corrections (regularization)

Employees who missed a punch use **Request correction** at the top of **My
attendance** (date within the last 60 days, actual in/out time and a reason).
Every day shows how it was marked — *Gate scanner*, *Field (GPS)*, *Marked by
HR*, *Corrected on request* or *Leave* — the same wording HR sees on the daily
board and the register. Requests arrive under **Regularizations**
with a badge in the sidebar. **Approve** writes the corrected attendance; tick
several rows to approve or reject in bulk. A day inside a finalised or paid
payroll month cannot be changed until you reopen that run.

## 7c. Performance appraisals

1. **Appraisals → New review cycle**: name, review period and the common goals
   (one per line, weight after a pipe: `Quality of work | 30`).
2. **Launch cycle** creates a review for every active employee. You can add
   individual goals per person.
3. Employees score each goal 1–5 under **Appraisal** in their portal and submit.
4. Open each review, give your 1–5 score per goal and feedback. The final rating
   defaults to the weighted score (override it if needed); add a recommended
   increment and **Complete review**. The employee then sees their rating.
5. **Close cycle** once every review is completed.

---

## 8. When something looks wrong

| Symptom | What to check |
|---|---|
| Someone's scan does not register | Are they **active**? Is a face enrolled (green badge)? Is today marked as leave? |
| A scan shows a different name | Two enrolments may hold the same face — re-enrol both people from fresh photos, and check the audit log for the similarity score |
| Times look wrong (04:30 instead of 10:00) | the server timezone (`HRMS_TZ`, default Asia/Kolkata) |
| Payroll shows more LOP days than expected | unmarked working days in the past count as absent — fix them on the Daily board and **Recalculate draft** |
| The gate says "Scanner offline" | the Face API service is down; HR can mark attendance manually meanwhile. Then call the administrator |
| Nothing at all loads | the server is down or the URL changed — try `/healthz` and call the administrator |
| "Page not found" | you may be signed in as **gate** on that device; the kiosk login only reaches the scanner |

Keep this rule in mind: **the gate is convenience, not proof.** If a scan is
disputed, the audit log and the manual-correction trail are the record of truth,
and HR has the final word.

---

## 9. Shift Management & Office Timings

1. **Company Shift Timings** (**Settings → Attendance & payroll rules**):
   - Set the standard office start time (e.g. `10:00 AM`), end time (e.g. `06:30 PM`), and late grace period (e.g. `15 minutes`).
   - Changing the organization shift automatically updates the default shift in the database in real-time.
2. **Multiple Shifts & Shift Master** (**Settings → Shift Management**):
   - Create additional shifts for different departments (e.g., *Morning Shift 07:00 - 15:30*, *Night Shift 22:00 - 06:30*).
   - Set custom grace periods and half-day thresholds per shift.
   - Any shift can be set as the Organization Default.
3. **Assigning Shifts to Employees**:
   - On the Employee Profile, select their designated shift under Job Details.
   - Or use **Employees → Bulk Update** (`/employees/bulk-update`) to batch-assign shifts to multiple staff members simultaneously.

---

## 10. Floating "Ask HR" Assistant

An assistant is available via the floating maroon button at the bottom-right of every screen (`Ask HR`). It matches keywords in English or Hinglish, does not use an LLM, and says so when it does not know an answer:

* **For Employees:**
  - *"How many casual leaves do I have left?"*
  - *"Did my punch register this morning?"*
  - *"What is our company late arrival policy?"*
* **For HR Admins:**
  - *"Who arrived late today?"*
  - *"Show me headcount in Engineering."*
  - *"What are the current shift timings?"*

Answers come from live records and include links to the relevant page. Employees only ever see their own data, and only HR can ask about other people. The assistant changes nothing and sends nothing to an outside service.

---

## 11. WhatsApp Integration & Real-Time Alerts

The HRMS integrates with **WAHA** to dispatch real-time WhatsApp notifications to employees and HR.

### A. Connecting / Linking WhatsApp
1. Navigate to **Settings → WhatsApp Integration** (`/settings#whatsapp`).
2. If the session is disconnected, a dynamic QR code will be displayed on the screen.
3. Open WhatsApp on your official company/HR phone:
   - Go to **Linked Devices** → **Link a Device**.
   - Point the camera at the QR code displayed in the HRMS.
4. Once scanned, the status instantly turns green (**Connected**) and shows your phone number, connected name, and device battery level.
5. You can unlink or reconnect the device anytime with the **Unlink Device** button.

### B. Configuring HR Direct Alerts
In **Settings → WhatsApp Integration**, enter your **HR WhatsApp Phone** (e.g. `+91XXXXXXXXXX`):
- **Morning HR Digest (9:30 AM):** Receive a concise summary of today's attendance directly on WhatsApp (Present count, Late arrivals, On Leave, Not marked).
- **Loan Requests:** Receive immediate WhatsApp alerts when an employee submits a new loan or salary advance.
- **Leave Requests:** Receive direct alerts when staff apply for leave.

### C. Automated Employee Alerts
Employees receive instant WhatsApp confirmations (provided their phone number is entered on their profile):
- **Punch-in & Check-out:** Time of arrival/departure and total hours worked.
- **Monthly Payslips:** Automated dispatch of salary payslip with the PDF attached directly in WhatsApp.
- **Leave & Loan Decisions:** Instant notifications when their leave or loan request is approved or rejected.
- **Celebrations:** Automated personalized birthday and work anniversary greetings on their special day.

---

## 12. Loans & Salary Advances Management

Manage personal loans and short-term advances with structured monthly EMI recovery:

### A. Employee Application (`/me/loans`)
1. Employees navigate to **Loans & Advances** in their self-service portal.
2. Click **Apply for Loan / Advance**, select the type (`Salary Advance` or `Personal Loan`), enter the requested amount, desired monthly EMI, and reason.
3. Submitting triggers in-app push, confirmation email, and WhatsApp confirmation to the applicant, plus immediate alerts to HR.

### B. HR Review & Approval (`/loans`)
1. HR reviews pending requests under **Loans & Advances** (`/loans`).
2. Review the applicant's tenure, existing advances, and proposed EMI.
3. Actions available:
   - **Approve:** Activates the loan and begins the EMI schedule.
   - **Disburse:** Direct record of disbursement to the employee.
   - **Reject:** Declines the request with an optional reason note.
   - **Close / Settle:** Marks the loan as fully recovered or settled early.
4. Every decision automatically dispatches multi-channel notifications (In-App Push + Email + WhatsApp) to the employee.
5. Active loan EMIs are reflected under the **Salary Advance** deduction column in monthly payroll.

---

## 13. Android Mobile App, Voice Alerts & Quick Productivity Tools

### A. Android Mobile App (APK) & Lock-Screen Voice Alerts
1. When an employee opens `https://hrms.fakhriitservices.com` in an **Android mobile browser**, a **Download APK** card appears automatically on `/login` and `/me` (hidden inside the installed app and on desktop/iOS).
2. Installing and signing into the **Fakhri HRMS** Android app enables:
   - **Lock-screen spoken voice notifications** for check-in/check-out, HR attendance updates, leave approvals/rejections, payslips, and Noticeboard announcements (respects Silent/Vibrate mode and active phone calls).
   - **Bell controls:** Tap the Bell icon (`🔔`) for **Test**, **Voice: ON / OFF**, and **Clear all**.

### B. Employee Salary Privacy Toggle (`/me` & `/me/payslips`)
- Salary figures on `/me` and `/me/payslips` are **masked by default (`₹••••••`)** on every login/load.
- Employees tap the **Eye (`👁`)** button to reveal or hide their Net Pay and Monthly Gross.

### C. Gate Kiosk Split Confirmation, Celebrations & Voice (`/kiosk`)
- Successful scans show a split confirmation screen (centered employee photo on top, crisp white details panel below) and speak a short confirmation (*"Welcome \<Name\>, checked in"* / *"Goodbye \<Name\>, checked out"*).
- On an employee's **Birthday, Wedding Anniversary, or Work Anniversary**, the kiosk launches a celebratory **fireworks animation**, displays a wishing banner, and includes the wish in both the kiosk voice and the employee's mobile push notification.

### D. HR Speed Tools (`Cmd+K`, Bulk Leave & Setup Checklist)
- Press **`Cmd+K` / `Ctrl+K`** (or `/`) anywhere to jump to any page or search employees by name, code, or department.
- On **Leave → Pending Approvals**, select multiple requests with checkboxes to **Approve selected** or **Reject selected** in one click.
- On any active employee's profile (`/employees/{id}`), a **Setup checklist** highlights missing Salary, Face enrolment, Portal login, or Bank details.
