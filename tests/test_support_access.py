"""S16: tenants control platform support access; admins are told about each visit."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Storage
from app.main import create_app
from app.platform.auth import create_support_token
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant


def _boot(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    bootstrap_saas(data_dir, admin_email="owner@fakhri.test", admin_password="OwnerPassword123!")
    settings = Settings(data_dir=data_dir, saas_mode=True, platform_host="platform.localhost", base_domain="localhost",
                        secret_key="support-access-secret", secure_cookies=False)
    master = MasterStorage(data_dir / "master.db")
    starter = master.query_one("SELECT id FROM plans WHERE slug = 'starter'")
    provision_tenant(master, settings, slug="acme", org_name="Acme", plan_id=starter["id"], status="active",
                     admin_name="Acme HR", admin_email="hr@acme.test", admin_password="AcmeHrPassword1!")
    master.close()
    return settings, data_dir / "tenants" / "acme"


def _set(tenant_dir: Path, settings: Settings, value: str) -> None:
    st = Storage(Settings(data_dir=tenant_dir, secret_key=settings.secret_key, saas_mode=True))
    st.set_setting("support_access", value)
    st.close()


def test_support_access_off_read_only_and_full(tmp_path):
    settings, tenant_dir = _boot(tmp_path)
    app = create_app(settings)
    with TestClient(app, base_url="http://acme.localhost") as c:
        _set(tenant_dir, settings, "off")
        tok = create_support_token(settings, "acme", "owner@fakhri.test")
        assert c.get(f"/auth/support-login?token={tok}", follow_redirects=False).status_code == 403

        _set(tenant_dir, settings, "read_only")
        tok = create_support_token(settings, "acme", "owner@fakhri.test")
        r = c.get(f"/auth/support-login?token={tok}", follow_redirects=False)
        assert r.status_code == 303
        page = c.get("/settings")
        assert page.status_code == 200 and "Support session" in page.text
        csrf = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
        blocked = c.post("/employees", data={"_csrf": csrf, "name": "Ghost"}, follow_redirects=False)
        assert blocked.status_code == 403 and "read-only support" in blocked.text

        st = app.state.tenant_pool.get(app.state.master_db.get_tenant_by_slug("acme"))[0]
        mails = st.query("SELECT recipient FROM notifications WHERE category = 'support_login'")
        assert {m["recipient"] for m in mails} == {"hr@acme.test"}
        audit = st.query("SELECT actor, detail FROM audit_log WHERE action = 'SUPPORT_LOGIN'")
        assert audit and audit[-1]["actor"] == "platform:owner@fakhri.test" and "read-only" in audit[-1]["detail"]


def test_strict_production_requires_platform_totp(tmp_path):
    from app.platform.routes import create_platform_app

    data_dir = tmp_path / "d"
    data_dir.mkdir()
    bootstrap_saas(data_dir, admin_email="owner@fakhri.test", admin_password="OwnerPassword123!")
    settings = Settings(data_dir=data_dir, saas_mode=True, secret_key="strict-secret", strict_production=True)
    master = MasterStorage(data_dir / "master.db")
    try:
        c = TestClient(create_platform_app(settings, master))
        c.post("/login", data={"email": "owner@fakhri.test", "password": "OwnerPassword123!"})
        r = c.get("/tenants", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/account")
        assert c.get("/account").status_code == 200
        master.execute("UPDATE platform_admins SET totp_secret = 'JBSWY3DPEHPK3PXP'")
        assert c.get("/tenants", follow_redirects=False).status_code == 200
    finally:
        master.close()
