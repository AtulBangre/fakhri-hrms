"""Tests for Cmd+K quick-search API and concurrent SQLite WAL read connections."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from app.services import employees as emp_svc


def test_quick_search_unauth(client):
    res_unauth = client.get("/api/quick-search?q=Zainab")
    assert res_unauth.status_code == 401


def test_quick_search_hr_results(hr_client, storage):
    emp_id = emp_svc.create_employee(
        storage,
        {"code": "QS01", "name": "Zainab Searchable", "department": "Design"},
    )
    res_hr = hr_client.get("/api/quick-search?q=Zainab")
    assert res_hr.status_code == 200
    data = res_hr.json()
    assert any(e["id"] == emp_id and e["code"] == "QS01" for e in data["employees"])


def test_storage_concurrent_reads_and_tx_isolation(storage):
    emp_svc.create_employee(storage, {"code": "CR01", "name": "Concurrent Reader"})

    def read_worker(_):
        rows = storage.query("SELECT code FROM employees WHERE code = ?", ("CR01",))
        return rows[0]["code"] if rows else None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(read_worker, range(24)))

    assert all(r == "CR01" for r in results)

    # Inside transaction, uncommitted write is visible to query() on same thread
    with storage.transaction():
        storage.execute_tx(
            "UPDATE employees SET department = ? WHERE code = ?",
            ("TxDept", "CR01"),
        )
        row = storage.query_one("SELECT department FROM employees WHERE code = ?", ("CR01",))
        assert row is not None and row["department"] == "TxDept"


def test_register_pagination_and_search(hr_client, storage):
    for i in range(12):
        emp_svc.create_employee(storage, {"code": f"RP{i:02d}", "name": f"Register Person {i:02d}"})

    res_page = hr_client.get("/attendance/register?per_page=10&page=1")
    assert res_page.status_code == 200
    assert "Page 1 of 2" in res_page.text

    res_search = hr_client.get("/attendance/register?q=RP11")
    assert res_search.status_code == 200
    assert "Register Person 11" in res_search.text
    assert "Register Person 00" not in res_search.text


def test_leave_bulk_approve_and_reject(hr_client, storage):
    from tests.helpers import csrf_of

    e1 = emp_svc.create_employee(storage, {"code": "LB01", "name": "Bulk Leave One", "joined_on": "2025-01-01"})
    e2 = emp_svc.create_employee(storage, {"code": "LB02", "name": "Bulk Leave Two", "joined_on": "2025-01-01"})

    storage.execute(
        "INSERT INTO leave_requests (employee_id, leave_type, from_date, to_date, days, reason, status, created_at) "
        "VALUES (?, 'cl', '2026-12-10', '2026-12-10', 1, 'Bulk test 1', 'pending', '2026-12-01T10:00:00+00:00')",
        (e1,),
    )
    l1 = storage.query_one("SELECT id FROM leave_requests WHERE employee_id = ?", (e1,))["id"]
    storage.execute(
        "INSERT INTO leave_requests (employee_id, leave_type, from_date, to_date, days, reason, status, created_at) "
        "VALUES (?, 'cl', '2026-12-11', '2026-12-11', 1, 'Bulk test 2', 'pending', '2026-12-01T10:00:00+00:00')",
        (e2,),
    )
    l2 = storage.query_one("SELECT id FROM leave_requests WHERE employee_id = ?", (e2,))["id"]

    csrf = csrf_of(hr_client, "/leave")
    r_app = hr_client.post(
        "/leave/bulk",
        data={"_csrf": csrf, "action": "approve", "leave_ids": [str(l1)]},
        follow_redirects=False,
    )
    assert r_app.status_code == 303
    assert storage.query_one("SELECT status FROM leave_requests WHERE id = ?", (l1,))["status"] == "approved"

    r_rej = hr_client.post(
        "/leave/bulk",
        data={"_csrf": csrf, "action": "reject", "leave_ids": [str(l2)], "reason": "Team busy"},
        follow_redirects=False,
    )
    assert r_rej.status_code == 303
    assert storage.query_one("SELECT status FROM leave_requests WHERE id = ?", (l2,))["status"] == "rejected"
