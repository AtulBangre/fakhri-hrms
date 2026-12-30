"""Shared fixtures: a throwaway database, brand settings and a fake face service."""

from __future__ import annotations

from datetime import date, datetime
import os
import re
from pathlib import Path

# Must run before the app is imported: tests never read the project's .env, never send
# real messages and never talk to a real cloud database.
os.environ["HRMS_SKIP_DOTENV"] = "1"
for _name in ("HRMS_SMTP_HOST", "HRMS_SMTP_USER", "HRMS_SMTP_PASSWORD", "HRMS_FIREBASE_CREDENTIALS",
              "HRMS_WAHA_URL", "HRMS_WAHA_API_KEY"):
    os.environ.pop(_name, None)
os.environ["HRMS_WHATSAPP_PROVIDER"] = "console"
os.environ["HRMS_SMS_PROVIDER"] = "console"
os.environ["HRMS_SUPABASE_SYNC_ENABLED"] = "false"
os.environ["HRMS_SUPABASE_DB_URL"] = ""
os.environ["HRMS_SUPABASE_URL"] = ""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

from app.config import Settings
from app.db import Storage
from app.face import EnrolmentResult, IdentificationResult
from app.services import employees as employees_service
from app.services import leave as leave_service

HR_USERNAME = "hr"
HR_PASSWORD = "changeme123"
KIOSK_USERNAME = "gate"
KIOSK_PASSWORD = "gatepass123"


@pytest.fixture(autouse=True)
def _first_scan_is_a_check_in(request, monkeypatch):
    """Most tests scan at the real clock time. Near shift end a first scan is recorded as a
    check-out (checkout_only_window_minutes), which would make them depend on the hour they
    run at. Tests of that rule opt back in with ``@pytest.mark.checkout_window``."""
    if request.node.get_closest_marker("checkout_window"):
        return
    from app.services import attendance as attendance_service

    monkeypatch.setattr(attendance_service, "in_checkout_only_window", lambda *_args, **_kwargs: False)


@pytest.fixture(autouse=True)
def _no_cloud_database(monkeypatch):
    """Second safety net: opening a Postgres connection fails any test that tries."""
    from app.services import sync_supabase

    def _refuse(*_args, **_kwargs):
        raise AssertionError("Tests must never connect to Supabase")

    monkeypatch.setattr(sync_supabase, "get_pg_connection", _refuse)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    config = Settings(
        data_dir=tmp_path,
        timezone="Asia/Kolkata",
        kiosk_debounce_seconds=45,
        log_level="WARNING",
        default_hr_username=HR_USERNAME,
        default_hr_password=HR_PASSWORD,
        default_kiosk_username=KIOSK_USERNAME,
        default_kiosk_password=KIOSK_PASSWORD,
        smtp_host="",
    )
    config.load_or_create_secret()
    return config


@pytest.fixture
def storage(settings: Settings):
    store = Storage(settings)
    yield store
    store.close()


def _get_or_create_user(storage: Storage, *, username: str, password: str, role: str,
                        display_name: str, device_label: str | None = None) -> dict:
    """The app itself creates the first logins at startup, so be idempotent here."""
    from app import auth

    user = auth.get_user_by_username(storage, username)
    if user is None:
        user = auth.create_user(
            storage, username=username, password=password, role=role,
            display_name=display_name, device_label=device_label,
        )
    else:
        # Pin the password so the tests can always sign in.
        auth.change_password(storage, user["id"], password)
    return user


@pytest.fixture
def hr_user(storage: Storage):
    from app import auth

    return _get_or_create_user(
        storage, username=HR_USERNAME, password=HR_PASSWORD, role=auth.ROLE_HR, display_name="HR Admin"
    )


@pytest.fixture
def kiosk_user(storage: Storage):
    from app import auth

    return _get_or_create_user(
        storage, username=KIOSK_USERNAME, password=KIOSK_PASSWORD, role=auth.ROLE_KIOSK,
        display_name="Gate Scanner", device_label="Main Gate",
    )


class FakeFaceService:
    """In-memory stand-in for the Face API, so tests need no model or network."""

    def __init__(self, *, fail_health: bool = False, identify_result: IdentificationResult | None = None):
        self.settings = None
        self.collection = "employees"
        self.enrolled: dict[str, str] = {}  # external_id -> face_id
        self.photos: dict[bytes, str] = {}  # enrolment photo -> external_id
        self.deleted: list[str] = []
        self.secure_calls: list[tuple[int, str]] = []
        self.identify_checks: list[bool] = []
        self.identify_result = identify_result
        self.fail_health = fail_health
        self._counter = 0

    # API used by the services -------------------------------------------
    def ensure_collection(self) -> None:
        return None

    def collection_stats(self) -> dict:
        return {
            "name": self.collection,
            "face_count": len(self.enrolled),
            "exists": True,
        }

    def health(self) -> dict:
        if self.fail_health:
            return {"ok": False, "detail": "cannot reach http://127.0.0.1:8000"}
        return {"ok": True, "detail": "connected", "auth_mode": "api_key", "collection": self.collection}

    def enrol_face(self, image_bytes: bytes, *, external_id: str, filename: str = "face.jpg", **kwargs) -> EnrolmentResult:
        if not image_bytes:
            raise ValueError("empty image")
        self._counter += 1
        face_id = f"face_{self._counter:04d}"
        self.enrolled[external_id] = face_id
        self.photos[image_bytes] = external_id  # the same photo later "matches" this person
        return EnrolmentResult(face_id=face_id, det_score=0.93, box={"x": 10, "y": 10, "width": 100, "height": 120})

    def delete_face(self, face_id: str) -> bool:
        self.deleted.append(face_id)
        for external_id, stored in list(self.enrolled.items()):
            if stored == face_id:
                del self.enrolled[external_id]
        return True

    def list_faces(self, *, limit: int = 500) -> list[dict]:
        return [{"face_id": face_id, "external_id": external_id} for external_id, face_id in self.enrolled.items()]

    def create_challenge(self) -> dict:
        return {"challenge_token": "token-1", "action": "turn_left", "expires_in": 10}

    def identify_secure(self, frames: list[bytes], *, challenge_token: str) -> IdentificationResult:
        self.secure_calls.append((len(frames), challenge_token))
        return self.identify(frames[0])

    def identify(self, image_bytes: bytes, *, filename: str = "scan.jpg", checks: bool = False, **kwargs) -> IdentificationResult:
        self.identify_checks.append(checks)
        if self.identify_result is not None:
            return self.identify_result
        owner = self.photos.get(image_bytes)
        if owner and owner in self.enrolled:
            return IdentificationResult(
                matched=True, external_id=owner, similarity=0.92, face_id=self.enrolled[owner], threshold=0.363,
                faces_in_probe=1, gallery_size=len(self.enrolled),
                candidates=[{"external_id": owner, "similarity": 0.92, "face_id": self.enrolled[owner]}],
            )
        return IdentificationResult(
            matched=False, external_id=None, similarity=None, face_id=None, threshold=0.363,
            faces_in_probe=0, gallery_size=len(self.enrolled), message="No face detected in the frame.",
        )

    def close(self) -> None:
        pass


