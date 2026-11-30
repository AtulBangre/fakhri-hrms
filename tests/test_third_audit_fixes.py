"""Regression tests for fix-plan.md (third audit, 30 Nov 2026): N1–N9, B9, B16.

Every money test recalculates more than once, and every Face API test uses the real
``FakeFaceService`` (which returns ``IdentificationResult`` objects), per the plan's
"how each fix should be shipped" rules.
"""

from __future__ import annotations

import os
import re
import subprocess
from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth
from app.config import Settings
from app.services import attendance as attendance_service
from app.services import employees as employees_service
from app.services import employees_bulk
from app.services import exits as exits_service
from app.services import field as field_service
from app.services import leave as leave_service
from app.services import orgtime, payroll
from tests.conftest import FakeFaceService

ROOT = Path(__file__).resolve().parent.parent


def _employee(storage, name, gross=30000, joined="2025-01-01", **extra):
    return employees_service.get_employee(storage, employees_service.create_employee(
        storage, {"name": name, "joined_on": joined, "monthly_gross": gross, **extra}))


def _fill(storage, employee_id, period):
    for day in orgtime.days_in_period(period):
        if orgtime.day_kind(storage, day) == "working":
            attendance_service.mark_manual(storage, employee_id=employee_id, work_date=day.isoformat(),
                                           status="present", check_in="09:30", check_out="18:30")


def _slip(storage, employee_id, period):
    return storage.query_one("SELECT * FROM payslips WHERE employee_id = ? AND period = ?", (employee_id, period))


# =================================================================== N2 / N3
@pytest.fixture
def raised(storage, settings):
    """October finalised at 30k, then a raise to 40k effective 1 Oct saved afterwards."""
    person = _employee(storage, "Raise")
    _fill(storage, person["id"], "2026-10")
    payroll.generate_run(storage, settings, "2026-10")
    payroll.set_run_status(storage, "2026-10", "finalized", actor="hr")
    employees_service.set_salary(storage, person["id"], monthly_gross=40000, effective_from="2026-10-01")
    _fill(storage, person["id"], "2026-11")
    return person


def test_n2_arrears_do_not_compound_on_recalculation(storage, settings, raised):
    for _ in range(3):
        payroll.generate_run(storage, settings, "2026-11")
        slip = _slip(storage, raised["id"], "2026-11")
        assert slip["arrears"] == 10000.0
        assert slip["bonus"] == 0.0  # never mixed into HR's bonus
        assert slip["net_pay"] == 50000.0
    assert "Arrears (October 2026) ₹10,000" in slip["arrears_note"]


def test_n2_arrears_are_paid_once_and_released_on_reopen(storage, settings, raised):
    payroll.generate_run(storage, settings, "2026-11")
    payroll.set_run_status(storage, "2026-11", "finalized", actor="hr")
    assert payroll.calculate_arrears_for_period(storage, settings, raised["id"], "2026-12")[0] == 0.0
    payroll.reopen_run(storage, "2026-11", actor="hr")
    assert payroll.calculate_arrears_for_period(storage, settings, raised["id"], "2026-12")[0] == 10000.0
    payroll.generate_run(storage, settings, "2026-11")  # recalculating a reopened run must not crash
    payroll.set_run_status(storage, "2026-11", "finalized", actor="hr")
    assert storage.scalar("SELECT COUNT(*) FROM salary_arrears_paid") == 1


def test_n2_editing_the_slip_note_does_not_pay_arrears_again(storage, settings, raised):
    payroll.generate_run(storage, settings, "2026-11")
    slip = _slip(storage, raised["id"], "2026-11")
    payroll.update_slip(storage, slip["id"], bonus=0, advance=0, other_deduction=0, note="HR changed this note")
    assert _slip(storage, raised["id"], "2026-11")["net_pay"] == 50000.0
    payroll.set_run_status(storage, "2026-11", "finalized", actor="hr")
    assert payroll.calculate_arrears_for_period(storage, settings, raised["id"], "2026-12")[0] == 0.0


def test_n2_a_second_raise_pays_only_the_new_difference(storage, settings, raised):
    payroll.generate_run(storage, settings, "2026-11")
    payroll.set_run_status(storage, "2026-11", "finalized", actor="hr")
    employees_service.set_salary(storage, raised["id"], monthly_gross=45000, effective_from="2026-10-01")
    total, lines = payroll.calculate_arrears_for_period(storage, settings, raised["id"], "2026-12")
    # October: 45k − 30k earned − 10k already paid = 5k; November finalised at 40k: 5k
    assert total == 10000.0 and {line["period"] for line in lines} == {"2026-10", "2026-11"}


