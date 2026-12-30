"""Security findings of the December 2026 audit. They fail on the code as it was before the fixes."""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from app import auth
from app.config import Settings
from app.db import utcnow_iso
from app.main import create_app
from app.platform import auth as platform_auth
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import (
    pending_onboarding_file,
    provision_tenant,
    remove_stale_onboarding_files,
)
from tests.helpers import csrf_of

PASSWORD = "Passw0rd!x"


def make_login(storage, name, role="staff", permissions=(), departments=(), employee_id=None):
    user = auth.create_user(storage, username=name, password=PASSWORD, role=role)
    storage.execute(
        "UPDATE users SET permissions_json = ?, dept_scope_json = ?, employee_id = ?, must_change_password = 0 WHERE id = ?",
        (json.dumps(list(permissions)), json.dumps(list(departments)), employee_id, user["id"]),
    )
    return user["id"]


def sign_in(app, name, password=PASSWORD) -> TestClient:
    client = TestClient(app)
    answer = client.post("/login", data={"username": name, "password": password}, follow_redirects=False)
    assert answer.status_code == 303, answer.status_code
    return client


def submit(client, path, page="/account", **data):
    return client.post(path, data={"_csrf": csrf_of(client, page), **data}, follow_redirects=False)


# ------------------------------------------------------------------ sessions
def test_signing_out_ends_a_copied_cookie(hr_client, storage):
    app = hr_client.app
    client = hr_client
    copied = dict(client.cookies)
    assert submit(client, "/logout").status_code == 303
    thief = TestClient(app, cookies=copied)
    assert thief.get("/dashboard", follow_redirects=False).status_code == 303


def test_a_stranger_cannot_lock_somebody_out(hr_client, storage):
    for _ in range(auth.LOCKOUT_PER_USER):
        auth.record_login_failure(storage, "hr", "203.0.113.9")
    assert auth.login_locked(storage, "hr", "203.0.113.9")
    assert not auth.login_locked(storage, "hr", "198.51.100.4")
    for n in range(auth.LOCKOUT_PER_USER_ALL_IPS):
        auth.record_login_failure(storage, "hr", f"203.0.113.{n}")
    assert auth.login_locked(storage, "hr", "198.51.100.4")


def test_unknown_username_costs_a_password_check(storage, monkeypatch):
    checks = []
    monkeypatch.setattr(auth, "verify_password", lambda *a: checks.append(a) or False)
    assert auth.authenticate(storage, "nobody-here", "x") is None
    assert len(checks) == 1


# --------------------------------------------------------------- permissions
def test_staff_limits_on_salary_logins_and_departments(hr_client, storage, staff):
    app = hr_client.app
    aarav, isha, _rohan = staff
    make_login(storage, "editor", permissions=["employees.view", "employees.manage"], departments=["Engineering"])
    make_login(storage, "setter", permissions=["settings.manage"])
    boss = make_login(storage, "boss", permissions=["settings.manage", "payroll.manage", "salary.view_edit"])
    make_login(storage, "leaver", permissions=["leave.manage"], departments=["Engineering"])
    make_login(storage, "looker", permissions=["employees.view"], departments=["Engineering"])

    # S4: editing employees is not permission to change pay
    editor = sign_in(app, "editor")
    submit(editor, f"/employees/{aarav['id']}", name="Aarav Sharma", department="Engineering",
           monthly_gross="99999", joined_on="2025-04-01", status="active")
    assert storage.scalar("SELECT monthly_gross FROM employees WHERE id = ?", (aarav["id"],)) == 60000

    # S5: nobody may take over a login that can do more than they can
    before = storage.scalar("SELECT password_hash FROM users WHERE id = ?", (boss,))
    submit(sign_in(app, "setter"), f"/settings/users/{boss}/password", password="Taken0ver!1", new_password="Taken0ver!1")
    assert storage.scalar("SELECT password_hash FROM users WHERE id = ?", (boss,)) == before

    # S6: leave of another department cannot be approved
    leave_id = storage.execute(
        "INSERT INTO leave_requests (employee_id, leave_type, from_date, to_date, days, status, created_at) "
        "VALUES (?, 'unpaid', '2026-11-20', '2026-11-20', 1, 'pending', ?)", (isha["id"], utcnow_iso()),
    ).lastrowid
    leaver = sign_in(app, "leaver")
    assert "Isha Verma" not in leaver.get("/leave").text
    assert submit(leaver, f"/leave/{leave_id}/approve").status_code == 403
    assert storage.scalar("SELECT status FROM leave_requests WHERE id = ?", (leave_id,)) == "pending"

    # S7: a viewer's export has no pay or identity columns, and only their department
    storage.execute("UPDATE employees SET pan = 'ABCDE1234F', account_number = '123456789012' WHERE id = ?", (aarav["id"],))
    export = sign_in(app, "looker").get("/employees/export.csv").text
    assert "Aarav" in export and "Isha" not in export
    assert "ABCDE1234F" not in export and "123456789012" not in export and "60000" not in export


