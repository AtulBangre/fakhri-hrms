"""Phase 3 of ui-ux.md: one visual system.

These checks keep the system from drifting back: colours come from the tokens in
app.css, never from hex values typed into a template; the retired iOS tokens stay
retired; fonts are self-hosted; behaviour is wired in app.js, not inline handlers.
The gate kiosk (kiosk.html) is outside the redesign and is not checked.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app import deps

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "app" / "templates"
CSS = ROOT / "app" / "static" / "css" / "app.css"
EXEMPT = {"kiosk.html"}

HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")
# Where a colour can be written: style="", <style> blocks and <script> blocks.
COLOUR_PLACES = re.compile(r'style="[^"]*"|<style[^>]*>.*?</style>|<script[^>]*>.*?</script>', re.S)


def _templates():
    return sorted(p for p in TEMPLATES.rglob("*.html") if p.name not in EXEMPT)


def test_templates_use_colour_tokens_not_hex():
    found = []
    for path in _templates():
        text = path.read_text(encoding="utf-8")
        for place in COLOUR_PLACES.finditer(text):
            for hit in HEX.finditer(place.group(0)):
                line = text.count("\n", 0, place.start() + hit.start()) + 1
                found.append(f"{path.relative_to(ROOT)}:{line} {hit.group(0)}")
    assert not found, "Use a colour token (var(--…)) or a class from app.css instead of:\n" + "\n".join(found)


def test_ios_tokens_are_retired():
    hits = [str(p.relative_to(ROOT)) for p in _templates() if "--ios-" in p.read_text(encoding="utf-8")]
    css = CSS.read_text(encoding="utf-8")
    assert not hits, f"--ios- tokens are back in: {hits}"
    assert "--ios-" not in css


def test_no_glass_blur_or_big_radii_outside_the_kiosk():
    css = CSS.read_text(encoding="utf-8")
    kiosk_start = css.index("/* ------------------------------------------------------------------- kiosk */")
    kiosk_end = css.index("/* -------------------------------------------------------------------- login */")
    rest = css[:kiosk_start] + css[kiosk_end:]
    assert "backdrop-filter" not in rest
    big = re.findall(r"border-radius:\s*(1[4-9]|2\d|3\d)px", rest)
    assert not big, f"radii are 6px, 10px or 999px; found {big}"


def test_inline_styles_stay_rare():
    count = sum(len(re.findall(r'\sstyle="', p.read_text(encoding="utf-8"))) for p in _templates())
    assert count < 100, f"{count} inline style attributes; move them into classes in app.css"


def test_no_inline_event_handlers():
    found = []
    for path in _templates():
        text = path.read_text(encoding="utf-8")
        for hit in re.finditer(r'\son(click|change|input|submit|load|keyup|keydown)=["\']', text):
            found.append(f"{path.relative_to(ROOT)}:{text.count(chr(10), 0, hit.start()) + 1}")
    assert not found, "Use data-* attributes handled in app.js instead of inline handlers:\n" + "\n".join(found)


def test_fonts_are_self_hosted():
    for path in _templates():
        assert "fonts.googleapis.com" not in path.read_text(encoding="utf-8"), path.name
    css = CSS.read_text(encoding="utf-8")
    for name in ("inter-400.woff2", "inter-500.woff2", "inter-400italic.woff2"):
        assert name in css
        assert (ROOT / "app" / "static" / "fonts" / name).is_file()
    assert (ROOT / "app" / "static" / "fonts" / "OFL-Inter.txt").is_file()
    # production's family and size: the system UI font (SF Pro), then Inter; 14 px body
    assert '--font-body: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter"' in css
    assert "html { font-size: 14px; }" in css


def test_interface_never_asks_for_bold():
    """400 for text and 500 for emphasis; only the kiosk and the printed documents
    (which match their PDFs) keep their own weights."""
    css = CSS.read_text(encoding="utf-8")
    kiosk = (css.index("/* ------------------------------------------------------------------- kiosk */"),
             css.index("/* -------------------------------------------------------------------- login */"))
    docs = (css.index("/* ===================================================================== documents"),
            css.index("/* ---------------------------------------------------------- Command Palette */"))
    bold = [m.start() for m in re.finditer(r"font-weight:\s*(600|700|800|900|bold)", css)
            if not (kiosk[0] <= m.start() < kiosk[1] or docs[0] <= m.start() < docs[1])]
    assert not bold, f"{len(bold)} bold weights outside the kiosk and documents"
    assert "font-weight: 500 900" in css  # a stray bold request gets Medium, never a faked bold
    for path in _templates():
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"font-weight:\s*(600|700|800|900|bold)|fontWeight\s*=\s*'bold'", text), path.name


def test_csp_drops_font_hosts_except_on_the_kiosk(hr_client):
    page = hr_client.get("/dashboard")
    assert "fonts.googleapis.com" not in page.headers["Content-Security-Policy"]
    assert "fonts.gstatic.com" not in page.headers["Content-Security-Policy"]
    assert "font-src 'self'" in page.headers["Content-Security-Policy"]


@pytest.mark.parametrize("status, mark", [
    ("present", "mark-p"), ("absent", "mark-a"), ("half_day", "mark-h"), ("leave", "mark-l"),
    ("leave_paid", "mark-l"), ("leave_unpaid", "mark-u"), ("week_off", "mark-off"), ("holiday", "mark-off"),
    ("pending", "mark-none"), (None, "mark-none"),
])
def test_status_mark(status, mark):
    assert deps.status_mark(status) == mark


def test_attendance_chips_use_marks():
    assert deps.status_chip("present") == "chip mark-p"
    assert deps.status_chip("absent") == "chip mark-a"
    assert deps.status_chip("pending") == "chip chip-ghost"
    css = CSS.read_text(encoding="utf-8")
    for mark in ("mark-p", "mark-a", "mark-h", "mark-l", "mark-u", "mark-off"):
        assert f".{mark} " in css


def test_palette_and_danger_buttons():
    css = CSS.read_text(encoding="utf-8")
    for token in ("--maroon: #870808", "--ink: #1c1917", "--stone: #746d68", "--paper: #ffffff",
                  "--ground: #f5f5f4", "--rule: #e7e5e4"):
        assert token in css
    # destructive buttons are outlined; only the confirm dialog's final button is filled red
    assert ".btn-danger { background: var(--card); border-color: var(--danger); color: var(--danger); }" in css
    assert ".confirm-dialog .modal-foot .btn-danger { background: var(--danger)" in css


def test_register_cells_carry_marks(hr_client):
    page = hr_client.get("/attendance/register")
    assert page.status_code == 200
    assert 'class="register dense"' in page.text


# ------------------------------------------------------------- contrast (ui-ux.md 10)
def _tokens() -> dict[str, str]:
    css = CSS.read_text(encoding="utf-8")
    root = css[css.index(":root {"):css.index("\n}", css.index(":root {"))]
    return dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})\b", root))


def _contrast(a: str, b: str) -> float:
    def lum(hexval: str) -> float:
        rgb = [int(hexval[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


TEXT_PAIRS = [  # (text, background): every pairing the interface uses for words
    ("ink", "paper"), ("ink", "ground"), ("stone", "paper"), ("stone", "ground"), ("stone", "subtle"),
    ("stone", "maroon-tint"), ("ink-soft", "paper"), ("maroon", "paper"), ("maroon", "maroon-tint"),
    ("maroon", "ground"), ("on-dark", "maroon"), ("on-dark", "maroon-dark"),
    ("mark-p", "mark-p-tint"), ("mark-a", "mark-a-tint"), ("mark-h", "mark-h-tint"), ("mark-l", "mark-l-tint"),
    ("mark-u", "mark-u-tint"), ("mark-off", "mark-off-tint"),
    ("mark-p", "paper"), ("mark-a", "paper"), ("mark-h", "paper"), ("mark-l", "paper"), ("mark-u", "paper"),
]


@pytest.mark.parametrize("text, background", TEXT_PAIRS)
def test_text_tokens_meet_4_5_to_1(text, background):
    tokens = _tokens()
    ratio = _contrast(tokens[text], tokens[background])
    assert ratio >= 4.5, f"--{text} on --{background} is {ratio:.2f}:1"


def test_faint_is_for_icons_and_rules_only():
    tokens = _tokens()
    assert _contrast(tokens["faint"], tokens["paper"]) >= 3.0
    assert _contrast(tokens["faint"], tokens["ground"]) >= 3.0
