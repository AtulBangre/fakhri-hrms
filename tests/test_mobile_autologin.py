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

        # 4. A user added after the last directory sync: the app asks for the company code
        #    (no password spraying across organisations), then the code signs them in.
        _seed_user(data_dir / "tenants" / "alpha", settings, username="newbie", email="newbie@alpha.test", password="NewbiePass123!")
        unknown = client.post(
            "http://platform.localhost/api/public/mobile-login",
            json={"identifier": "newbie@alpha.test", "password": "NewbiePass123!"},
        )
        assert unknown.status_code == 401 and unknown.json()["workspace_hint"] is True
        with_code = client.post(
            "http://platform.localhost/api/public/mobile-login",
            json={"identifier": "newbie@alpha.test", "password": "NewbiePass123!", "slug": "alpha"},
        )
        assert with_code.status_code == 200 and with_code.json()["status"] == "authenticated"
        # ... and from now on no code is needed.
        again = client.post(
            "http://platform.localhost/api/public/mobile-login",
            json={"identifier": "newbie@alpha.test", "password": "NewbiePass123!"},
        )
        assert again.status_code == 200 and again.json()["slug"] == "alpha"

        # 5. POST handoff (token never appears in a URL) works once.
        tok = again.json()["handoff_token"]
        posted = client.post("http://alpha.localhost/auth/handoff", data={"token": tok}, follow_redirects=False)
        assert posted.status_code == 303 and posted.headers["location"] == "/me"
        assert client.post("http://alpha.localhost/auth/handoff", data={"token": tok},
                           follow_redirects=False).headers["location"] == "/login"

        # 6. Repeated wrong passwords lock the account (same lockout as the web login).
        for _ in range(12):
            r = client.post(
                "http://platform.localhost/api/public/mobile-login",
                json={"identifier": "alice@alpha.test", "password": "nope-nope"},
            )
        assert r.status_code in (401, 429)
        locked = client.post(
            "http://platform.localhost/api/public/mobile-login",
            json={"identifier": "alice@alpha.test", "password": "UserPass123!"},
        )
        assert locked.status_code == 429


def test_mobile_login_sends_otp_users_to_the_web_login(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    bootstrap_saas(data_dir, admin_email="owner@fakhri.test", admin_password="OwnerPassword123!")
    settings = Settings(data_dir=data_dir, saas_mode=True, platform_host="platform.localhost",
                        base_domain="localhost", secret_key="mobile-otp-test-secret-key", secure_cookies=False)
    master = MasterStorage(data_dir / "master.db")
    starter = master.query_one("SELECT id FROM plans WHERE slug = 'starter'")
    provision_tenant(master, settings, slug="gamma", org_name="Gamma", plan_id=starter["id"], status="active",
                     admin_name="Gamma HR", admin_email="hr@gamma.test", admin_password="GammaHrPassword1!")
    master.close()
    _seed_user(data_dir / "tenants" / "gamma", settings, username="otpuser", email="otp@gamma.test", password="OtpUserPass123!")
    st = Storage(Settings(data_dir=data_dir / "tenants" / "gamma", secret_key=settings.secret_key, saas_mode=True))
    st.execute("UPDATE users SET login_otp_mode = 'self' WHERE username = 'otpuser'")
    st.close()

    with TestClient(create_app(settings)) as client:
        r = client.post("http://platform.localhost/api/public/mobile-login",
                        json={"identifier": "otp@gamma.test", "password": "OtpUserPass123!"})
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "otp_required"
        assert "handoff_token" not in body and "handoff_url" not in body
        assert body["login_url"].startswith("http")


def test_role_session_lifetimes(tmp_path: Path):
    from app.auth import ROLE_EMPLOYEE, ROLE_HR, ROLE_KIOSK, session_lifetime_seconds

    settings = Settings(data_dir=tmp_path, secret_key="session-ttl-test-secret", saas_mode=False)
    assert settings.employee_session_days == 30
    assert session_lifetime_seconds(settings, ROLE_EMPLOYEE) == 30 * 86400
    assert session_lifetime_seconds(settings, ROLE_HR) == settings.hr_session_hours * 3600
    assert session_lifetime_seconds(settings, ROLE_KIOSK) == settings.kiosk_session_days * 86400
    assert session_lifetime_seconds(settings, "admin") == settings.hr_session_hours * 3600

    with TestClient(create_app(settings)) as client:
        st = client.app.state.storage
        pw_h, pw_s = hash_password("EmpPass123!")
        st.execute(
            """
            INSERT INTO users (username, email, password_hash, salt, role, display_name, active, created_at, permissions_json, dept_scope_json, login_otp_mode)
            VALUES (?, ?, ?, ?, 'employee', 'Emp User', 1, ?, '[]', '[]', 'off')
            """,
            ("emp30", "emp30@co.in", pw_h, pw_s, utcnow_iso()),
        )
        res = client.post("/login", data={"username": "emp30", "password": "EmpPass123!"}, follow_redirects=False)
        assert res.status_code == 303
        set_cookie = res.headers.get("set-cookie", "")
        assert "Max-Age=2592000" in set_cookie
