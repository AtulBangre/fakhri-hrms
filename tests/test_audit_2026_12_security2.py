"""Second security pass of December 2026 (S23 to S35). Each test fails on the code before the fixes."""

from __future__ import annotations

import io
import json
import re
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from app import auth, logo, xlsx
from app.face import IdentificationResult
from app.platform import auth as platform_auth
from app.platform.provisioning import validate_slug
from app.services import account, orgtime, sync_supabase
from app.services import attendance as attendance_service
from app.services import leave as leave_service
from tests.conftest import flash_of
from tests.helpers import csrf_of
from tests.test_audit_2026_12_security import PASSWORD, make_login, saas, sign_in, submit  # noqa: F401

ACME_PASSWORD = "AcmeHrPassword1!"


# ------------------------------------------------------------ S23, S34: reset codes
def test_guesses_sent_together_each_use_an_attempt(storage, settings, hr_user, monkeypatch):
    user = auth.get_user_by_username(storage, "hr")
    account.issue_otp(storage, settings, user)
    checked, real = [], account._hash

    def slow(code, *, salt):
        if salt != "0" * 16:
            checked.append(code)
            time.sleep(0.05)
        return real(code, salt=salt)

    monkeypatch.setattr(account, "_hash", slow)
    guesses = [threading.Thread(target=account.verify_otp, args=(storage, settings, user["id"], f"x{n}")) for n in range(25)]
    [t.start() for t in guesses]
    [t.join() for t in guesses]
    assert len(checked) == settings.otp_max_attempts


def test_a_reset_code_works_once(storage, settings, hr_user):
    user = auth.get_user_by_username(storage, "hr")
    code = account.issue_otp(storage, settings, user)
    assert account.verify_otp(storage, settings, user["id"], code) == (True, "ok")
    assert account.verify_otp(storage, settings, user["id"], code)[0] is False


def test_reset_pages_say_the_same_for_real_and_unknown_accounts(client, storage):
    make_login(storage, "zq-real")
    storage.execute("UPDATE users SET email = 'real@example.com' WHERE username = 'zq-real'")

    def replies(name):
        asked = [flash_of(client.post("/forgot-password", data={"username": name}, follow_redirects=False)) for _ in range(2)]
        tried = [client.post("/reset-password", data={"username": name, "code": "000000", "password": "Newpass123!"}).text
                 for _ in range(7)]
        return asked, [text.replace(name, "NAME") for text in tried]

    assert replies("zq-real") == replies("zq-fake")


def test_reset_requests_are_limited(client, storage, settings, hr_user):
    storage.execute("UPDATE users SET email = 'hr@example.com' WHERE username = 'hr'")
    settings.otp_cooldown_seconds = 0
    for _ in range(12):
        account.request_reset(storage, settings, "hr")
    assert storage.scalar("SELECT COUNT(*) FROM otp_codes") == account.RESET_CODES_PER_HOUR
    codes = [client.post("/reset-password", data={"username": "x", "code": "1", "password": "Newpass123!"}).status_code
             for _ in range(22)]
    assert codes.count(429) == 2


# ----------------------------------------------------------------- S24: the mirror
class _Cursor:
    def __init__(self, conn):
        self.conn, self.answer = conn, []

    def execute(self, sql, params=None):
        self.conn.sql.append(sql)
        self.answer = [("password_hash",), ("salt",)] if "column_name FROM information_schema" in sql and params == ("users",) else []

    def fetchall(self):
        return self.answer


class _Conn:
    def __init__(self):
        self.sql, self.rows = [], {}

    def cursor(self):
        return _Cursor(self)

    def commit(self): ...
    def rollback(self): ...
    def close(self): ...


@pytest.fixture
def mirror(monkeypatch):
    conn = _Conn()
    monkeypatch.setattr(sync_supabase, "HAS_PSYCOPG2", True)
    monkeypatch.setattr(sync_supabase, "get_pg_connection", lambda _url: conn)
    monkeypatch.setattr(sync_supabase, "execute_batch", lambda _c, sql, rows, page_size=0: conn.rows.setdefault(
        re.search(r'INTO "(\w+)"', sql)[1], []).extend((sql, row) for row in rows), raising=False)
    return conn


