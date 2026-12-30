"""Phase 1 of ui-ux.md: after an action people land where they started.

Covers the return address helper, one-time messages in a signed cookie, ``?tab=``
pages rendered on the server, Settings section anchors, back links that keep list
filters, and the cache policy for HTML pages.
"""

from __future__ import annotations

import re
import time

import pytest
from fastapi.testclient import TestClient

from app import navigation
from app.navigation import FLASH_COOKIE, back_query, read_flash, safe_return, sign_flash, with_params
from app.services import leave as leave_service
from tests.conftest import flash_of
from tests.helpers import csrf_of


# ---------------------------------------------------------------- return addresses
@pytest.mark.parametrize(
    "value",
    [
        "https://evil.example/x",
        "//evil.example/x",
        "/\\evil.example",
        "javascript:alert(1)",
        "leave",
        "",
        None,
        "/leave\r\nSet-Cookie: x=1",
        "/" + "a" * 2100,
    ],
)
def test_safe_return_refuses_anything_off_site(value):
    assert safe_return(value, "/fallback") == "/fallback"


def test_safe_return_keeps_query_and_fragment_but_drops_messages():
    got = safe_return("/leave?tab=pending&ok=Done&err=x&status=all#pending-4", "/")
    assert got == "/leave?tab=pending&status=all#pending-4"


def test_with_params_replaces_existing_keys_and_keeps_fragment():
    assert with_params("/payroll?period=2026-01#slip-3", period="2026-02", x=None) == "/payroll?period=2026-02#slip-3"


def test_back_query_only_for_filtered_lists():
    class _Req:
        def __init__(self, path, query):
            from starlette.datastructures import QueryParams, URL

            self.url = URL(f"http://t{path}" + (f"?{query}" if query else ""))
            self.query_params = QueryParams(query)

    assert back_query(_Req("/employees", "")) == ""
    assert back_query(_Req("/employees", "q=ravi&status=active")) == "?back=%2Femployees%3Fq%3Dravi%26status%3Dactive"


# ---------------------------------------------------------------- one-time messages
def test_flash_cookie_is_signed_scoped_and_expires(monkeypatch):
    cookie = sign_flash("secret-a", "acme", {"ok": "Saved"})
    assert read_flash("secret-a", "acme", cookie) == {"ok": "Saved"}
    # another organisation, another key, or a tampered body is ignored
    assert read_flash("secret-a", "other-org", cookie) == {}
    assert read_flash("secret-b", "acme", cookie) == {}
    body, sig = cookie.rsplit(".", 1)
    assert read_flash("secret-a", "acme", body[:-2] + "AA." + sig) == {}
    # and it does not outlive its short life
    later = time.time() + navigation.FLASH_TTL_SECONDS + 5
    monkeypatch.setattr(navigation.time, "time", lambda: later)
    assert read_flash("secret-a", "acme", cookie) == {}


