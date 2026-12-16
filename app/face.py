"""Client for the Face API service (the sibling ``faceapi`` project).

The HRMS deliberately owns **no face model**: detection and 1:N matching happen
in the Face API service, which keeps this app small, keeps the biometric maths
in one audited place, and means the HRMS is a real consumer of that API.

Every employee is enrolled into one collection (``HRMS_FACE_COLLECTION``) using
``emp-<row id>`` as the Face API ``external_id`` (older enrolments used the employee
code). An ``external_id`` alone does not prove identity: only the template matching
the employee's current ``face_id`` counts (see ``employees.resolve_face_match``).

If the face service is down, the HRMS keeps working — HR can still mark
attendance manually, and the kiosk shows a clear "scanner offline" state instead
of pretending to work.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

import httpx

from .config import Settings

logger = logging.getLogger("hrms.face")

#: Enough to see past stale templates to the employee's current one.
CANDIDATE_LIMIT = 10


class FaceServiceError(RuntimeError):
    """Raised when the face service rejects a request."""

    def __init__(self, message: str, *, status_code: int | None = None, code: str | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class FaceServiceUnavailable(FaceServiceError):
    """Raised when the face service cannot be reached at all."""


class FaceServiceBusy(FaceServiceUnavailable):
    """Every inference slot is taken: the caller should simply try again."""


@dataclass(slots=True)
class IdentificationResult:
    matched: bool
    external_id: str | None
    similarity: float | None
    face_id: str | None
    threshold: float | None
    faces_in_probe: int = 0
    gallery_size: int = 0
    candidates: list[dict] = field(default_factory=list)
    message: str | None = None
    #: ``None`` means liveness was not verified, never that the person is live.
    is_live: bool | None = None
    liveness_score: float | None = None
    spoof_reason: str | None = None
    #: match, no_match, spoof or retry
    decision: str | None = None
    retry_reason: str | None = None
    margin: float = 0.0

    @property
    def employee_code(self) -> str | None:
        return self.external_id


@dataclass(slots=True)
class EnrolmentResult:
    face_id: str
    det_score: float | None
    box: dict | None
    faces_in_image: int = 0


class FaceService:
    """Thin, well-behaved HTTP client for the Face API with connection pooling."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base_url = settings.faceapi_url.rstrip("/")
        self.collection = settings.face_collection
        self.timeout = settings.face_timeout
        self._ready_collections: set[str] = set()
        self._collection_ready = False
        self._cached_health: tuple[float, dict] | None = None
        self._pool = httpx.Client(base_url=self.base_url, headers=self._headers, timeout=self.timeout)
        # Back-pressure for inference calls: a slow or hung Face API used to hold every
        # request thread for the full timeout and freeze the whole app.
        self._max_concurrent = max(1, int(getattr(settings, "face_max_concurrent", 4)))
        self._slots = threading.BoundedSemaphore(self._max_concurrent)
        self._queue_wait = float(getattr(settings, "face_queue_wait", 1.5))
        self._scan_timeout = float(getattr(settings, "face_scan_timeout", 20.0))
        self._breaker_failures = max(1, int(getattr(settings, "face_breaker_failures", 3)))
        self._breaker_seconds = float(getattr(settings, "face_breaker_seconds", 30.0))
        self._state_lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0

    def close(self) -> None:
        """Close the persistent connection pool."""
        if hasattr(self, "_pool") and not self._pool.is_closed:
            self._pool.close()

    # ------------------------------------------------------------- internals
    @property
    def _headers(self) -> dict[str, str]:
        return {"X-API-Key": self.settings.faceapi_key} if self.settings.faceapi_key else {}

    @contextmanager
    def _client(self):
        """Yield the pooled HTTP client without tearing down connections on every call."""
        if self._pool.is_closed:
            self._pool = httpx.Client(base_url=self.base_url, headers=self._headers, timeout=self.timeout)
        yield self._pool

    @contextmanager
    def _guarded(self, timeout: float | None = None):
        """Run one inference call with a concurrency cap and a circuit breaker."""
        if time.monotonic() < self._open_until:
            raise FaceServiceUnavailable("The face service is not responding — please try again in a few seconds.")
        wait = self._queue_wait if timeout is None else timeout
        if not self._slots.acquire(timeout=wait):
            raise FaceServiceBusy("The scanner is busy — please scan again.")
        try:
            yield
        except FaceServiceError as exc:
            # unreachable / timed out / overloaded counts towards opening the breaker;
            # an ordinary 4xx answer (no face, bad image) does not
            if isinstance(exc, FaceServiceUnavailable) or (exc.status_code or 0) >= 500:
                self._record_failure()
            raise
        else:
            with self._state_lock:
                self._failures = 0
        finally:
            self._slots.release()

    def _record_failure(self) -> None:
        with self._state_lock:
            self._failures += 1
            if self._failures >= self._breaker_failures:
                self._open_until = time.monotonic() + self._breaker_seconds
                self._failures = 0
                logger.warning("face service failing: pausing inference calls for %.0fs", self._breaker_seconds)

    def status(self) -> dict:
        """Live back-pressure state, shown by /api/health."""
        return {
            "breaker_open": time.monotonic() < self._open_until,
            "consecutive_failures": self._failures,
            "max_concurrent": self._max_concurrent,
        }

    @staticmethod
    def _error_from_response(response: httpx.Response) -> FaceServiceError:
        code = None
        message = f"Face service returned HTTP {response.status_code}"
        try:
            body = response.json()
            error = body.get("error") or {}
            code = error.get("code")
            if error.get("message"):
                message = error["message"]
        except (ValueError, AttributeError):
            pass
        return FaceServiceError(message, status_code=response.status_code, code=code)

    # ---------------------------------------------------------------- health
    def health(self, force: bool = False) -> dict:
        """Return ``{"ok": bool, "detail": str, ...}`` — never raises.
        Caches health for 15s so page navigations do not block on external HTTP calls.
        """
        now = time.monotonic()
        if not force and self._cached_health is not None:
            cached_at, cached_res = self._cached_health
            if (now - cached_at) < 15.0:
                return cached_res

        # Healthcheck timeout: balance responsiveness with busy inference spikes
        quick = min(3.0, float(self.timeout))
        try:
            with self._client() as client:
                root = client.get("/", timeout=quick)
                if root.status_code >= 400:
                    error = self._error_from_response(root)
                    res = {"ok": False, "detail": error.message, "status_code": root.status_code}
                    self._cached_health = (now, res)
                    return res
                info = root.json()
                ready = client.get("/readyz", timeout=quick)
                # /readyz is public; make sure our key is accepted for the calls that matter
                probe = client.get(f"/v1/collections/{self.collection}", timeout=quick)
                if probe.status_code in (401, 403):
                    res = {
                        "ok": False, "status_code": probe.status_code, "auth_mode": info.get("auth_mode"),
                        "detail": "Face API rejected the HRMS key: set HRMS_FACEAPI_KEY (or FACEAPI_SERVICE_KEY) "
                                  "to the Face API service key.",
                    }
                    self._cached_health = (now, res)
                    return res
                res = {
                    "ok": ready.status_code == 200,
                    "detail": "connected",
                    "auth_mode": info.get("auth_mode"),
                    "models": info.get("models", {}),
                    "version": info.get("version"),
                    "collection": self.collection,
                }
                self._cached_health = (now, res)
                return res
        except httpx.HTTPError as exc:
            res = {"ok": False, "detail": f"cannot reach {self.base_url}: {exc.__class__.__name__}"}
            self._cached_health = (now, res)
            return res

    # ----------------------------------------------------------- collections
    def for_collection(self, collection: str) -> "FaceService":
        """Return a tenant-scoped proxy sharing the connection pool & circuit breaker."""
        if not collection or collection == self.collection:
            return self
        return _ScopedFaceView(self, collection)

    def ensure_collection(self, collection: str | None = None) -> None:
        """Create the employee collection if it does not exist yet."""
        col = collection or self.collection
        if col in self._ready_collections or (col == self.collection and self._collection_ready):
            return
        try:
            with self._client() as client:
                probe = client.get(f"/v1/collections/{col}", timeout=self._scan_timeout)
                if probe.status_code == 200:
                    self._ready_collections.add(col)
                    if col == self.collection:
                        self._collection_ready = True
                    return
                response = client.post(
                    "/v1/collections",
                    json={"name": col, "description": f"Fakhri HRMS faces ({col})"},
                    timeout=self._scan_timeout,
                )
                if response.status_code in (200, 201, 409):  # 409 = already exists
                    self._ready_collections.add(col)
                    if col == self.collection:
                        self._collection_ready = True
                    return
                raise self._error_from_response(response)
        except httpx.HTTPError as exc:
            raise FaceServiceUnavailable(f"Cannot reach the face service at {self.base_url}.") from exc

    def collection_stats(self) -> dict:
        try:
            with self._client() as client:
                response = client.get(f"/v1/collections/{self.collection}")
                if response.status_code == 404:
                    return {"name": self.collection, "face_count": 0, "exists": False}
                if response.status_code >= 400:
                    raise self._error_from_response(response)
                data = response.json()
                data["exists"] = True
                return data
        except httpx.HTTPError as exc:
            raise FaceServiceUnavailable(f"Cannot reach the face service at {self.base_url}.") from exc

    def list_faces(self, *, limit: int = 500) -> list[dict]:
        try:
            with self._client() as client:
                response = client.get(f"/v1/collections/{self.collection}/faces", params={"limit": limit})
                if response.status_code == 404:
                    return []
                if response.status_code >= 400:
                    raise self._error_from_response(response)
                return response.json().get("faces", [])
        except httpx.HTTPError as exc:
            raise FaceServiceUnavailable(f"Cannot reach the face service at {self.base_url}.") from exc

    # -------------------------------------------------------------- enrol
    def enrol_face(self, image_bytes: bytes, *, external_id: str, filename: str = "face.jpg", timeout: float | None = 15.0) -> EnrolmentResult:
        with self._guarded(timeout=timeout):
            self.ensure_collection()
            try:
                with self._client() as client:
                    response = client.post(
                        f"/v1/collections/{self.collection}/faces",
                        files={"image": (filename, image_bytes, "image/jpeg")},
                        data={"external_id": external_id, "metadata": '{"source":"hrms"}'},
                    )
                    if response.status_code >= 400:
                        raise self._error_from_response(response)
                    body = response.json()
                    return EnrolmentResult(
                        face_id=body["face_id"],
                        det_score=body.get("det_score"),
                        box=body.get("box"),
                        faces_in_image=1,
                    )
            except httpx.HTTPError as exc:
                raise FaceServiceUnavailable(f"Cannot reach the face service at {self.base_url}.") from exc

    def delete_face(self, face_id: str) -> bool:
        try:
            with self._client() as client:
                response = client.delete(f"/v1/collections/{self.collection}/faces/{face_id}")
                if response.status_code == 404:
                    return False
                if response.status_code >= 400:
                    raise self._error_from_response(response)
                return True
        except httpx.HTTPError as exc:
            raise FaceServiceUnavailable(f"Cannot reach the face service at {self.base_url}.") from exc

    # ------------------------------------------------------------ identify
    def identify(
        self, image_bytes: bytes, *, filename: str = "scan.jpg", checks: bool = False, timeout: float | None = None
    ) -> IdentificationResult:
        """1:N match one frame. ``checks`` adds FaceAPI's quality gate and passive liveness."""
        with self._guarded(timeout=timeout):
            self.ensure_collection()
            try:
                with self._client() as client:
                    response = client.post(
                        "/v1/identify",
                        params={"collection": self.collection, "top_k": CANDIDATE_LIMIT, "checks": checks},
                        files={"image": (filename, image_bytes, "image/jpeg")},
                        timeout=self._scan_timeout,
                    )
            except httpx.HTTPError as exc:
                raise FaceServiceUnavailable(f"Cannot reach the face service at {self.base_url}.") from exc
            if response.status_code == 422:
                # Most common case by far: no face in the frame.
                detail = "No face detected in the frame."
                try:
                    detail = response.json()["error"]["message"]
                except (ValueError, KeyError):
                    pass
                return IdentificationResult(
                    matched=False, external_id=None, similarity=None, face_id=None,
                    threshold=None, message=detail,
                )
            if response.status_code >= 400:
                raise self._error_from_response(response)
            return self._parse_identification(response.json())

    def create_challenge(self) -> dict:
        """Start a head-turn liveness challenge: ``challenge_token``, ``action``, ``expires_in``."""
        with self._guarded():
            try:
                with self._client() as client:
                    response = client.post("/v1/liveness/challenge")
            except httpx.HTTPError as exc:
                raise FaceServiceUnavailable(f"Cannot reach the face service at {self.base_url}.") from exc
            if response.status_code >= 400:
                raise self._error_from_response(response)
            return response.json()

    def identify_secure(self, frames: list[bytes], *, challenge_token: str) -> IdentificationResult:
        """Full check over the frames of one challenge. A spoof never reaches the gallery."""
        with self._guarded():
            self.ensure_collection()
            try:
                with self._client() as client:
                    response = client.post(
                        "/v1/identify/secure",
                        params={"collection": self.collection, "top_k": CANDIDATE_LIMIT},
                        data={"challenge_token": challenge_token},
                        files=[("frames", (f"{i}.jpg", frame, "image/jpeg")) for i, frame in enumerate(frames)],
                        timeout=self._scan_timeout * 2,  # several frames of work
                    )
            except httpx.HTTPError as exc:
                raise FaceServiceUnavailable(f"Cannot reach the face service at {self.base_url}.") from exc
            if response.status_code == 422:
                detail = "No face detected in the frame."
                try:
                    detail = response.json()["error"]["message"]
                except (ValueError, KeyError):
                    pass
                return IdentificationResult(
                    matched=False, external_id=None, similarity=None, face_id=None,
                    threshold=None, message=detail,
                )
            if response.status_code >= 400:
                raise self._error_from_response(response)
            return self._parse_identification(response.json())

    @staticmethod
    def _parse_identification(body: dict) -> IdentificationResult:
        best = body.get("best_match") or {}
        is_live = body.get("is_live")
        score = body.get("liveness_score")
        decision = body.get("decision")
        return IdentificationResult(
            matched=bool(body.get("match")),
            external_id=best.get("external_id"),
            similarity=best.get("similarity"),
            face_id=best.get("face_id"),
            threshold=body.get("threshold"),
            faces_in_probe=int(body.get("faces_in_probe") or 0),
            gallery_size=int(body.get("gallery_size") or 0),
            candidates=body.get("candidates") or [],
            is_live=None if is_live is None else bool(is_live),
            liveness_score=None if score is None else float(score),
            spoof_reason=body.get("spoof_reason"),
            decision=decision,
            retry_reason=body.get("reason") if decision == "retry" else None,
            margin=float(body.get("margin") or 0.0),
        )

    def embedding(self, image_bytes: bytes, *, filename: str = "face.jpg") -> dict:
        """Utility used by the enrolment preview (score + box, no gallery write)."""
        with self._guarded():
            self.ensure_collection()
            try:
                with self._client() as client:
                    response = client.post("/v1/embed", files={"image": (filename, image_bytes, "image/jpeg")})
                    if response.status_code >= 400:
                        raise self._error_from_response(response)
                    return response.json()
            except httpx.HTTPError as exc:
                raise FaceServiceUnavailable(f"Cannot reach the face service at {self.base_url}.") from exc


