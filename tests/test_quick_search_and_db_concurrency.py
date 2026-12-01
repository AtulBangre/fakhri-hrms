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