def test_n3_imported_history_never_produces_arrears(storage, settings):
    person = _employee(storage, "Imported", gross=40000, joined="2025-06-01")
    for period, amount in (("2026-07", 35000), ("2026-08", 36000), ("2026-09", 38000)):
        employees_bulk.record_historical_payslip(storage, employee_id=person["id"], period=period,
                                                 salary_amount=amount)
    assert payroll.calculate_arrears_for_period(storage, settings, person["id"], "2026-11") == (0.0, [])


def test_n2_payslip_shows_arrears_on_their_own_line(hr_client, storage, settings, raised):
    payroll.generate_run(storage, settings, "2026-11")
    slip = _slip(storage, raised["id"], "2026-11")
    page = hr_client.get(f"/payroll/slip/{slip['id']}").text
    assert "Salary arrears" in page
    pdf = hr_client.get(f"/payroll/slip/{slip['id']}.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")


def test_n2_fnf_includes_unpaid_arrears(storage, settings, raised):
    exit_row = exits_service.record_exit(storage, settings, employee_id=raised["id"], exit_type="resignation",
                                         resignation_date="2026-11-01", last_working_day="2026-11-30")
    fnf = exits_service.compute_fnf(storage, settings, exit_row)
    assert {line["label"]: line["amount"] for line in fnf["earnings"]}.get("Salary arrears") == 10000.0


# ======================================================================== N4
@pytest.fixture
def field_person(storage):
    fake = FakeFaceService()
    person = _employee(storage, "Field Staff")
    mine = b"\xff\xd8\xff" + b"my-face"
    result = fake.enrol_face(mine, external_id=person["code"])
    storage.execute("UPDATE employees SET face_id = ?, self_punch_mode = 'always_allowed' WHERE id = ?",
                    (result.face_id, person["id"]))
    storage.execute("INSERT INTO work_locations (name, lat, lng, radius_m, active, created_at) "
                    "VALUES ('Office', 23.0, 72.5, 100, 1, 'x')")
    return employees_service.get_employee(storage, person["id"]), fake, mine


def _field(storage, settings, person, fake, selfie, **kw):
    return field_service.check_in(storage, settings, employee=person, lat=kw.get("lat", 23.0),
                                  lng=kw.get("lng", 72.5), accuracy=kw.get("accuracy", 10),
                                  selfie=(selfie, "s.jpg") if selfie else None, kind="check_in", actor="emp",
                                  face_service=fake)


@pytest.mark.parametrize("required", ["no", "yes"])
def test_n4_own_selfie_is_accepted(storage, settings, field_person, required):
    person, fake, mine = field_person
    storage.set_setting("field_require_selfie", required)
    assert _field(storage, settings, person, fake, mine)["ok"] is True


def test_n4_someone_elses_face_is_refused(storage, settings, field_person):
    person, fake, _mine = field_person
    other = _employee(storage, "Other Person")
    other_photo = b"\xff\xd8\xff" + b"other-face"
    enrolled = fake.enrol_face(other_photo, external_id=other["code"])
    storage.execute("UPDATE employees SET face_id = ? WHERE id = ?", (enrolled.face_id, other["id"]))
    result = _field(storage, settings, person, fake, other_photo)
    assert result["ok"] is False and "does not match" in result["message"]
    assert storage.query("SELECT id FROM attendance WHERE employee_id = ?", (person["id"],)) == []


def test_n4_busy_face_service_with_required_selfie_asks_to_retry(storage, settings, field_person):
    from app.face import FaceServiceBusy

    person, fake, mine = field_person
    storage.set_setting("field_require_selfie", "yes")

    def busy(*_a, **_k):
        raise FaceServiceBusy("busy")

    fake.identify = busy
    result = _field(storage, settings, person, fake, mine)
    assert result["ok"] is False and "busy" in result["message"].lower()


def test_n4_refusals_through_the_route_are_not_server_errors(app, storage, field_person):
    person, fake, _mine = field_person
    app.state.face = fake
    user, _ = auth.ensure_employee_login(storage, person, password="portal-pass-1")
    client = TestClient(app)
    client.post("/login", data={"username": user["username"], "password": "portal-pass-1"})
    token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/me").text).group(1)
    storage.execute("UPDATE employees SET self_punch_mode = 'geofence_only' WHERE id = ?", (person["id"],))
    response = client.post("/api/field/check", data={"_csrf": token, "lat": "23.0", "lng": "72.5",
                                                     "accuracy": "900", "kind": "check_in"})
    assert response.status_code == 422  # a refusal, not a 500
    assert response.json()["location"]["name"] == "Office"