class _ScopedFaceView:
    """Lightweight tenant-collection view over a shared ``FaceService``."""

    def __init__(self, parent: FaceService, collection: str) -> None:
        self._parent = parent
        self.collection = collection

    def __getattr__(self, name: str):
        return getattr(self._parent, name)

    def ensure_collection(self) -> None:
        self._parent.ensure_collection(self.collection)

    def collection_stats(self) -> dict:
        with self._parent._client() as client:
            res = client.get(f"/v1/collections/{self.collection}")
            if res.status_code == 404:
                return {"name": self.collection, "face_count": 0, "exists": False}
            if res.status_code >= 400:
                raise self._parent._error_from_response(res)
            data = res.json()
            data["exists"] = True
            return data

    def list_faces(self, *, limit: int = 500) -> list[dict]:
        with self._parent._client() as client:
            res = client.get(f"/v1/collections/{self.collection}/faces", params={"limit": limit})
            if res.status_code == 404:
                return []
            if res.status_code >= 400:
                raise self._parent._error_from_response(res)
            return res.json().get("faces", [])

    def enrol_face(self, image_bytes: bytes, *, external_id: str, filename: str = "face.jpg", timeout: float | None = 15.0) -> EnrolmentResult:
        with self._parent._guarded(timeout=timeout):
            self.ensure_collection()
            with self._parent._client() as client:
                res = client.post(
                    f"/v1/collections/{self.collection}/faces",
                    files={"image": (filename, image_bytes, "image/jpeg")},
                    data={"external_id": external_id, "metadata": f'{{"source":"hrms","collection":"{self.collection}"}}'},
                )
                if res.status_code >= 400:
                    raise self._parent._error_from_response(res)
                body = res.json()
                return EnrolmentResult(face_id=body["face_id"], det_score=body.get("det_score"), box=body.get("box"), faces_in_image=1)

    def delete_face(self, face_id: str) -> bool:
        with self._parent._client() as client:
            res = client.delete(f"/v1/collections/{self.collection}/faces/{face_id}")
            if res.status_code == 404:
                return False
            if res.status_code >= 400:
                raise self._parent._error_from_response(res)
            return True

    def identify(self, image_bytes: bytes, *, filename: str = "scan.jpg", checks: bool = False, timeout: float | None = None) -> IdentificationResult:
        with self._parent._guarded(timeout=timeout):
            self.ensure_collection()
            with self._parent._client() as client:
                res = client.post(
                    "/v1/identify",
                    params={"collection": self.collection, "top_k": CANDIDATE_LIMIT, "checks": checks},
                    files={"image": (filename, image_bytes, "image/jpeg")},
                    timeout=self._parent._scan_timeout,
                )
                if res.status_code == 422:
                    return IdentificationResult(matched=False, external_id=None, similarity=None, face_id=None, threshold=None, message="No face detected in the frame.")
                if res.status_code >= 400:
                    raise self._parent._error_from_response(res)
                return self._parent._parse_identification(res.json())

    def identify_secure(self, frames: list[bytes], *, challenge_token: str) -> IdentificationResult:
        with self._parent._guarded():
            self.ensure_collection()
            with self._parent._client() as client:
                res = client.post(
                    "/v1/identify/secure",
                    params={"collection": self.collection, "top_k": CANDIDATE_LIMIT},
                    data={"challenge_token": challenge_token},
                    files=[("frames", (f"{i}.jpg", frame, "image/jpeg")) for i, frame in enumerate(frames)],
                    timeout=self._parent._scan_timeout * 2,
                )
                if res.status_code == 422:
                    return IdentificationResult(matched=False, external_id=None, similarity=None, face_id=None, threshold=None, message="No face detected.")
                if res.status_code >= 400:
                    raise self._parent._error_from_response(res)
                return self._parent._parse_identification(res.json())
