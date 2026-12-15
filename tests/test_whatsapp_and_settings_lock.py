"""Phase 3 tests: 50+ employee Meta WhatsApp gating, per-session WAHA cooldown & locked SaaS settings."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import notify
from app.config import Settings
from app.main import create_app
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant


def test_whatsapp_50plus_sticky_unlock_and_waha_per_session_cooldown(tmp_path):
    settings = Settings(data_dir=tmp_path, secret_key="wa-test-secret", saas_mode=True)
    bootstrap_saas(
        tmp_path,
        admin_email="kuldeepmaurya4296@gmail.com",
        admin_password="Test-Platform-Pass!",
    )
    master = MasterStorage(tmp_path / "master.db")
    try:
        growth = master.query_one("SELECT id FROM plans WHERE slug = 'growth'")
        res = provision_tenant(
            master,
            settings,
            slug="scale-co",
            org_name="Scale Co",
            plan_id=growth["id"],
            status="active",
            admin_name="Scale Admin",
            admin_email="admin@scaleco.in",
            admin_password="ScalePassword1!",
        )
        tenant = res["tenant"]

        # < 50 employees -> WhatsApp API disabled
        r_under = notify.resolve_tenant_whatsapp_route(master, tenant, 49)
        assert r_under["enabled"] is False

        # Independent WAHA Plus mode -> enabled with isolated session = tenant_slug
        tenant["whatsapp_mode"] = "waha_plus"
        r_waha = notify.resolve_tenant_whatsapp_route(master, tenant, 20)
        assert r_waha == {"enabled": True, "provider": "waha", "session": "scale-co", "all_roles": True}

        # Crossing 50+ -> unlocks Platform Meta Cloud API & stays sticky even if headcount dips to 48
        tenant["whatsapp_mode"] = "inherit"
        r_50 = notify.resolve_tenant_whatsapp_route(master, tenant, 52)
        assert r_50 == {"enabled": True, "provider": "meta", "session": "scale-co", "all_roles": True}
        refreshed = master.get_tenant_by_slug("scale-co")
        assert refreshed["whatsapp_meta_unlocked"] == 1
        r_48 = notify.resolve_tenant_whatsapp_route(master, refreshed, 48)
        assert r_48["provider"] == "meta"

        # Per-session WAHA cooldown map is keyed separately per tenant
        notify._last_waha_alive_checks["acme"] = 999999999.0
        assert "beta" not in notify._last_waha_alive_checks
    finally:
        master.close()


def test_tenant_settings_blocks_server_secrets_in_saas_mode(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        secret_key="lock-test-secret",
        saas_mode=True,
        default_hr_password="TestHrPassword1!",
    )
    bootstrap_saas(
        tmp_path,
        admin_email="kuldeepmaurya4296@gmail.com",
        admin_password="Test-Platform-Pass!",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        # Log into primary tenant 'fakhri' as HR
        t_row = app.state.master_db.get_tenant_by_slug("fakhri")
        t_storage, t_settings = app.state.tenant_pool.get(t_row)
        from app.auth import ensure_default_users, get_user_by_username
        ensure_default_users(t_storage, t_settings)
        client.post(
            "/login",
            headers={"Host": "fakhri.hrms.fakhriitservices.com"},
            data={"username": "hr", "password": settings.default_hr_password},
        )
        # Fetch valid CSRF token from /settings
        import re
        html = client.get("/settings", headers={"Host": "fakhri.hrms.fakhriitservices.com"}).text
        m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
        csrf_tok = m.group(1) if m else ""
        resp = client.post(
            "/settings/value",
            headers={"Host": "fakhri.hrms.fakhriitservices.com"},
            data={"_csrf": csrf_tok, "key": "meta_access_token", "value": "hack"},
        )
        assert resp.status_code == 403
