"""Phase 5 of ui-ux.md: polish.

Copy (action verbs, errors that say how to fix them, Indian English), accessibility (names
on icon-only controls, focus after in-place actions, dialogs), mobile (stacked labels, Save
above the bottom tabs), performance (one payroll dialog, no font requests) and production's
type sizes, which the owner asked to keep.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
TEMPLATES = APP / "templates"
CSS = (APP / "static" / "css" / "app.css").read_text()


def _templates():
    return [p for p in sorted(TEMPLATES.glob("*.html")) if p.name != "kiosk.html"]


def _rule(selector: str) -> str:
    match = re.search(r"(?m)^" + re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
    assert match, f"no rule for {selector}"
    return match.group(1)


# ------------------------------------------------------------------ type sizes
@pytest.mark.parametrize("selector, size", [
    ("table.data", ".82rem"),
    (".nav a", ".84rem"),
    ("h1", "1.25rem"),
    ("h2", ".95rem"),
    (".btn-sm", ".76rem"),
    ("small, .small", ".8rem"),
])
def test_production_type_sizes_are_kept(selector, size):
    assert f"font-size: {size}" in _rule(selector)


def test_root_and_controls_match_production():
    assert "html { font-size: 14px; }" in CSS
    assert "height: 32px" in _rule(".btn") and "height: 26px" in _rule(".btn-sm")
    assert "--sidebar-w: 224px;" in CSS
    assert "font-size: 13px" not in CSS.split("/* ------------------------------------------------------------------- kiosk */")[0]


# ------------------------------------------------------------------ accessibility
_CONTROL = re.compile(r"<(button|a)\b([^>]*)>(.*?)</\1>", re.S)


def _visible_text(inner: str) -> str:
    text = re.sub(r"\{\{\s*icon\([^}]*\}\}", "", inner)
    text = re.sub(r"<svg.*?</svg>", "", text, flags=re.S)
    text = re.sub(r"\{#.*?#\}", "", text, flags=re.S)
    return re.sub(r"<[^>]+>", "", text).strip()


def test_icon_only_controls_have_a_name():
    unnamed = []
    for path in _templates():
        source = path.read_text()
        for m in _CONTROL.finditer(source):
            attrs, inner = m.group(2), m.group(3)
            if _visible_text(inner) not in ("", "×", "&times;", "✕"):
                continue
            if "aria-label" in attrs or re.search(r'<img[^>]*\balt="[^"]+"', inner):
                continue
            if re.search(r'class="[^"]*\b(offscreen|sr-only)\b', inner):
                continue
            unnamed.append(f"{path.name}:{source[:m.start()].count(chr(10)) + 1}")
    assert not unnamed, unnamed


def test_dialogs_return_focus_and_inplace_moves_it_to_the_message():
    app_js = (APP / "static" / "js" / "app.js").read_text()
    inplace = (APP / "static" / "js" / "inplace.js").read_text()
    assert "initFocusManager" in app_js and "showModal" in app_js
    assert "focusMessage" in inplace


def test_save_bar_clears_the_bottom_tabs():
    assert re.search(r"\.sticky-save \{ bottom: calc\(var\(--bottom-nav-h\)", CSS)


# ------------------------------------------------------------------ mobile
def test_payroll_totals_keep_their_labels_when_stacked(hr_client):
    page = (TEMPLATES / "payroll.html").read_text()
    foot = page[page.index("<tfoot>"):page.index("</tfoot>")]
    for label in ("Gross", "Present", "LOP", "Deductions", "Net pay"):
        assert f'data-label="{label}"' in foot
    assert "TDS {{ totals.tds | money }}" in foot  # shown inside Deductions
    assert "table.stack td:empty { display: none; }" in CSS


@pytest.mark.parametrize("name", ["employees.html", "leave.html", "attendance.html", "payroll.html"])
def test_busiest_tables_label_their_cells(name):
    source = (TEMPLATES / name).read_text()
    cells = re.findall(r"<td\b([^>]*)>", source)
    data_cells = [c for c in cells if "colspan" not in c and "actions-cell" not in c and "check-cell" not in c
                  and "empty-state" not in c]
    labelled = [c for c in data_cells if "data-label" in c]
    assert len(labelled) >= len(data_cells) - 4, f"{name}: {len(labelled)}/{len(data_cells)} labelled"


# ------------------------------------------------------------------ copy
def _code_files():
    for folder in ("routes", "services"):
        yield from (APP / folder).glob("*.py")
    yield from (APP / "static" / "js").glob("*.js")
    yield from _templates()


def test_no_successfully_or_exclaimed_flash():
    hits = []
    for path in _code_files():
        if path.name in ("kiosk.js", "celebrations.py"):
            continue
        text = path.read_text()
        for m in re.finditer(r"successfully|(ok|err|msg)=f?\"[^\"]*!\"", text, flags=re.I):
            hits.append(f"{path.name}: {m.group(0)}")
    assert not hits, hits


def test_flash_messages_tell_not_beg():
    hits = []
    for path in (APP / "routes").glob("*.py"):
        for m in re.finditer(r"(ok|err|msg)=f?\"(Please [^\"]*)\"", path.read_text()):
            hits.append(f"{path.name}: {m.group(2)}")
    assert not hits, hits


@pytest.mark.parametrize("american", [r"\borganization\b", r"\bEnroll\b", r"Finalized\"", r"\bcanceled\b"])
def test_indian_english_in_visible_copy(american):
    for path in _templates():
        text = re.sub(r"\{%.*?%\}|\{\{.*?\}\}", "", path.read_text(), flags=re.S)
        assert not re.search(american, text), f"{path.name} has {american}"


def test_empty_lists_say_what_they_are_for_and_how_to_fill_them():
    expectations = {
        "announcements.html": "Post an announcement",
        "documents.html": "Upload a document",
        "me_leave.html": "Apply for leave",
        "me_expenses.html": "New claim",
        "loans.html": "Disburse loan / advance",
        "payroll.html": "Generate payroll",
    }
    for name, action in expectations.items():
        source = (TEMPLATES / name).read_text()
        states = re.findall(r'class="empty-state[^"]*">(.*?)</(?:td|div|li)>', source, flags=re.S)
        assert any(action in s for s in states), f"{name}: empty state should point to {action}"


def test_payslip_verdicts_use_indian_spelling():
    source = (APP / "services" / "payslip_templates.py").read_text()
    assert "finalised" in source and "Finalized" not in source


# ------------------------------------------------------------------ performance
def test_no_external_font_requests():
    for path in _templates():
        assert "fonts.googleapis.com" not in path.read_text(), path.name
    assert "fonts.googleapis.com" not in CSS and "@import" not in CSS


def test_one_shared_payroll_adjust_dialog():
    page = (TEMPLATES / "payroll.html").read_text()
    assert len(re.findall(r'<dialog[^>]*id="adj-dialog"', page)) == 1 and page.count("<dialog") == 1
    assert "adj-modal-" not in page


# ------------------------------------------------------------------ audit sweep follow-ups
def test_header_cells_and_register_fines_are_never_bold():
    assert "th { font-weight: var(--fw-strong); }" in CSS
    register = (TEMPLATES / "register.html").read_text()
    assert "font-weight:{{" not in register
    kiosk = (CSS.index("/* ------------------------------------------------------------------- kiosk */"),
             CSS.index("/* -------------------------------------------------------------------- login */"))
    docs = (CSS.index("/* ===================================================================== documents"),
            CSS.index("/* ---------------------------------------------------------- Command Palette */"))
    heavy = [m.group(0) for m in re.finditer(r"font-weight:\s*(\d+|bold\w*)", CSS)
             if not (kiosk[0] <= m.start() < kiosk[1] or docs[0] <= m.start() < docs[1])
             and (not m.group(1).isdigit() or int(m.group(1)) > 500)]
    assert not heavy, heavy  # any weight above 500, not only the round hundreds


def test_phone_rules_cover_tabs_sorts_drawer_and_switch():
    coarse = CSS[CSS.index("@media (pointer: coarse) {"):]
    coarse = coarse[:coarse.index("\n}\n")]
    for selector in (".th-sort", ".profile-tab-btn", ".leave-tab-btn", ".ask-hr-chips .chip", "select.select-sm",
                     ".drawer-close-btn", ".cmd-trigger { min-height: 44px", ".switch.switch", "input[type=color]"):
        assert selector in coarse, selector


def test_messages_and_popup_use_indian_dates(hr_client, storage, staff):
    from tests.helpers import csrf_of
    token = csrf_of(hr_client, "/attendance")
    res = hr_client.post("/attendance/mark", data={"_csrf": token, "employee_id": staff[0]["id"],
                                                   "work_date": "2026-01-05", "status": "absent"}, follow_redirects=True)
    assert "on 05 Jan 2026" in res.text and "on 2026-01-05" not in res.text
    register = (TEMPLATES / "register.html").read_text()
    assert '"Jan", "Feb", "Mar"' in register and "modalCurrentCodeDisplay" in register


def test_ui_text_uses_a_real_ellipsis():
    pattern = re.compile(r"(?<=[A-Za-z)])\.\.\.(?=['\"< ])")
    for path in _templates() + sorted((APP / "static" / "js").glob("*.js")):
        if "kiosk" in path.name:
            continue
        assert not pattern.search(path.read_text()), path.name


def test_no_bare_no_x_yet_empty_states():
    bare = re.compile(r'class="empty-state[^"]*">(No employees yet\.|No payslips in this run\.|Nothing pending\.|'
                      r'No leave taken yet\.|No valid lines\.|No employees in this cycle\.)<')
    for path in _templates():
        assert not bare.search(path.read_text()), path.name
