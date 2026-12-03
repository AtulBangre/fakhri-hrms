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