def test_hr_login_with_a_narrow_list_is_really_limited(hr_client, storage, staff):
    make_login(storage, "hrnarrow", role="hr", permissions=["employees.view"])
    narrow = sign_in(hr_client.app, "hrnarrow")
    assert narrow.get("/employees").status_code == 200
    assert narrow.get("/payroll").status_code == 403
    # an empty list is how onboarding stored full HR logins: those keep working
    make_login(storage, "hrfull", role="hr", permissions=[])
    assert sign_in(hr_client.app, "hrfull").get("/payroll").status_code == 200


def test_department_limited_payroll_user_sees_no_company_actions(hr_client, storage, staff):
    submit(hr_client, "/payroll/generate", period="2026-10")
    make_login(storage, "payer", permissions=["payroll.manage"], departments=["Engineering"])
    payer = sign_in(hr_client.app, "payer")
    page = payer.get("/payroll?period=2026-10")
    assert page.status_code == 200
    assert "Aarav Sharma" in page.text and "Isha Verma" not in page.text
    assert "/payroll/export-payout.csv" not in page.text and "Delete run" not in page.text
    assert payer.get("/payroll/export-payout.csv?period=2026-10").status_code == 403


# ------------------------------------------------------------- pending codes
def test_login_codes_of_office_logins_are_never_shown(hr_client, storage, staff):
    settings = hr_client.app.state.settings
    office = make_login(storage, "office", role="admin", permissions=["*"])
    worker = make_login(storage, "worker", role="employee", employee_id=staff[0]["id"])
    for uid, code in ((office, "111222"), (worker, "333444")):
        storage.execute(
            "INSERT INTO otp_codes (user_id, code_hash, code_encrypted, target_email, created_at, expires_at) "
            "VALUES (?, 'h', ?, 'x@example.com', ?, '2099-01-01T00:00:00Z')",
            (uid, platform_auth.encrypt_secret(settings, code), utcnow_iso()),
        )
    page = hr_client.get("/settings/otps").text
    assert "111222" not in page and "333444" in page
    assert storage.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'login_code_viewed' AND entity_id = ?", (str(worker),)) == 1


# ------------------------------------------------------------ platform (SaaS)
@pytest.fixture
def saas(tmp_path):
    data_dir = tmp_path / "saas"
    data_dir.mkdir()
    bootstrap_saas(data_dir, admin_email="owner@fakhri.test", admin_password="OwnerPassword123!")
    settings = Settings(data_dir=data_dir, saas_mode=True, platform_host="platform.localhost", base_domain="localhost",
                        secret_key="audit-2026-12-secret", secure_cookies=False)
    master = MasterStorage(data_dir / "master.db")
    plan = master.query_one("SELECT id FROM plans WHERE slug = 'growth'")["id"]
    provision_tenant(master, settings, slug="acme", org_name="Acme", plan_id=plan, status="active", admin_name="Acme HR",
                     admin_email="hr@acme.test", admin_password="AcmeHrPassword1!")
    master.close()
    app = create_app(settings)
    with TestClient(app, base_url="http://platform.localhost"):
        yield app, settings


