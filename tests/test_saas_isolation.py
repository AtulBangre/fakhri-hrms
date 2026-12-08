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