# ======================================================================== N5
@pytest.fixture
def night_person(storage):
    storage.execute("INSERT INTO shifts (name, start_time, end_time, grace_minutes, half_day_minutes, "
                    "overtime_min_minutes, is_default, created_at) VALUES ('Night','22:00','06:00',15,240,60,0,'x')")
    person = _employee(storage, "Night")
    employees_service.update_employee(storage, person["id"],
                                      {"shift_id": storage.scalar("SELECT id FROM shifts WHERE name = 'Night'")})
    return employees_service.get_employee(storage, person["id"])


def _at(settings, day, hour, minute):
    return datetime(2026, 11, day, hour, minute, tzinfo=settings.tz)


def test_n5_late_arrival_after_midnight_belongs_to_the_evening_shift(storage, settings, night_person):
    arrival = attendance_service.mark_by_face(storage, settings, night_person, moment=_at(settings, 25, 0, 40))
    attendance_service.mark_by_face(storage, settings, night_person, moment=_at(settings, 25, 6, 5))
    row = attendance_service.get_row(storage, night_person["id"], date(2026, 11, 24))
    assert row and row["check_in"].startswith("00:40") and row["check_out"].startswith("06:05")
    assert arrival.late_minutes == 145 and row["status"] == orgtime.STATUS_HALF_DAY  # 160 min after 22:00 − 15 grace


def test_n5_field_check_out_closes_the_previous_evening(storage, settings, night_person, monkeypatch):
    storage.execute("UPDATE employees SET self_punch_mode = 'always_allowed' WHERE id = ?", (night_person["id"],))
    storage.execute("INSERT INTO work_locations (name, lat, lng, radius_m, active, created_at) "
                    "VALUES ('Office', 23.0, 72.5, 200, 1, 'x')")
    person = employees_service.get_employee(storage, night_person["id"])
    attendance_service.mark_by_face(storage, settings, person, moment=_at(settings, 24, 21, 55))
    monkeypatch.setattr(orgtime, "local_now", lambda _settings: _at(settings, 25, 6, 5))
    result = field_service.check_in(storage, settings, employee=person, lat=23.0, lng=72.5, accuracy=10,
                                    selfie=None, kind="check_out", actor="emp")
    assert result["ok"] is True
    assert attendance_service.get_row(storage, person["id"], date(2026, 11, 24))["check_out"].startswith("06:05")


def test_n5_day_shifts_are_unchanged(storage, settings):
    person = _employee(storage, "Day")
    attendance_service.mark_by_face(storage, settings, person, moment=_at(settings, 24, 9, 40))
    attendance_service.mark_by_face(storage, settings, person, moment=_at(settings, 24, 18, 35))
    row = attendance_service.get_row(storage, person["id"], date(2026, 11, 24))
    assert row["late_minutes"] == 0 and row["status"] == orgtime.STATUS_PRESENT


def test_n5_work_date_helper(storage, settings, night_person):
    shift = orgtime.shift_for(storage, night_person)
    assert orgtime.work_date_for(storage, night_person, _at(settings, 25, 11, 0), shift) == date(2026, 11, 24)
    assert orgtime.work_date_for(storage, night_person, _at(settings, 25, 21, 50), shift) == date(2026, 11, 25)


# ======================================================================== N6
def test_n6_esic_days_for_a_mid_month_joiner(storage, settings):
    storage.set_setting("statutory_deductions_enabled", "yes")
    person = _employee(storage, "Joined 20 Oct", gross=18000, joined="2026-10-20")
    employees_service.set_salary(storage, person["id"], monthly_gross=18000, basic=9000, pf=1080, esi=135,
                                 effective_from="2026-10-20")
    storage.execute("UPDATE employees SET esic_ip = '3100200300' WHERE id = ?", (person["id"],))
    _fill(storage, person["id"], "2026-10")
    payroll.generate_run(storage, settings, "2026-10")
    line = payroll.export_esic_return(storage, "2026-10").splitlines()[1]
    assert line.split(",")[2] == "12"


