"""Tests for primary-tenant-only external score sync, matching, dynamic weighting, and isolation."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant
from app.services import employees as emp_svc
from app.services import external_scores as ext_svc
from app.services import recognition


def test_dynamic_weightage_and_3tier_matching(tmp_path):
    settings = Settings(data_dir=tmp_path, secret_key="ext-score-test-secret", saas_mode=False)
    app = create_app(settings)
    with TestClient(app) as client:
        storage = app.state.storage
        # Employees covering email match, phone match, name match, and no-external-score
        e_all = emp_svc.create_employee(storage, {"code": "E1", "name": "Shweta Shakya", "email": "shweta@co.in", "joined_on": "2026-01-01"})
        e_two = emp_svc.create_employee(storage, {"code": "E2", "name": "Nageena Gupta", "email": "personal@gmail.com", "phone": "6261769279", "joined_on": "2026-01-01"})
        e_name = emp_svc.create_employee(storage, {"code": "E3", "name": "Atul Bangre", "email": "2604atul@gmail.com", "joined_on": "2026-01-01"})
        e_none = emp_svc.create_employee(storage, {"code": "E4", "name": "Intern Only", "email": "intern@co.in", "joined_on": "2026-01-01"})

        def fake_fakhri(_uri, _period):
            users = [
                {"ext_id": "u1", "name": "Shweta Shakya", "norm_name": "shweta shakya", "email": "shweta@co.in", "raw_email": "shweta@co.in", "phone": "", "role": "admin"},
                {"ext_id": "u2", "name": "Nageena Gupta", "norm_name": "nageena gupta", "email": "nageena@co.in", "raw_email": "nageena@co.in", "phone": "6261769279", "role": "admin"},
                # Duplicate name: u3_bad has no score, u3_good has score -> must pick u3_good!
                {"ext_id": "u3_bad", "name": "Atul Bangre", "norm_name": "atul bangre", "email": "typo@co.in", "raw_email": "typo@co.in", "phone": "", "role": "admin"},
                {"ext_id": "u3_good", "name": "Atul Bangre", "norm_name": "atul bangre", "email": "atul@co.in", "raw_email": "atul@co.in", "phone": "", "role": "admin"},
            ]
            scores = {
                "u1": {"score": 40.0, "metrics": {"rank": 10, "kpis_count": 3}},
                "u2": {"score": 80.0, "metrics": {"rank": 2, "kpis_count": 2}},
                "u3_good": {"score": 90.0, "metrics": {"rank": 1, "kpis_count": 4}},
            }
            return users, scores

        def fake_flexsell(_uri, _period):
            mgrs = [
                {"ext_id": "m1", "name": "Shweta Shakya", "norm_name": "shweta shakya", "email": "shweta@co.in", "raw_email": "shweta@co.in", "phone": "", "role": "Staff Manager"},
            ]
            scores = {
                "m1": {"score": 60.0, "metrics": {"orders": 76, "accuracy_pct": 97.4, "active_hours": 198.8}},
            }
            return mgrs, scores

        summary = ext_svc.sync_external_scores(
            storage, settings, "2026-12", fakhri_fetcher=fake_fakhri, flexsell_fetcher=fake_flexsell
        )
        assert summary["sources"][ext_svc.SOURCE_FAKHRI]["matched"] == 3
        assert summary["sources"][ext_svc.SOURCE_FAKHRI]["scored"] == 3
        assert summary["sources"][ext_svc.SOURCE_FLEXSELL]["matched"] == 1

        # Verify availability-based combinations
        w = ext_svc.get_weights(storage)
        c_all = ext_svc.compute_combined_score(70.0, 40.0, 60.0, w)
        assert c_all["mode"] == "hrms_fakhri_flexsell"
        assert c_all["final_score"] == round(70.0 * 0.30 + 40.0 * 0.50 + 60.0 * 0.20, 1)  # 53.0

        c_two = ext_svc.compute_combined_score(70.0, 80.0, None, w)
        assert c_two["mode"] == "hrms_fakhri"
        assert c_two["final_score"] == 75.0

        c_one = ext_svc.compute_combined_score(82.5, None, None, w)
        assert c_one["mode"] == "hrms_only"
        assert c_one["final_score"] == 82.5

        # Seed 1 present attendance row in 2026-12 so recognition includes them as active candidates
        for eid in (e_all, e_two, e_name, e_none):
            storage.execute(
                "INSERT INTO attendance (employee_id, work_date, status, worked_minutes, late_minutes, source, created_at, updated_at) VALUES (?, ?, 'present', 480, 0, 'face', '2026-12-08T09:00:00', '2026-12-08T09:00:00')",
                (eid, "2026-12-08"),
            )

        # Preview mode keeps recognition at 100% HRMS; Apply Live switches to blended score!
        rec_preview = recognition.get_monthly_recognition(storage, settings, period="2026-12", use_cache=False)
        shweta_p = rec_preview["_candidates_by_id"][e_all]
        assert shweta_p["breakdown"]["external_mode"] == "hrms_only"

        storage.set_setting("ext_apply_live", "1")
        rec_live = recognition.get_monthly_recognition(storage, settings, period="2026-12", use_cache=False)
        shweta_l = rec_live["_candidates_by_id"][e_all]
        nageena_l = rec_live["_candidates_by_id"][e_two]
        intern_l = rec_live["_candidates_by_id"][e_none]
        assert shweta_l["breakdown"]["external_mode"] == "hrms_fakhri_flexsell"
        assert nageena_l["breakdown"]["external_mode"] == "hrms_fakhri"
        assert intern_l["breakdown"]["external_mode"] == "hrms_only"
        assert shweta_l["score"] == ext_svc.compute_combined_score(shweta_l["breakdown"]["hrms_score"], 40.0, 60.0, w)["final_score"]


def test_external_scores_primary_tenant_only(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        secret_key="ext-saas-isolation-secret",
        saas_mode=True,
        platform_host="platform.hrms.fakhriitservices.com",
        base_domain="hrms.fakhriitservices.com",
    )
    bootstrap_saas(tmp_path, admin_email="owner@fakhri.test", admin_password="OwnerPassword1!")
    master = MasterStorage(tmp_path / "master.db")
    try:
        growth = master.query_one("SELECT id FROM plans WHERE slug = 'growth'")
        provision_tenant(
            master, settings, slug="acme", org_name="Acme Corp", plan_id=growth["id"],
            status="active", admin_name="Acme Admin", admin_email="admin@acme.in", admin_password="AcmePassword1!",
        )
    finally:
        master.close()

    app = create_app(settings)
    with TestClient(app) as client:
        from app.auth import create_user

        f_row = app.state.master_db.get_primary_tenant()
        f_storage, _ = app.state.tenant_pool.get(f_row)
        create_user(f_storage, username="hr@fakhri.test", password="FakhriHrPassword1!", role="hr")

        # Primary tenant ('fakhri') can access /external-scores and sees nav link
        f_login = client.post(
            "/login", headers={"Host": "fakhri.hrms.fakhriitservices.com"},
            data={"username": "hr@fakhri.test", "password": "FakhriHrPassword1!"}, follow_redirects=False,
        )
        assert f_login.status_code == 303
        f_ext = client.get("/external-scores", headers={"Host": "fakhri.hrms.fakhriitservices.com"})
        assert f_ext.status_code == 200 and "/external-scores" in f_ext.text

        # Exercise POST /config, /weights, and /sync on primary tenant
        import re
        csrf_m = re.search(r'name="_csrf" value="([^"]+)"', f_ext.text)
        assert csrf_m
        csrf_tok = csrf_m.group(1)
        assert client.post(
            "/external-scores/config", headers={"Host": "fakhri.hrms.fakhriitservices.com"},
            data={"_csrf": csrf_tok, "apply_live": "0"}, follow_redirects=False,
        ).status_code == 303
        assert client.post(
            "/external-scores/weights", headers={"Host": "fakhri.hrms.fakhriitservices.com"},
            data={"_csrf": csrf_tok, "two_hrms": "50", "two_fakhri": "50", "three_hrms": "30", "three_fakhri": "50", "three_flexsell": "20", "fx_only_hrms": "80", "fx_only_flexsell": "20"},
            follow_redirects=False,
        ).status_code == 303
        assert client.post(
            "/external-scores/sync", headers={"Host": "fakhri.hrms.fakhriitservices.com"},
            data={"_csrf": csrf_tok, "period": "2026-12"}, follow_redirects=False,
        ).status_code == 303

        # Non-primary tenant ('acme') gets 404 and no nav link!
        a_login = client.post(
            "/login", headers={"Host": "acme.hrms.fakhriitservices.com"},
            data={"username": "admin@acme.in", "password": "AcmePassword1!"}, follow_redirects=False,
        )
        assert a_login.status_code == 303
        a_dash = client.get("/dashboard", headers={"Host": "acme.hrms.fakhriitservices.com"})
        assert "/external-scores" not in a_dash.text
        a_ext = client.get("/external-scores", headers={"Host": "acme.hrms.fakhriitservices.com"})
        assert a_ext.status_code == 404
