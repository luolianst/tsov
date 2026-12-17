"""UI v2.1 U2 interaction-skeleton structural & contract tests."""

from __future__ import annotations

import re
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parents[3] / "tsov" / "web" / "static"
JS_DIR = STATIC_DIR / "js"


def test_no_native_prompt_confirm_alert_in_frontend():
    pat = re.compile(r"\b(?:window\.)?(?:prompt|confirm|alert)\(")
    offenders: list[str] = []
    for p in sorted(JS_DIR.rglob("*.js")):
        txt = p.read_text(encoding="utf-8")
        # Ignore comments
        txt_nc = re.sub(r"/\*.*?\*/", "", txt, flags=re.S)
        txt_nc = re.sub(r"//.*", "", txt_nc)
        if pat.search(txt_nc):
            offenders.append(p.name)
    assert not offenders, f"Native prompt/confirm/alert found in: {offenders}"


def test_single_global_keydown_hub_and_exports():
    keymap_js = (JS_DIR / "ui/keymap.js").read_text(encoding="utf-8")
    for sym in ("export function registerAction", "export function runAction", "export function listActions", "export function renderKeysDialog", "export function initKeymap"):
        assert sym in keymap_js
    assert "document.addEventListener('keydown'" in keymap_js
    assert "window.__tsovKeys" in keymap_js

    for mod_name in ("main.js", "editor/tools.js", "editor/parts_edit.js", "timeline.js"):
        txt = (JS_DIR / mod_name).read_text(encoding="utf-8")
        assert "document.addEventListener('keydown'" not in txt, f"Document keydown still present in {mod_name}"

    main_js = (JS_DIR / "main.js").read_text(encoding="utf-8")
    for expected_action in ("'undo'", "'redo'", "'delete'", "'select_all_notes'", "'follow_cycle'", "'transpose_up'", "'velocity_up'"):
        assert expected_action in main_js, f"Expected registered keymap action {expected_action}"


def test_notify_and_dialog_modules_exist_with_api():
    notify_js = (JS_DIR / "ui/notify.js").read_text(encoding="utf-8")
    for sym in ("export function notify", "export const notifyOk", "window.__tsovNotify"):
        assert sym in notify_js

    dialog_js = (JS_DIR / "dialog.js").read_text(encoding="utf-8")
    for sym in ("export function askDialog", "export function confirmDialog", "export function isDialogOpen", "export function closeActiveDialog"):
        assert sym in dialog_js


def test_unified_transport_history_tab_and_floating_selbar():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="btn-play"' in html
    assert 'id="btn-stop"' in html
    assert 'id="btn-engine"' not in html
    assert 'id="btn-render"' not in html
    assert 'id="btn-follow"' in html
    assert 'id="btn-play-wav"' not in html
    assert 'id="btn-play-host"' not in html
    assert 'data-view="history"' in html
    assert 'id="history-view"' in html
    assert 'id="chat-actions"' not in html
    assert 'id="split-partner-sel"' in html

    # #sel-bar must sit inside #stage-body (floating over canvas, no grid jump)
    stage_m = re.search(r'<div id="stage-body">(.*?)</div>\s*</section>', html, flags=re.S)
    assert stage_m is not None and 'id="sel-bar"' in stage_m.group(1)

    state_js = (JS_DIR / "state.js").read_text(encoding="utf-8")
    for field in ("followMode:", "selectedTracks:", "cycleTrackVis"):
        assert field in state_js