def test_message_travels_in_cookie_and_shows_once(hr_client: TestClient, staff):
    csrf = csrf_of(hr_client)
    response = hr_client.post(
        "/settings/values",
        data={"_csrf": csrf, "late_grace_minutes": "21", "return_to": "/settings?cat=late#settings-form"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert "ok=" not in location and "err=" not in location
    assert location == "/settings?cat=late#settings-form"
    assert "x-hrms-flash" not in response.headers  # internal header never reaches the browser
    assert "Saved 1 setting" in flash_of(response)["ok"]

    first = hr_client.get("/settings?cat=late")
    assert "Saved 1 setting" in first.text
    second = hr_client.get("/settings?cat=late")
    assert "Saved 1 setting" not in second.text


def test_forged_flash_cookie_is_ignored(hr_client: TestClient):
    hr_client.cookies.set(FLASH_COOKIE, sign_flash("not-the-real-secret", "-", {"ok": "Forged text"}))
    page = hr_client.get("/dashboard")
    assert "Forged text" not in page.text


def test_a_link_cannot_make_the_app_say_something(hr_client: TestClient):
    page = hr_client.get("/dashboard?ok=Call+this+number&err=Account+blocked").text
    assert "Call this number" not in page and "Account blocked" not in page


# ---------------------------------------------------------------- stay in place
def _pending_leave(storage, settings, employee_id: int) -> int:
    row = leave_service.apply_leave(
        storage, settings, employee_id=employee_id, leave_type="unpaid",
        from_date="2026-03-10", to_date="2026-03-10", status="pending", reason="family",
    )
    return int(row["leave"]["id"])


def test_leave_approve_returns_to_the_page_it_came_from(hr_client: TestClient, storage, settings, staff):
    first = _pending_leave(storage, settings, staff[0]["id"])
    second = _pending_leave(storage, settings, staff[1]["id"])
    csrf = csrf_of(hr_client)
    response = hr_client.post(
        f"/leave/{first}/approve",
        data={"_csrf": csrf, "return_to": f"/leave?tab=pending&status=all#pending-{second}"},
        follow_redirects=False,
    )
    assert response.headers["location"] == f"/leave?tab=pending&status=all#pending-{second}"
    assert "ok" in flash_of(response)


def test_leave_actions_without_return_to_default_to_their_tab(hr_client: TestClient, storage, settings, staff):
    leave_id = _pending_leave(storage, settings, staff[0]["id"])
    csrf = csrf_of(hr_client)
    response = hr_client.post(f"/leave/{leave_id}/approve", data={"_csrf": csrf}, follow_redirects=False)
    assert response.headers["location"] == "/leave?tab=pending"


def test_external_return_to_is_refused(hr_client: TestClient, storage, settings, staff):
    leave_id = _pending_leave(storage, settings, staff[0]["id"])
    csrf = csrf_of(hr_client)
    response = hr_client.post(
        f"/leave/{leave_id}/approve",
        data={"_csrf": csrf, "return_to": "https://evil.example/phish"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/leave?tab=pending"


def test_leave_tab_is_rendered_on_the_server(hr_client: TestClient, storage, settings, staff):
    leave_id = _pending_leave(storage, settings, staff[0]["id"])
    page = hr_client.get("/leave?tab=records&period=2026-03").text
    assert 'class="leave-tab-btn active" id="btn-tab-records" aria-selected="true"' in page
    assert re.search(r'id="btn-tab-pending"[^>]*aria-selected="false"', page)
    assert f'id="leave-{leave_id}"' in page and f'id="pending-{leave_id}"' in page
    # with something waiting and no tab asked for, the queue opens first
    assert re.search(r'id="btn-tab-pending"[^>]*aria-selected="true"', hr_client.get("/leave").text)


def test_salary_save_defaults_to_the_salary_tab(hr_client: TestClient, staff):
    emp = staff[0]
    csrf = csrf_of(hr_client)
    response = hr_client.post(
        f"/employees/{emp['id']}/salary",
        data={"_csrf": csrf, "monthly_gross": "30000", "basic": "15000", "hra": "6000"},
        follow_redirects=False,
    )
    assert response.headers["location"].startswith(f"/employees/{emp['id']}?tab=salary")


def test_profile_tab_and_back_link_keep_state(hr_client: TestClient, staff):
    emp = staff[0]
    page = hr_client.get(f"/employees/{emp['id']}?tab=salary&back=%2Femployees%3Fstatus%3Dall").text
    assert 'href="/employees?status=all"' in page
    assert 'data-tab="salary" role="tab" aria-selected="true"' in page
    hostile = hr_client.get(f"/employees/{emp['id']}?back=https%3A%2F%2Fevil.example").text
    # an off-site back address falls back to the plain list
    assert 'class="back-link" href="/employees"' in hostile
    assert 'href="https://evil.example' not in hostile


@pytest.mark.parametrize(
    ("path", "data", "location"),
    [
        ("/settings/users", {"username": "x", "password": "short", "role": "hr"}, "/settings/logins#add-login"),
        ("/settings/shifts", {"name": " ", "start_time": "09:00", "end_time": "18:00"}, "/settings/shifts#shifts"),
        ("/settings/value", {"key": "no_such_key", "value": "1"}, "/settings"),
    ],
)
def test_settings_redirects_keep_their_section(hr_client: TestClient, path, data, location):
    csrf = csrf_of(hr_client)
    response = hr_client.post(path, data={"_csrf": csrf, **data}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == location
    assert "err" in flash_of(response)


def test_settings_login_actions_return_to_that_login(hr_client: TestClient, storage, hr_user, kiosk_user):
    kiosk_id = storage.query_one("SELECT id FROM users WHERE role = 'kiosk'")["id"]
    csrf = csrf_of(hr_client)
    response = hr_client.post(f"/settings/users/{kiosk_id}/password",
                              data={"_csrf": csrf, "password": "brand-new-pass"}, follow_redirects=False)
    assert response.headers["location"] == f"/settings/logins#user-{kiosk_id}"
    page = hr_client.get("/settings/logins").text
    assert f'id="user-{kiosk_id}"' in page
    for path, section in (("/settings", "settings-form"), ("/settings/logins", "logins"), ("/settings/logins", "add-login"),
                          ("/settings/shifts", "shifts"), ("/settings/leave", "holidays")):
        assert f'id="{section}"' in hr_client.get(path).text, (path, section)


# ---------------------------------------------------------------- cache policy
def test_cache_policy_for_html_pages(hr_client: TestClient, staff):
    assert hr_client.get("/dashboard").headers["cache-control"] == "private, no-cache"
    assert hr_client.get("/payroll").headers["cache-control"] == "no-store"
    assert hr_client.get(f"/employees/{staff[0]['id']}").headers["cache-control"] == "no-store"


def test_logout_clears_the_browser_cache(hr_client: TestClient):
    csrf = csrf_of(hr_client)
    response = hr_client.post("/logout", data={"_csrf": csrf}, follow_redirects=False)
    assert "no-store" in (response.headers.get("cache-control") or "")