@pytest.fixture
def fake_face() -> FakeFaceService:
    return FakeFaceService()


#: The HRMS reuses the sample portraits that ship with the Face API project, so
#: there is only one copy of the test imagery in the repository.
FACEAPI_ASSETS = Path(__file__).resolve().parent.parent.parent / "faceapi" / "tests" / "assets"


@pytest.fixture(scope="session")
def assets() -> dict[str, bytes]:
    files = {
        "person_a_1": "person_a_1.jpg",
        "person_a_2": "person_a_2.jpg",
        "person_b_1": "person_b_1.jpg",
        "no_face": "no_face.png",
    }
    missing = [name for name in files.values() if not (FACEAPI_ASSETS / name).exists()]
    if missing:
        pytest.skip(f"faceapi test assets missing: {', '.join(missing)}")
    return {key: (FACEAPI_ASSETS / name).read_bytes() for key, name in files.items()}


@pytest.fixture
def staff(storage: Storage) -> list[dict]:
    """Three employees with predictable codes and salaries."""
    created = []
    specs = [
        ("Aarav Sharma", "Engineering", "Backend Developer", "2025-04-01", 60000.0),
        ("Isha Verma", "Marketing", "Content Lead", "2025-06-15", 45000.0),
        ("Rohan Khan", "Operations", "Fulfilment Executive", "2026-01-05", 28000.0),
    ]
    for name, department, designation, joined, gross in specs:
        employee_id = employees_service.create_employee(
            storage,
            {
                "name": name,
                "department": department,
                "designation": designation,
                "joined_on": joined,
                "monthly_gross": gross,
                "employment_type": "full_time",
                "status": "active",
            },
        )
        employee = employees_service.get_employee(storage, employee_id)
        assert employee is not None
        created.append(employee)
    return created


@pytest.fixture
def aarav(staff: list[dict]) -> dict:
    return staff[0]


@pytest.fixture
def isha(staff: list[dict]) -> dict:
    return staff[1]


def at(hour: int, minute: int, day: date = date(2026, 1, 5)) -> datetime:
    """Deterministic naive local timestamp for attendance tests."""
    return datetime(day.year, day.month, day.day, hour, minute, 0)


@pytest.fixture
def apply_leave(storage: Storage, settings: Settings):
    def _apply(employee_id: int, **kwargs):
        return leave_service.apply_leave(storage, settings, employee_id=employee_id, **kwargs)

    return _apply


# ---------------------------------------------------------------- web fixtures


@pytest.fixture
def app(settings: Settings):
    """The real application, with the Face API swapped for an in-memory fake."""
    application = create_app(settings)
    with TestClient(application) as client:
        application.state.client = client
        yield application


@pytest.fixture
def client(app):
    return app.state.client


@pytest.fixture
def fake_face(app) -> FakeFaceService:
    fake = FakeFaceService()
    app.state.face = fake
    return fake


@pytest.fixture
def hr_client(client, storage, hr_user, kiosk_user):
    """A signed-in HR session."""
    response = client.post(
        "/login",
        data={"username": HR_USERNAME, "password": HR_PASSWORD, "next": ""},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return client


@pytest.fixture
def ess_credentials(storage, staff):
    """A portal login for the first staff member."""
    from app import auth

    user, password = auth.ensure_employee_login(storage, staff[0], password="portal-pass-1")
    return {"user": user, "username": user["username"], "password": password, "employee": staff[0]}


@pytest.fixture
def ess_client(client, ess_credentials, hr_user, kiosk_user):
    """A signed-in employee session."""
    response = client.post(
        "/login",
        data={"username": ess_credentials["username"], "password": ess_credentials["password"], "next": ""},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return client


def flash_of(response) -> dict:
    """The one-time message a redirect carries (``{"ok": ...}`` or ``{"err": ...}``).

    Messages travel in a signed cookie now, not in the redirect address.
    """
    import base64
    import json
    from http.cookies import SimpleCookie

    for raw in response.headers.get_list("set-cookie"):
        jar = SimpleCookie()
        jar.load(raw)
        if "hrms_flash" in jar and jar["hrms_flash"].value:
            body = jar["hrms_flash"].value.rpartition(".")[0]
            data = json.loads(base64.urlsafe_b64decode(body.encode("ascii")))
            return {k: data[k] for k in ("ok", "err") if data.get(k)}
    return {}
