"""Gate scan rules for leaving, and dates that have not come yet.

* A first scan within ``checkout_only_window_minutes`` of shift end (default 2 hours) is the
  person leaving: it is recorded as check-out with the check-in left for HR to add.
* Every later scan moves the check-out, so someone who stays on is recorded at their last scan.
* Present, absent and half day cannot be entered for a future date; planned leave can.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app.services import attendance as attendance_service
from app.services import employees as employees_service
from app.services import orgtime

from tests.conftest import at
from tests.helpers import csrf_of

MONDAY = date(2026, 1, 5)  # a working day; the company shift is 09:30–18:30

pytestmark = pytest.mark.checkout_window


# ------------------------------------------------------------- late first scan
def test_a_first_scan_near_shift_end_is_a_check_out(storage, settings, aarav):
    outcome = attendance_service.mark_by_face(storage, settings, aarav, moment=at(17, 0))
    assert outcome.ok and outcome.action == "check_out"
    assert "no check-in" in outcome.message
    row = attendance_service.get_row(storage, aarav["id"], MONDAY)
    assert row["check_in"] is None and row["check_out"] == "17:00:00"
    assert row["late_minutes"] == 0 and not row["late_fine"]
    assert attendance_service.CHECKOUT_ONLY_NOTE in row["note"]


def test_a_first_scan_after_shift_end_is_a_check_out(storage, settings, aarav):
    outcome = attendance_service.mark_by_face(storage, settings, aarav, moment=at(21, 15))
    assert outcome.action == "check_out" and outcome.check_in is None


def test_before_the_window_the_first_scan_is_still_a_late_check_in(storage, settings, aarav):
    outcome = attendance_service.mark_by_face(storage, settings, aarav, moment=at(16, 29))
    assert outcome.action == "check_in"
    early = attendance_service.mark_by_face(storage, settings, aarav, moment=at(8, 50, MONDAY + timedelta(days=1)))
    assert early.action == "check_in"  # arriving before the shift is never mistaken for leaving


def test_the_window_follows_the_setting(storage, settings, aarav, isha):
    storage.set_setting("checkout_only_window_minutes", "30")
    assert attendance_service.mark_by_face(storage, settings, aarav, moment=at(17, 0)).action == "check_in"
    assert attendance_service.mark_by_face(storage, settings, isha, moment=at(18, 5)).action == "check_out"


def test_zero_turns_the_rule_off(storage, settings, aarav):
    storage.set_setting("checkout_only_window_minutes", "0")
    assert attendance_service.mark_by_face(storage, settings, aarav, moment=at(20, 0)).action == "check_in"


def test_a_later_scan_moves_a_check_out_only_day(storage, settings, aarav):
    attendance_service.mark_by_face(storage, settings, aarav, moment=at(17, 30))
    later = attendance_service.mark_by_face(storage, settings, aarav, moment=at(19, 10))
    assert later.action == "check_out"
    row = attendance_service.get_row(storage, aarav["id"], MONDAY)
    assert row["check_in"] is None and row["check_out"] == "19:10:00"


def test_a_check_out_only_day_counts_as_a_missing_punch(storage, settings, aarav):
    attendance_service.mark_by_face(storage, settings, aarav, moment=at(18, 0))
    row = attendance_service.get_row(storage, aarav["id"], MONDAY)
    window = (MONDAY, MONDAY)
    today = MONDAY + timedelta(days=1)
    assert attendance_service.classify_day(row, "working", MONDAY, today, window, "absent") == "absent"
    assert attendance_service.classify_day(row, "working", MONDAY, today, window, "none") == "present"
    register = attendance_service.monthly_register(storage, settings, "2026-01")
    cell = next(r for r in register["rows"] if r["employee"]["id"] == aarav["id"])["cells"][MONDAY.day - 1]
    assert cell["missing_out"]  # the register flags a missing check-in as well as a missing check-out


def test_hr_marked_absent_then_a_late_scan_records_the_check_out(storage, settings, aarav):
    attendance_service.mark_manual(storage, employee_id=aarav["id"], work_date=MONDAY.isoformat(), status="absent")
    outcome = attendance_service.mark_by_face(storage, settings, aarav, moment=at(18, 10))
    assert outcome.action == "check_out"
    row = attendance_service.get_row(storage, aarav["id"], MONDAY)
    assert row["status"] == orgtime.STATUS_PRESENT and row["check_in"] is None and row["check_out"] == "18:10:00"


def test_night_shift_window_is_before_the_morning_end(storage, settings, aarav, isha):
    shift_id = storage.scalar(
        "INSERT INTO shifts (name, start_time, end_time, created_at) VALUES ('Night', '22:00', '06:00', ?) RETURNING id",
        (MONDAY.isoformat(),),
    )
    storage.execute("UPDATE employees SET shift_id = ? WHERE id IN (?, ?)", (shift_id, aarav["id"], isha["id"]))
    aarav = employees_service.require_employee(storage, aarav["id"])
    isha = employees_service.require_employee(storage, isha["id"])
    # arriving for the night shift is a check-in, even though it is long after the day's 18:30
    assert attendance_service.mark_by_face(storage, settings, aarav, moment=at(21, 45)).action == "check_in"
    # 05:00 next morning, no check-in: within two hours of the 06:00 end, so it is leaving
    out = attendance_service.mark_by_face(storage, settings, isha, moment=at(5, 0, MONDAY + timedelta(days=1)))
    assert out.action == "check_out"
    assert attendance_service.get_row(storage, isha["id"], MONDAY)["check_out"] == "05:00:00"


def test_the_rule_is_an_attendance_setting(hr_client):
    page = hr_client.get("/settings/attendance").text
    assert 'id="s-checkout_only_window_minutes"' in page


# ------------------------------------------------------------- future dates
def _future_working_day(storage, settings, ahead=3):
    day = orgtime.today(settings) + timedelta(days=ahead)
    while orgtime.day_kind(storage, day) != "working":
        day += timedelta(days=1)
    return day


@pytest.mark.parametrize("status", ["present", "absent", "half_day"])
def test_a_future_day_cannot_be_marked(storage, settings, aarav, status):
    day = _future_working_day(storage, settings)
    with pytest.raises(employees_service.ValidationError, match="has not come yet"):
        attendance_service.mark_manual(storage, employee_id=aarav["id"], work_date=day.isoformat(),
                                       status=status, check_in="10:00")
    assert attendance_service.get_row(storage, aarav["id"], day) is None


def test_planned_leave_can_still_be_entered_ahead(storage, settings, aarav):
    day = _future_working_day(storage, settings)
    attendance_service.mark_manual(storage, employee_id=aarav["id"], work_date=day.isoformat(),
                                   status="leave", leave_type="casual")
    assert attendance_service.get_row(storage, aarav["id"], day)["status"] == orgtime.STATUS_LEAVE


def test_register_refuses_a_future_present_and_stays_put(hr_client, storage, settings, staff):
    day = _future_working_day(storage, settings)
    back = "/attendance/register"
    token = csrf_of(hr_client, back)
    res = hr_client.post("/attendance/mark", data={
        "_csrf": token, "employee_id": staff[0]["id"], "work_date": day.isoformat(),
        "status": "present", "check_in": "10:00", "return_to": back}, follow_redirects=True)
    assert res.url.path == back
    assert "has not come yet" in res.text
    assert attendance_service.get_row(storage, staff[0]["id"], day) is None


def test_register_marks_future_cells_and_daily_board_hides_present(hr_client, storage, settings, staff):
    register = hr_client.get("/attendance/register").text
    assert 'data-future="true"' in register and 'id="modalFutureHint"' in register
    day = _future_working_day(storage, settings)
    board = hr_client.get(f"/attendance?day={day.isoformat()}").text
    assert 'title="Quick mark present"' not in board


# ------------------------------------------------- everywhere a check-out-only day shows
def _check_out_only_today(storage, settings, employee):
    from app.db import utcnow_iso
    now = utcnow_iso()
    storage.execute(
        "INSERT INTO attendance (employee_id, work_date, status, check_out, source, note, created_at, updated_at) "
        "VALUES (?, ?, 'present', '18:05:00', 'face', ?, ?, ?)",
        (employee["id"], orgtime.today(settings).isoformat(), attendance_service.CHECKOUT_ONLY_NOTE, now, now),
    )


def test_employee_home_asks_for_a_correction(ess_client, storage, settings, staff):
    _check_out_only_today(storage, settings, staff[0])
    page = ess_client.get("/me").text
    assert "There is no check-in for today" in page and 'href="/me/attendance">Send a correction' in page


def test_ask_hr_does_not_invent_a_check_in(storage, settings, staff):
    from app.services import assistant
    _check_out_only_today(storage, settings, staff[0])
    reply = assistant._my_today(storage, settings, staff[0])
    text = reply.get("text") or reply.get("answer") or str(reply)
    assert "no check-in" in text and "checked in at" not in text


def test_live_gate_feed_shows_a_check_out_only_scan(storage, settings, staff):
    _check_out_only_today(storage, settings, staff[0])
    scans = attendance_service.recent_scans(storage, day=orgtime.today(settings))
    assert [s["employee_id"] for s in scans] == [staff[0]["id"]]


def test_register_tooltip_warns_about_the_missing_check_in(storage, settings, aarav):
    attendance_service.mark_by_face(storage, settings, aarav, moment=at(18, 0))
    title = attendance_service._cell_title(attendance_service.get_row(storage, aarav["id"], MONDAY))
    assert "no check-in" in title and f"out {orgtime.format_clock('18:00:00')}" in title


def test_phone_alert_after_a_check_out_only_scan_asks_for_a_correction(storage, settings, aarav, monkeypatch):
    from app import notify
    sent = []
    monkeypatch.setattr(notify, "push_employee", lambda *args, **kwargs: sent.append(args))
    outcome = attendance_service.mark_by_face(storage, settings, aarav, moment=at(18, 0))
    notify.push_punch(storage, settings, aarav, outcome)
    assert sent and "no check-in" in sent[0][4]


def test_old_future_entries_are_listed_and_not_counted(hr_client, storage, settings, staff):
    """Entries typed in for a future date before that was refused: shown to HR, left out of the totals."""
    from app.db import utcnow_iso
    day = _future_working_day(storage, settings, ahead=2)
    if day.strftime("%Y-%m") != orgtime.today(settings).strftime("%Y-%m"):
        pytest.skip("no working day left in this month")
    period = day.strftime("%Y-%m")
    before = attendance_service.monthly_register(storage, settings, period)
    payable = {r["employee"]["id"]: r["totals"]["payable_days"] for r in before["rows"]}
    now = utcnow_iso()
    storage.execute("INSERT INTO attendance (employee_id, work_date, status, check_in, source, created_at, updated_at) "
                    "VALUES (?, ?, 'present', '10:00:00', 'manual', ?, ?)", (staff[0]["id"], day.isoformat(), now, now))
    after = attendance_service.monthly_register(storage, settings, period)
    row = next(r for r in after["rows"] if r["employee"]["id"] == staff[0]["id"])
    assert row["totals"]["payable_days"] == payable[staff[0]["id"]]
    assert [e["iso"] for e in after["future_entries"]] == [day.isoformat()]
    page = hr_client.get(f"/attendance/register?period={period}").text
    assert "marked for days that have not come yet" in page
    assert f'href="/attendance?day={day.isoformat()}#emp-{staff[0]["id"]}"' in page


def test_kiosk_avatar_available_after_checkout_only_scan(client, storage, settings, aarav):
    from app.auth import create_session_token
    from app.db import utcnow_iso
    from app.uploads import save_upload

    app_settings = client.app.state.settings
    gate_user = client.app.state.storage.query_one("SELECT * FROM users WHERE role = 'kiosk' LIMIT 1")
    tok, _ = create_session_token(gate_user, app_settings, lifetime_seconds=3600)
    client.cookies.set(app_settings.session_cookie, tok)

    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 16
    stored = save_upload(settings, "avatars", jpeg_bytes, original_name="aarav.jpg")
    storage.execute("UPDATE employees SET photo_filename = ? WHERE id = ?", (stored.stored_name, aarav["id"]))

    # Before any scan today, kiosk cannot fetch employee avatar
    assert client.get(f"/employees/{aarav['id']}/avatar").status_code == 404

    # After a check-out-only scan (check_in IS NULL, check_out IS NOT NULL), kiosk CAN fetch avatar
    now = utcnow_iso()
    today_iso = orgtime.today(settings).isoformat()
    storage.execute(
        "INSERT INTO attendance (employee_id, work_date, status, check_out, source, created_at, updated_at) "
        "VALUES (?, ?, 'present', '18:35:00', 'face', ?, ?)",
        (aarav["id"], today_iso, now, now),
    )
    resp = client.get(f"/employees/{aarav['id']}/avatar")
    assert resp.status_code == 200
    assert resp.content == jpeg_bytes