def test_the_mirror_gets_no_secrets_and_is_closed(storage, settings, staff, hr_user, mirror):
    storage.set_setting("supabase_db_url", "postgresql://u:TopSecret@db/x")
    storage.set_setting("passkeys:1", "[]")
    ok, message, _ = sync_supabase.sync_database(storage, settings, override_url="postgres://x")
    assert ok, message
    assert "password_hash" not in mirror.rows["users"][0][0] and '"salt"' not in mirror.rows["users"][0][0]
    keys = {row[0] for _sql, row in mirror.rows["app_settings"]}
    assert keys and not keys & {"supabase_db_url", "passkeys:1"}
    created = {re.search(r'EXISTS "(\w+)"', q)[1] for q in mirror.sql if q.startswith("CREATE TABLE")}
    closed = {re.search(r'TABLE "(\w+)"', q)[1] for q in mirror.sql if "ENABLE ROW LEVEL SECURITY" in q}
    assert created and created <= closed
    assert 'UPDATE "users" SET "password_hash" = NULL WHERE "password_hash" IS NOT NULL' in mirror.sql
    assert 'SET search_path TO "hrms_private";' in mirror.sql


def test_an_empty_or_missing_database_never_empties_the_mirror(storage, settings, staff, hr_user, mirror, tmp_path):
    missing = tmp_path / "gone.db"
    ok, message, _ = sync_supabase.sync_database(None, settings, override_url="postgres://x", schema="tenant_x",
                                                 db_path_override=missing)
    assert not ok and message.startswith(sync_supabase.EMPTY_SOURCE)
    assert not missing.exists() and mirror.sql == []
    storage.execute("DELETE FROM employees")
    ok, *_ = sync_supabase.sync_database(None, settings, override_url="postgres://x", schema="tenant_x",
                                         db_path_override=storage.db_path, must_have=("users",))
    assert ok
    assert not any(re.search(r'(TRUNCATE TABLE|DELETE FROM) "employees"', q) for q in mirror.sql)


def test_a_missing_certificate_file_never_falls_back(monkeypatch, tmp_path):
    monkeypatch.undo()  # the real function; it must refuse before opening any connection
    monkeypatch.setenv("HRMS_SUPABASE_CA_FILE", str(tmp_path / "none.crt"))
    monkeypatch.setattr(sync_supabase.psycopg2, "connect", lambda *a, **k: pytest.fail("connected without the certificate"))
    with pytest.raises(RuntimeError, match="does not exist"):
        sync_supabase.get_pg_connection("postgres://x")


# ------------------------------------------------------ S25, S26: whole-database access
def _acme(app) -> TestClient:
    client = TestClient(app, base_url="http://acme.localhost")
    assert client.post("/login", data={"username": "hr@acme.test", "password": ACME_PASSWORD},
                       follow_redirects=False).status_code == 303
    return client


def _acme_storage(app):
    return app.state.tenant_pool.get(app.state.master_db.get_tenant_by_slug("acme"))[0]


def test_full_export_needs_full_access_and_the_password(saas):  # noqa: F811
    app, _settings = saas
    storage = _acme_storage(app)
    make_login(storage, "setter", permissions=["settings.manage"])
    setter = TestClient(app, base_url="http://acme.localhost")
    setter.post("/login", data={"username": "setter", "password": PASSWORD})
    assert submit(setter, "/billing/export.zip", page="/billing", password=PASSWORD).status_code == 403

    boss = _acme(app)
    assert boss.get("/billing/export.zip", follow_redirects=False).status_code == 303  # an old link downloads nothing
    wrong = submit(boss, "/billing/export.zip", page="/billing", password="nope")
    assert wrong.status_code == 303 and "not correct" in str(flash_of(wrong))
    right = submit(boss, "/billing/export.zip", page="/billing", password=ACME_PASSWORD)
    assert right.status_code == 200 and "employees.csv" in zipfile.ZipFile(io.BytesIO(right.content)).namelist()
    assert storage.scalar("SELECT COUNT(*) FROM notifications WHERE category = 'security'") == 1

    # an overdue customer can still take their data out
    app.state.master_db.execute("UPDATE tenants SET status = 'expired' WHERE slug = 'acme'")
    app.state.tenant_pool.invalidate("acme")
    assert submit(boss, "/billing/export.zip", page="/billing", password=ACME_PASSWORD).status_code == 200


