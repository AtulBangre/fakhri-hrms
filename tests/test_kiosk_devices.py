"""N7: a revoked or unregistered gate tablet cannot mark attendance."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.face import IdentificationResult
from tests.helpers import csrf_of


def _scan(client: TestClient, token: str, assets, device: str | None = None):
    headers = {"X-Kiosk-Device": device} if device else {}
    return client.post(
        "/api/kiosk/scan", data={"_csrf": token}, headers=headers,
        files={"image": ("scan.jpg", assets["person_a_1"], "image/jpeg")},
    )


def test_revoked_device_cannot_scan(app, storage, staff, fake_face, assets, hr_user, kiosk_user):
    fake_face.identify_result = IdentificationResult(
        matched=True, external_id=staff[0]["code"], similarity=0.9, face_id="f1", threshold=0.363, faces_in_probe=1,
    )
    hr = TestClient(app)
    hr.post("/login", data={"username": "hr", "password": "changeme123"})
    hr_token = csrf_of(hr, "/kiosk")

    gate = TestClient(app)
    gate.post("/login", data={"username": "gate", "password": "gatepass123"})
    gate_token = csrf_of(gate, "/kiosk")

    # No devices registered yet: the kiosk login alone works (existing installs keep working).
    first = _scan(gate, gate_token, assets)
    assert first.status_code == 200, first.text

    reg = hr.post("/api/kiosk/devices", data={"_csrf": hr_token, "device_name": "Main gate"})
    assert reg.status_code == 200
    device, dev_id = reg.json()["device_token"], reg.json()["id"]

    # Registry on: a tablet without a token is refused; the registered one works.
    assert _scan(gate, gate_token, assets).status_code == 401
    assert gate.post("/api/kiosk/challenge", data={"_csrf": gate_token}).status_code == 401
    assert _scan(gate, gate_token, assets, device).status_code == 200

    # Revoke: the very next scan from that tablet is refused, even with a valid kiosk session.
    assert hr.post(f"/api/kiosk/devices/{dev_id}/revoke", data={"_csrf": hr_token}).status_code == 200
    refused = _scan(gate, gate_token, assets, device)
    assert refused.status_code == 401 and refused.json()["action"] == "device_not_registered"


def test_kiosk_spoof_lockout_is_shared(app):
    from types import SimpleNamespace

    from app.routes import kiosk

    req = SimpleNamespace(state=SimpleNamespace(tenant_slug="t-spoof"), app=app)
    for _ in range(kiosk.SPOOF_LIMIT):
        kiosk._record_spoof(req, "gate-1")
    assert kiosk._spoof_locked(req, "gate-1")
    assert not kiosk._spoof_locked(req, "gate-2")
