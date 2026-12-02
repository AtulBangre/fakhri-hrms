"""Tests for mobile device registration, voice preferences, and FCM payload building."""

from __future__ import annotations

from app import fcm
from tests.helpers import csrf_of


def test_mobile_device_register_reassign_and_unregister(hr_client, ess_client, storage):
    # Unauthenticated/missing CSRF is rejected
    r_no_csrf = hr_client.post("/api/mobile/register-device", json={"token": "tok-1", "platform": "android"})
    assert r_no_csrf.status_code == 403

    csrf_hr = csrf_of(hr_client, "/dashboard")
    r_reg = hr_client.post(
        "/api/mobile/register-device",
        headers={"X-CSRF-Token": csrf_hr},
        json={"token": "shared-phone-tok", "platform": "android", "device_name": "Pixel 8"},
    )
    assert r_reg.status_code == 200
    assert r_reg.json()["ok"] is True

    # Shared phone: employee logs in and registers the same token -> reassigned cleanly
    csrf_emp = csrf_of(ess_client, "/me")
    r_emp = ess_client.post(
        "/api/mobile/register-device",
        headers={"X-CSRF-Token": csrf_emp},
        json={"token": "shared-phone-tok", "platform": "android", "device_name": "Pixel 8"},
    )
    assert r_emp.status_code == 200
    rows = storage.query("SELECT user_id FROM mobile_devices WHERE token = ?", ("shared-phone-tok",))
    assert len(rows) == 1

    # Voice preference toggle
    r_pref = ess_client.post(
        "/api/mobile/voice-preference",
        headers={"X-CSRF-Token": csrf_emp},
        json={"voice_enabled": False},
    )
    assert r_pref.status_code == 200
    assert r_pref.json()["voice_enabled"] is False

    # Unregister on logout
    r_unreg = ess_client.post(
        "/api/mobile/unregister-device",
        headers={"X-CSRF-Token": csrf_emp},
        json={"token": "shared-phone-tok"},
    )
    assert r_unreg.status_code == 200
    assert storage.query("SELECT id FROM mobile_devices WHERE token = ?", ("shared-phone-tok",)) == []


def test_fcm_payload_android_data_only_and_ios_caf():
    android_msg = fcm.build_message(
        {"token": "a-tok", "platform": "android", "voice_enabled": 1},
        notif_id=101,
        title="Checked in at 10:05",
        body="Have a good day at work.",
        url="/me",
        category="attendance_check_in",
    )
    assert "notification" not in android_msg["message"]  # must be data-only for killed-app TTS
    assert android_msg["message"]["android"]["priority"] == "HIGH"
    assert android_msg["message"]["data"]["speak_text"] == "Checked in at 10:05. Have a good day at work."

    ios_msg = fcm.build_message(
        {"token": "i-tok", "platform": "ios", "voice_enabled": 1},
        notif_id=102,
        title="Checked out at 18:30",
        body="Attendance for today is complete.",
        url="/me",
        category="attendance_check_out",
    )
    assert ios_msg["message"]["apns"]["payload"]["aps"]["sound"] == "checkout.caf"


def test_android_download_route_and_cta_present(client, ess_client):
    r_dl = client.get("/download/android-app", follow_redirects=False)
    assert r_dl.status_code in (200, 302)

    r_login = client.get("/login")
    assert r_login.status_code == 200
    assert "data-android-apk-cta" in r_login.text
    assert "/download/android-app" in r_login.text

    r_me = ess_client.get("/me")
    assert r_me.status_code == 200
    assert "data-android-apk-cta" in r_me.text


def test_inbox_clear_and_announcement_push(hr_client, ess_credentials, storage):
    from fastapi.testclient import TestClient

    csrf_hr = csrf_of(hr_client, "/announcements")
    r_ann = hr_client.post(
        "/announcements",
        data={
            "_csrf": csrf_hr,
            "title": "Office Closed Tomorrow",
            "body": "Holiday declared.",
            "level": "info",
            "audience": "all",
        },
        follow_redirects=False,
    )
    assert r_ann.status_code == 303

    emp_client = TestClient(hr_client.app)
    r_login = emp_client.post(
        "/login",
        data={"username": ess_credentials["username"], "password": ess_credentials["password"]},
        follow_redirects=False,
    )
    assert r_login.status_code == 303

    inbox_before = emp_client.get("/api/inbox").json()
    assert any(item["title"] == "Office Closed Tomorrow" for item in inbox_before["items"])

    csrf_emp = csrf_of(emp_client, "/me")
    r_clear = emp_client.post("/api/inbox/clear", headers={"X-CSRF-Token": csrf_emp})
    assert r_clear.status_code == 200
    inbox_after = emp_client.get("/api/inbox").json()
    assert inbox_after["items"] == []
    assert inbox_after["unread"] == 0


def test_today_celebration_for_employee():
    from datetime import date
    from app.services import celebrations

    today = date(2026, 12, 2)
    bday = celebrations.today_celebration_for_employee({"name": "Kuldeep Maurya", "date_of_birth": "1996-12-02"}, today)
    assert bday is not None and bday["kind"] == "birthday" and "Kuldeep" in bday["voice_text"]

    work = celebrations.today_celebration_for_employee({"name": "Aarav Sharma", "joined_on": "2024-12-02"}, today)
    assert work is not None and work["kind"] == "work" and "2nd Work Anniversary" in work["title"]

    none_celeb = celebrations.today_celebration_for_employee({"name": "New Joiner", "joined_on": "2026-12-02"}, today)
    assert none_celeb is None