def test_only_full_access_can_see_or_move_the_mirror(hr_client, storage):
    saved = "postgresql://postgres:TopSecretPw@db.example.com/postgres"
    storage.set_setting("supabase_db_url", saved)
    make_login(storage, "setter", permissions=["settings.manage"])
    setter = sign_in(hr_client.app, "setter")
    assert setter.get("/settings/integrations").status_code == 404
    for path in ("config", "test", "sync"):
        assert submit(setter, f"/settings/supabase/{path}", db_url="postgresql://evil/x").status_code == 403
    assert submit(setter, "/settings/value", key="supabase_db_url", value="postgresql://evil/x").status_code == 403
    submit(setter, "/settings/values", supabase_db_url="postgresql://evil/x", supabase_sync_enabled="1")
    assert storage.get_setting("supabase_db_url") == saved and storage.get_setting("supabase_sync_enabled", "0") != "1"

    page = hr_client.get("/settings/integrations")
    assert page.status_code == 200 and "TopSecretPw" not in page.text
    assert page.text.count('name="db_url"') == 1 and 'name="supabase_db_url"' not in page.text
    submit(hr_client, "/settings/values", supabase_db_url="")  # the box is always empty: that means unchanged
    submit(hr_client, "/settings/supabase/config", enabled="0", db_url="")
    assert storage.get_setting("supabase_db_url") == saved


# --------------------------------------------------------------- S27: spreadsheets
def _xlsx(sheet: str, shared: str = "") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", f"<worksheet><sheetData>{sheet}</sheetData></worksheet>")
        if shared:
            zf.writestr("xl/sharedStrings.xml", f"<sst>{shared}</sst>")
    return out.getvalue()


def test_spreadsheet_limits(monkeypatch):
    good = _xlsx('<row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr"><is><t>PL</t></is></c></row>'
                 '<row r="3"><c r="A3"><v>7.5</v></c></row>', "<si><r><t>Co</t></r><r><t>de</t></r></si>")
    assert leave_service.parse_spreadsheet_rows(good, "a.xlsx") == [["Code", "", "PL"], ["7.5"]]
    cell = "<c><v>1</v></c>"
    refused = {
        "size": _xlsx("<row>" + " " * (xlsx.MAX_UNCOMPRESSED_XML + 1) + "</row>"),
        "rows": _xlsx(f"<row>{cell}</row>" * (xlsx.MAX_ROWS + 1)),
        "columns": _xlsx(f"<row>{cell * (xlsx.MAX_COLUMNS + 1)}</row>"),
        "cells": _xlsx("<row>" + "<c/>" * (xlsx.MAX_CELLS + 1) + "</row>"),
        "damaged": good[:-40],
        "nesting": _xlsx("<a>" * 500 + "</a>" * 500),
        "text": _xlsx(f'<row><c t="inlineStr"><is><t>{"x" * (xlsx.MAX_CELL_TEXT + 1)}</t></is></c></row>'),
    }
    for reason, raw in refused.items():
        with pytest.raises(ValueError):
            leave_service.parse_spreadsheet_rows(raw, "a.xlsx")
            pytest.fail(reason)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", '<!DOCTYPE x [<!ENTITY a "b">]><worksheet/>')
    with pytest.raises(ValueError, match="Unsafe"):
        xlsx.read_sheet(out.getvalue())


def test_a_refused_import_says_why_and_changes_nothing(hr_client, storage, staff):
    before = storage.query("SELECT * FROM employees ORDER BY id")
    raw = _xlsx("<row><c><v>1</v></c></row>" * (xlsx.MAX_ROWS + 1))
    answer = hr_client.post("/leave/balances/import", data={"_csrf": csrf_of(hr_client, "/leave")},
                            files={"file": ("a.xlsx", raw)}, headers={"accept": "application/json"})
    assert answer.status_code == 400 and "rows" in answer.json()["error"]
    assert storage.query("SELECT * FROM employees ORDER BY id") == before


