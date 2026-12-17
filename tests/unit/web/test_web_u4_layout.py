"""UI v2.1 U4 layout, DAW wheel (P48), row height, inspector & dock overview tests."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STATIC_DIR = ROOT / "tsov" / "web" / "static"
JS_DIR = STATIC_DIR / "js"


def test_u4_html_structure_row_height_stage_head_and_inspector():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    # 1. Row height presets + fit button in tracks panel header
    for needle in (
        'class="row-h-group"',
        'data-rowh="S"',
        'data-rowh="M"',
        'data-rowh="L"',
        'id="btn-row-fit"',
    ):
        assert needle in html, f"Missing {needle} in index.html"

    # 2. Wheel mode selector in settings menu
    assert 'id="set-wheel-mode"' in html
    assert 'value="daw"' in html and 'value="classic"' in html

    # 3. #tools-bar merged inside #stage-head (before </section> / #ruler)
    m_head = re.search(r'<div id="stage-head"[^>]*>([\s\S]*?)<canvas id="ruler"', html)
    assert m_head is not None, "#stage-head before #ruler not found"
    assert 'id="tools-bar"' in m_head.group(1), "#tools-bar must live inside #stage-head"

    # 4. #tracks-panel is pure track list (segments/meta/bookmarks moved to #inspector-view)
    m_tracks = re.search(r'<aside id="tracks-panel">([\s\S]*?)</aside>', html)
    assert m_tracks is not None
    tracks_html = m_tracks.group(1)
    for moved_id in ('id="segments-info"', 'id="meta-info"', 'id="bm-list"'):
        assert moved_id not in tracks_html, f"{moved_id} should be moved out of #tracks-panel"

    m_insp = re.search(r'<div id="inspector-view"[^>]*>([\s\S]*?)</div>\s*<div id="chat-chips">', html)
    assert m_insp is not None, "#inspector-view not found"
    insp_html = m_insp.group(1)
    for moved_id in ('id="segments-info"', 'id="meta-info"', 'id="bm-list"'):
        assert moved_id in insp_html, f"{moved_id} must be inside #inspector-view"
    assert 'data-view="inspector"' in html

    # 5. Dock vertical resize handle present
    assert 'id="dock-resize"' in html


def test_u4_css_tokens_grid_overview_and_inspector():
    css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
    assert "--ruler-h: 28px;" in css
    assert "--rail-w: 32px;" in css
    assert "grid-template-rows: auto var(--ruler-h) auto minmax(0, 1fr);" in css
    for cls in ("#dock-resize", ".chan-overview", ".ov-strip", "#inspector-view", "#chat-panel.view-inspector", ".row-h-group"):
        assert cls in css, f"Missing CSS selector {cls}"
    assert '#dock:not(.folded)[data-pane="src"] { height:' not in css
    assert "#dock:not(.folded) { height: 200px;" not in css


def test_u4_wheel_daw_and_p48_alt_guard():
    roll_js = (JS_DIR / "editor/roll.js").read_text(encoding="utf-8")
    lanes_js = (JS_DIR / "editor/lanes.js").read_text(encoding="utf-8")
    for src in (roll_js, lanes_js):
        assert "store.wheelMode === 'daw'" in src
        assert "e.ctrlKey || e.altKey" in src
        assert "e.preventDefault()" in src


def test_u4_dock_overview_command_path_and_resize_and_steps_inspector():
    dock_js = (JS_DIR / "dock.js").read_text(encoding="utf-8")
    assert "chan-overview" in dock_js
    assert "ov-strip" in dock_js
    assert "set_track_mix" in dock_js
    assert "tsov.dockH" in dock_js
    assert "#dock-resize" in dock_js
    assert "focus-rec" in dock_js

    steps_js = (JS_DIR / "agent/steps.js").read_text(encoding="utf-8")
    assert "'inspector'" in steps_js
    assert "view-inspector" in steps_js
    assert "inspector-view" in steps_js

    main_js = (JS_DIR / "main.js").read_text(encoding="utf-8")
    for sym in ("setRowHeightPx", "setLaneHeightMode", "setWheelMode", "btn-row-fit", "set-wheel-mode"):
        assert sym in main_js


def test_u4_state_row_height_and_wheel_mode_runtime(tmp_path: Path):
    node = shutil.which("node")
    assert node, "node is required for state.js U4 test"

    script = r"""
import { pathToFileURL } from 'node:url';
const ls = {};
const props = {};
globalThis.window = { dispatchEvent() {}, addEventListener() {} };
globalThis.document = {
  documentElement: {
    lang: 'zh-CN',
    dataset: { theme: 'light' },
    style: { setProperty(k, v) { props[k] = v; }, getPropertyValue(k) { return props[k] || ''; } },
  },
  querySelectorAll: () => [],
};
globalThis.localStorage = {
  getItem: (k) => (k in ls ? ls[k] : null),
  setItem: (k, v) => { ls[k] = String(v); },
};
globalThis.location = { search: '' };

(async () => {
  const mod = await import(pathToFileURL(process.argv[2]).href);
  mod.setLaneHeightMode('S');
  const sS = { mode: mod.store.laneHeightMode, px: mod.store.rowHeightPx, css: props['--row-h'] };
  mod.setLaneHeightMode('L');
  const sL = { mode: mod.store.laneHeightMode, px: mod.store.rowHeightPx, css: props['--row-h'] };
  mod.setRowHeightPx(999);
  const sClampHi = mod.store.rowHeightPx;
  mod.setRowHeightPx(5);
  const sClampLo = mod.store.rowHeightPx;
  mod.setWheelMode('classic');
  const wClassic = mod.store.wheelMode;
  mod.setWheelMode('daw');
  const wDaw = mod.store.wheelMode;
  const snap = globalThis.window.__tsovState();
  console.log(JSON.stringify({ sS, sL, sClampHi, sClampLo, wClassic, wDaw, snapRowH: snap.rowHeight, snapWheel: snap.wheelMode }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
    script_path = tmp_path / "u4_state_check.mjs"
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [node, str(script_path), str(JS_DIR / "state.js")],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    res = json.loads(proc.stdout.strip())
    assert res["sS"] == {"mode": "S", "px": 28, "css": "28px"}
    assert res["sL"] == {"mode": "L", "px": 72, "css": "72px"}
    assert res["sClampHi"] == 96
    assert res["sClampLo"] == 28
    assert res["wClassic"] == "classic"
    assert res["wDaw"] == "daw"
    assert res["snapWheel"] == "daw"