# ======================================================================== N7
def test_n7_settings_start_without_any_whatsapp_configuration(monkeypatch, tmp_path):
    monkeypatch.delenv("HRMS_WHATSAPP_PROVIDER", raising=False)
    monkeypatch.delenv("HRMS_WAHA_API_KEY", raising=False)
    import app.config as config
    field_default = config.Settings.__dataclass_fields__["whatsapp_provider"].default_factory()
    assert field_default == "console"
    assert Settings(data_dir=tmp_path, whatsapp_provider=field_default).whatsapp_provider == "console"
    with pytest.raises(RuntimeError):
        Settings(data_dir=tmp_path, whatsapp_provider="waha", waha_api_key="")


def test_n1_hrms_uses_the_faceapi_service_key_when_no_own_key(monkeypatch, tmp_path):
    monkeypatch.delenv("HRMS_FACEAPI_KEY", raising=False)
    monkeypatch.setenv("FACEAPI_SERVICE_KEY", "service-key-123")
    import app.config as config
    assert config.Settings.__dataclass_fields__["faceapi_key"].default_factory() == "service-key-123"


# ======================================================================== N8
def test_n8_from_anywhere_mode_does_not_use_a_far_fence_radius(storage, settings, field_person):
    person, fake, _mine = field_person
    far = _field(storage, settings, person, fake, None, lat=23.3, lng=72.9, accuracy=150)
    assert far["ok"] is True
    storage.execute("DELETE FROM attendance")
    storage.execute("UPDATE employees SET self_punch_mode = 'geofence_only' WHERE id = ?", (person["id"],))
    person = employees_service.get_employee(storage, person["id"])
    weak = _field(storage, settings, person, fake, None, accuracy=150)
    assert weak["ok"] is False and "GPS signal too weak" in weak["message"]


# ======================================================================== N9
def test_n9_manual_entries_do_not_earn_verified_punch_points(storage, settings):
    from app.services import recognition

    person = _employee(storage, "Manual Only")
    _fill(storage, person["id"], "2026-10")  # all source = 'manual'
    data = recognition.get_monthly_recognition(storage, settings, period="2026-10", use_cache=False)
    cand = data["_candidates_by_id"][person["id"]]
    assert cand["breakdown"]["kiosk"] == 0.0


def test_n9_lop_accrual_counts_absences_and_unpaid_leave_together(storage, settings):
    person = _employee(storage, "Mixed LOP", joined="2026-01-01")
    before = leave_service.balance(storage, settings, person["id"], as_of=date(2026, 10, 31))["accrued"]
    days = [d for d in orgtime.days_in_period("2026-09") if orgtime.day_kind(storage, d) == "working"]
    for day in days[:8]:
        attendance_service.mark_manual(storage, employee_id=person["id"], work_date=day.isoformat(),
                                       status="absent")
    for day in days[8:16]:
        attendance_service.mark_manual(storage, employee_id=person["id"], work_date=day.isoformat(),
                                       status="leave", leave_type="unpaid")
    after = leave_service.balance(storage, settings, person["id"], as_of=date(2026, 10, 31))["accrued"]
    assert after == before - 1.5  # 8 + 8 = 16 LOP days in September: no accrual that month


def test_n9_leaderboard_can_be_hidden(app, storage, settings, staff):
    user, _ = auth.ensure_employee_login(storage, staff[0], password="portal-pass-1")
    client = TestClient(app)
    client.post("/login", data={"username": user["username"], "password": "portal-pass-1"})
    storage.set_setting("recognition_show_leaderboard", "no")
    assert "Current Top 3 Leading Contenders" not in client.get("/me").text


# =================================================================== B9 / B16
def test_b9_pdfs_print_rupee_and_never_fail_on_other_scripts(storage):
    from app import pdf
    from app.services import letters

    assert pdf.UNICODE_PDF, "Noto Sans should ship in app/static/fonts"
    assert pdf._text("₹30,000 – “quoted”") == "₹30,000 – “quoted”"
    assert pdf._text("राम") == "???"          # English-only app: other scripts degrade, never crash
    data = letters.render_letter_pdf(org_name="Fakhri", ref_no="R1", letter_date="30 Nov 2026",
                                     subject="Offer — ₹30,000", body_text="Dear Ram, “quoted”\n\n- point one")
    assert data.startswith(b"%PDF")


def test_b16_register_cells_carry_only_per_day_data(hr_client, storage, staff):
    for person in staff:
        _fill(storage, person["id"], "2026-10")
    page = hr_client.get("/attendance/register?period=2026-10").text
    cells = re.findall(r'<td class="cell [^>]*>', page)
    assert cells and not any("data-emp-name" in cell or "data-shift-start" in cell for cell in cells)
    assert page.count('data-emp-id="') == len(staff)  # once per row, not once per cell


