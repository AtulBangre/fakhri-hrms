"""Phase 3 tests: Multi-tenant host routing, cookie isolation, kiosk spoof scoping, support login & Caddy check."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.platform.auth import create_support_token
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant
from app.routes.kiosk import _record_spoof, _spoof_locked


def _boot_saas_app(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        secret_key="saas-isolation-test-secret",
        saas_mode=True,
        platform_host="platform.hrms.fakhriitservices.com",
        base_domain="hrms.fakhriitservices.com",
    )
    bootstrap_saas(
        tmp_path,
        admin_email="kuldeepmaurya4296@gmail.com",
        admin_password="Test-Platform-Pass!",
    )
    master = MasterStorage(tmp_path / "master.db")
    try:
        growth = master.query_one("SELECT id FROM plans WHERE slug = 'growth'")
        provision_tenant(
            master,
            settings,
            slug="acme",
            org_name="Acme Corp",
            plan_id=growth["id"],
            status="active",
            admin_name="Acme Admin",
            admin_email="admin@acme.in",
            admin_password="AcmePassword1!",
        )
        provision_tenant(
            master,
            settings,
            slug="beta",
            org_name="Beta Corp",
            plan_id=growth["id"],
            status="suspended",
            admin_name="Beta Admin",
            admin_email="admin@beta.in",
            admin_password="BetaPassword1!",
        )
    finally:
        master.close()
    return create_app(settings), settings


def test_host_routing_platform_vs_tenants_and_cookie_isolation(tmp_path):
    app, settings = _boot_saas_app(tmp_path)
    with TestClient(app) as client:
        # 1. Platform host routes strictly to Platform Portal
        p_resp = client.get(
            "/api/public/plans",
            headers={"Host": "platform.hrms.fakhriitservices.com"},
        )
        assert p_resp.status_code == 200
        assert "plans" in p_resp.json()

        # 2. Suspended tenant ('beta') returns 403
        s_resp = client.get("/login", headers={"Host": "beta.hrms.fakhriitservices.com"})
        assert s_resp.status_code == 403

        # 3. Unknown subdomain returns 404
        u_resp = client.get("/login", headers={"Host": "unknown.hrms.fakhriitservices.com"})
        assert u_resp.status_code == 404

        # 4. Caddy On-Demand TLS domain validation
        assert client.get("/internal/caddy-allow-domain?domain=acme.hrms.fakhriitservices.com").status_code == 200
        assert client.get("/internal/caddy-allow-domain?domain=evil.com").status_code == 404

        # 5. Login on 'acme' binds cookie to 'acme'; replaying on 'fakhri' fails!
        login_resp = client.post(
            "/login",
            headers={"Host": "acme.hrms.fakhriitservices.com"},
            data={"username": "admin@acme.in", "password": "AcmePassword1!"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 303
        acme_dash = client.get("/dashboard", headers={"Host": "acme.hrms.fakhriitservices.com"})
        assert acme_dash.status_code == 200
        assert "Acme Corp" in acme_dash.text

        # Replay Acme's cookie against Fakhri host -> must redirect to /login!
        replay = client.get(
            "/dashboard",
            headers={"Host": "fakhri.hrms.fakhriitservices.com"},
            follow_redirects=False,
        )
        assert replay.status_code == 303 and "/login" in replay.headers["location"]


def test_support_login_and_kiosk_spoof_isolation(tmp_path):
    app, settings = _boot_saas_app(tmp_path)
    with TestClient(app) as client:
        # Audited Support Login into 'acme'
        tok = create_support_token(settings, "acme", "kuldeepmaurya4296@gmail.com")
        resp = client.get(
            f"/auth/support-login?token={tok}",
            headers={"Host": "acme.hrms.fakhriitservices.com"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/dashboard"

        # Verify tenant audit_log recorded SUPPORT_LOGIN
        t_row = app.state.master_db.get_tenant_by_slug("acme")
        t_storage, _ = app.state.tenant_pool.get(t_row)
        audit = t_storage.query_one("SELECT actor, action FROM audit_log WHERE action = 'SUPPORT_LOGIN'")
        assert audit is not None and audit["actor"] == "platform:kuldeepmaurya4296@gmail.com"

        # Kiosk spoof lockout on 'acme' device 'gate-1' must NOT lock 'fakhri' device 'gate-1'
        class DummyState:
            pass

        class DummyReq:
            def __init__(self, slug: str):
                self.app = type("A", (), {"state": app.state})()
                self.state = DummyState()
                self.state.tenant_slug = slug

        req_acme = DummyReq("acme")
        req_fakhri = DummyReq("fakhri")
        for _ in range(5):
            _record_spoof(req_acme, "gate-1")
        assert _spoof_locked(req_acme, "gate-1") is True
        assert _spoof_locked(req_fakhri, "gate-1") is False


def test_recognition_cache_is_tenant_isolated(tmp_path):
    from app.services import orgtime, recognition

    recognition.clear_cache()
    app, settings = _boot_saas_app(tmp_path)
    with TestClient(app):
        fakhri_row = app.state.master_db.get_tenant_by_slug("fakhri")
        acme_row = app.state.master_db.get_tenant_by_slug("acme")
        f_storage, f_settings = app.state.tenant_pool.get(fakhri_row)
        a_storage, a_settings = app.state.tenant_pool.get(acme_row)

        today_iso = orgtime.today(f_settings).isoformat()
        f_cur = f_storage.execute(
            "INSERT INTO employees (code, name, department, designation, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'active', datetime('now'), datetime('now'))",
            ("FAKHRI01", "Fakhri Star", "Ops", "Lead"),
        )
        f_storage.execute(
            "INSERT INTO attendance (employee_id, work_date, status, check_in, source, created_at, updated_at) "
            "VALUES (?, ?, 'present', '09:30:00', 'face', datetime('now'), datetime('now'))",
            (f_cur.lastrowid, today_iso),
        )
        a_cur = a_storage.execute(
            "INSERT INTO employees (code, name, department, designation, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'active', datetime('now'), datetime('now'))",
            ("ACME01", "Acme Star", "Sales", "Exec"),
        )
        a_storage.execute(
            "INSERT INTO attendance (employee_id, work_date, status, check_in, source, created_at, updated_at) "
            "VALUES (?, ?, 'present', '09:30:00', 'face', datetime('now'), datetime('now'))",
            (a_cur.lastrowid, today_iso),
        )

        f_res = recognition.get_monthly_recognition(f_storage, f_settings)
        a_res = recognition.get_monthly_recognition(a_storage, a_settings)

        f_names = [c["employee"]["name"] for c in f_res["top3"]]
        a_names = [c["employee"]["name"] for c in a_res["top3"]]
        assert "Fakhri Star" in f_names
        assert "Fakhri Star" not in a_names
        assert "Acme Star" in a_names

        # Tenant-scoped clear_cache removes only Fakhri's entries
        recognition.clear_cache(f_storage, f_settings)
        assert any(k[0].endswith("acme/hrms.db") for k in recognition._CACHE)
        assert not any(k[0].endswith("fakhri/hrms.db") for k in recognition._CACHE)


def test_face_enrolment_saves_avatar_in_tenant_uploads(tmp_path):
    from pathlib import Path
    from types import SimpleNamespace
    from app.services import employees as employees_service

    app, settings = _boot_saas_app(tmp_path)
    with TestClient(app):
        acme_row = app.state.master_db.get_tenant_by_slug("acme")
        a_storage, _a_settings = app.state.tenant_pool.get(acme_row)
        cur = a_storage.execute(
            "INSERT INTO employees (code, name, status, created_at, updated_at) "
            "VALUES ('ACME99', 'Acme Face', 'active', datetime('now'), datetime('now'))"
        )
        emp_id = cur.lastrowid

        fake_face = SimpleNamespace(
            identify=lambda *_a, **_k: SimpleNamespace(
                matched=False, external_id=None, similarity=0.0, threshold=0.5, candidates=()
            ),
            enrol_face=lambda *_a, **_k: SimpleNamespace(face_id="face-acme-99", det_score=0.99),
            delete_face=lambda *_a, **_k: True,
        )
        jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 16
        employees_service.enrol_face(a_storage, fake_face, emp_id, jpeg_bytes, actor="hr")

        emp = a_storage.query_one("SELECT photo_filename FROM employees WHERE id = ?", (emp_id,))
        assert emp and emp["photo_filename"]
        tenant_avatar = Path(acme_row["db_path"]).parent / "uploads" / "avatars" / emp["photo_filename"]
        root_avatar = Path(settings.data_dir) / "uploads" / "avatars" / emp["photo_filename"]
        assert tenant_avatar.is_file()
        assert not root_avatar.exists()


def test_centralized_login_picker_otp_dashboards_and_autopurge(tmp_path):
    from app.auth import create_user
    from app.platform.auth import decrypt_secret, encrypt_secret
    from app.platform.login_directory import remember

    app, settings = _boot_saas_app(tmp_path)
    with TestClient(app) as client:
        master = app.state.master_db
        growth = master.query_one("SELECT id FROM plans WHERE slug = 'growth'")
        provision_tenant(
            master,
            settings,
            slug="gamma",
            org_name="Gamma Corp",
            plan_id=growth["id"],
            status="active",
            admin_name="Gamma Admin",
            admin_email="admin@gamma.in",
            admin_password="GammaPassword1!",
        )
        acme_row = master.get_tenant_by_slug("acme")
        gamma_row = master.get_tenant_by_slug("gamma")
        a_storage, a_settings = app.state.tenant_pool.get(acme_row)
        g_storage, _g_settings = app.state.tenant_pool.get(gamma_row)

        # Shared user across acme and gamma
        create_user(a_storage, username="shared@user.in", password="SharedPass123!", role="employee")
        a_storage.execute("UPDATE users SET email = 'shared@user.in' WHERE username = 'shared@user.in'")
        create_user(g_storage, username="shared@user.in", password="SharedPass123!", role="kiosk")
        g_storage.execute("UPDATE users SET email = 'shared@user.in' WHERE username = 'shared@user.in'")
        remember(master, settings, "acme", ["shared@user.in", "admin@acme.in"])
        remember(master, settings, "gamma", ["shared@user.in", "admin@gamma.in"])

        # 1. Single-tenant centralized login on base_domain -> always requires 2FA OTP
        r1 = client.post(
            "/login",
            headers={"Host": "hrms.fakhriitservices.com"},
            data={"username": "admin@acme.in", "password": "AcmePassword1!"},
            follow_redirects=False,
        )
        assert r1.status_code == 303 and r1.headers["location"] == "/login/otp"

        # Verify branded email queued + encrypted OTP stored in both DBs
        notif = a_storage.query_one("SELECT subject, body, category FROM notifications WHERE category = 'login_otp' ORDER BY id DESC LIMIT 1")
        assert notif is not None and "sign-in verification code" in notif["subject"]
        plat_otp = master.query_one("SELECT * FROM platform_live_otps WHERE tenant_slug = 'acme' AND username = 'admin@acme.in'")
        assert plat_otp is not None
        live_code = decrypt_secret(settings, plat_otp["code_encrypted"])
        assert len(live_code) == 6 and live_code in notif["body"]

        # Resend OTP issues a fresh code and shows confirmation
        resend_resp = client.post(
            "/login/otp/resend",
            headers={"Host": "hrms.fakhriitservices.com"},
            follow_redirects=False,
        )
        assert resend_resp.status_code == 303 and resend_resp.headers["location"] == "/login/otp?resent=1"
        resent_page = client.get("/login/otp?resent=1", headers={"Host": "hrms.fakhriitservices.com"})
        assert resent_page.status_code == 200 and "A new 6-digit OTP has been sent." in resent_page.text
        plat_otp = master.query_one("SELECT * FROM platform_live_otps WHERE tenant_slug = 'acme' AND username = 'admin@acme.in'")
        live_code = decrypt_secret(settings, plat_otp["code_encrypted"])

        # Platform /otps shows it
        client.post(
            "/login",
            headers={"Host": "platform.hrms.fakhriitservices.com"},
            data={"email": "kuldeepmaurya4296@gmail.com", "password": "Test-Platform-Pass!"},
            follow_redirects=False,
        )
        p_otps = client.get("/otps", headers={"Host": "platform.hrms.fakhriitservices.com"})
        assert p_otps.status_code == 200 and live_code in p_otps.text

        # Tenant admin /settings/otps: acme sees it, gamma does NOT
        g_login = client.post(
            "/login",
            headers={"Host": "gamma.hrms.fakhriitservices.com"},
            data={"username": "admin@gamma.in", "password": "GammaPassword1!"},
            follow_redirects=False,
        )
        assert g_login.status_code == 303
        g_otps = client.get("/settings/otps", headers={"Host": "gamma.hrms.fakhriitservices.com"})
        assert g_otps.status_code == 200 and live_code not in g_otps.text

        # Verify OTP on centralized host -> redirects to acme /auth/handoff and deletes OTP from both DBs
        v_resp = client.post(
            "/login/otp",
            headers={"Host": "hrms.fakhriitservices.com"},
            data={"code": live_code},
            follow_redirects=False,
        )
        assert v_resp.status_code == 303
        assert "acme.hrms.fakhriitservices.com/auth/handoff?token=" in v_resp.headers["location"]
        assert master.query_one("SELECT id FROM platform_live_otps WHERE tenant_slug = 'acme' AND username = 'admin@acme.in'") is None
        assert a_storage.query_one("SELECT id FROM otp_codes WHERE used_at IS NULL") is None

        # Follow handoff on acme host -> lands on /dashboard and can see /settings/otps
        handoff_path = v_resp.headers["location"].split("acme.hrms.fakhriitservices.com", 1)[1]
        h_resp = client.get(handoff_path, headers={"Host": "acme.hrms.fakhriitservices.com"}, follow_redirects=False)
        assert h_resp.status_code == 303 and h_resp.headers["location"] == "/dashboard"

        # Active session guard: while logged in on acme, /login, POST /login, /login/otp all redirect to /dashboard
        assert client.get("/login", headers={"Host": "acme.hrms.fakhriitservices.com"}, follow_redirects=False).headers["location"] == "/dashboard"
        assert client.post("/login", headers={"Host": "acme.hrms.fakhriitservices.com"}, data={"username": "x", "password": "y"}, follow_redirects=False).headers["location"] == "/dashboard"
        assert client.get("/login/otp", headers={"Host": "acme.hrms.fakhriitservices.com"}, follow_redirects=False).headers["location"] == "/dashboard"
        assert client.post("/login/otp", headers={"Host": "acme.hrms.fakhriitservices.com"}, data={"code": "000000"}, follow_redirects=False).headers["location"] == "/dashboard"

        # 2. Multi-tenant picker: pick first, NO OTP sent before picking!
        pick_page = client.post(
            "/login",
            headers={"Host": "hrms.fakhriitservices.com"},
            data={"username": "shared@user.in", "password": "SharedPass123!"},
            follow_redirects=False,
        )
        assert pick_page.status_code == 200 and "Choose your workspace" in pick_page.text
        assert master.query_one("SELECT id FROM platform_live_otps WHERE username = 'shared@user.in'") is None

        picked = client.post(
            "/login/pick-tenant",
            headers={"Host": "hrms.fakhriitservices.com"},
            data={"tenant_slug": "gamma"},
            follow_redirects=False,
        )
        assert picked.status_code == 303 and picked.headers["location"] == "/login/otp"
        g_otp = master.query_one("SELECT * FROM platform_live_otps WHERE tenant_slug = 'gamma' AND username = 'shared@user.in'")
        assert g_otp is not None and g_otp["role"] == "kiosk"

        # 3. Expired OTP auto-deletion from DB and dashboards
        master.execute(
            "INSERT INTO platform_live_otps (tenant_slug, org_name, user_id, username, role, target_email, code_encrypted, created_at, expires_at) "
            "VALUES ('acme', 'Acme Corp', 1, 'expired_user', 'employee', 'e@acme.in', ?, '2020-01-01T00:00:00Z', '2020-01-01T00:05:00Z')",
            (encrypt_secret(settings, "111222"),),
        )
        a_storage.execute(
            "INSERT INTO otp_codes (user_id, code_hash, code_encrypted, target_email, created_at, expires_at) "
            "VALUES (1, 'h', ?, 'e@acme.in', '2020-01-01T00:00:00Z', '2020-01-01T00:05:00Z')",
            (encrypt_secret(a_settings, "111222"),),
        )
        p_after = client.get("/otps", headers={"Host": "platform.hrms.fakhriitservices.com"})
        a_after = client.get("/settings/otps", headers={"Host": "acme.hrms.fakhriitservices.com"})
        assert "111222" not in p_after.text and "111222" not in a_after.text
        assert master.query_one("SELECT id FROM platform_live_otps WHERE username = 'expired_user'") is None
        assert a_storage.query_one("SELECT id FROM otp_codes WHERE target_email = 'e@acme.in'") is None



