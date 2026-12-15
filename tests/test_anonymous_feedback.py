"""Tests for anonymous employee feedback dialog and HR/Admin inbox."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import auth
from app.services import employees as employees_service
from app.services import feedback as feedback_service
from tests.conftest import HR_PASSWORD, HR_USERNAME, flash_of
from tests.helpers import csrf_of


def _make_employee_and_login(app, storage, *, code: str = "EMP901", name: str = "Riya Sharma"):
    emp_id = employees_service.create_employee(
        storage,
        {
            "code": code,
            "name": name,
            "email": f"{code.lower()}@company.test",
            "department": "Engineering",
            "designation": "Developer",
            "monthly_gross": 50000,
        },
    )
    auth.create_user(
        storage,
        username=code.lower(),
        password="EmpPassword1!",
        role=auth.ROLE_EMPLOYEE,
        employee_id=emp_id,
        display_name=name,
    )
    client = TestClient(app)
    r = client.post("/login", data={"username": code.lower(), "password": "EmpPassword1!"}, follow_redirects=False)
    assert r.status_code == 303
    return client, emp_id


def test_employee_feedback_flow_anonymity_and_persistence(app, storage, settings):
    emp_client, emp_id = _make_employee_and_login(app, storage, code="EMP901", name="Riya Sharma")

    # Employee sees the anonymous feedback dialog on /me
    me_page = emp_client.get("/me")
    assert me_page.status_code == 200
    assert "anon-feedback-dialog" in me_page.text
    csrf = csrf_of(emp_client, "/me")

    secret_msg = "Management should review late evening workload in engineering."
    post_res = emp_client.post(
        "/me/feedback",
        data={"_csrf": csrf, "category": "management", "message": secret_msg, "next": "/me"},
        follow_redirects=False,
    )
    assert post_res.status_code == 303
    assert "anonymous feedback has been sent" in (flash_of(post_res).get("ok") or "").lower()

    # Employee side has NO sent-history view of submitted feedback
    me_after = emp_client.get("/me")
    assert secret_msg not in me_after.text
    assert emp_client.get("/me/feedback").status_code in (404, 405)

    # Audit log must NOT leak employee username/identity
    audit_rows = storage.query("SELECT * FROM audit_log WHERE action LIKE '%FEEDBACK%' OR detail LIKE '%EMP901%'")
    assert audit_rows == []

    # DB retains encrypted sender reference for severe/unethical case inspection
    db_row = storage.query_one("SELECT * FROM anonymous_feedback ORDER BY id DESC LIMIT 1")
    assert db_row is not None
    assert db_row["sender_ref_enc"] != str(emp_id)
    decoded = feedback_service.decrypt_sender_ref(settings.secret_key, db_row["sender_ref_enc"])
    assert decoded is not None and decoded["employee_id"] == emp_id

    # HR logs in and views /feedback — sees message, zero sender identity
    hr_client = TestClient(app)
    assert hr_client.post("/login", data={"username": HR_USERNAME, "password": HR_PASSWORD}, follow_redirects=False).status_code == 303
    fb_page = hr_client.get("/feedback")
    assert fb_page.status_code == 200
    assert secret_msg in fb_page.text
    assert "Riya Sharma" not in fb_page.text
    assert "emp901" not in fb_page.text.lower()

    # HR updates status to resolved with notes; feedback remains visible in inbox
    hr_csrf = csrf_of(hr_client, "/feedback")
    upd = hr_client.post(
        f"/feedback/{db_row['id']}/update",
        data={"_csrf": hr_csrf, "status": "resolved", "hr_notes": "Discussed with leads."},
        follow_redirects=False,
    )
    assert upd.status_code == 303
    fb_after = hr_client.get("/feedback")
    assert secret_msg in fb_after.text
    assert "Discussed with leads." in fb_after.text


def test_staff_blocked_and_daily_rate_limit_enforced(app, storage):
    # Sub-HR (staff) must NOT be able to read /feedback
    auth.create_user(
        storage,
        username="subhr",
        password="SubHrPassword1!",
        role=auth.ROLE_STAFF,
        display_name="Sub HR",
    )
    storage.execute("UPDATE users SET permissions_json = '[\"announcements.manage\"]' WHERE username = 'subhr'")
    staff_client = TestClient(app)
    assert staff_client.post("/login", data={"username": "subhr", "password": "SubHrPassword1!"}, follow_redirects=False).status_code == 303
    assert staff_client.get("/feedback").status_code == 403

    # Daily limit (5 per day) enforced for an employee
    emp_client, _ = _make_employee_and_login(app, storage, code="EMP902", name="Aman Verma")
    csrf = csrf_of(emp_client, "/me")
    for i in range(feedback_service.MAX_DAILY_SUBMISSIONS):
        res = emp_client.post(
            "/me/feedback",
            data={"_csrf": csrf, "category": "suggestion", "message": f"Feedback item number {i} with enough detail."},
            follow_redirects=False,
        )
        assert res.status_code == 303
        assert "anonymous feedback has been sent" in (flash_of(res).get("ok") or "").lower()

    blocked = emp_client.post(
        "/me/feedback",
        data={"_csrf": csrf, "category": "suggestion", "message": "Sixth feedback submission today should be blocked."},
        follow_redirects=False,
    )
    assert blocked.status_code == 303
    assert "daily limit reached" in (flash_of(blocked).get("err") or "").lower()
