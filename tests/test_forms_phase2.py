"""Phase 2 of ui-ux.md: forms that don't lose work.

* A refused form is shown again (HTTP 422) with what was typed, the error next to its
  field and a summary that takes focus; nothing is half saved.
* In-place approvals get a small JSON answer instead of a redirect.
* Reversible actions offer Undo; destructive ones use the styled confirm.
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.navigation import FLASH_COOKIE, read_flash, sign_flash
from app.services import announcements as announcement_service
from app.services import employees as employees_service
from app.services import leave as leave_service
from tests.conftest import flash_of
from tests.helpers import csrf_of

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "templates"


def _state(page: str, form_id: str) -> dict:
    match = re.search(rf'id="form-errors-{form_id}"[^>]*data-form-state="([^"]*)"', page)
    assert match, f"no error summary for {form_id}"
    return json.loads(html.unescape(match.group(1)))


def _edit_payload(emp: dict, csrf: str, **changes) -> dict:
    data = {
        "_csrf": csrf, "name": emp["name"], "code": emp["code"], "email": emp.get("email") or "",
        "phone": emp.get("phone") or "", "department": emp.get("department") or "",
        "designation": emp.get("designation") or "", "joined_on": emp.get("joined_on") or "2025-01-01",
        "employment_type": emp.get("employment_type") or "full_time", "status": "active",
    }
    data.update(changes)
    return data


# ---------------------------------------------------------------- 7.1 re-render
def test_employee_edit_with_bad_pan_keeps_every_edit(hr_client: TestClient, storage, staff):
    emp = staff[0]
    csrf = csrf_of(hr_client, f"/employees/{emp['id']}/edit")
    response = hr_client.post(
        f"/employees/{emp['id']}",
        data=_edit_payload(emp, csrf, name="Renamed Person", designation="Lead Engineer", pan="NOTAPAN"),
        follow_redirects=False,
    )
    assert response.status_code == 422
    page = response.text
    assert 'value="Renamed Person"' in page and 'value="Lead Engineer"' in page
    assert '<a href="#pan" data-field="pan">PAN must look like ABCDE1234F.</a>' in page
    assert f'<meta name="hrms-page" content="/employees/{emp["id"]}/edit">' in page
    state = _state(page, "employee")
    assert state["errors"] == {"pan": "PAN must look like ABCDE1234F."}
    assert "_csrf" not in state["values"]
    # nothing was saved
    assert employees_service.get_employee(storage, emp["id"])["name"] == emp["name"]


def test_employee_edit_is_all_or_nothing(hr_client: TestClient, storage, staff):
    """A refused salary revision must not leave the profile half saved."""
    emp = staff[1]
    csrf = csrf_of(hr_client, f"/employees/{emp['id']}/edit")
    response = hr_client.post(
        f"/employees/{emp['id']}",
        data=_edit_payload(emp, csrf, name="Half Saved", monthly_gross="99999", effective_from="2026-13-45"),
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert 'data-field="effective_from"' in response.text
    assert employees_service.get_employee(storage, emp["id"])["name"] == emp["name"]


def test_bad_number_in_an_optional_field_is_a_field_error_not_a_crash(hr_client: TestClient, staff):
    emp = staff[0]
    csrf = csrf_of(hr_client, f"/employees/{emp['id']}/edit")
    response = hr_client.post(
        f"/employees/{emp['id']}", data=_edit_payload(emp, csrf, custom_grace_minutes="ten"),
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert _state(response.text, "employee")["errors"] == {"custom_grace_minutes": "Enter a whole number."}


def test_new_employee_names_each_missing_field(hr_client: TestClient):
    csrf = csrf_of(hr_client, "/employees/new")
    response = hr_client.post("/employees", data={"_csrf": csrf, "name": "Asha Rao", "code": ""},
                              follow_redirects=False)
    assert response.status_code == 422
    errors = _state(response.text, "employee")["errors"]
    assert set(errors) == {"code", "joined_on", "monthly_gross"}
    assert 'value="Asha Rao"' in response.text


def test_loan_request_with_text_amount_is_shown_again(ess_client: TestClient, storage, ess_credentials):
    csrf = csrf_of(ess_client, "/me/loans")
    response = ess_client.post("/me/loans/apply", data={
        "_csrf": csrf, "principal_amount": "twenty thousand", "loan_type": "salary_advance", "reason": "school fees",
    }, follow_redirects=False)
    assert response.status_code == 422
    state = _state(response.text, "loan-request")
    assert "principal_amount" in state["errors"]
    assert state["values"]["reason"] == ["school fees"]
    assert storage.query("SELECT id FROM employee_loans") == []


def test_profile_change_checks_the_format_before_hr_sees_it(ess_client: TestClient, storage, ess_credentials):
    csrf = csrf_of(ess_client, "/me/profile")
    response = ess_client.post("/me/profile", data={"_csrf": csrf, "ifsc": "BAD", "address": "12 MG Road"},
                               follow_redirects=False)
    assert response.status_code == 422
    assert "ifsc" in _state(response.text, "profile-change")["errors"]
    assert storage.query("SELECT id FROM profile_change_requests") == []


def test_hr_forms_are_shown_again_with_the_field_at_fault(hr_client: TestClient, storage, staff):
    csrf = csrf_of(hr_client)
    hr_client.post("/assets", data={"_csrf": csrf, "tag": "LAP-1", "name": "Laptop"})
    dup = hr_client.post("/assets", data={"_csrf": csrf, "tag": "LAP-1", "name": "Second laptop"},
                         follow_redirects=False)
    assert dup.status_code == 422 and "tag" in _state(dup.text, "asset-new")["errors"]
    assert 'value="Second laptop"' in dup.text or "Second laptop" in dup.text

    bad = hr_client.post("/deductions/add", data={
        "_csrf": csrf, "employee_id": staff[0]["id"], "period": "2026-01", "category": "other",
        "amount": "lots", "reason": "canteen",
    }, follow_redirects=False)
    assert bad.status_code == 422 and "amount" in _state(bad.text, "deduction-new")["errors"]

    cycle = hr_client.post("/appraisals/cycles", data={
        "_csrf": csrf, "name": "", "period_start": "2026-04-01", "period_end": "2027-03-31", "goals": "Ship",
    }, follow_redirects=False)
    assert cycle.status_code == 422 and "name" in _state(cycle.text, "cycle-new")["errors"]


def test_return_address_on_a_refused_page_is_the_page_not_the_action():
    """return_to fields on a re-rendered page must not point at a POST-only URL."""
    from types import SimpleNamespace

    from starlette.datastructures import URL, QueryParams

    from app.navigation import current_path

    request = SimpleNamespace(
        url=URL("http://t/me/loans/apply"), query_params=QueryParams(""),
        state=SimpleNamespace(form_feedback={"page": "/me/loans"}),
    )
    assert current_path(request) == "/me/loans"


# ---------------------------------------------------------------- 7.4 in place
def _pending_leave(storage, settings, employee_id: int) -> int:
    return int(leave_service.apply_leave(
        storage, settings, employee_id=employee_id, leave_type="unpaid",
        from_date="2026-03-10", to_date="2026-03-10", status="pending", reason="family",
    )["leave"]["id"])


def test_inplace_approval_answers_with_json(hr_client: TestClient, storage, settings, staff):
    leave_id = _pending_leave(storage, settings, staff[0]["id"])
    csrf = csrf_of(hr_client)
    headers = {"X-HRMS-Inplace": "1", "Accept": "application/json"}
    response = hr_client.post(f"/leave/{leave_id}/approve",
                              data={"_csrf": csrf, "return_to": "/leave?tab=pending"},
                              headers=headers, follow_redirects=False)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["ok"] is True and body["location"] == "/leave?tab=pending" and body["message"]
    assert FLASH_COOKIE not in response.headers.get("set-cookie", "")
    assert "x-hrms-flash" not in response.headers

    again = hr_client.post(f"/leave/{leave_id}/approve", data={"_csrf": csrf}, headers=headers,
                           follow_redirects=False)
    assert again.json()["ok"] is False and "already" in again.json()["message"]


def test_without_the_header_the_same_form_still_redirects(hr_client: TestClient, storage, settings, staff):
    leave_id = _pending_leave(storage, settings, staff[0]["id"])
    csrf = csrf_of(hr_client)
    response = hr_client.post(f"/leave/{leave_id}/approve", data={"_csrf": csrf}, follow_redirects=False)
    assert response.status_code == 303 and "ok" in flash_of(response)


def test_queue_forms_are_marked_for_inplace_and_rows_have_ids():
    expectations = {
        "leave.html": ("/leave/{{ item.id }}/approve", 'id="pending-{{ item.id }}"'),
        "regularizations.html": ("/attendance/regularizations/{{ row.id }}/approve", 'id="reg-{{ row.id }}"'),
        "expenses.html": ("/expenses/{{ row.id }}/approve", 'id="claim-{{ row.id }}"'),
        "documents.html": ("/documents/{{ row.id }}/verify", 'id="doc-{{ row.id }}"'),
        "profile_requests.html": ("/profile-requests/{{ item.id }}/approve", 'id="req-{{ item.id }}"'),
        "me_team.html": ("/me/team/leave/{{ item.id }}/approve", 'id="team-leave-{{ item.id }}"'),
    }
    for name, (action, row_id) in expectations.items():
        text = (TEMPLATES / name).read_text()
        tag = re.search(r'<form\b[^>]*action="' + re.escape(action) + r'"[^>]*>', text, re.S).group(0)
        assert "data-inplace" in tag, name
        assert row_id in text, name


# ---------------------------------------------------------------- 7.3 confirm and undo
def test_no_browser_confirm_boxes_left_in_templates():
    for path in TEMPLATES.glob("*.html"):
        if path.name.startswith("kiosk"):
            continue  # the gate tablet is out of scope
        text = path.read_text()
        assert "return confirm(" not in text, path.name
        assert not re.search(r"(?<![\w.])confirm\(", text), path.name


def test_reversible_toggle_offers_undo(hr_client: TestClient, storage):
    note = announcement_service.create(storage, title="Diwali", body="Office closed", actor="hr")
    csrf = csrf_of(hr_client)
    response = hr_client.post(f"/announcements/{note['id']}/toggle", data={"_csrf": csrf}, follow_redirects=False)
    page = hr_client.get("/announcements").text
    assert f'class="alert-undo"' in page and f'action="/announcements/{note["id"]}/toggle"' in page
    assert response.status_code == 303


def test_undo_target_must_be_on_this_site():
    cookie = sign_flash("s", "-", {"ok": "Hidden", "undo": "https://evil.example/x"})
    assert read_flash("s", "-", cookie) == {"ok": "Hidden"}
    cookie = sign_flash("s", "-", {"ok": "Hidden", "undo": "/announcements/3/toggle"})
    assert read_flash("s", "-", cookie)["undo"] == "/announcements/3/toggle"


# ---------------------------------------------------------------- Phase 1 gaps
def test_exit_actions_keep_the_list_address(hr_client: TestClient, staff):
    csrf = csrf_of(hr_client)
    created = hr_client.post("/exits", data={
        "_csrf": csrf, "employee_id": staff[2]["id"], "exit_type": "resignation",
        "resignation_date": "2026-01-05", "last_working_day": "2026-02-04", "reason": "relocating",
    }, follow_redirects=False)
    exit_id = int(created.headers["location"].split("/")[2].split("?")[0])
    back = f"/exits/{exit_id}?back=%2Fexits%3Fstatus%3Drequested"
    response = hr_client.post(f"/exits/{exit_id}/withdraw", data={"_csrf": csrf, "return_to": back},
                              follow_redirects=False)
    assert response.headers["location"] == back


def test_document_upload_returns_to_the_tab_it_came_from(hr_client: TestClient, staff):
    emp = staff[0]
    csrf = csrf_of(hr_client)
    response = hr_client.post(f"/employees/{emp['id']}/documents",
                              data={"_csrf": csrf, "return_to": f"/employees/{emp['id']}?tab=overview"},
                              follow_redirects=False)
    assert response.headers["location"] == f"/employees/{emp['id']}?tab=overview"
    assert "err" in flash_of(response)  # no file chosen


def test_profile_opens_on_overview_unless_a_month_is_picked(hr_client: TestClient, staff):
    emp = staff[0]
    plain = hr_client.get(f"/employees/{emp['id']}").text
    assert 'data-tab="overview" role="tab" aria-selected="true"' in plain
    month = hr_client.get(f"/employees/{emp['id']}?period=2026-01").text
    assert 'data-tab="attendance" role="tab" aria-selected="true"' in month


def test_blank_details_do_not_render_as_none(hr_client: TestClient, staff):
    """An employee with no email used to get value="None", which the browser refuses to
    submit ("include an '@'"), so the edit form could not be saved at all."""
    page = hr_client.get(f"/employees/{staff[0]['id']}/edit").text
    assert 'value="None"' not in page and ">None</textarea>" not in page