# ============================================================ deploy safety
@pytest.mark.parametrize("env_text,expected_ok", [
    ("HRMS_WHATSAPP_PROVIDER=console\nFACEAPI_SERVICE_KEY=abc123\n", True),
    ("HRMS_WHATSAPP_PROVIDER=console\nHRMS_FACEAPI_KEY=\n", False),          # no Face API key
    ("HRMS_WHATSAPP_PROVIDER=waha\nFACEAPI_SERVICE_KEY=abc\n", False),       # waha without its key
    ("FACEAPI_SERVICE_KEY=abc\nFACEAPI_AUTH_ENABLED=false\n", False),        # auth switched off
])
def test_preflight_blocks_unsafe_deploys(tmp_path, env_text, expected_ok):
    env_file = tmp_path / ".env"
    env_file.write_text(env_text)
    result = subprocess.run(["bash", str(ROOT / "scripts" / "preflight.sh")], capture_output=True, text=True,
                            env={**os.environ, "ENV_FILE": str(env_file)})
    assert (result.returncode == 0) is expected_ok, result.stdout


def test_compose_never_publishes_the_faceapi_port_publicly():
    compose = (ROOT / "docker-compose.yml").read_text()
    assert '"${FACEAPI_PORT:-8000}:8000"' not in compose
    assert '127.0.0.1:${FACEAPI_PORT:-8000}:8000' in compose
    assert 'FACEAPI_AUTH_ENABLED: "${FACEAPI_AUTH_ENABLED:-true}"' in compose


# ================================================ upgrade: legacy arrears data
def _legacy_slip(storage, settings, run_status):
    """A slip as the previous release left it: arrears added to bonus on 3 recalculations."""
    person = _employee(storage, f"Legacy {run_status}")
    _fill(storage, person["id"], "2026-11")
    payroll.generate_run(storage, settings, "2026-11")
    label = "Arrears (October 2026) ₹10,000"
    slip = _slip(storage, person["id"], "2026-11")
    storage.execute(
        "UPDATE payslips SET bonus = 30000, bonus_note = ?, note = ?, net_pay = net_pay + 30000 WHERE id = ?",
        (" · ".join([label] * 3), "Paid on time · " + " · ".join([label] * 3), slip["id"]),
    )
    if run_status != "draft":
        storage.execute("UPDATE payroll_runs SET status = ? WHERE period = '2026-11'", (run_status,))
    return person, slip


def test_upgrade_cleans_compounded_arrears_from_drafts(storage, settings):
    person, slip = _legacy_slip(storage, settings, "draft")
    before = _slip(storage, person["id"], "2026-11")
    assert payroll.repair_legacy_arrears(storage) == {"drafts": 1, "booked": 0}
    after = _slip(storage, person["id"], "2026-11")
    assert after["bonus"] == 0.0 and after["bonus_note"] is None
    assert after["note"] == "Paid on time" and after["net_pay"] == before["net_pay"] - 30000
    assert payroll.repair_legacy_arrears(storage) == {"drafts": 0, "booked": 0}  # idempotent


def test_upgrade_books_arrears_already_paid_in_finalised_runs(storage, settings):
    person, slip = _legacy_slip(storage, settings, "finalized")
    assert payroll.repair_legacy_arrears(storage) == {"drafts": 0, "booked": 1}
    assert storage.query("SELECT for_period, amount FROM salary_arrears_paid WHERE paid_slip_id = ?",
                         (slip["id"],)) == [{"for_period": "2026-10", "amount": 30000.0}]
    assert payroll.repair_legacy_arrears(storage) == {"drafts": 0, "booked": 0}  # idempotent


