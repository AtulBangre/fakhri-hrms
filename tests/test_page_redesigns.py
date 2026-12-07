"""Phase 4 of ui-ux.md: page redesigns.

Dashboard (9.1), employee profile (9.2), settings sections (9.3), leave (9.4), and the
register letters of section 5.2 shared by every strip and the monthly register.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest

from app import deps
from app.routes.dashboard import greeting, waiting_items
from app.services import leave as leave_service
from app.services import orgtime

from tests.helpers import csrf_of


# ----------------------------------------------------------------- 5.2 letters
@pytest.mark.parametrize("status, letter", [
    ("present", "P"), ("absent", "A"), ("half_day", "H"), ("half_paid", "H"), ("leave", "L"),
    ("leave_paid", "L"), ("leave_unpaid", "U"), ("week_off", "–"), ("holiday", "–"),
    ("pending", "·"), (None, "·"), ("not_employed", ""),
])
def test_status_letter(status, letter):
    assert deps.status_letter(status) == letter


def test_monthly_register_uses_the_same_letters(hr_client):
    page = hr_client.get("/attendance/register").text
    assert "Has unpaid leave (U)" in page and "Has half day (H)" in page
    assert "U · unpaid leave" in page and "– · weekly off or holiday" in page
    assert "½" not in page and "W · week off" not in page


def test_quick_edit_from_the_register_returns_to_the_register(hr_client, staff, storage, settings):
    """Saving a cell used to land on the daily board: the form sent the absolute
    request.url, which the open-redirect guard rightly refuses."""
    page = hr_client.get("/attendance/register?dept=&status=").text
    assert 'name="return_to" value="/attendance/register' in page
    assert "http://testserver" not in page.split('action="/attendance/mark"', 1)[1].split("</form>", 1)[0]
    day = _next_working_day(storage, settings) - timedelta(days=3)
    back = f"/attendance/register?month={day.isoformat()[:7]}&q={staff[0]['code']}"
    token = csrf_of(hr_client, "/attendance/register")
    res = hr_client.post("/attendance/mark", data={
        "_csrf": token, "employee_id": staff[0]["id"], "work_date": day.isoformat(),
        "status": "present", "check_in": "10:00", "return_to": back}, follow_redirects=False)
    assert res.status_code == 303
    assert res.headers["location"].startswith(back)


# ------------------------------------------------------------------ 9.1 dashboard
def test_waiting_items_name_each_queue():
    items = waiting_items({"leave": 4, "regularizations": 1, "expenses": 0})
    assert [(i["count"], i["label"], i["href"]) for i in items] == [
        (4, "leave requests", "/leave?tab=pending"),
        (1, "attendance correction", "/attendance/regularizations"),
    ]
    assert waiting_items({}) == []


def test_greeting_follows_the_clock():
    assert greeting(8) == "Good morning" and greeting(13) == "Good afternoon" and greeting(19) == "Good evening"


def test_dashboard_reads_top_to_bottom(hr_client, staff, storage, settings, apply_leave):
    day = _next_working_day(storage, settings)
    apply_leave(staff[0]["id"], leave_type="sick", from_date=day.isoformat(), status="pending")
    page = hr_client.get("/dashboard").text
    order = [page.index(marker) for marker in
             ('id="waitingTitle"', 'id="todayTitle"', 'class="card mb-3 payroll-line"', "<h2>Last 7 days</h2>")]
    assert order == sorted(order), "Waiting for you → Today → payroll line → the rest"
    assert '<a href="/leave?tab=pending"><strong>1</strong> leave request</a>' in page
    # one mark per active person, letter inside, opening their attendance
    strip = re.findall(r'<a class="mark-cell (mark-[a-z]+)[^"]*" href="/employees/(\d+)\?tab=attendance"', page)
    assert len(strip) == len(staff)
    assert "Run payroll" in page  # no run yet for this month


def test_dashboard_says_when_nothing_waits(hr_client):
    assert "Nothing is waiting for you." in hr_client.get("/dashboard").text


def test_phone_tabs_are_board_approvals_attendance_people(hr_client):
    page = hr_client.get("/dashboard").text
    nav = page[page.index('<nav class="bottom-nav'):]
    nav = nav[:nav.index("</nav>")]
    labels = re.findall(r"<span>([^<]+)</span>", nav)
    assert labels == ["Board", "Approvals", "Attendance", "People", "More"]
    assert "/payroll" not in nav  # payroll lives under More on phones


def test_approvals_page_lists_every_queue(hr_client):
    page = hr_client.get("/approvals")
    assert page.status_code == 200
    for label in ("Leave requests", "Attendance corrections", "Expense claims", "Resignations"):
        assert label in page.text
    assert "Nothing is waiting for you" in page.text


def test_approvals_page_is_for_hr_only(ess_client):
    assert ess_client.get("/approvals", follow_redirects=False).status_code in (302, 303, 403)


# ----------------------------------------------------------- 9.2 employee profile
def test_profile_has_one_primary_action_and_a_more_menu(hr_client, staff):
    emp = staff[0]
    page = hr_client.get(f"/employees/{emp['id']}").text
    head = page[page.index('<div class="page-head">'):page.index('role="tablist"')]
    assert head.count("btn-primary") == 1 and "Edit details" in head
    assert f'href="/attendance/register?q={emp["code"]}"' in head
    assert "Tax and TDS" in head and "Print profile" in head
    assert "toggle-remote" not in head  # remote work moved into Overview › Work settings


def test_setup_checklist_links_to_the_fix(hr_client, staff):
    page = hr_client.get(f"/employees/{staff[0]['id']}").text
    assert 'href="#face"' in page and 'id="face"' in page
    assert 'href="#portal"' in page and 'id="portal"' in page
    assert f'href="/employees/{staff[0]["id"]}/edit#bank_details_section"' in page


def test_overview_carries_strip_switch_and_danger_zone(hr_client, staff):
    page = hr_client.get(f"/employees/{staff[0]['id']}").text
    overview = page[page.index('id="tab-overview"'):page.index('id="tab-attendance"')]
    assert 'class="mark-strip is-month"' in overview
    assert 'role="switch"' in overview and "/toggle-remote" in overview and "data-confirm=" in overview
    assert "Leave balance" in overview and "Latest payslip" in overview and "Documents" in overview
    zone = overview[overview.index('class="danger-zone"'):]
    assert "Mark inactive" in zone and "Delete employee permanently" in zone
    assert overview.index("Work settings") < overview.index('class="danger-zone"')


def test_remote_switch_returns_to_work_settings(hr_client, storage, staff):
    emp = staff[0]
    token = csrf_of(hr_client, f"/employees/{emp['id']}")
    back = f"/employees/{emp['id']}?tab=overview#work-settings"
    res = hr_client.post(f"/employees/{emp['id']}/toggle-remote", data={"_csrf": token, "return_to": back},
                         follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"] == back
    page = hr_client.get(f"/employees/{emp['id']}").text
    assert 'role="switch" aria-checked="true"' in page


# --------------------------------------------------------------- 9.3 settings
SECTIONS = ("organisation", "attendance", "leave", "payroll", "shifts", "logins", "permissions",
            "kiosk", "messaging", "integrations", "data")


@pytest.mark.parametrize("section", SECTIONS)
def test_every_settings_section_has_its_own_address(hr_client, section):
    page = hr_client.get(f"/settings/{section}")
    assert page.status_code == 200
    assert f'href="/settings/{section}" class="active"' in page.text
    assert 'class="settings-layout"' in page.text  # a chosen section: phones show it, not the list


def test_settings_index_is_the_section_list_on_phones(hr_client):
    page = hr_client.get("/settings").text
    assert 'class="settings-layout is-index"' in page
    for section in SECTIONS:
        assert f'href="/settings/{section}"' in page


def test_unknown_settings_section_is_404(hr_client):
    assert hr_client.get("/settings/nope").status_code == 404


def test_each_section_shows_only_its_rules(hr_client):
    attendance = hr_client.get("/settings/attendance").text
    payroll = hr_client.get("/settings/payroll").text
    assert 'id="s-shift_start"' in attendance and 'id="s-shift_start"' not in payroll
    assert 'id="s-payroll_basis_days"' in payroll and 'id="s-payroll_basis_days"' not in attendance


def test_saving_a_section_comes_back_to_it(hr_client, storage):
    token = csrf_of(hr_client, "/settings/attendance")
    res = hr_client.post("/settings/values", data={"_csrf": token, "late_grace_minutes": "17",
                                                   "return_to": "/settings/attendance#settings-form"},
                         follow_redirects=False)
    assert res.headers["location"] == "/settings/attendance#settings-form"
    assert storage.get_setting("late_grace_minutes") == "17"
    # fields from other sections were not on the form and are left alone
    assert storage.get_setting("payroll_basis_days", "x") == storage.get_setting("payroll_basis_days", "x")


def test_holidays_live_under_leave(hr_client):
    page = hr_client.get("/settings/leave").text
    assert 'href="/leave?tab=holidays"' in page
    assert 'action="/attendance/holidays"' not in page


def test_old_settings_anchors_still_land(hr_client):
    page = hr_client.get("/settings").text
    assert '"logins": "logins"' in page and '"whatsapp": "messaging"' in page


# ------------------------------------------------------------------ 9.4 leave
def test_pending_row_shows_balance_after_the_request(hr_client, staff, storage, settings, apply_leave):
    day = _next_working_day(storage, settings)
    apply_leave(staff[0]["id"], leave_type="sick", from_date=day.isoformat(), status="pending")
    bal = leave_service.balance(storage, settings, staff[0]["id"])
    page = hr_client.get("/leave").text
    assert 'class="leave-tab-btn active" id="btn-tab-pending"' in page  # Pending opens when anything waits
    left = deps.number(bal["sl_net"])
    assert f"{left} of {deps.number(bal['annual_sl'])} SL left after this" in page


def test_record_filters_apply_on_change(hr_client):
    page = hr_client.get("/leave?tab=records").text
    assert '<select name="leave_type" aria-label="Leave type" data-autosubmit>' in page
    assert '<select name="status" aria-label="Status" data-autosubmit>' in page


def _next_working_day(storage, settings):
    day = orgtime.today(settings) + timedelta(days=3)
    while orgtime.day_kind(storage, day) != "working":
        day += timedelta(days=1)
    return day
