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


def test_batch_leave_balances_match_single(storage, settings):
    from app.services import leave as leave_svc

    e1 = emp_svc.create_employee(storage, {"code": "BL01", "name": "Batch Leave 1", "joined_on": "2025-01-01"})
    e2 = emp_svc.create_employee(storage, {"code": "BL02", "name": "Batch Leave 2", "joined_on": "2025-06-01"})
    storage.execute(
        "INSERT INTO leave_requests (employee_id, leave_type, from_date, to_date, days, reason, status, created_at) "
        "VALUES (?, 'paid', '2026-02-02', '2026-02-03', 2, 'Trip', 'approved', '2026-02-01T10:00:00+00:00')",
        (e1,),
    )
    people = emp_svc.list_employees(storage, limit=50)
    batched = {row["employee"]["id"]: row for row in leave_svc.balances_for_employees(storage, settings, people)}
    for p in people:
        single = leave_svc.balance(storage, settings, p["id"])
        assert batched[p["id"]]["used_pl"] == single["used_pl"]
        assert batched[p["id"]]["accrued"] == single["accrued"]
        assert batched[p["id"]]["total_available"] == single["total_available"]


def test_dashboard_and_scalar_returning(hr_client, storage, settings):
    from app.services import attendance as att_svc

    new_id = storage.scalar(
        "INSERT INTO employees (code, name, department, monthly_gross, created_at, updated_at) "
        "VALUES ('RET01', 'Returning Test', 'Ops', 30000, '2026-01-01', '2026-01-01') RETURNING id"
    )
    assert isinstance(new_id, int) and new_id > 0

    board_full = att_svc.dashboard(storage, settings)
    assert len(board_full["trend"]) == 7

    board_fast = att_svc.dashboard(storage, settings, include_trend=False)
    assert board_fast["trend"] == []
    assert board_fast["counts"]["total"] == board_full["counts"]["total"]

    res_dash = hr_client.get("/dashboard")
    assert res_dash.status_code == 200
    assert 'class="bar-col"' in res_dash.text

    res_live = hr_client.get("/api/dashboard/live-scans")
    assert res_live.status_code == 200
    assert "counts" in res_live.json()


def test_batch_leave_balances_fixed_carry_forward_and_exports(storage, settings):
    from app.services import leave as leave_svc

    storage.set_setting("pl_policy_mode", "fixed")
    storage.set_setting("leave_carry_forward", "yes")
    storage.set_setting("leave_max_carry_forward", "4")

    e1 = emp_svc.create_employee(storage, {"code": "BCF1", "name": "Fixed CF 1", "joined_on": "2024-01-01"})
    e2 = emp_svc.create_employee(storage, {"code": "BCF2", "name": "Fixed CF 2", "joined_on": "2026-06-01"})
    storage.execute(
        "INSERT INTO leave_requests (employee_id, leave_type, from_date, to_date, days, reason, status, created_at) "
        "VALUES (?, 'paid', '2025-05-05', '2025-05-06', 2, 'Prev year', 'approved', '2025-05-01T10:00:00+00:00')",
        (e1,),
    )

    people = emp_svc.list_employees(storage, limit=50)
    batched = {row["employee"]["id"]: row for row in leave_svc.balances_for_employees(storage, settings, people)}
    for p in people:
        single = leave_svc.balance(storage, settings, p["id"])
        assert batched[p["id"]]["carried_forward"] == single["carried_forward"]
        assert batched[p["id"]]["accrued"] == single["accrued"]
        assert batched[p["id"]]["total_available"] == single["total_available"]

    csv_text = leave_svc.export_balances_csv(storage, settings)
    assert "BCF1" in csv_text and "BCF2" in csv_text
    xlsx_bytes = leave_svc.export_balances_xlsx(storage, settings)
    assert xlsx_bytes[:2] == b"PK"


def test_employees_stats_single_query_and_empty(storage):
    empty = emp_svc.stats(storage)
    assert empty == {
        "total": 0,
        "active": 0,
        "inactive": 0,
        "remote_work": 0,
        "face_enrolled": 0,
        "missing_face": 0,
        "monthly_payroll": 0.0,
        "incomplete_profiles": 0,
    }

    e1 = emp_svc.create_employee(
        storage,
        {"code": "ST01", "name": "Stats Active", "monthly_gross": 40000, "remote_work_enabled": 1},
    )
    e2 = emp_svc.create_employee(
        storage,
        {"code": "ST02", "name": "Stats Inactive", "monthly_gross": 25000, "status": "inactive"},
    )
    storage.execute("UPDATE employees SET face_id = 'face-st01' WHERE id = ?", (e1,))
    assert e2 > 0

    s = emp_svc.stats(storage)
    assert s["total"] == 2
    assert s["active"] == 1
    assert s["inactive"] == 1
    assert s["remote_work"] == 1
    assert s["face_enrolled"] == 1
    assert s["missing_face"] == 0
    assert s["monthly_payroll"] == 40000.0


