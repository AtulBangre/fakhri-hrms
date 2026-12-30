"""Rejected forms keep their work (ui-ux.md Phase 2, section 7.1).

When a form is refused, the route re-renders the page the form lives on with status
422 instead of redirecting away from it:

    except ValidationError as exc:
        keep_form(request, "leave-apply", exc, page="/me/leave")
        return failed(my_leave(request, user=user, storage=storage, settings=settings))

* :func:`keep_form` records the submitted values, the message and (when the error
  names one) the field at fault on ``request.state``.
* The page template prints ``{{ form_errors(request, "leave-apply") }}`` at the top
  of that form: a summary that takes focus, with a link to each field at fault.
  ``app.js`` puts the message next to the field and refills fields the template
  does not fill itself.
* ``page`` is the address the form was opened from. ``app.js`` restores it in the
  address bar, so a reload shows the page instead of asking to resend the form, and
  later ``return_to`` values point at the page, not at the POST-only action.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Annotated, Any

from fastapi import Request
from markupsafe import Markup, escape
from pydantic import BeforeValidator

#: Never echoed back into a page.
_SECRET_NAMES = ("_csrf", "return_to", "password", "new_password", "current_password", "confirm_password",
                 "aadhaar", "otp", "token")


def submitted_values(request: Any) -> dict[str, list[str]]:
    """The text fields of the submitted form (files, secrets and the CSRF token left out).

    FastAPI has already parsed the body for the route's ``Form`` parameters and the
    parsed form is cached on the request, so this does not read the body again.
    """
    form = getattr(request, "_form", None)
    if form is None:
        return {}
    values: dict[str, list[str]] = {}
    for key, value in form.multi_items():
        if not isinstance(value, str) or any(secret in key.lower() for secret in _SECRET_NAMES):
            continue
        values.setdefault(key, []).append(value[:2000])
    return values


def keep_form(
    request: Any,
    form_id: str,
    error: Exception | str,
    *,
    page: str | None = None,
    field: str | None = None,
    errors: dict[str, str] | None = None,
) -> None:
    """Remember that ``form_id`` was refused with ``error``, for the re-rendered page."""
    from .navigation import safe_return

    message = str(error)
    field = field or getattr(error, "field", None)
    field_errors = dict(errors or {})
    if field and field not in field_errors:
        field_errors[field] = message
    request.state.form_feedback = {
        "form": form_id,
        "message": message,
        "errors": field_errors,
        "values": submitted_values(request),
        "page": safe_return(page, "") or None,
    }


def parse_amount(value: Any, field: str, default: float | None = None) -> float:
    """A rupee amount typed into ``field`` ("12,500" and "₹ 500" are fine).

    Raises the service ``ValidationError`` naming the field, so the form can say where.
    """
    from .services.employees import ValidationError

    text = str(value if value is not None else "").replace(",", "").replace("₹", "").strip()
    if not text:
        if default is not None:
            return default
        raise ValidationError("Enter an amount.", field=field)
    try:
        number = float(text)
    except ValueError:
        raise ValidationError("Enter the amount as a number, for example 25000.", field=field) from None
    if number != number or number in (float("inf"), float("-inf")):
        raise ValidationError("Enter the amount as a number, for example 25000.", field=field)
    return number


def failed(response: Any) -> Any:
    """Mark a re-rendered page as a refused submission (HTTP 422).

    A redirect (the record vanished meanwhile, say) is passed through unchanged.
    """
    if getattr(response, "status_code", None) == 200:
        response.status_code = 422
    return response


def feedback(request: Any) -> dict[str, Any] | None:
    return getattr(getattr(request, "state", None), "form_feedback", None)


def _title(count: int) -> str:
    if not count:
        return "Not saved yet."
    return f"Not saved yet. Fix the highlighted {'field' if count == 1 else 'fields'} and try again."


def form_errors(request: Any, form_id: str) -> Markup:
    """The error summary for ``form_id`` (empty unless that form was just refused)."""
    state = feedback(request)
    if not state or state.get("form") != form_id:
        return Markup("")
    errors: dict[str, str] = state.get("errors") or {}
    dom_id = f"form-errors-{escape(form_id)}"
    items = "".join(
        f'<li><a href="#{escape(name)}" data-field="{escape(name)}">{escape(text)}</a></li>'
        for name, text in errors.items()
    )
    message = state.get("message") or ""
    lead = "" if message in errors.values() else f"<p>{escape(message)}</p>"
    payload = json.dumps({"values": state.get("values") or {}, "errors": errors}, ensure_ascii=False)
    return Markup(
        f'<div class="form-errors" id="{dom_id}" tabindex="-1" role="alert" aria-labelledby="{dom_id}-title" '
        f'data-form-state="{escape(payload)}">'
        f'<p class="form-errors-title" id="{dom_id}-title">{_title(len(errors))}</p>'
        f"{lead}"
        f'{"<ul>" + items + "</ul>" if items else ""}'
        "</div>"
    )


async def form_body(request: Request):
    """The submitted form, read on the event loop.

    Use as ``form=Depends(form_body)`` in a plain ``def`` route: the route itself then runs in a
    worker thread, so its database, file and network calls never block other requests.
    """
    return await request.form()


async def json_body(request: Request):
    """The JSON body, or ``None`` when it is not valid JSON (see :func:`form_body`)."""
    try:
        return await request.json()
    except ValueError:
        return None


# ---------------------------------------------------------- month and day fields
def _month(value: Any) -> Any:
    text = str(value or "").strip()
    if not text:
        return None
    from .services import orgtime

    parsed = orgtime.parse_period(text[:7] if len(text) == 10 else text)  # a full date means its month
    if parsed is None:
        raise ValueError(f"'{text[:20]}' is not a month. Use a form like 2026-12.")
    return parsed


def _day(value: Any) -> Any:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        raise ValueError(f"'{text[:20]}' is not a date. Use a form like 2026-12-31.") from None


#: Use these as the type of a ``period`` or ``day`` parameter. A wrong value gets a plain message, never a 500.
MonthOrNone = Annotated[str | None, BeforeValidator(_month)]
MonthOrBlank = Annotated[str, BeforeValidator(lambda value: _month(value) or "")]
Month = Annotated[str, BeforeValidator(_month)]
DayOrNone = Annotated[str | None, BeforeValidator(_day)]
DayOrBlank = Annotated[str, BeforeValidator(lambda value: _day(value) or "")]
Day = Annotated[str, BeforeValidator(_day)]
