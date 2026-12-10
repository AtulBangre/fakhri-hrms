"""Lightweight, read-only external score sync (Fakhri2.0 KPI + FlexSell Manager Index) for the primary tenant."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import Settings
from ..db import Storage, utcnow_iso
from ..platform.auth import decrypt_secret, encrypt_secret

logger = logging.getLogger("hrms.external_scores")

SOURCE_FAKHRI = "fakhri_kpi"
SOURCE_FLEXSELL = "flexsell"

DEFAULT_WEIGHTS: dict[str, int] = {
    "two_hrms": 50,
    "two_fakhri": 50,
    "three_hrms": 30,
    "three_fakhri": 50,
    "three_flexsell": 20,
    "fx_only_hrms": 80,
    "fx_only_flexsell": 20,
}


def is_primary_tenant(request: Any, settings: Settings) -> bool:
    if not getattr(settings, "saas_mode", False):
        return True
    tenant = getattr(getattr(request, "state", None), "tenant", None)
    if tenant is None:
        return False
    return bool(tenant.get("is_primary")) or str(tenant.get("slug") or "") == "fakhri"


def _norm_email(val: str | None) -> str:
    return (val or "").strip().lower()


def _norm_phone(val: str | None) -> str:
    digits = "".join(ch for ch in str(val or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else ""


def _norm_name(val: str | None) -> str:
    return " ".join(str(val or "").strip().lower().split())


def get_weights(storage: Storage) -> dict[str, int]:
    raw = storage.get_setting("ext_weights_json", "")
    out = dict(DEFAULT_WEIGHTS)
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k in out:
                    if k in parsed:
                        out[k] = max(0, min(100, int(parsed[k])))
        except Exception:
            pass
    return out


def save_weights(storage: Storage, weights: dict[str, int]) -> dict[str, int]:
    clean = {k: max(0, min(100, int(weights.get(k, DEFAULT_WEIGHTS[k])))) for k in DEFAULT_WEIGHTS}
    if clean["two_hrms"] + clean["two_fakhri"] != 100:
        raise ValueError("2-Source weights (HRMS + Fakhri) must sum to 100%.")
    if clean["three_hrms"] + clean["three_fakhri"] + clean["three_flexsell"] != 100:
        raise ValueError("3-Source weights (HRMS + Fakhri + FlexSell) must sum to 100%.")
    if clean["fx_only_hrms"] + clean["fx_only_flexsell"] != 100:
        raise ValueError("FlexSell-only weights (HRMS + FlexSell) must sum to 100%.")
    storage.set_setting("ext_weights_json", json.dumps(clean))
    return clean


def is_apply_live(storage: Storage) -> bool:
    return (storage.get_setting("ext_apply_live", "0") or "0").strip() == "1"


def get_uri(storage: Storage, settings: Settings, source: str) -> str:
    key = "ext_fakhri_mongo_uri" if source == SOURCE_FAKHRI else "ext_flexsell_mongo_uri"
    enc = storage.get_setting(key, "")
    if enc:
        try:
            val = decrypt_secret(settings, enc)
            if val:
                return val
        except Exception:
            pass
    env_val = (
        getattr(settings, "fakhri_mongodb_uri", "")
        if source == SOURCE_FAKHRI
        else getattr(settings, "flexsell_mongodb_uri", "")
    )
    return (env_val or "").strip()


def uri_status(storage: Storage, settings: Settings, source: str) -> str:
    key = "ext_fakhri_mongo_uri" if source == SOURCE_FAKHRI else "ext_flexsell_mongo_uri"
    enc = storage.get_setting(key, "")
    if enc:
        try:
            if decrypt_secret(settings, enc):
                return "saved"
        except Exception:
            pass
    env_val = (
        getattr(settings, "fakhri_mongodb_uri", "")
        if source == SOURCE_FAKHRI
        else getattr(settings, "flexsell_mongodb_uri", "")
    )
    return "env" if (env_val or "").strip() else ""


def save_uri(storage: Storage, settings: Settings, source: str, uri: str) -> None:
    key = "ext_fakhri_mongo_uri" if source == SOURCE_FAKHRI else "ext_flexsell_mongo_uri"
    clean = (uri or "").strip()
    storage.set_setting(key, encrypt_secret(settings, clean) if clean else "")


def _ist_period_bounds_utc(period: str) -> tuple[datetime, datetime]:
    year, month = (int(x) for x in period.split("-", 1))
    ist = timezone(timedelta(hours=5, minutes=30))
    start_ist = datetime(year, month, 1, 0, 0, 0, tzinfo=ist)
    if month == 12:
        next_ist = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=ist)
    else:
        next_ist = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=ist)
    end_ist = next_ist - timedelta(milliseconds=1)
    return start_ist.astimezone(timezone.utc), end_ist.astimezone(timezone.utc)


def _open_mongo(uri: str):
    from pymongo import MongoClient

    return MongoClient(
        uri,
        serverSelectionTimeoutMS=4500,
        connectTimeoutMS=4500,
        socketTimeoutMS=6000,
    )


def test_mongo_connection(uri: str, expected_collections: tuple[str, ...]) -> dict[str, Any]:
    if not uri:
        return {"ok": False, "error": "URI is not configured."}
    try:
        with _open_mongo(uri) as client:
            db = client.get_default_database()
            if db is None:
                return {"ok": False, "error": "Database name missing in MongoDB URI."}
            client.admin.command("ping")
            cols = set(db.list_collection_names())
            missing = [c for c in expected_collections if c not in cols]
            return {
                "ok": True,
                "database": db.name,
                "collections_count": len(cols),
                "missing": missing,
            }
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:220]}


def _pick_best_match(
    emp: dict[str, Any],
    ext_records: list[dict[str, Any]],
    manual_ext_id: str | None = None,
    prefer_scored: set[str] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    scored = prefer_scored or set()
    if manual_ext_id:
        for rec in ext_records:
            if str(rec["ext_id"]) == str(manual_ext_id):
                return rec, "manual"

    e_mail = _norm_email(emp.get("email"))
    e_phone = _norm_phone(emp.get("phone"))
    e_name = _norm_name(emp.get("name"))

    def _choose(cands: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not cands:
            return None
        for c in cands:
            if str(c["ext_id"]) in scored:
                return c
        return cands[0]

    if e_mail:
        hit = _choose([r for r in ext_records if r["email"] == e_mail])
        if hit:
            return hit, "email"
    if e_phone:
        hit = _choose([r for r in ext_records if r["phone"] == e_phone])
        if hit:
            return hit, "phone"
    if e_name:
        hit = _choose([r for r in ext_records if r["norm_name"] == e_name])
        if hit:
            return hit, "name"
    return None, ""


def _fetch_fakhri_kpi_data(uri: str, period: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    start_utc, end_utc = _ist_period_bounds_utc(period)
    win_lo = start_utc - timedelta(hours=36)
    win_hi = start_utc + timedelta(hours=36)

    with _open_mongo(uri) as client:
        db = client.get_default_database()
        users_raw = list(
            db["users"].find(
                {"role": {"$ne": "client"}},
                {"_id": 1, "name": 1, "email": 1, "phone": 1, "role": 1},
            )
        )
        snaps_raw = list(
            db["scoresnapshots"].find(
                {
                    "periodType": "monthly",
                    "scopeType": "user",
                    "periodStart": {"$gte": win_lo, "$lte": win_hi},
                },
                {
                    "scopeId": 1,
                    "finalScore": 1,
                    "directScore": 1,
                    "rank": 1,
                    "includedKpis": 1,
                    "isFinal": 1,
                    "updatedAt": 1,
                },
            )
        )

    ext_users: list[dict[str, Any]] = []
    for u in users_raw:
        ext_users.append(
            {
                "ext_id": str(u["_id"]),
                "name": str(u.get("name") or ""),
                "norm_name": _norm_name(u.get("name")),
                "email": _norm_email(u.get("email")),
                "raw_email": str(u.get("email") or ""),
                "phone": _norm_phone(u.get("phone")),
                "role": str(u.get("role") or ""),
            }
        )

    scores_by_id: dict[str, dict[str, Any]] = {}
    for s in snaps_raw:
        final_val = s.get("finalScore")
        if final_val is None:
            continue
        inc = s.get("includedKpis") or []
        score_f = round(max(0.0, min(100.0, float(final_val))), 1)
        if score_f == 0.0 and len(inc) == 0:
            continue
        sid = str(s["scopeId"])
        scores_by_id[sid] = {
            "score": score_f,
            "metrics": {
                "rank": s.get("rank"),
                "kpis_count": len(inc),
                "is_final": bool(s.get("isFinal")),
                "period_end_utc": end_utc.isoformat(),
            },
        }
    return ext_users, scores_by_id


def _compute_flexsell_index(
    *,
    orders_valid: int,
    orders_cancelled: int,
    revenue: float,
    active_hours: float,
    sessions: int,
) -> float | None:
    total_orders = orders_valid + orders_cancelled
    if total_orders == 0 and active_hours <= 0.1 and sessions == 0:
        return None
    acc_pct = (orders_valid / total_orders) * 100.0 if total_orders > 0 else 0.0
    # Calibrated against FlexSell Productivity Index (orders + accuracy + active hours + revenue)
    s_acc = min(35.0, (acc_pct / 100.0) * 35.0) if total_orders > 0 else 0.0
    s_orders = min(30.0, (total_orders / 100.0) * 30.0)
    s_hours = min(20.0, (active_hours / 200.0) * 20.0)
    s_rev = min(15.0, (revenue / 50000.0) * 15.0)
    return round(max(0.0, min(100.0, s_acc + s_orders + s_hours + s_rev)), 1)


def _fetch_flexsell_data(uri: str, period: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    _start_utc, end_utc = _ist_period_bounds_utc(period)
    now_utc = min(datetime.now(timezone.utc), end_utc)
    win60_start = now_utc - timedelta(days=60)

    with _open_mongo(uri) as client:
        db = client.get_default_database()
        mgrs_raw = list(
            db["managers"].find(
                {},
                {"_id": 1, "name": 1, "email": 1, "assignedRole": 1, "status": 1, "loginHistory": 1},
            )
        )
        orders_raw = list(
            db["orders"].find(
                {"createdAt": {"$gte": win60_start, "$lte": now_utc}},
                {"manager": 1, "createdBy": 1, "recordedBy": 1, "status": 1, "totalAmount": 1, "grandTotal": 1, "netAmount": 1},
            )
        )

    order_stats: dict[str, dict[str, Any]] = {}
    for o in orders_raw:
        mgr_ref = o.get("manager") or o.get("createdBy") or o.get("recordedBy")
        if mgr_ref is None:
            continue
        mid = str(mgr_ref)
        st = order_stats.setdefault(mid, {"valid": 0, "cancelled": 0, "revenue": 0.0})
        status_str = str(o.get("status") or "").strip().lower()
        amt = float(o.get("netAmount") or o.get("grandTotal") or o.get("totalAmount") or 0.0)
        if "cancel" in status_str:
            st["cancelled"] += 1
        else:
            st["valid"] += 1
            st["revenue"] += max(0.0, amt)

    ext_mgrs: list[dict[str, Any]] = []
    scores_by_id: dict[str, dict[str, Any]] = {}
    for m in mgrs_raw:
        mid = str(m["_id"])
        ext_mgrs.append(
            {
                "ext_id": mid,
                "name": str(m.get("name") or ""),
                "norm_name": _norm_name(m.get("name")),
                "email": _norm_email(m.get("email")),
                "raw_email": str(m.get("email") or ""),
                "phone": "",
                "role": str(m.get("assignedRole") or "Manager"),
            }
        )
        sessions = 0
        active_secs = 0.0
        for h in m.get("loginHistory") or []:
            lt = h.get("loginTime")
            lo = h.get("logoutTime")
            if isinstance(lt, datetime):
                lt_utc = lt if lt.tzinfo else lt.replace(tzinfo=timezone.utc)
                if lt_utc < win60_start or lt_utc > now_utc:
                    continue
                sessions += 1
                if isinstance(lo, datetime):
                    lo_utc = lo if lo.tzinfo else lo.replace(tzinfo=timezone.utc)
                    dur = (lo_utc - lt_utc).total_seconds()
                    if 0 < dur <= 16 * 3600:
                        active_secs += dur
        ost = order_stats.get(mid, {"valid": 0, "cancelled": 0, "revenue": 0.0})
        active_hours = round(active_secs / 3600.0, 1)
        idx = _compute_flexsell_index(
            orders_valid=ost["valid"],
            orders_cancelled=ost["cancelled"],
            revenue=ost["revenue"],
            active_hours=active_hours,
            sessions=sessions,
        )
        if idx is not None:
            total_o = ost["valid"] + ost["cancelled"]
            acc = round((ost["valid"] / total_o) * 100.0, 1) if total_o else 0.0
            scores_by_id[mid] = {
                "score": idx,
                "metrics": {
                    "orders": total_o,
                    "valid_orders": ost["valid"],
                    "accuracy_pct": acc,
                    "revenue": round(ost["revenue"], 2),
                    "active_hours": active_hours,
                    "sessions": sessions,
                },
            }
    return ext_mgrs, scores_by_id


def sync_external_scores(
    storage: Storage,
    settings: Settings,
    period: str,
    *,
    fakhri_fetcher=None,
    flexsell_fetcher=None,
) -> dict[str, Any]:
    """Read-only sync of external scores + 3-tier matching into local SQLite cache."""
    now_iso = utcnow_iso()
    employees = storage.query(
        "SELECT id, code, name, email, phone, employment_type FROM employees WHERE status = 'active' ORDER BY name COLLATE NOCASE"
    )
    existing_links = {
        (int(r["employee_id"]), str(r["source"])): r
        for r in storage.query("SELECT * FROM external_score_links")
    }

    summary: dict[str, Any] = {"period": period, "synced_at": now_iso, "sources": {}}
    sources_cfg = [
        (SOURCE_FAKHRI, fakhri_fetcher or _fetch_fakhri_kpi_data),
        (SOURCE_FLEXSELL, flexsell_fetcher or _fetch_flexsell_data),
    ]

    for src, fetcher in sources_cfg:
        uri = get_uri(storage, settings, src)
        if not uri and fetcher in (_fetch_fakhri_kpi_data, _fetch_flexsell_data):
            summary["sources"][src] = {"configured": False, "matched": 0, "scored": 0}
            continue
        try:
            ext_users, scores_by_id = fetcher(uri, period)
        except Exception as exc:
            logger.warning("external score sync failed for %s: %s", src, exc)
            summary["sources"][src] = {"configured": True, "error": str(exc)[:220], "matched": 0, "scored": 0}
            continue

        matched_cnt = 0
        scored_cnt = 0
        scored_ids = set(scores_by_id.keys())
        with storage.transaction():
            for emp in employees:
                prev = existing_links.get((int(emp["id"]), src))
                manual_id = prev["external_id"] if (prev and prev["match_method"] == "manual") else None
                hit, method = _pick_best_match(emp, ext_users, manual_ext_id=manual_id, prefer_scored=scored_ids)
                if hit is None:
                    continue
                matched_cnt += 1
                storage.execute_tx(
                    """
                    INSERT INTO external_score_links (employee_id, source, external_id, external_email, external_name, match_method, verified_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(employee_id, source) DO UPDATE SET
                        external_id = excluded.external_id,
                        external_email = excluded.external_email,
                        external_name = excluded.external_name,
                        match_method = excluded.match_method,
                        verified_at = excluded.verified_at
                    """,
                    (emp["id"], src, hit["ext_id"], hit.get("raw_email") or hit["email"], hit["name"], method, now_iso),
                )
                sc = scores_by_id.get(hit["ext_id"])
                if sc is not None:
                    scored_cnt += 1
                    storage.execute_tx(
                        """
                        INSERT INTO external_scores (employee_id, period, source, score, metrics_json, synced_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(employee_id, period, source) DO UPDATE SET
                            score = excluded.score,
                            metrics_json = excluded.metrics_json,
                            synced_at = excluded.synced_at
                        """,
                        (emp["id"], period, src, float(sc["score"]), json.dumps(sc["metrics"]), now_iso),
                    )
        summary["sources"][src] = {"configured": True, "matched": matched_cnt, "scored": scored_cnt, "total_ext": len(ext_users)}
    storage.set_setting("ext_last_sync_at", now_iso)
    return summary


def compute_combined_score(
    hrms_score: float,
    fakhri_score: float | None,
    flexsell_score: float | None,
    weights: dict[str, int] | None = None,
) -> dict[str, Any]:
    w = weights or DEFAULT_WEIGHTS
    if fakhri_score is not None and flexsell_score is not None:
        wh, wf, wx = w["three_hrms"], w["three_fakhri"], w["three_flexsell"]
        final = round((hrms_score * wh + fakhri_score * wf + flexsell_score * wx) / 100.0, 1)
        return {
            "final_score": final,
            "mode": "hrms_fakhri_flexsell",
            "mode_label": f"HRMS {wh}% + Fakhri {wf}% + FlexSell {wx}%",
            "weights": {"hrms": wh, "fakhri": wf, "flexsell": wx},
        }
    if fakhri_score is not None:
        wh, wf = w["two_hrms"], w["two_fakhri"]
        final = round((hrms_score * wh + fakhri_score * wf) / 100.0, 1)
        return {
            "final_score": final,
            "mode": "hrms_fakhri",
            "mode_label": f"HRMS {wh}% + Fakhri {wf}%",
            "weights": {"hrms": wh, "fakhri": wf, "flexsell": 0},
        }
    if flexsell_score is not None:
        wh, wx = w["fx_only_hrms"], w["fx_only_flexsell"]
        final = round((hrms_score * wh + flexsell_score * wx) / 100.0, 1)
        return {
            "final_score": final,
            "mode": "hrms_flexsell",
            "mode_label": f"HRMS {wh}% + FlexSell {wx}%",
            "weights": {"hrms": wh, "fakhri": 0, "flexsell": wx},
        }
    return {
        "final_score": round(hrms_score, 1),
        "mode": "hrms_only",
        "mode_label": "HRMS 100%",
        "weights": {"hrms": 100, "fakhri": 0, "flexsell": 0},
    }


def cached_scores_for_period(storage: Storage, period: str) -> dict[int, dict[str, Any]]:
    rows = storage.query(
        "SELECT employee_id, source, score, metrics_json, synced_at FROM external_scores WHERE period = ?",
        (period,),
    )
    by_emp: dict[int, dict[str, Any]] = {}
    for r in rows:
        eid = int(r["employee_id"])
        entry = by_emp.setdefault(eid, {})
        try:
            metrics = json.loads(r["metrics_json"] or "{}")
        except Exception:
            metrics = {}
        entry[str(r["source"])] = {"score": float(r["score"]), "metrics": metrics, "synced_at": r["synced_at"]}
    return by_emp
