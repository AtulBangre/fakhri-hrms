"""Primary-tenant dedicated page for MongoDB external KPI & FlexSell score sync and dynamic weighting."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request

from ..auth import SessionUser, require_hr, verify_form_csrf
from ..deps import get_settings_dep, get_storage, redirect, render
from ..forms import MonthOrBlank, MonthOrNone
from ..services import external_scores as ext_svc
from ..services import orgtime, recognition

router = APIRouter(prefix="/external-scores", tags=["external-scores"])


def _require_primary(request: Request, settings) -> None:
    if not ext_svc.is_primary_tenant(request, settings):
        raise HTTPException(status_code=404, detail="Not found")


@router.get("")
def external_scores_page(
    request: Request,
    period: MonthOrNone = None,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    _require_primary(request, settings)
    cur_period = orgtime.period_of(orgtime.today(settings))
    sel_period = orgtime.parse_period(period or "") or cur_period

    weights = ext_svc.get_weights(storage)
    apply_live = ext_svc.is_apply_live(storage)
    last_sync = storage.get_setting("ext_last_sync_at", "")
    fakhri_uri_status = ext_svc.uri_status(storage, settings, ext_svc.SOURCE_FAKHRI)
    flexsell_uri_status = ext_svc.uri_status(storage, settings, ext_svc.SOURCE_FLEXSELL)
    fakhri_uri_set = bool(fakhri_uri_status)
    flexsell_uri_set = bool(flexsell_uri_status)

    rec_data = recognition.get_monthly_recognition(storage, settings, period=sel_period, use_cache=False)
    hrms_by_emp = {
        int(eid): float(c["breakdown"].get("hrms_score", c["score"]))
        for eid, c in rec_data.get("_candidates_by_id", {}).items()
    }

    employees = storage.query(
        "SELECT id, code, name, email, phone, department, designation FROM employees WHERE status = 'active' ORDER BY name COLLATE NOCASE"
    )
    links = {
        (int(r["employee_id"]), str(r["source"])): r
        for r in storage.query("SELECT * FROM external_score_links")
    }
    scores = ext_svc.cached_scores_for_period(storage, sel_period)

    rows = []
    matched_fakhri = 0
    matched_flexsell = 0
    scored_fakhri = 0
    scored_flexsell = 0
    for emp in employees:
        eid = int(emp["id"])
        f_link = links.get((eid, ext_svc.SOURCE_FAKHRI))
        x_link = links.get((eid, ext_svc.SOURCE_FLEXSELL))
        if f_link:
            matched_fakhri += 1
        if x_link:
            matched_flexsell += 1
        emp_sc = scores.get(eid, {})
        f_sc = emp_sc.get(ext_svc.SOURCE_FAKHRI)
        x_sc = emp_sc.get(ext_svc.SOURCE_FLEXSELL)
        if f_sc is not None:
            scored_fakhri += 1
        if x_sc is not None:
            scored_flexsell += 1
        h_val = hrms_by_emp.get(eid, 0.0)
        preview = ext_svc.compute_combined_score(
            h_val,
            f_sc["score"] if f_sc else None,
            x_sc["score"] if x_sc else None,
            weights,
        )
        rows.append(
            {
                "emp": emp,
                "hrms_score": h_val,
                "f_link": f_link,
                "x_link": x_link,
                "f_sc": f_sc,
                "x_sc": x_sc,
                "preview": preview,
            }
        )

    return render(
        request,
        "external_scores.html",
        active="external-scores",
        user=user,
        period=sel_period,
        weights=weights,
        apply_live=apply_live,
        last_sync=last_sync,
        fakhri_uri_set=fakhri_uri_set,
        flexsell_uri_set=flexsell_uri_set,
        fakhri_uri_status=fakhri_uri_status,
        flexsell_uri_status=flexsell_uri_status,
        rows=rows,
        stats={
            "total": len(employees),
            "matched_fakhri": matched_fakhri,
            "matched_flexsell": matched_flexsell,
            "scored_fakhri": scored_fakhri,
            "scored_flexsell": scored_flexsell,
        },
    )


@router.post("/config")
def save_config(
    request: Request,
    fakhri_mongo_uri: str = Form(""),
    flexsell_mongo_uri: str = Form(""),
    apply_live: str = Form("0"),
    clear_fakhri: str = Form(""),
    clear_flexsell: str = Form(""),
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    _require_primary(request, settings)
    verify_form_csrf(user, csrf)
    if clear_fakhri == "1":
        ext_svc.save_uri(storage, settings, ext_svc.SOURCE_FAKHRI, "")
    elif fakhri_mongo_uri.strip():
        ext_svc.save_uri(storage, settings, ext_svc.SOURCE_FAKHRI, fakhri_mongo_uri.strip())

    if clear_flexsell == "1":
        ext_svc.save_uri(storage, settings, ext_svc.SOURCE_FLEXSELL, "")
    elif flexsell_mongo_uri.strip():
        ext_svc.save_uri(storage, settings, ext_svc.SOURCE_FLEXSELL, flexsell_mongo_uri.strip())

    storage.set_setting("ext_apply_live", "1" if apply_live.strip() == "1" else "0")
    recognition.clear_cache(storage, settings)
    storage.audit(actor=user.username, action="EXTERNAL_SCORES_CONFIG", entity="settings")
    return redirect("/external-scores", ok="External score settings saved.")


@router.post("/weights")
def save_weights_route(
    request: Request,
    two_hrms: int = Form(50),
    two_fakhri: int = Form(50),
    three_hrms: int = Form(30),
    three_fakhri: int = Form(50),
    three_flexsell: int = Form(20),
    fx_only_hrms: int = Form(80),
    fx_only_flexsell: int = Form(20),
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    _require_primary(request, settings)
    verify_form_csrf(user, csrf)
    try:
        ext_svc.save_weights(
            storage,
            {
                "two_hrms": two_hrms,
                "two_fakhri": two_fakhri,
                "three_hrms": three_hrms,
                "three_fakhri": three_fakhri,
                "three_flexsell": three_flexsell,
                "fx_only_hrms": fx_only_hrms,
                "fx_only_flexsell": fx_only_flexsell,
            },
        )
    except ValueError as exc:
        return redirect("/external-scores", err=str(exc))
    recognition.clear_cache(storage, settings)
    storage.audit(actor=user.username, action="EXTERNAL_SCORES_WEIGHTS", entity="settings")
    return redirect("/external-scores", ok="Dynamic weightages updated and scorecard cache refreshed.")


@router.post("/test")
def test_connections(
    request: Request,
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    _require_primary(request, settings)
    verify_form_csrf(user, csrf)
    f_uri = ext_svc.get_uri(storage, settings, ext_svc.SOURCE_FAKHRI)
    x_uri = ext_svc.get_uri(storage, settings, ext_svc.SOURCE_FLEXSELL)
    msgs = []
    if f_uri:
        r1 = ext_svc.test_mongo_connection(f_uri, ("users", "scoresnapshots"))
        msgs.append(f"Fakhri2.0: {'OK (' + r1['database'] + ')' if r1['ok'] else 'ERR: ' + r1['error']}")
    if x_uri:
        r2 = ext_svc.test_mongo_connection(x_uri, ("managers", "orders"))
        msgs.append(f"FlexSell: {'OK (' + r2['database'] + ')' if r2['ok'] else 'ERR: ' + r2['error']}")
    if not msgs:
        return redirect("/external-scores", err="Configure at least one MongoDB URI first.")
    has_err = any("ERR:" in m for m in msgs)
    return redirect("/external-scores", err=" | ".join(msgs) if has_err else None, ok=None if has_err else " | ".join(msgs))


@router.post("/sync")
def sync_now(
    request: Request,
    period: MonthOrBlank = Form(""),
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    _require_primary(request, settings)
    verify_form_csrf(user, csrf)
    sel_period = orgtime.parse_period(period) or orgtime.period_of(orgtime.today(settings))
    res = ext_svc.sync_external_scores(storage, settings, sel_period)
    recognition.clear_cache(storage, settings)
    storage.audit(actor=user.username, action="EXTERNAL_SCORES_SYNC", entity="external_scores", detail=json.dumps(res["sources"]))
    parts = []
    for k, v in res["sources"].items():
        if v.get("error"):
            parts.append(f"{k}: error ({v['error']})")
        elif v.get("configured"):
            parts.append(f"{k}: {v.get('matched', 0)} matched, {v.get('scored', 0)} scored")
    msg = f"Sync complete for {sel_period}: " + (" · ".join(parts) if parts else "no sources configured")
    return redirect(f"/external-scores?period={sel_period}", ok=msg)


@router.post("/link")
def manual_link(
    request: Request,
    employee_id: int = Form(...),
    source: str = Form(...),
    external_id: str = Form(...),
    external_email: str = Form(""),
    period: MonthOrBlank = Form(""),
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    _require_primary(request, settings)
    verify_form_csrf(user, csrf)
    if source not in (ext_svc.SOURCE_FAKHRI, ext_svc.SOURCE_FLEXSELL):
        return redirect("/external-scores", err="Invalid source.")
    from ..db import utcnow_iso

    storage.execute(
        """
        INSERT INTO external_score_links (employee_id, source, external_id, external_email, external_name, match_method, verified_at)
        VALUES (?, ?, ?, ?, 'Manual Link', 'manual', ?)
        ON CONFLICT(employee_id, source) DO UPDATE SET
            external_id = excluded.external_id,
            external_email = excluded.external_email,
            match_method = 'manual',
            verified_at = excluded.verified_at
        """,
        (employee_id, source, external_id.strip(), external_email.strip().lower(), utcnow_iso()),
    )
    sel_period = orgtime.parse_period(period) or orgtime.period_of(orgtime.today(settings))
    return redirect(f"/external-scores?period={sel_period}", ok="Manual link saved. Run Sync Now to fetch score.")