def test_retention_fund_analytics_batched(storage):
    from app.services import payroll as payroll_svc

    empty = payroll_svc.retention_fund_analytics(storage)
    assert empty["total_enrolled"] == 0
    assert empty["records"] == []

    emp_id = emp_svc.create_employee(
        storage,
        {
            "code": "RT01",
            "name": "Retention Person",
            "monthly_gross": 50000,
            "retention_enabled": 1,
            "retention_percent": 20,
            "retention_months": 3,
        },
    )
    res = payroll_svc.retention_fund_analytics(storage)
    assert res["total_enrolled"] == 1
    assert res["active_plans_count"] == 1
    assert res["records"][0]["employee_id"] == emp_id
    assert res["records"][0]["monthly_deduct"] == 10000.0
    assert res["records"][0]["upcoming_held"] == 30000.0


def test_batch_leave_balances_ignores_pre_joining_lop_attendance(storage, settings):
    from datetime import date
    from app.services import leave as leave_svc

    storage.set_setting("pl_policy_mode", "accrual")
    storage.set_setting("pl_lop_threshold_days", "5")
    emp_id = emp_svc.create_employee(
        storage,
        {"code": "PJ01", "name": "Mid Month Joiner", "joined_on": "2026-06-20"},
    )
    for d in range(1, 7):
        storage.execute(
            "INSERT INTO attendance (employee_id, work_date, status, source, created_at, updated_at) "
            "VALUES (?, ?, 'absent', 'manual', '2026-06-10T00:00:00+00:00', '2026-06-10T00:00:00+00:00')",
            (emp_id, f"2026-06-0{d}"),
        )
    as_of = date(2026, 8, 25)
    emp = emp_svc.require_employee(storage, emp_id)
    single = leave_svc.balance(storage, settings, emp_id, as_of=as_of)
    batched = leave_svc.balances_for_employees(storage, settings, [emp], as_of=as_of)[0]
    assert batched["accrued"] == single["accrued"]
    assert batched["months_of_service"] == single["months_of_service"]


def test_retention_fund_analytics_multiple_exits_and_slips(storage):
    from app.services import payroll as payroll_svc

    emp_id = emp_svc.create_employee(
        storage,
        {
            "code": "RT02",
            "name": "Settled Retention",
            "monthly_gross": 40000,
            "retention_enabled": 1,
            "retention_percent": 10,
            "retention_months": 2,
        },
    )
    run_id = storage.scalar(
        "INSERT INTO payroll_runs (period, status, basis_days, generated_at) "
        "VALUES ('2026-10', 'finalized', 26, '2026-10-31T00:00:00+00:00') RETURNING id"
    )
    storage.execute(
        "INSERT INTO payslips (run_id, employee_id, period, basis_days, present_days, monthly_gross, earned_gross, net_pay, retention_amount, retention_month_num, created_at, updated_at) "
        "VALUES (?, ?, '2026-10', 26, 26, 40000, 40000, 36000, 4000, 1, '2026-10-31T00:00:00+00:00', '2026-10-31T00:00:00+00:00')",
        (run_id, emp_id),
    )
    # Older exit row was pending, newer exit row is settled -> should pick settled
    storage.execute(
        "INSERT INTO employee_exits (employee_id, resignation_date, last_working_day, status, created_at, updated_at) "
        "VALUES (?, '2026-10-01', '2026-10-31', 'pending', '2026-10-01', '2026-10-01')",
        (emp_id,),
    )
    storage.execute(
        "INSERT INTO employee_exits (employee_id, resignation_date, last_working_day, status, created_at, updated_at) "
        "VALUES (?, '2026-10-01', '2026-10-31', 'settled', '2026-11-01', '2026-11-01')",
        (emp_id,),
    )

    res = payroll_svc.retention_fund_analytics(storage)
    rec = next(r for r in res["records"] if r["employee_id"] == emp_id)
    assert rec["is_settled"] is True
    assert rec["is_exiting"] is False
    assert rec["held_so_far"] == 4000.0
    assert res["total_disbursed"] >= 4000.0


def test_employees_export_batched_leave_balances(storage, settings):
    from app.services import employees_export

    emp_id = emp_svc.create_employee(
        storage,
        {"code": "EX99", "name": "Export Batch", "joined_on": "2025-01-01"},
    )
    storage.execute(
        "INSERT INTO leave_requests (employee_id, leave_type, from_date, to_date, days, reason, status, created_at) "
        "VALUES (?, 'paid', '2026-02-02', '2026-02-03', 2, 'Trip', 'approved', '2026-02-01T10:00:00+00:00')",
        (emp_id,),
    )
    headers, rows = employees_export.get_employees_dataset(storage, settings, q="EX99")
    assert len(rows) == 1
    pl_taken_idx = headers.index("Paid Leave Taken")
    assert rows[0][pl_taken_idx] == 2.0