# ---------------------------------------------------------------- S28, S32: scanner
def test_backdated_scans_and_the_board_follow_permissions(hr_client, storage, settings, staff, fake_face):
    app = hr_client.app
    aarav = staff[0]
    make_login(storage, "nothing")
    make_login(storage, "looker", permissions=["attendance.view"], departments=["Marketing"])
    make_login(storage, "marker", permissions=["attendance.manage"], departments=["Marketing"])
    fake_face.identify_result = IdentificationResult(matched=True, external_id=aarav["code"], similarity=0.9, face_id="f",
                                                     threshold=0.363, faces_in_probe=1, gallery_size=3)
    for name in ("nothing", "looker", "marker"):  # the last one may mark, but not in Engineering
        client = sign_in(app, name)
        sent = client.post("/api/kiosk/offline-sync", headers={"X-CSRF-Token": csrf_of(client, "/account")},
                           data={"scan_id": "ab" * 10, "captured_at": str(int((time.time() - 60) * 1000))},
                           files={"image": ("s.jpg", b"jpeg", "image/jpeg")})
        assert sent.status_code == 403, name  # the tablet keeps its copy on 403
    assert storage.scalar("SELECT COUNT(*) FROM attendance") == 0

    attendance_service.mark_by_face(storage, settings, aarav, moment=orgtime.local_now(settings))
    assert "recent" not in sign_in(app, "nothing").get("/api/kiosk/status").json()
    seen = sign_in(app, "looker").get("/api/kiosk/status").json()
    assert seen["recent"] == [] and seen["counts"]["headcount"] == 1 and seen["counts"]["inside_now"] == 0
    whole = hr_client.get("/api/kiosk/status").json()
    assert whole["recent"][0]["name"] == "Aarav Sharma" and whole["counts"]["inside_now"] == 1


# -------------------------------------------------------------------- S31: Ask HR
def test_ask_hr_checks_the_answer_not_the_words(hr_client, storage, staff):
    make_login(storage, "nothing")
    client = sign_in(hr_client.app, "nothing")
    for question in ("ecr", "bank", "slip", "approve", "enrolled faces", "scan", "sick"):
        assert client.post("/api/ai-hr/query", json={"query": question}).status_code == 403, question
    answer = client.post("/api/ai-hr/query", json={"query": "Aarav balance"}).text
    assert "Aarav" not in answer
    assert client.post("/api/ai-hr/query", json={"query": "upcoming holidays"}).status_code == 200

    make_login(storage, "viewer", permissions=["employees.view"])
    person = sign_in(hr_client.app, "viewer").post("/api/ai-hr/query", json={"query": "Aarav"}).json()["answer"]
    assert "Aarav Sharma" in person and "Leave available" not in person and "Today:" not in person


# --------------------------------------------------------------- S29: support visits
def test_support_cannot_leave_itself_a_way_back_in(saas):  # noqa: F811
    app, settings = saas
    storage = _acme_storage(app)
    token = platform_auth.create_support_token(settings, "acme", "helper@fakhri.test")
    support = TestClient(app, base_url="http://acme.localhost")
    support.get(f"/auth/support-login?token={token}")
    csrf = csrf_of(support, "/settings")
    before = storage.query("SELECT id, password_hash, active, permissions_json FROM users ORDER BY id")
    for path in ("/settings/users", "/settings/users/1/password", "/settings/users/1/rbac", "/settings/users/1/delete",
                 "/settings/users/1/email", "/account/passkeys/remove-all", "/api/passkey/register/options",
                 "/employees/1/portal", "/api/kiosk/devices", "/mobile/register-device"):
        sent = support.post(path, data={"_csrf": csrf, "username": "backdoor", "password": PASSWORD, "role": "hr"},
                            headers={"X-CSRF-Token": csrf}, follow_redirects=False)
        assert sent.status_code == 403, path
    assert storage.query("SELECT id, password_hash, active, permissions_json FROM users ORDER BY id") == before
    storage.set_setting("support_access", "full")
    assert submit(support, "/settings/value", page="/settings", key="support_access", value="full").status_code == 403
    # ordinary help still works, and so does the customer's own login management
    assert submit(support, "/settings/value", page="/settings", key="late_grace_minutes", value="20").status_code == 303
    submit(_acme(app), "/settings/users", page="/settings/logins", username="newhr", password=PASSWORD, role="hr",
           display_name="New HR")
    assert auth.get_user_by_username(storage, "newhr")


