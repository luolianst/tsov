"""UI v2.1 U3 rendering-performance & P36 3k/5k/10k synthetic baseline tests."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STATIC_DIR = ROOT / "tsov" / "web" / "static"
JS_DIR = STATIC_DIR / "js"


def test_scheduler_and_gpu_playhead_wiring():
    sched_js = (JS_DIR / "render" / "scheduler.js").read_text(encoding="utf-8")
    for sym in ("export function createScheduler", "window.__tsovPerf", "baseDraws", "playheadMoves"):
        assert sym in sched_js

    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="stage-playhead"' in html

    css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
    assert ".stage-playhead" in css and "will-change: transform" in css

    main_js = (JS_DIR / "main.js").read_text(encoding="utf-8")
    assert "syncPlayheadDom" in main_js and "bumpPlayheadMove" in main_js


def test_lanes_roll_timeline_no_playhead_base_redraw_and_use_culling():
    lanes_js = (JS_DIR / "editor/lanes.js").read_text(encoding="utf-8")
    roll_js = (JS_DIR / "editor/roll.js").read_text(encoding="utf-8")
    timeline_js = (JS_DIR / "timeline.js").read_text(encoding="utf-8")

    # Playhead must not trigger base canvas redraws in lanes or roll
    m_lanes = re.search(r"for\s*\(const topic of \[(.*?)\]\)", lanes_js)
    m_roll = re.search(r"for\s*\(const topic of \[(.*?)\]\)", roll_js)
    assert m_lanes is not None and "'playhead'" not in m_lanes.group(1)
    assert m_roll is not None and "'playhead'" not in m_roll.group(1)

    for src in (lanes_js, roll_js):
        assert "lowerBoundStart(" in src
        assert "new Path2D()" in src
        assert "createScheduler()" in src

    # Zero getComputedStyle inside draw loops
    assert "getComputedStyle" not in lanes_js.split("export function draw()")[1]
    assert "cachedMonoFont" in timeline_js
    m_ruler = re.search(r"export function drawRuler\(\)\s*\{(.*?)^\}", timeline_js, flags=re.S | re.M)
    if m_ruler:
        assert "getComputedStyle" not in m_ruler.group(1)


def test_derived_cache_and_visibility_throttling():
    state_js = (JS_DIR / "state.js").read_text(encoding="utf-8")
    for sym in ("export function computeDerived", "export function lowerBoundStart", "store.derived ="):
        assert sym in state_js

    for fname in ("chain.js", "warnings.js", "playback.js"):
        src = (JS_DIR / fname).read_text(encoding="utf-8")
        assert "visibilityState === 'hidden'" in src or "visibilityState !== 'hidden'" in src, f"Missing visibilityState guard in {fname}"


def test_p36_synthetic_3k_5k_10k_benchmark(tmp_path: Path):
    node = shutil.which("node")
    assert node, "node is required for JS P36 synthetic performance benchmark"

    script = r"""
import { pathToFileURL } from 'node:url';
globalThis.window = { dispatchEvent() {}, addEventListener() {} };
globalThis.document = {
  documentElement: {
    lang: 'zh-CN',
    dataset: { theme: 'light' },
    style: { setProperty() {}, getPropertyValue() { return ''; } },
  },
  querySelectorAll: () => [],
};
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.location = { search: '' };

(async () => {
  const stateUrl = pathToFileURL(process.argv[2]).href;
  const { setState, scoreBounds, computeDerived, lowerBoundStart, store } = await import(stateUrl);

  function makeScore(totalNotes) {
    const nTracks = 8;
    const per = Math.ceil(totalNotes / nTracks);
    const tracks = [];
    let created = 0;
    for (let ti = 0; ti < nTracks; ti++) {
      const notes = [];
      for (let i = 0; i < per && created < totalNotes; i++, created++) {
        const start = Number(((created * 0.04) % 240).toFixed(3));
        notes.push({
          pitch_midi: 48 + (created % 36),
          start,
          end: start + 0.25,
          velocity: 0.75,
        });
      }
      tracks.push({ name: 'Track ' + ti, instrument: { program: 'piano' }, notes });
    }
    return { tempo: 120, time_signature: '4/4', tracks };
  }

  const results = {};
  for (const count of [3000, 5000, 10000]) {
    const sc = makeScore(count);
    const t0 = performance.now();
    setState({ project: 'bench-' + count, score: sc, duration: 242, git_log: [], history: {} });
    const deriveMs = performance.now() - t0;

    const b0 = performance.now();
    const bounds = scoreBounds();
    const boundsMs = performance.now() - b0;

    const visT0 = 40.0, visT1 = 48.0;
    const c0 = performance.now();
    let drawn = 0;
    for (let frame = 0; frame < 20; frame++) {
      for (const dt of store.derived.perTrack) {
        let k = lowerBoundStart(dt.byStart, visT0 - dt.maxDur);
        for (; k < dt.byStart.length; k++) {
          const n = dt.byStart[k].n;
          if (n.start > visT1) break;
          if (frame === 0) drawn += 1;
        }
      }
    }
    const cullPerFrameMs = (performance.now() - c0) / 20;
    results[String(count)] = {
      totalNotes: store.derived.totalNotes,
      bounds,
      deriveMs: Number(deriveMs.toFixed(3)),
      boundsMs: Number(boundsMs.toFixed(3)),
      cullPerFrameMs: Number(cullPerFrameMs.toFixed(3)),
      culledVisibleNotes: drawn,
    };
  }
  console.log(JSON.stringify(results, null, 2));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    script_file = tmp_path / "bench_u3.mjs"
    script_file.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [node, str(script_file), str(JS_DIR / "state.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node benchmark failed ({proc.returncode}):\n{proc.stderr}\n{proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["3000"]["totalNotes"] == 3000
    assert data["5000"]["totalNotes"] == 5000
    assert data["10000"]["totalNotes"] == 10000
    assert data["10000"]["deriveMs"] < 50.0, f"10k derive too slow: {data['10000']}"
    assert data["10000"]["boundsMs"] < 2.0, f"scoreBounds not O(1): {data['10000']}"
    assert data["10000"]["cullPerFrameMs"] < 3.0, f"10k cull too slow: {data['10000']}"

    out_dir = ROOT / "output" / "perf-baseline"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "u3-baseline.json").write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def test_lanes_left_clip_uniform_disappearance():
    lanes_js = (JS_DIR / "editor/lanes.js").read_text(encoding="utf-8")
    assert "const CLIP_L = 6;" in lanes_js
    assert "ctx.rect(CLIP_L, 0, Math.max(0, W - CLIP_L), H);" in lanes_js
    assert "ctx.clip();" in lanes_js
    assert "tOf(CLIP_L)" in lanes_js
    assert "x + w < CLIP_L" in lanes_js
    assert "xLo: CLIP_L, xHi: W" in lanes_js
    assert "x + w < KEYS" not in lanes_js

    roll_js = (JS_DIR / "editor/roll.js").read_text(encoding="utf-8")
    m_region = re.search(r"function drawRegion\([^\)]*\)\s*\{([\s\S]*?)^\}", roll_js, flags=re.M)
    assert m_region is not None
    assert m_region.group(1).count("ctx.clip()") >= 3

