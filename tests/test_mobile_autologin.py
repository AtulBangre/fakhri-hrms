"""Tests for universal mobile direct login, auto-organization discovery, and single-use handoff."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from fastapi.testclient import TestClient

from app.auth import hash_password
from app.config import Settings
from app.db import Storage, utcnow_iso
from app.main import create_app
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant


def _seed_user(tenant_dir: Path, settings: Settings, *, username: str, email: str, password: str, role: str = "employee"):
    st = Storage(Settings(data_dir=tenant_dir, secret_key=settings.secret_key, saas_mode=True))
    try:
        pw_h, pw_s = hash_password(password)
        st.execute(
            """
            INSERT INTO users (username, email, password_hash, salt, role, display_name, active, created_at, permissions_json, dept_scope_json, login_otp_mode)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, '[]', '[]', 'off')
            """,
            (username, email, pw_h, pw_s, role, username, utcnow_iso()),
        )
    finally:
        st.close()


def test_mobile_autologin_single_multi_and_single_use_handoff(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    bootstrap_saas(data_dir, admin_email="owner@fakhri.test", admin_password="OwnerPassword123!")

    settings = Settings(
        data_dir=data_dir,
        saas_mode=True,
        platform_host="platform.localhost",
        base_domain="localhost",
        secret_key="mobile-autologin-test-secret-key",
        secure_cookies=False,
    )
    master = MasterStorage(data_dir / "master.db")
    starter = master.query_one("SELECT id FROM plans WHERE slug = 'starter'")
    assert starter is not None

    provision_tenant(
        master,
        settings,
        slug="alpha",
        org_name="Alpha Tech",
        plan_id=starter["id"],
        status="active",
        admin_name="Alpha HR",
        admin_email="hr@alpha.test",
        admin_password="AlphaHrPassword1!",
    )
    provision_tenant(
        master,
        settings,
        slug="beta",
        org_name="Beta Corp",
        plan_id=starter["id"],
        status="active",
        admin_name="Beta HR",
        admin_email="hr@beta.test",
        admin_password="BetaHrPassword1!",
    )
    master.close()

    _seed_user(data_dir / "tenants" / "alpha", settings, username="alice", email="alice@alpha.test", password="UserPass123!")
    # Shared email/password across alpha and beta for multi-org test
    _seed_user(data_dir / "tenants" / "alpha", settings, username="shared", email="shared@multi.test", password="SharedPass123!")
    _seed_user(data_dir / "tenants" / "beta", settings, username="shared", email="shared@multi.test", password="SharedPass123!")

    app = create_app(settings)
    with TestClient(app) as client:
        # 1. Wrong credentials -> 401 generic error + Capacitor CORS header
        bad = client.post(
            "http://platform.localhost/api/public/mobile-login",
            json={"identifier": "alice@alpha.test", "password": "WrongPassword"},
            headers={"Origin": "https://localhost"},
        )
        assert bad.status_code == 401
        assert bad.headers.get("access-control-allow-origin") == "https://localhost"
        assert "invalid" in bad.json()["error"].lower()

        # 2. Single-org match -> authenticated + handoff_url
        ok = client.post(
            "http://platform.localhost/api/public/mobile-login",
            json={"identifier": "alice@alpha.test", "password": "UserPass123!"},
            headers={"Origin": "https://localhost"},
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["status"] == "authenticated"
        assert body["slug"] == "alpha"
        parsed = urlparse(body["handoff_url"])
        assert parsed.netloc == "alpha.localhost"

        # Follow handoff URL on alpha.localhost -> sets session cookie & redirects to /me
        handoff = client.get(f"http://alpha.localhost{parsed.path}?{parsed.query}", follow_redirects=False)
        assert handoff.status_code == 303
        assert handoff.headers["location"] == "/me"
        assert "hrms_session" in handoff.cookies

        # Replay of same single-use handoff token must fail back to /login
        replay = client.get(f"http://alpha.localhost{parsed.path}?{parsed.query}", follow_redirects=False)
        assert replay.status_code == 303
        assert replay.headers["location"] == "/login"

        # 3. Multi-org match -> returns org picker, then slug selection logs in
        multi = client.post(
            "http://platform.localhost/api/public/mobile-login",
            json={"identifier": "shared@multi.test", "password": "SharedPass123!"},
        )
        assert multi.status_code == 200
        m_body = multi.json()
        assert m_body["status"] == "multiple"
        assert {o["slug"] for o in m_body["organizations"]} == {"alpha", "beta"}

        chosen = client.post(
            "http://platform.localhost/api/public/mobile-login",
            json={"identifier": "shared@multi.test", "password": "SharedPass123!", "slug": "beta"},
        )
        assert chosen.status_code == 200
        assert chosen.json()["status"] == "authenticated"
        assert chosen.json()["slug"] == "beta"
