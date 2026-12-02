from __future__ import annotations

import re
from pathlib import Path

_STATIC = Path(__file__).resolve().parents[2] / "tsov" / "web" / "static"


def test_app_css_has_no_undefined_u0_vars_or_duplicate_chat_chips():
    css = (_STATIC / "css" / "app.css").read_text(encoding="utf-8")
    assert "var(--hover)" not in css
    assert "var(--foreground)" not in css
    assert len(re.findall(r"(?m)^#chat-chips\s*\{", css)) == 1
    assert "#C0392B" not in css and "#c0392b" not in css


def test_tools_js_has_no_hardcoded_sample_rate_chip():
    js = (_STATIC / "js" / "tools.js").read_text(encoding="utf-8")
    assert "44.1kHz · 16-bit" not in js


def test_index_html_play_tooltips_and_single_snap_control():
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    m_play = re.search(r'id="btn-play"[^>]*title="([^"]+)"', html)
    m_eng = re.search(r'id="btn-engine"', html)
    assert m_play is not None and "Space" in m_play.group(1)
    assert m_eng is not None
    assert 'id="snap-sel"' not in html
    assert 'id="tl-snap"' in html and 'id="tl-grid"' in html


def test_main_js_empty_project_prompt_and_error_autohide():
    js = (_STATIC / "js" / "main.js").read_text(encoding="utf-8")
    assert "「＋ 新建」或「📥 导入」" not in js
    assert "点 ☰ 文件 → 新建 / 导入" in js
    assert "8000" in js and "clipboard" in js


def test_api_and_playback_skip_background_render_under_live_or_no_change():
    api_js = (_STATIC / "js" / "api.js").read_text(encoding="utf-8")
    pb_js = (_STATIC / "js" / "playback.js").read_text(encoding="utf-8")
    assert "r.changed !== false" in api_js
    assert "store.playEngine !== 'wav'" in pb_js