def owner(app, password="OwnerPassword123!") -> TestClient:
    client = TestClient(app, base_url="http://platform.localhost")
    assert client.post("/login", data={"email": "owner@fakhri.test", "password": password},
                       follow_redirects=False).status_code == 303
    return client


def platform_csrf(client) -> str:
    return re.search(r'name="_csrf" value="([^"]+)"', client.get("/account").text).group(1)


def test_support_actions_name_the_support_person(saas):
    app, settings = saas
    token = platform_auth.create_support_token(settings, "acme", "helper@fakhri.test")
    client = TestClient(app, base_url="http://acme.localhost")
    assert client.get(f"/auth/support-login?token={token}", follow_redirects=False).status_code == 303
    submit(client, "/settings/value", page="/settings", key="late_grace_minutes", value="20")
    storage, _ = app.state.tenant_pool.get(app.state.master_db.get_tenant_by_slug("acme"))
    row = storage.query_one("SELECT actor FROM audit_log WHERE action = 'update_setting' ORDER BY id DESC LIMIT 1")
    assert row["actor"].startswith("platform:helper@fakhri.test")
    assert client.get("/settings/otps").status_code == 403

    # the customer's own actions keep the customer's own name
    own = TestClient(app, base_url="http://acme.localhost")
    own.post("/login", data={"username": "hr@acme.test", "password": "AcmeHrPassword1!"}, follow_redirects=False)
    if "must" in own.get("/dashboard", follow_redirects=False).headers.get("location", ""):
        pytest.skip("password change required")
    submit(own, "/settings/value", page="/settings", key="late_grace_minutes", value="25")
    row = storage.query_one("SELECT actor FROM audit_log WHERE action = 'update_setting' ORDER BY id DESC LIMIT 1")
    assert not row["actor"].startswith("platform:")


def test_platform_password_change_and_sign_out_end_other_sessions(saas):
    app, _settings = saas
    first, second, third = owner(app), owner(app), owner(app)
    copied = dict(third.cookies)
    third.post("/logout", data={"_csrf": platform_csrf(third)})
    assert TestClient(app, base_url="http://platform.localhost", cookies=copied).get(
        "/tenants", follow_redirects=False).status_code == 303
    assert second.get("/tenants", follow_redirects=False).status_code == 200
    first.post("/account/password", data={"_csrf": platform_csrf(first), "current_password": "OwnerPassword123!",
                                          "new_password": "NewOwnerPassword456!"}, follow_redirects=False)
    assert first.get("/tenants", follow_redirects=False).status_code == 200
    assert second.get("/tenants", follow_redirects=False).status_code == 303


def test_turning_off_platform_2fa_needs_password_and_code(saas):
    app, _settings = saas
    client = owner(app)
    app.state.master_db.execute("UPDATE platform_admins SET totp_secret = 'JBSWY3DPEHPK3PXP'")
    client.post("/account/totp/disable", data={"_csrf": platform_csrf(client)}, follow_redirects=False)
    client.post("/account/totp/disable", data={"_csrf": platform_csrf(client), "current_password": "OwnerPassword123!",
                                               "totp_code": "000000"}, follow_redirects=False)
    assert app.state.master_db.query_one("SELECT totp_secret FROM platform_admins")["totp_secret"]


def test_signup_files_belong_to_one_request(saas):
    app, settings = saas
    assert pending_onboarding_file(settings, 1) != pending_onboarding_file(settings, 2)
    orphan = pending_onboarding_file(settings, 999)
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"x")
    remove_stale_onboarding_files(app.state.master_db, settings)
    assert not orphan.exists()


