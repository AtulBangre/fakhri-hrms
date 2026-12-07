"""Keeping people where they were: safe return addresses and one-time messages.

Two problems this module solves (see ``ui-ux.md``, Phase 1):

* **Return addresses.** After an action the person should land on the same page, tab,
  filters and row they started from. Forms send ``return_to`` (filled in by the browser
  with the current address, see ``app.js``); :func:`safe_return` accepts it only when it
  is a path on this site, so it can never send anyone to another website.
* **One-time messages.** "Leave approved" used to travel in the address (``?ok=...``),
  so it reappeared on Back or refresh and anybody could craft a link with fake text.
  :func:`redirect` now hands the message to the response in an internal header; the
  request middleware turns it into a short-lived signed cookie (scoped to this
  organisation's host and slug), and the next page shows it once and clears it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from markupsafe import Markup, escape

#: Internal response header carrying a message from :func:`redirect` to the middleware.
FLASH_HEADER = "x-hrms-flash"
#: Cookie holding the signed one-time message.
FLASH_COOKIE = "hrms_flash"
#: A message not shown within this time is dropped.
FLASH_TTL_SECONDS = 120
#: Messages are short; anything longer is cut so the cookie stays small.
_MAX_MESSAGE = 600
#: Query keys that are never carried over into a return address.
_DROP_KEYS = {"ok", "err"}
#: What a one-time message may carry.
_MESSAGE_KEYS = ("ok", "err", "undo")


# ---------------------------------------------------------------- return addresses
def safe_return(value: str | None, default: str) -> str:
    """``value`` if it is a path on this site, else ``default``.

    Keeps the query string and ``#fragment`` (tab, filters, row anchor) and drops any
    leftover ``ok``/``err`` message parameters.
    """
    raw = (value or "").strip()
    if (
        not raw
        or not raw.startswith("/")
        or raw.startswith("//")
        or "\\" in raw
        or any(ord(ch) < 32 for ch in raw)
        or len(raw) > 2000
    ):
        return default
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        return default
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in _DROP_KEYS]
    return urlunsplit(("", "", parts.path or "/", urlencode(query), parts.fragment))


def with_params(path: str, **params: Any) -> str:
    """``path`` with ``params`` merged into its query (``None``/empty values are skipped).

    A key that is already in the query is replaced, never repeated. The fragment stays.
    """
    parts = urlsplit(path)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    for key, value in params.items():
        if value is None or value == "":
            continue
        query[key] = str(value)
    return urlunsplit(("", "", parts.path or "/", urlencode(query), parts.fragment))


def current_path(request: Any) -> str:
    """This page's path and query, without message parameters (for ``return_to``).

    On a page re-rendered after a refused form (see :mod:`app.forms`) the request is
    the POST to the form's action, so the address of the page itself is used instead.
    """
    kept = getattr(getattr(request, "state", None), "form_feedback", None)
    if kept and kept.get("page"):
        return kept["page"]
    query = [(k, v) for k, v in request.query_params.multi_items() if k not in _DROP_KEYS]
    return request.url.path + (("?" + urlencode(query)) if query else "")


def return_field(request: Any) -> Markup:
    """Hidden ``return_to`` input. The browser refreshes it on submit with the live
    address (tab switched, filters changed, row anchor), see ``initReturnTo`` in app.js."""
    return Markup(
        f'<input type="hidden" name="return_to" value="{escape(current_path(request))}" data-return-here>'
    )


def back_query(request: Any) -> str:
    """``?back=<this list's address>`` for links from a filtered list to a detail page,
    so the detail page's back link returns to the same filters. Empty when unfiltered."""
    here = current_path(request)
    return ("?" + urlencode({"back": here})) if "?" in here else ""


def back_to(request: Any, default: str) -> str:
    """The detail page's back link: the list address it was opened from, if safe."""
    return safe_return(request.query_params.get("back"), default)


# ------------------------------------------------------------- one-time messages
def encode_pending(ok: str | None, err: str | None, undo: str | None = None) -> str:
    """Value of :data:`FLASH_HEADER` (plain base64 JSON; it never leaves the server).

    ``undo`` is the path that reverses the action (posted by the message's Undo button).
    """
    data = {k: str(v)[:_MAX_MESSAGE] for k, v in (("ok", ok), ("err", err), ("undo", undo)) if v}
    return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode("utf-8")).decode("ascii")


def decode_pending(value: str) -> dict[str, str]:
    try:
        data = json.loads(base64.urlsafe_b64decode(value.encode("ascii")))
    except (ValueError, TypeError):
        return {}
    return {k: str(v) for k, v in data.items() if k in _MESSAGE_KEYS and v} if isinstance(data, dict) else {}


def _key(secret: str) -> bytes:
    return hmac.new((secret or "").encode("utf-8"), b"fakhri-hrms/flash/v1", hashlib.sha256).digest()


def sign_flash(secret: str, scope: str, data: dict[str, str]) -> str:
    """Cookie value: ``payload.signature``. ``scope`` ties it to one organisation."""
    payload = dict(data, s=scope, e=int(time.time()) + FLASH_TTL_SECONDS)
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")
    sig = hmac.new(_key(secret), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def read_flash(secret: str, scope: str, cookie: str | None) -> dict[str, str]:
    """The message in ``cookie`` if it is genuine, unexpired and for this organisation."""
    if not cookie or "." not in cookie:
        return {}
    body, _, sig = cookie.rpartition(".")
    expected = hmac.new(_key(secret), body.encode("ascii", "ignore"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return {}
    try:
        payload = json.loads(base64.urlsafe_b64decode(body.encode("ascii")))
    except (ValueError, TypeError):
        return {}
    if not isinstance(payload, dict) or payload.get("s") != scope or int(payload.get("e") or 0) < time.time():
        return {}
    found = {k: str(payload[k]) for k in _MESSAGE_KEYS if payload.get(k)}
    if "undo" in found:
        found["undo"] = safe_return(found["undo"], "")
        if not found["undo"]:
            del found["undo"]
    return found


def flash_scope(request: Any) -> str:
    """Which organisation a message belongs to (the tenant slug; ``-`` outside SaaS)."""
    return str(getattr(request.state, "tenant_slug", None) or "-")
