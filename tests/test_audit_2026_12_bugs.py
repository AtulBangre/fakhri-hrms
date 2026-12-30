"""Functional findings of the December 2026 audit. Nearly all of them fail on the code as it was before."""

from __future__ import annotations

import zipfile

import pytest

from app.config import SETTING_DEFS, setting_problem
from app.db import utcnow_iso
from app.routes import billing
from app.services import employees as employees_service
from app.services import leave, payroll
from tests.helpers import csrf_of


def _generate(client, period="2026-10"):
    client.post("/payroll/generate", data={"_csrf": csrf_of(client), "period": period}, follow_redirects=False)


def test_editing_a_payslip_keeps_overtime(hr_client, storage, staff):
    _generate(hr_client)
    slip = payroll.list_slips(storage, "2026-10")[0]
    storage.execute("UPDATE payslips SET overtime_pay = 5000, net_pay = net_pay + 5000 WHERE id = ?", (slip["id"],))
    before = storage.scalar("SELECT net_pay FROM payslips WHERE id = ?", (slip["id"],))
    payroll.update_slip(storage, slip["id"], note="checked", actor="hr")
    assert storage.scalar("SELECT net_pay FROM payslips WHERE id = ?", (slip["id"],)) == before


@pytest.mark.parametrize("path", [
    "/payroll?period=abc", "/leave?period=abc", "/attendance?day=abc", "/attendance?day=2026-02-31",
    "/payroll/export-ecr.txt?period=abc", "/payroll/export.csv?period=2026-13", "/attendance/register?period=abc",
    "/payslips?period=abc",
])
def test_wrong_month_or_day_is_never_a_server_error(hr_client, path):
    assert hr_client.get(path).status_code in (200, 400)


def test_wrong_month_message_and_month_from_a_full_date(hr_client):
    assert "is not a month" in hr_client.get("/payroll?period=abc").text
    assert hr_client.get("/payroll?period=2026-10-01").status_code == 200


@pytest.mark.parametrize("key, value", [
    ("shift_start", "99:99"), ("late_grace_minutes", "-50"), ("overtime_rate_multiplier", "nan"),
    ("overtime_rate_multiplier", "inf"), ("payroll_basis_days", "banana"), ("department_late_overrides", "[1"),
])
def test_nonsense_settings_are_refused(hr_client, storage, key, value):
    before = storage.get_setting(key)
    for path, data in (("/settings/value", {"key": key, "value": value}), ("/settings/values", {key: value})):
        hr_client.post(path, data={"_csrf": csrf_of(hr_client), **data}, follow_redirects=False)
        assert storage.get_setting(key) == before


def test_every_default_setting_is_valid():
    problems = {d[0]: setting_problem(d[0], d[1]) for d in SETTING_DEFS}
    assert not {key: text for key, text in problems.items() if text}


def test_only_waiting_leave_can_be_rejected(storage, staff):
    leave_id = storage.execute(
        "INSERT INTO leave_requests (employee_id, leave_type, from_date, to_date, days, status, created_at) "
        "VALUES (?, 'unpaid', '2026-11-20', '2026-11-20', 1, 'cancelled', ?)", (staff[0]["id"], utcnow_iso()),
    ).lastrowid
    with pytest.raises(employees_service.ValidationError):
        leave.reject_leave(storage, leave_id=leave_id, actor="hr")
    assert storage.scalar("SELECT status FROM leave_requests WHERE id = ?", (leave_id,)) == "cancelled"


def test_leave_summary_survives_leave_across_two_months(hr_client, storage, staff):
    storage.execute(
        "INSERT INTO leave_requests (employee_id, leave_type, from_date, to_date, days, status, created_at) "
        "VALUES (?, 'paid', '2026-10-30', '2026-11-03', 5, 'approved', ?)", (staff[0]["id"], utcnow_iso()),
    )
    assert hr_client.get("/leave?period=2026-10").status_code == 200
    assert hr_client.get("/leave?period=2026-11").status_code == 200


def test_data_export_has_every_table_but_no_secrets(storage, staff, tmp_path):
    storage.set_setting("smtp_password", "do-not-export")
    path = billing.build_data_export(storage, tmp_path)
    with zipfile.ZipFile(path) as archive:
        names = {name[:-4] for name in archive.namelist() if name.endswith(".csv")}
        settings_csv = archive.read("app_settings.csv").decode()
        users_header = archive.read("users.csv").decode().splitlines()[0]
    path.unlink()
    tables = {r["name"] for r in storage.query("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables - names <= billing.EXPORT_SKIP_TABLES
    assert {"leave_events", "work_locations", "letter_templates", "profile_change_requests"} <= names
    assert "do-not-export" not in settings_csv and "password_hash" not in users_header


def test_employee_csv_has_one_byte_order_mark(hr_client, staff):
    body = hr_client.get("/employees/export.csv").content
    assert body.startswith(b"\xef\xbb\xbf") and body.count(b"\xef\xbb\xbf") == 1


def test_draft_payslip_is_not_emailed(hr_client, storage, staff):
    _generate(hr_client)
    slip = payroll.list_slips(storage, "2026-10")[0]
    storage.execute("UPDATE employees SET email = 'a@example.com' WHERE id = ?", (slip["employee_id"],))
    storage.execute("DELETE FROM notifications")
    hr_client.post(f"/payroll/slip/{slip['id']}/email", data={"_csrf": csrf_of(hr_client)}, follow_redirects=False)
    assert storage.scalar("SELECT COUNT(*) FROM notifications WHERE channel = 'email'") == 0


def test_next_code_follows_the_companys_own_pattern(storage):
    employees_service.create_employee(storage, {"name": "First", "code": "E041", "joined_on": "2026-01-01"})
    assert employees_service.next_employee_code(storage) == "E042"


def test_new_workspace_sees_first_steps_until_payroll_runs(hr_client, storage, staff):
    assert "Set up your workspace" in hr_client.get("/dashboard").text
    _generate(hr_client)
    assert "Set up your workspace" not in hr_client.get("/dashboard").text


def test_notice_is_not_sent_outside_the_app_by_default(hr_client, staff):
    import re

    page = hr_client.get("/announcements").text
    assert not re.search(r'id="also_(email|whatsapp)"[^>]*checked', page)


def test_new_letters_use_the_companys_reference_prefix(storage):
    storage.set_setting("letter_ref_prefix", "acme/hr")
    assert employees_service.letter_ref_prefix(storage) == "ACME/HR"
    assert setting_problem("letter_ref_prefix", "<b>") is not None