# ------------------------------------------------------------------- S30: passkeys
def _give_passkey(storage, user_id, credential="cred-1"):
    storage.set_setting(auth.passkeys_key(user_id), json.dumps([{"id": credential, "name": "Phone", "created_at": "2026-12-01"}]))
    storage.set_setting(auth.passkey_owner_key(credential), str(user_id))


def test_resets_and_disabling_remove_fingerprint_sign_in(storage, hr_user):
    uid = make_login(storage, "someone")
    other = make_login(storage, "other")
    _give_passkey(storage, other, "cred-other")
    for step in (lambda: auth.change_password(storage, uid, "Another123!"),
                 lambda: auth.set_user_active(storage, uid, False),
                 lambda: auth.delete_user(storage, uid)):
        _give_passkey(storage, uid)
        step()
        assert storage.get_setting(auth.passkeys_key(uid), "") == ""
        assert storage.get_setting(auth.passkey_owner_key("cred-1"), "") == ""
    assert storage.get_setting(auth.passkey_owner_key("cred-other"), "") == str(other)
    auth.change_password(storage, other, "Another123!", keep_passkeys=True)
    assert "cred-other" in storage.get_setting(auth.passkeys_key(other), "")


def test_adding_a_passkey_needs_the_password(hr_client, settings, monkeypatch):
    from app.routes import passkeys

    monkeypatch.setattr(passkeys, "_relying_party", lambda *_a: ("localhost", "http://localhost"))
    assert 'id="passkeyPassword"' in hr_client.get("/account/passkeys").text
    headers = {"X-CSRF-Token": csrf_of(hr_client, "/account/passkeys")}
    assert hr_client.post("/api/passkey/register/options", headers=headers).status_code == 403
    # a sign-in challenge, which needs no password, cannot be used to add a device
    assert hr_client.post("/api/passkey/login/options").status_code == 200
    swapped = hr_client.post("/api/passkey/register/verify", headers=headers, json={"credential": {}})
    assert swapped.status_code == 400 and "took too long" in swapped.json()["detail"]
    from tests.conftest import HR_PASSWORD

    assert hr_client.post("/api/passkey/register/options", headers=headers, json={"password": HR_PASSWORD}).status_code == 200
    for _ in range(auth.LOCKOUT_PER_USER):
        hr_client.post("/api/passkey/register/options", headers=headers, json={"password": "wrong"})
    locked = hr_client.post("/api/passkey/register/options", headers=headers, json={"password": HR_PASSWORD})
    assert locked.status_code == 403 and "Too many" in locked.json()["detail"]
    assert not auth.login_locked(hr_client.app.state.storage, "hr", "testclient")  # sign-in itself is not locked


# --------------------------------------------------------------- S33, S35: the rest
def test_a_huge_logo_is_refused_before_it_is_unpacked(monkeypatch):
    from PIL import Image

    def png(*size):
        out = io.BytesIO()
        Image.new("1", size).save(out, "PNG")
        return out.getvalue()

    bomb = png(4000, 4000)
    assert len(bomb) < logo.MAX_LOGO_BYTES
    with monkeypatch.context() as patch:
        patch.setattr(Image.Image, "load", lambda *_a: pytest.fail("decoded"))
        with pytest.raises(ValueError, match="4000"):
            logo.clean_logo(bomb)
    small, extension = logo.clean_logo(png(2000, 1000))
    assert extension == ".png" and Image.open(io.BytesIO(small)).size == (1024, 512)
    with pytest.raises(ValueError):
        logo.clean_logo(b"\x89PNG\r\n\x1a\nnot really")


def test_default_is_a_reserved_workspace_name():
    with pytest.raises(ValueError):
        validate_slug("default")
    assert validate_slug("default-traders") == "default-traders"
