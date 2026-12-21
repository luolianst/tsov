"""UI v2.1 U1 static hygiene & design-token invariants tests."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parents[3] / "tsov" / "web" / "static"


def _strip_root_blocks(css_text: str) -> str:
    """Remove :root { ... } and :root[data-theme=...] { ... } blocks."""
    out: list[str] = []
    i = 0
    n = len(css_text)
    while i < n:
        if css_text.startswith(":root", i):
            brace = css_text.find("{", i)
            if brace != -1:
                depth = 1
                j = brace + 1
                while j < n and depth > 0:
                    if css_text[j] == "{":
                        depth += 1
                    elif css_text[j] == "}":
                        depth -= 1
                    j += 1
                i = j
                continue
        out.append(css_text[i])
        i += 1
    return "".join(out)


def test_app_css_tokens_and_no_bare_hex_or_px_radius():
    css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
    for token in (
        "--ui-scale:",
        "--solo:",
        "--r-0:",
        "--r-ctl:",
        "--r-note:",
        "--r-card:",
        "--r-pill:",
        "--shadow-pop:",
        "--scrim:",
        "--fs-xs:",
        "--fs-md:",
        "--lbl-track:",
    ):
        assert token in css, f"Missing token {token} in app.css"

    # Non-:root blocks must have zero bare hex colors and zero px border-radius literals
    body_css = _strip_root_blocks(css)
    # Strip CSS comments before checking literals
    body_css_nocomment = re.sub(r"/\*.*?\*/", "", body_css, flags=re.S)
    bare_hex = re.findall(r"#[0-9a-fA-F]{3,8}\b", body_css_nocomment)
    assert not bare_hex, f"Bare hex colors outside :root: {bare_hex}"

    raw_radii = re.findall(r"border-radius\s*:\s*\d+px", body_css_nocomment)
    assert not raw_radii, f"Hardcoded px border-radius outside :root: {raw_radii}"

    # Ink-inverse & solo semantic checks
    assert ".tool-btn.on { background: var(--text);" in css
    assert "#btn-loop.on, #btn-metro.on { background: var(--text);" in css
    assert ".ms.solo.on { background: var(--solo);" in css


def test_icons_sprite_valid_and_index_refs_exist():
    icons_xml = (STATIC_DIR / "icons.svg").read_text(encoding="utf-8")
    root = ET.fromstring(icons_xml)
    symbols = {
        el.attrib["id"]
        for el in root.iter()
        if el.tag.endswith("symbol") and "id" in el.attrib
    }
    assert len(symbols) >= 24, f"Expected >=24 SVG symbols, found {len(symbols)}"

    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    refs = set(re.findall(r'href="icons\.svg#([a-z0-9-]+)"', html))
    assert refs, "index.html should reference icons.svg#<id> symbols"
    missing = sorted(refs - symbols)
    assert not missing, f"index.html references missing icons.svg symbols: {missing}"

    assert 'id="set-ui-scale"' in html
    for opt in ('value="0.9"', 'value="1"', 'value="1.15"', 'value="1.3"'):
        assert opt in html
    assert 'id="dock-fold" class="dock-fold-btn"' in html
    assert 'style="margin-left:0' not in html
    assert 'style="border:none;background:none' not in html


def test_theme_js_ten_non_red_track_colors_and_scale_exports():
    theme_js = (STATIC_DIR / "js" / "theme.js").read_text(encoding="utf-8")
    for light_name in ("TRACK_COLORS_LIGHT", "TRACK_COLORS_DARK"):
        m = re.search(rf"export const {light_name}\s*=\s*\[(.*?)\];", theme_js, flags=re.S)
        assert m, f"{light_name} not found in theme.js"
        colors = re.findall(r"#[0-9A-Fa-f]{6}", m.group(1))
        assert len(colors) == 10, f"{light_name} should have 10 colors, got {len(colors)}"
        for hx in colors:
            r, g, b = int(hx[1:3], 16), int(hx[3:5], 16), int(hx[5:7], 16)
            assert not (r >= 180 and g < 85 and b < 85), f"Track color {hx} is red-dominant"

    for fn in ("trackColorFor", "uiScale", "initUiScale", "setUiScale"):
        assert f"export function {fn}" in theme_js

    state_js = (STATIC_DIR / "js" / "state.js").read_text(encoding="utf-8")
    assert "themeName()" in state_js
    assert "uiScale()" in state_js
    assert "trackColors()" in state_js


def test_preview_theme_tokens_and_labels():
    css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
    js = (STATIC_DIR / "js" / "theme.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    light, dark = css.split(':root[data-theme="dark"]', 1)
    for token, light_value, dark_value in (
        ("--bg", "#ECE9E0", "#0A0B0D"),
        ("--accent", "#B4F514", "#3864FF"),
        ("--accent-ink", "#466D00", "#84A2FF"),
    ):
        assert f"{token}: {light_value}" in light
        assert f"{token}: {dark_value}" in dark
    assert "rollBg: '#ECE9E0'" in js
    assert "rollBg: '#0A0B0D'" in js
    assert "LIGHT · LIME" in html and "DARK · KLEIN" in html
    assert ".rec-btn.recording { background: var(--err);" in css


def test_preview_theme_native_controls_and_active_tabs():
    css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
    assert "color-scheme: light" in css and "color-scheme: dark" in css
    assert "scrollbar-color: var(--border-strong) var(--bg-sunken)" in css
    assert 'input[type="checkbox"], input[type="radio"] { accent-color: var(--accent-ink); }' in css
    assert "#btn-play:not(.playing):not(:disabled)" in css
    assert "#btn-play.playing { background: var(--text);" in css
    assert ".sp-tab.active::after, .dock-tab.active::after" in css