@pytest.mark.parametrize("answer, expected", [(True, "deleted"), (False, "none stored"), (None, "face service did not answer")])
def test_purging_a_workspace_deletes_its_face_data(saas, monkeypatch, answer, expected):
    from app.face import FaceServiceUnavailable

    app, _settings = saas
    asked = []

    def delete_collection(name):
        asked.append(name)
        if answer is None:
            raise FaceServiceUnavailable("down")
        return answer

    monkeypatch.setattr(app.state.face, "delete_collection", delete_collection)
    master = app.state.master_db
    master.execute("UPDATE tenants SET archived_at = datetime('now') WHERE slug = 'acme'")
    collection = master.get_tenant_by_slug("acme")["face_collection"]
    client = owner(app)
    client.post("/tenants/acme/purge", data={"_csrf": platform_csrf(client), "confirm_slug": "acme"}, follow_redirects=False)
    assert asked == [collection]
    log = master.query_one("SELECT * FROM platform_audit_log WHERE action = 'PURGE_TENANT_DATA'")
    assert expected in json.dumps(dict(log))


def test_daily_backup_is_test_restored_and_copied(saas, tmp_path):
    import dataclasses

    from app.platform.backup_offsite import run_daily_backup

    app, settings = saas
    away = tmp_path / "other-disk"
    away.mkdir()
    done = run_daily_backup(app.state.master_db, dataclasses.replace(settings, backup_copy_dir=str(away)))
    assert done["ok"] and done["restore_tested"] and done["copied"]
    assert list(away.glob("*/tenants/acme.fkhr"))
    missing = run_daily_backup(app.state.master_db, dataclasses.replace(settings, backup_copy_dir=str(tmp_path / "gone")))
    assert not missing["ok"]
    assert app.state.master_db.query_one("SELECT id FROM platform_audit_log WHERE action = 'DAILY_BACKUP_FAILED'")


@pytest.mark.parametrize("mode, live, status", [("off", True, 403), ("live_only", None, 403)])
def test_face_sign_in_follows_the_companys_choice(hr_client, storage, fake_face, mode, live, status):
    from app.face import IdentificationResult

    storage.set_setting("face_login", mode)
    fake_face.identify_result = IdentificationResult(
        matched=True, external_id="X", similarity=0.9, face_id="f", threshold=0.3, faces_in_probe=1, gallery_size=1, is_live=live)
    hr_client.app.state.face = fake_face
    answer = hr_client.post("/api/auth/face-login", files={"image": ("a.jpg", b"x" * 100, "image/jpeg")})
    assert answer.status_code == status


def test_platform_messages_must_be_signed(saas):
    app, _settings = saas
    assert "Call this number" not in owner(app).get("/tenants?ok=Call+this+number").text


def test_message_log_never_shows_sign_in_codes(hr_client, storage):
    from app.db import utcnow_iso

    for category, subject in (("otp", "Your password reset code: 482913"), ("login_otp", "482913 is your code")):
        storage.execute(
            "INSERT INTO notifications (created_at, channel, recipient, subject, body, category, status) "
            "VALUES (?, 'email', 'owner@example.com', ?, 'code 482913', ?, 'sent')", (utcnow_iso(), subject, category))
    for page in ("/notifications", "/announcements"):
        assert "482913" not in hr_client.get(page).text


def test_quick_jump_respects_permission_and_department(hr_client, storage, staff):
    from app.services import employees

    for n in range(30):  # enough other people to fill the first page of results
        employees.create_employee(storage, {
            "code": f"Z{n:03d}", "name": f"Aaa Person {n:02d}", "department": "Stores", "monthly_gross": 20000,
            "joined_on": "2025-01-01", "email": f"z{n}@example.com", "phone": f"97000{n:05d}"})
    employees.create_employee(storage, {
        "code": "Y001", "name": "Zed Person", "department": "Design", "monthly_gross": 20000,
        "joined_on": "2025-01-01", "email": "zed@example.com", "phone": "9711100001"})
    make_login(storage, "nobody")
    make_login(storage, "designer", permissions=["employees.view"], departments=["Design"])
    find = "/api/quick-search?q=Person"
    assert sign_in(hr_client.app, "nobody").get(find).json()["employees"] == []
    assert [p["name"] for p in sign_in(hr_client.app, "designer").get(find).json()["employees"]] == ["Zed Person"]
    assert len(hr_client.get(find).json()["employees"]) == 8