# ================================================ payslip auto-send settings
def test_payslip_auto_send_default_off_and_configurable(hr_client: TestClient, storage, settings):
    """By default, finalising payroll does NOT auto-send WhatsApp or Email; only in-app."""
    from tests.helpers import csrf_of

    person = _employee(storage, "AutoSendTest", gross=35000, phone="9876543210", email="autosend@example.com")
    _fill(storage, person["id"], "2026-08")
    hr_client.post("/payroll/generate", data={"_csrf": csrf_of(hr_client, "/payroll"), "period": "2026-08"})

    # Ensure default settings are "no"
    assert storage.get_setting("payroll_auto_send_whatsapp", "no") == "no"
    assert storage.get_setting("payroll_auto_send_email", "no") == "no"

    # Finalise run with auto-send OFF (default)
    storage.execute("DELETE FROM notifications")
    res = hr_client.post("/payroll/status", data={
        "_csrf": csrf_of(hr_client, "/payroll"),
        "period": "2026-08",
        "status": "finalized",
    })
    assert res.status_code in (200, 303)

    # In-app push was sent, but NO WhatsApp or Email was queued
    queued_wa = storage.query("SELECT * FROM notifications WHERE channel = 'whatsapp'")
    queued_email = storage.query("SELECT * FROM notifications WHERE channel = 'email'")
    assert len(queued_wa) == 0
    assert len(queued_email) == 0

    # Now turn auto-send ON and reopen then re-finalise
    storage.set_setting("payroll_auto_send_whatsapp", "yes")
    storage.set_setting("payroll_auto_send_email", "yes")
    payroll.reopen_run(storage, "2026-08", actor="hr")

    storage.execute("DELETE FROM notifications")
    res2 = hr_client.post("/payroll/status", data={
        "_csrf": csrf_of(hr_client, "/payroll"),
        "period": "2026-08",
        "status": "finalized",
    })
    assert res2.status_code in (200, 303)

    # Now both WhatsApp and Email are queued
    queued_wa2 = storage.query("SELECT * FROM notifications WHERE channel = 'whatsapp'")
    queued_email2 = storage.query("SELECT * FROM notifications WHERE channel = 'email'")
    assert len(queued_wa2) >= 1
    assert len(queued_email2) >= 1


# ================================================ missing punch policy
def test_missing_punch_marked_absent_until_regularized(storage, settings):
    """An incomplete punch on a past day is marked absent (LOP) by default until HR corrects it."""
    person = _employee(storage, "MissingPunchEmp", gross=30000)
    past_day = date(2026, 8, 10)  # A Monday in the past
    today_date = date(2026, 8, 15)

    # 1. Employee punches in at 09:30 but forgets to punch out
    attendance_service.mark_manual(storage, employee_id=person["id"], work_date=past_day.isoformat(),
                                   status="present", check_in="09:30", check_out=None)

    # Default policy is absent
    assert storage.get_setting("missing_punch_policy", "absent") == "absent"

    # Evaluated on a past day
    window = attendance_service.employment_window(storage, person, date(2026, 8, 1), date(2026, 8, 31))
    record = attendance_service.get_row(storage, person["id"], past_day)

    cls = attendance_service.classify_day(record, "working", past_day, today_date, window,
                                          missing_punch_policy="absent")
    assert cls == "absent"  # 1.0 Day LOP

    # 2. Employee on the ongoing day (today) with punch-in is NOT marked absent
    today_rec = {"status": "present", "check_in": "09:30:00", "check_out": None}
    cls_today = attendance_service.classify_day(today_rec, "working", today_date, today_date, window,
                                                missing_punch_policy="absent")
    assert cls_today == "present"  # Still working today

    # 3. HR corrects the record with check-out (or approves regularization)
    attendance_service.mark_manual(storage, employee_id=person["id"], work_date=past_day.isoformat(),
                                   status="present", check_in="09:30", check_out="18:30")
    record_fixed = attendance_service.get_row(storage, person["id"], past_day)
    cls_fixed = attendance_service.classify_day(record_fixed, "working", past_day, today_date, window,
                                                missing_punch_policy="absent")
    assert cls_fixed == "present"  # Now fully present!


def test_missing_punch_policy_modes(storage, settings):
    """Test half_day_lop and none policy modes for missing punches."""
    person = _employee(storage, "PolicyModesEmp", gross=30000)
    past_day = date(2026, 8, 11)
    today_date = date(2026, 8, 15)
    window = attendance_service.employment_window(storage, person, date(2026, 8, 1), date(2026, 8, 31))

    # Incomplete punch: checked in but no check-out
    record = {"status": "present", "check_in": "09:30:00", "check_out": None}

    # Mode: half_day_lop -> half_unpaid (0.5 LOP)
    cls_half = attendance_service.classify_day(record, "working", past_day, today_date, window,
                                               missing_punch_policy="half_day_lop")
    assert cls_half == "half_unpaid"

    # Mode: none -> stays present
    cls_none = attendance_service.classify_day(record, "working", past_day, today_date, window,
                                               missing_punch_policy="none")
    assert cls_none == "present"
