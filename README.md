# tsov — the shape of voice

**[简体中文](README.zh-CN.md) | English**

> **Hum it — get a song you can keep editing.**
> tsov is a local-first, AI-native music workspace: hum a melody, and an LLM agent works on a real music project *with* you — transcribing, arranging, mixing, exporting — through one shared command layer where every action is visible, undoable, and reversible.

![demo](docs/assets/hero.gif)

**Demo video (2:14)** — English & 中文 versions are attached to the [v0.1.0 release](https://github.com/luolianst/tsov/releases/latest); the Chinese version is also up on **[Bilibili](https://www.bilibili.com/video/BV1XEHE6bEjP/)**. The demo covers the full loop: import a humming recording → transcribe → adopt MIDI → four rounds of agent chat (arrangement, orchestration, mixing guidance, mix & export) → listen to the result.

| Workspace & chat | Humming quick-lane | Export | Play the result |
|---|---|---|---|
| ![overview](docs/assets/ui-overview.jpg) | ![chain](docs/assets/chain-cards.jpg) | ![export](docs/assets/export-dialog.jpg) | ![player](docs/assets/player-playing.jpg) |

## What it does

tsov turns “I can hum it, but I can't write it” into a real, editable music project:

| Step | What happens |
|---|---|
| 🎤 **Hum** | Record a voice memo and import it (or any audio / MIDI file). |
| 🎼 **Transcribe** | One click runs the **humming quick-lane**: denoise → loudnorm → transcribe (RMVPE for humming, GAME for produced vocals) → quantize → scale-snap. Every step keeps its artifacts; adopt the final result to the project as an editable MIDI track. |
| 💬 **Talk** | Chat with an agent that edits the project for you: “set the tempo to its natural speed and give me a folk arrangement”, “analyze this melody and orchestrate it”, “guide the mix”, “mix it and export”. Every round shows up as reviewable diffs and action cards — with undo. |
| 🎛 **Work** | A real workspace in your browser: piano-roll score editor (full score ↔ single-track), multi-track arrangement, buses & effect chains (pedalboard), automation lanes, metering, audio clips with non-destructive editing, recording with monitoring. |
| 📦 **Export** | Master mix / stems / buses / MIDI; 16/24/32-bit; range export; everything lands in a timestamped `exports/` folder. |

The whole loop runs **locally** in a browser UI served by `tsov web`. The only cloud piece is the LLM endpoint you configure.

## Design principles

- **Humans and agents share one path.** Every feature — UI control, REST endpoint, or agent tool — goes through the same transactional command layer (validated `EditBatch` edits). Agents get no side doors; humans get no magic buttons. Every change is versioned, diffable, and undoable. → [ADR-0017](docs/decisions/0017-共享动作路径.md), [docs/decisions](docs/decisions)
- **Nothing is a black box.** LLM edits are proposed as actions, applied as transactions, and shown as diffs. The deterministic parts (rendering, transcription plumbing, mixing, export) are plain Python with a 600+ test suite.
- **Local-first.** Your audio and projects stay on your machine. Only LLM calls leave it — to the endpoint you configure.

## Quickstart

**Requirements:** Windows 10/11 (primary target; macOS/Linux should mostly work but is untested) · Python 3.12 + [uv](https://docs.astral.sh/uv/) · ffmpeg on `PATH`.

```bash
git clone https://github.com/luolianst/tsov && cd tsov
uv venv tsov/.venv --python 3.12
uv pip install --python tsov/.venv -e .

# give tsov an LLM key (DeepSeek by default; any OpenAI-compatible endpoint works)
echo "TSOV_LLM_API_KEY=sk-your-key" > .env   # …or: cp .env.example .env, then edit it
# …or skip this and fill the key in the WebUI after startup: ⚙ Settings → Chat / LLM

# start the web workspace
tsov/.venv/Scripts/tsov.exe web --host 127.0.0.1 --port 8790   # Windows
# tsov/.venv/bin/tsov web --host 127.0.0.1 --port 8790          # macOS / Linux
```

Open **http://127.0.0.1:8790**, then:

1. ☰ File → New project.
2. Import a humming recording (or any audio / MIDI).
3. Right-click the audio track → **Transcribe to score…** → in the quick-lane panel click **Run full chain**.
4. **Adopt** the steps — MIDI tracks land in the project.
5. Open the chat panel and start talking about your song.

### Engines to provide (not bundled)

Large third-party binaries are **not** shipped in this repo (size/licensing). For the full experience, place them under `vendor/`:

| Engine | Purpose | Expected path | Get it from |
|---|---|---|---|
| FluidSynth 2.x DLL | MIDI rendering / playback | `vendor/fluidsynth/bin/libfluidsynth-3.dll` | [FluidSynth releases](https://github.com/FluidSynth/fluidsynth/releases) |
| `FluidR3_GM.sf2` soundfont | GM instruments | `vendor/soundfonts/FluidR3_GM.sf2` | [FluidR3_GM](https://member.keymusician.com/Member/FluidR3_GM/index.html) |
| RMVPE (`rmvpe.pt`) | Humming transcription | `vendor/RMVPE/rmvpe.pt` | [RVC Project](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI) |
| [GAME](https://github.com/openvpi/GAME) | Produced-vocal transcription | `vendor/GAME/` | openvpi/GAME |
| `htdemucs` / `htdemucs_ft` weights ([demucs](https://github.com/facebookresearch/demucs)) | Song decomposition — stem separation | HuggingFace cache (`adefossez/HTDemucs`, `HTDemucs-ft`) | [demucs](https://github.com/facebookresearch/demucs) |
| `vocals_mel_band_roformer` ([python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator)) | High-quality vocal separation | `vendor/audio-separator-models/` | [python-audio-separator releases](https://github.com/nomadkaraoke/python-audio-separator/releases) |
| [ADTOF-pytorch](https://github.com/xavriley/ADTOF-pytorch) | Drum transcription | `vendor/ADTOF-pytorch/` | xavriley/ADTOF-pytorch |
| [YourMT3](https://github.com/mimbres/YourMT3) checkpoint (`mt3-infer`) | Bass / everything-else transcription | `vendor/mt3-checkpoints/` | mimbres/YourMT3 |
| Dexed (VST3 synth) · TAL-Chorus-LX (chorus) | VST3 instrument & effect support (the demo-tested pair) | `vendor/vst3/` | [Dexed](https://github.com/asb2m10/dexed) · [TAL](https://tal-software.com/products/tal-chorus-lx) |

**Shortcut:** `python scripts/fetch_engines.py` downloads and places everything above and runs quick functional checks (GAME's venv wiring and the pinned MT3 install included). The separation / drums / multi-instrument steps additionally use the `demucs`, `audio-separator` and `mt3-infer` Python packages — tested install commands are in [docs/setup-engines.md](docs/setup-engines.md) §2f–§2i, along with the manual walkthrough.

Without these, the web UI, score editing, mixing and MIDI import/export still work — audio rendering, transcription and song decomposition won't.

### One-click Windows bundle (optional)

For a fully self-contained share (embeds the Python runtime, all dependencies, the engines above and ffmpeg — nothing to install on the target machine), build the netdisk-style bundle:

```bash
python scripts/make_bundle.py          # stage + self-check + zip to your Desktop
```

The result extracts to any folder; double-click `启动tsov.bat` and the workspace opens in the browser. First run: fill your LLM key via **⚙ Settings → Chat / LLM** (or skip — everything but the AI chat works without a key).

**Prebuilt v0.1.5 (win64, 3.7 GB)** — use it without building: **[Quark Drive mirror](https://pan.quark.cn/s/5492bdc95fb8?pwd=WYgU)** (China; Quark account required — the package exceeds GitHub's release-asset limit, so it's distributed via the mirror).

### Configure the LLM

A commented template lives at **[`.env.example`](.env.example)** — `cp .env.example .env`, fill in your key, done. Defaults: `https://api.deepseek.com` · model `deepseek-v4-flash`. Override any of it with environment variables (or `.env`):

- `TSOV_LLM_API_KEY` — your key (also accepts `DEEPSEEK_API_KEY`)
- `TSOV_LLM_ENDPOINT` — e.g. `https://api.deepseek.com/v1/chat/completions`
- `TSOV_LLM_MODEL` — model name

…or fill it right in the WebUI — **⚙ Settings → Chat / LLM**: key, endpoint and model, stored locally in `tsov-settings.json` (environment variables / `.env` still take priority, the panel shows which layer is active). There's a built-in **Test connection** button.

## Architecture

```
hum / audio / MIDI ──► tsov core (dsp · analysis · midi · render · host)
                          │   one shared command layer (EditBatch transactions)
                          ▼
                tsov web workspace  ⇄  agent loop (LLM tool-calling)
                  (FastAPI + vanilla-JS frontend)
```

- **`tsov/`** — the package: `core/` (units, key, snap), `dsp/` (transcription backends: rmvpe / game), `chain/` (humming quick-lane), `midi/`, `render/`, `host/` (engine: mixing · buses · effects · transport · export), `analysis/`, `arrange/`, `tune/`, `agent/` (tool loop + skills), `webapp/` + `web/` (FastAPI + zero-build vanilla ES-module frontend), `eval/`, `pipeline.py`, `cli.py`.
- **`presets/`** — effect-chain & arrangement presets (14 + 6), each with provenance notes.
- **`tests/`** — unit / smoke / compare suites (600+ tests).
- **`docs/`** — [decisions/](docs/decisions) (**ADR design records** — start here for the deep dive) · the user guide (`tsov功能表.md`, 中文).
- **`.github/`** — issue templates · **`scripts/`**, **`vendor/`** (not shipped).

For the deeper story — why a command layer, why AGPL, how the agent loop works — read the ADRs. The short version: this project was built by a human and an agent working as peers.

## Status: v0.1 (prototype)

Trailer (2026-12-19) — *Creation Carnival* has a 148-second Chinese animatic at 1080p60 with guide vocals and simulated interface sequences. All 8,880 frames decoded successfully.

Music evaluation (2026-12-14) — Three arrangements rendered and reviewed. The second variation of the shared theme was left unfinished.

Song production (2026-12-14) — Aligned seven accompaniment tracks with the first chorus of 《破晓共鸣》 and checked the Japanese vocal draft against all 81 original chorus notes.
Mapped the Japanese vocal draft to 177 melody positions, verified 175 sung notes in SynthV and auditioned the dry vocal export.

2026-12-15 — Imported the hand-tuned vocal for 《破晓共鸣》 at 0 s, muted the MIDI guide and verified the chorus mix with live-host drums.
Auditioned a second eight-bar intro with a bass pickup, open strumming on both guitars, high piano arpeggios and a full-bar drum fill.
The third draft sustains the bass pickup and changes the guitar strumming every two bars in response to drum fills.
Tested a two-beat triplet ending in bar 12 and compared sustained and sliding bass pickups.
Added a sliding bass pickup and paired both guitars with kick and crash accents on the closing triplet.
Archived the v5 intro session and prepared the arrangement handoff for AGY.
Completed the bars 13–28 verse/pre-chorus arrangement for 《破晓共鸣》—including bars 24–27 syncopated push variations and a smoothed bar 12→13 vocal transition—converted T6 guitar strums to direct re-triggered chord rolls (plus T10 overlap cleanup and live drum verification), and bounced the finalized half-song v1 master (`65.273s`, 24-bit, `Dawn-v1-full.wav`).
Completed the full-song v2 arrangement of 《破晓共鸣》 across bars 1–119 (168 BPM, 11 tracks) — refining the intro drum ramp (bars 1–4), `#C minor` Ride-driven interlude (bars 45–53), half-time-to-push verse 2 / pre-chorus 2 with 1/16 syncopation alignment enforced in `AGENTS.md` (bars 54–72), smooth bar 72→73 `E major` modulation + repeated chorus 2 tag (bars 73–89), staggered Bridge entries for clean guitar/drums/bass/distorted guitars (bars 90–103), and direct chorus 3 finale ending (bars 104–119) — and bounced both 24-bit/44.1kHz full masters (`173.000s`, `Dawn-v2-full-guide.wav` & `Dawn-v2-full.wav`).

2026-12-15 — 《破晓共鸣》已整理歌曲级共创记录与日语全曲试唱稿，逐音对照覆盖 501 个旋律音位。后半人声尚未合成。

2026-12-16 — 《破晓共鸣》原工程采用 Teto V3 全曲人声，保留旧版归档，第三副歌改由清音吉他主导。见 ADR-0045。

2026-12-16 — 《破晓共鸣》V10 完成前奏三击、预副歌一上行与副歌二渐隐的分段对听。见 ADR-0046。

2026-12-16 — 《破晓共鸣》V11 在手绘 G2 上试用 G 大三和弦，延长乐队渐隐至桥段。见 ADR-0047。

2026-12-16 — 《破晓共鸣》进入混音阶段，实时宿主导出 Mix 01。见 ADR-0048。

2026-12-16 — 《破晓共鸣》Mix 02 完成分轨均衡、轻压缩与 PianoPhysics 分段补偿，导出全曲及等响度选段。见 ADR-0049。

2026-12-16 — 《破晓共鸣》Mix 02B 在原工程单独提高三段副歌钢琴，见 ADR-0049 补记。

2026-12-16 — 《破晓共鸣》Mix 02C 已从实时宿主导出全曲，前两段副歌钢琴较 02B 各回落 1 dB。

2026-12-16 — 《破晓共鸣》Mix 03 已导出全曲与三段对照，间奏钢琴呼应前奏，新增共享短混响并调整鼓组与人声。

2026-12-16 — 《破晓共鸣》Mix 03 暂定为发布候选 RC1，已归档工程与核听版 WAV。

2026-12-16 — 秀场脸配乐《造物狂欢曲》（暂名）已建工程，进入主旋律创作。

2026-12-16 — 《造物狂欢曲》20:54 即兴已续扒到第 100 小节，作为候选素材。

2026-12-16 — 《造物狂欢曲》已整理第 77–93 小节琶音，保留原节奏。

2026-12-16 — 《造物狂欢曲》第 3–18 小节完成首版真人哼唱、钢琴和独奏小提琴编配，前两小节预留高潮闪回。

2026-12-16 — 《造物狂欢曲》开篇更新为低音提琴托底、小提琴渐入接唱，编曲钢琴暂用 Kontakt。

2026-12-16 — 《造物狂欢曲》第 19–26 小节加入主题 B、碎拍鼓组和 Vital 贝斯。

2026-12-17 — 《造物狂欢曲》第 19–26 小节改为主题 A 二倍速器乐答句，已核听。

2026-12-17 — 《造物狂欢曲》答句增补三组弦乐、二分重拍和结尾上滑贝斯。

Unit tests are grouped by feature. Run a single group with `python -m pytest tests/unit/host` or run the full suite with `python -m pytest`. See [ADR-0032](docs/decisions/0032-仓库归档与测试分域.md).

The workbench loads native ES modules from `tsov/web/static/js/main.js`. Editor tools, agent panels and shared interactions live under `editor/`, `agent/` and `ui/` respectively.

- **Repository cleanup (2026-12-13).** New verification and development artifacts go under ignored `work/` subdirectories; existing project paths and formal pipeline outputs remain stable. Eight local verification packages were moved to `work/verify/`, while tracked P86 evidence stays at its historical paths.
- **Archive review (2026-12-14).** Two more report folders moved to `work/verify/`. Ten empty test and temporary directories were set aside under `work/tmp/`. Project and runtime paths stayed in place.

tsov is young, and honest about it. The full pipeline already runs end to end (hum → transcribed MIDI → agent arrangement → mix → mastered export — see the demo), but:

- **UI language: Chinese / English (switchable).** Pick 中文 or English under ⚙ Settings → 语言 / Language (or open the app with `?lang=en`). The [glossary](docs/glossary.md) maps every UI term to English (and to its DAW equivalent).
- **Windows-first.** macOS/Linux are untested.
- **Prototype quality.** Expect rough edges; breaking changes are possible before v1.0.
- **The agent needs an LLM key.** Everything else runs offline.
- **v0.2 in progress.** Batch E landed: finished-song decomposition — segment 1 (grid detection → 4-stem separation → vocal transcription → quantize/scale-snap → one-click multi-track placement) and **segment 2** (drums via ADTOF, bass/others via MT3/YourMT3 — full 4-stem transcription, 13-step chain, per-step addressing) — alongside the humming quick-lane, all driven from the same chain panel.
- **Realtime host (v0.2, S2.10).** The JUCE sidecar plays VST3 and GM SoundFont tracks through one transport, with sample-accurate looping, output-latency-compensated playhead, editor-state reload, and sidecar recording/monitoring. The legacy wav/sounddevice playback path is retired: `/play` goes live-only and returns a clear 409 when a project cannot run live; snapshots stay versioned, while offline WAV rendering is reserved for export, Freeze and diagnostics. If the exclusive device cannot be opened, the transport falls back to Windows Audio shared mode with an explicit UI notice.
- **Fast stop/play cycle (v0.2, P86).** Stop releases the WASAPI/ASIO device but keeps the sidecar and its plugins resident, so the next Play only re-opens the device (≈0.1 s instead of rebuilding the whole graph, which took 2.5–9 s on audio-stem projects). Audio-track preview assets are content-addressed and reused across plays (`.tsov-live/`, stale generations pruned), the device is opened directly without JUCE's 1.5 s type-switch sleep, and edits no longer trigger a background wav re-render while live playback is running. The resident sidecar is reclaimed after 10 idle minutes (`TSOV_LIVE_IDLE_SHUTDOWN`).
- **Part model (v0.2, S3.1–S3.3).** Tracks now carry an additive `parts[]` schema (Part-local notes, `start`/`length`); legacy flat scores auto-migrate on `Project.open` to one default Part with a byte-identical `score.json.bak`, and `Track.notes` remains the absolute-time read view for older callers. The command layer exposes `add_part` / `move_part` / `copy_part` / `resize_part` (loop-extend/crop) / `delete_part` / `move_part_to_track`, with part-aware `set_notes` and undo/redo; the lanes and single-track views expose draggable Part top-strips (move, edge crop/loop, Alt-copy, cross-track, Delete). Audio tracks support multiple clips (`add_audio_clip` / `set_audio_clips` / `split_audio_clip` / `move_audio_clip_to_track`) and drop-to-append onto an existing audio lane; chain output is placed at the source clip's start.
- **Source library & templates (v0.2, S4.1–S4.2).** A global `sources.json` scans VST3/SFZ/SF2 with stable ids and relink; the source panel supports search/favorite/mount/drag (drop on a track = replace, drop on blank = new track); per-track SF2 soundfonts and layout-only track templates are supported, and chain runs can mount a source via `apply.mount`. Both **directory bundles and single-file `.vst3`** plugins are indexed — single-file plugins (the usual Windows form, e.g. Kontakt 8 / Vital) get a `vst3:file-…` id derived from file name + size, so moving them between folders keeps their identity and projects stay linked. The browser now lists the **whole** library grouped by **library → instrument family → articulation** (collapsed by default; VPO's 454 articulation files nest under 51 families), and search still shows a flat result list.
- **Deterministic export (v0.2, S5).** Two offline exports of the same project are sample-identical (regression enforced; the SF2 synth pool is opt-in via `TSOV_SF2_POOL=1` because pooled synths are not bit-deterministic). Explicit per-track freeze/unfreeze is implemented (P83): the sidecar plays the baked audio asset while the instrument is stopped, the source side is locked while mix controls stay live, and export reads the frozen asset with explicit stale/missing failures.
- **MCP interface (experimental).** `tsov mcp` runs a stdio MCP server: external agents (Claude Code, Hermes, Codex, …) can list, read, edit, render and export projects through the same action layer the built-in agent uses — edits stay reviewable and reversible.
- **Realtime host full cutover (v0.2, ADR-0029).** Project playback runs exclusively through the JUCE `tsov-host` sidecar with zero browser `<audio>` / `AudioContext` playback, retiring legacy Python `sounddevice` streamers and Web `/render` + `/wav` preview routes while keeping offline rendering solely for export, Freeze, MCP/Agent render evaluation, and headless tests. `Space` pauses at the current playhead and resumes cleanly (with soft MIDI `Note-Off` + `CC64=0` + `CC123` release to prevent hanging notes), while `tsov-host` now runs all 11 built-in `juce_dsp` effects, buses/post-fader sends, volume/pan automation, folder VCA, MIDI perf (`cc1`/`cc11`/`cc64`/`bend`), sidecar metronome, and stereo peak metering.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Issues and small PRs are welcome; for big changes, open an issue first. Solo project — best-effort support, no SLA.

## License

[AGPL-3.0](LICENSE). Use it, modify it, share it — but if you run a modified version as a network service, you must share your source. This keeps tsov from being swallowed by a closed-source clone.

---

<sub>Built on the shoulders of: [FluidSynth](https://www.fluidsynth.org/) · [pedalboard](https://github.com/spotify/pedalboard) · [librosa](https://librosa.org/) · [pretty_midi](https://github.com/craffel/pretty-midi) · [FastAPI](https://fastapi.tiangolo.com/) · [MCP](https://modelcontextprotocol.io) · [RMVPE](https://github.com/Dream-High/RMVPE) · [GAME](https://github.com/openvpi/GAME) · [demucs](https://github.com/facebookresearch/demucs) · [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator) · [ADTOF](https://github.com/xavriley/ADTOF-pytorch) · [YourMT3](https://github.com/mimbres/YourMT3) — and an agent that never sleeps.</sub>

> **2026-10-21 收档**：夜航（Night Passage）停写，词曲与工程证据归档到桌面 `tsov-全时期留档-2026-09-20/05-夜航收档-2026-10-21/`（仓库内不留归档点），说明见 `docs/tasks/收档-2026-10-21-夜航.md`。tsov 工具链保留（本日闭合实时宿主 P86b–P86k 七个根因）。工程列表已清理：18GB→3.9GB，只留 5 个对照工程（output 内缓存/日志/测试录音一并清）。

2026-12-16 — 《破晓共鸣》全曲人声 V3 编配试听副本已导出，原工程保留。

2026-12-16 — 《破晓共鸣》原工程采用 V3 末副歌，更新开头和两处主歌鼓点，已导出 V4 试听。

2026-12-16 — 《破晓共鸣》V5 开场及第二副歌尾句已同步原工程。

2026-12-16 — 《破晓共鸣》完成前两段副歌钢琴回调，见 ADR-0049。

2026-12-17 — 《造物狂欢曲》答句改为 1.5 倍速度，中低弦与摇滚鼓版已核听。

2026-12-17 — 《造物狂欢曲》三声桶鼓接独奏版已核听。

2026-12-17 — 《造物狂欢曲》已接即兴 23–28，核听桶鼓引拍与失真吉他入口。

2026-12-17 — 《造物狂欢曲》延长贝斯上滑与第 31 小节对位版已核听。

2026-12-17 — 《造物狂欢曲》第 31 小节双哼唱替换版已核听。

2026-12-17 — 《造物狂欢曲》伴奏已跟随新版独奏至第 34 小节。

2026-12-17 — 《造物狂欢曲》长弓、铜管、管弦打击乐与混声合唱版已核听。

2026-12-17 — 《造物狂欢曲》19 轨实时导出与独奏尾句跟奏已核听。

2026-12-17 — 《造物狂欢曲》35–38 小节二倍速高潮版已核听。

2026-12-17 — 《造物狂欢曲》首次高潮已调至 1.5 倍并核听。

2026-12-17 — 实时宿主冷启动与切屏音频优化（批1）落地：修复中文轨名 UTF-8 解码崩溃、音频输出默认系统共享模式并打通共享/独占切换与切屏释放、闲置回收延长至 30 分钟，上线 C++ 并行预加载与静音重轨 `dormant` 延迟唤醒；批2（渐进式热身与上次混音快照）任务书已立项。

2026-12-17 — 冷启动优化（批2）落地：上线 B1 渐进式后台热身队列与顶栏进度胶囊，以及 B2 `.preview-cache/last-preview.wav` 上次全曲预览快照（支持指纹过期检测、秒播预览与切回实时引擎）。

2026-12-17 — 《造物狂欢曲》第一轮高潮接至第 45 小节，已核听。

2026-12-17 — 《造物狂欢曲》钢琴补空版已与 840 对听。

2026-12-17 — 《造物狂欢曲》钢琴柱式与第 43–44 小节连句版已核听。

2026-12-17 — 《造物狂欢曲》钢琴下行、哼唱回归与电子四击已核听。

2026-12-17 — 《造物狂欢曲》琴尾直连与紧四击已核听。

2026-12-17 — 《造物狂欢曲》电子鼓与钢琴入口过渡版已核听。

2026-12-17 — 《造物狂欢曲》柔反拍与第30小节电子鼓版已核听。

2026-12-17 — 《造物狂欢曲》856 版已分段核听，管弦随钢琴下行逐层退出，第 56 小节后半接电子四击。

2026-12-17 — 《造物狂欢曲》即兴素材已完成四组电子段短样对听，工程保持 856。

2026-12-17 — 《造物狂欢曲》858 已核听王座弦乐、电子四击与 D → B → C 主奏、A 循环琶音。

2026-12-17 — 《造物狂欢曲》868 双八度弦乐完整复述主旋律，四击移至第 64 小节第 3 拍。

2026-12-17 — 《造物狂欢曲》868 电子段鼓组 A/B 短样已核听，未改工程。

2026-12-17 — 本地编曲素材已归档，860 个采样包 WAV、100 对钢琴 MIDI 与试听，见 samples/README.md。

2026-12-17 — 《造物狂欢曲》Vital 四音色与实采鼓组首版试听完成，工程保留 868。

2026-12-17 — 《造物狂欢曲》870 已写入低弓、钢琴加花、四轨 Vital 和实采鼓组，电子主题完整复述已核听。

2026-12-17 — 《造物狂欢曲》876 王座缩回 8 小节，56 第 3 拍电子切入，电子主题保留 16 小节。

2026-12-17 — 《造物狂欢曲》即兴 77–92 两倍速连奏试听已完成，未改工程。

2026-12-17 — 《造物狂欢曲》886 连奏琶音、碎拍与电子主题交接已分段核听。

2026-12-18 — 《造物狂欢曲》888 全曲声像初分、吉他切分应答，已导出立体声全曲。

2026-12-18 — 《造物狂欢曲》889 完成两层混响初混，已分段核听并导出全曲与等电平对比。

2026-12-18 — 《造物狂欢曲》891 第 56 小节三连击和第 65 小节主题琶音已写入、核听并导出。

2026-12-18 — 《造物狂欢曲》924 管钟与圆号警报段已核听，第 73 小节接电子主题。

2026-12-18 — 《造物狂欢曲》927 六小节警报与中段鼓花已写入，两端连续性已核听。

2026-12-18 — 《造物狂欢曲》929 版新增 57–72 电子段，73 接高速琶音，81 接六小节警报。

2026-12-18 — 《造物狂欢曲》933 版 56 小节 C 版三击首击留低频、后两击突出军鼓。57–72 三轮 1.5 倍速动机，Vital 与 Spitfire Celli Long、ProjectSAM Bold Legato Brass 叠奏。73 起疾奏及警报沿用 929。

2026-12-18 — 《造物狂欢曲》934 版试淡入。56 小节延长升 C，撤下三击。57–72 以合成圣咏、远处警戒音和 170 BPM 滚动低音渐入，73 接原琶音。

2026-12-18 — 《造物狂欢曲》935 版从 49 小节交叉淡入，保留四踩律动，73–96 琶音作背景，新增 16 小节，警报移至 97–102。

2026-12-18 — 《造物狂欢曲》937 版沿用 C 版，73–96 每轮三处提前十六分换和声改回正拍，65 起加花递增，89–96 加滑音与切片问答。

2026-12-18 — 《造物狂欢曲》938 版删原 65–72，原 73 起琶音提前到 65，89–100 为十二小节 Colour Bass，末段退鼓衔接 101–103 三小节警报。

2026-12-18 — 《造物狂欢曲》939 版将 43、44 小节合奏及 90、94 小节底鼓与贝斯移回正拍，保留拍间加花。新增合成鼓瞬态与液态 FM 两条音频轨。

2026-12-18 — 《造物狂欢曲》940 版在 89–100 小节叠加撕裂 FM，第 100 小节军鼓滚奏接下行通鼓，101 小节警报起点不变。

2026-12-18 — 《造物狂欢曲》941–942 版完成全曲电平、声场调整，叠加基频与节奏泛音两轨 Sub，高潮撕裂 FM 基准降低 8.6 dB，保留原有 MIDI 和警报过渡。

2026-12-18 — 《造物狂欢曲》943–944 版加厚第 29 小节滑音，43–44 保留正拍重音、恢复三连细分，57–64 加入双速背景主题，89 起换液滴弹拨主奏。

2026-12-18 — 《造物狂欢曲》945 版让 43–44 呼应 41–42，Spitfire Celli 和 ProjectSAM Bold Legato Brass 接替部分 VPO 长音，57–72 双速主题两轮渐退，73 起突出琶音，81–88 留空与回收低频。

2026-12-18 — 《造物狂欢曲》基于 945 版离线试听前段电子重音和 Vital 琶音固定电平 0.88，工程未改。

2026-12-18 — 《造物狂欢曲》947 版新增电子重音鼓与近场亮度两条音频轨，Vital 流动琶音推子固定 0.88，仅保留声像自动化。

2026-12-18 — 《造物狂欢曲》948 版收疏 65–88 小节光谱三轨，89–100 静音玻璃主奏，降低失真和弦及双 FM，改用 Arcane 碎切与短和弦、玻璃应答两轨主导。

2026-12-18 — 《造物狂欢曲》950 版调低即兴琶音与右侧回声、抬高双速主题。101 和 104 小节采样过鼓，102–103、105–106 各三声 Braamamma 汽笛叠电子高音、长号与管钟，旧滑音和哼唱静音。

2026-12-18 — 《造物狂欢曲》951 版将第 101 小节鼓花缩为两拍，第三拍起大提琴、弦乐、铜管和电子长音。102 小节起移调汽笛每三拍一次，共七次，取消中段鼓花。

2026-12-18 — 《造物狂欢曲》953 版在 101 小节后半重写重音鼓花，叠加高一及两八度弦乐与管钟，Braamamma 全长压缩到约 1.45 秒，汽笛推子 0.83。

2026-12-18 — 《造物狂欢曲》954 版新增三轨混声合唱，汽笛升一八度并下调约 6.3 dB，收弱第 100 小节滚奏，第 101 小节后半鼓花重写，落在 102 小节第一声管钟。

2026-12-19 — 导出链路稳定性与母带对齐修复（P133–P137）：修复冷启动 `live/bounce` 漏等渐进热身、乐器轨 `.state` 签名键错位与关窗自写自载、`BuiltinEffect` `brickwall` 替换为零自动增益 4× 过采样真峰限幅、`offline_bounce` 默认超时提至 `600s`；实锤并将 `creation-carnival` `track[55]` 触发 Spitfire Keyswitch 的低音 `MIDI 30/31/33/35` 升八度，端到端冷启 R1 / 热态 R2 双轮验证均 `I=-15.3 LUFS / LRA=11.4 LU / SPK=-2.11 dBFS / TPK=-2.0 dBTP` 且零掉轨。
