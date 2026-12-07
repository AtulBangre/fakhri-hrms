"""N11: HR can credit comp-off, and the employee can then use it."""

from __future__ import annotations

from app.services import leave as leave_service
from tests.helpers import csrf_of
from tests.conftest import flash_of


def test_hr_grants_comp_off_then_it_can_be_used(hr_client, storage, settings, staff):
    emp = staff[0]
    token = csrf_of(hr_client, "/leave")
    assert "Grant comp-off" in hr_client.get("/leave").text

    missing_reason = hr_client.post("/leave/comp-off", data={"_csrf": token, "employee_id": emp["id"], "days": "1"},
                                    follow_redirects=False)
    assert "err" in flash_of(missing_reason)

    ok = hr_client.post("/leave/comp-off", data={"_csrf": token, "employee_id": emp["id"], "days": "1.5",
                                                 "reason": "Worked on Sunday"}, follow_redirects=False)
    assert "ok" in flash_of(ok)
    assert leave_service.balance(storage, settings, emp["id"])["comp_off_available"] == 1.5

    res = leave_service.apply_leave(storage, settings, employee_id=emp["id"], leave_type="comp_off",
                                    from_date="2026-10-13", to_date="2026-10-13", status="approved")
    assert res["leave"]["leave_type"] == "comp_off"

    # Cannot take back more than was credited.
    too_much = hr_client.post("/leave/comp-off", data={"_csrf": token, "employee_id": emp["id"], "days": "-5",
                                                       "reason": "Correction"}, follow_redirects=False)
    assert "err" in flash_of(too_much)
