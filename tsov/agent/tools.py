"""tsov 领域工具集（ADR-0012）：agentloop 的工具链 = 现有 CLI 能力的函数化。

工具清单：load_score / edit_score / set_tempo / render_wav / transcribe / understand / list_dir / use_skill，
外加作曲/工程工具链（tools_compose.py）：voice_to_score / detect_key / create_track / write_notes / duplicate_bars /
set_track_mix / apply_effect / apply_pattern / analyze_levels / export_audio。
每个工具：JSON schema 参数 + 返回文本观测；错误直接抛，由 loop 捕获成观测回喂。
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

from ..core.names import midi_to_note_name
from .registry import ToolRegistry, ToolSpec
from .skills import SkillLibrary, tool_use_skill

_SUMMARY_NOTE_CAP = 80  # load_score 每个轨最多列出的音符数（防超长观测）


# ---------------------------------------------------------------------------
# 工具实现
# ---------------------------------------------------------------------------


def _automation_counts(automation: dict | None) -> dict[str, int]:
    """automation {param: points} → {param: point_count}（忽略空/坏曲线）。"""
    counts: dict[str, int] = {}
    for param, points in (automation or {}).items():
        try:
            count = len(points)
        except TypeError:
            continue
        if count:
            counts[str(param)] = count
    return counts


def _effect_types(effects) -> str:
    return ",".join(str(getattr(effect, "type", "") or "?") for effect in (effects or []))


def _parts_summary(parts) -> str:
    return json.dumps(
        [
            {
                "id": str(part.id),
                "start": float(part.start),
                "length": float(part.length),
                "notes": len(part.notes),
            }
            for part in parts
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _has_automation(automation: dict | None) -> bool:
    return bool(_automation_counts(automation))


def _score_from_path(score_path: str):
    from ..core.score import Score

    with open(score_path, encoding="utf-8") as f:
        return Score.from_dict(json.load(f))


def tool_load_score(args: dict) -> str:
    """读 Score JSON → 紧凑摘要（标题/调性/各轨音符表）。键名兼容 score_path / path（2026-09-21 修正）。"""
    path = args.get("score_path") or args.get("path")
    if not path:
        raise ValueError("load_score 需要 score_path（兼容别名 path）：score json 路径")
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    try:
        score = _score_from_path(path)
    except KeyError as e:
        raise ValueError(
            f"不是合法的 Score JSON：缺字段 {e}。Score 需含 title/tempo/key_candidates/tracks/meta；"
            f"如果这是预设/技能/配置文件，请用 read_text 读取原文."
        ) from None
    except json.JSONDecodeError as e:
        raise ValueError(f"不是 JSON 文件（{e}）；文本文件请用 read_text 读取") from None
    lines = [f"score: {score.title or '(无标题)'} tempo={score.tempo} sig={score.time_signature} "
             f"keys={[k.key for k in score.key_candidates]} tracks={len(score.tracks)}"]
    if score.buses:
        bus_summaries = []
        for bus in score.buses:
            auto = _automation_counts(getattr(bus, "automation", None))
            auto_text = ",".join(f"{param}:{count}" for param, count in auto.items()) or "-"
            bus_summaries.append(
                f"{bus.name}(volume={float(bus.volume):g},pan={float(bus.pan):g},"
                f"mute={bool(getattr(bus, 'mute', False))},"
                f"effects={_effect_types(getattr(bus, 'effects', None)) or '-'},auto={auto_text})"
            )
        lines.append(f"buses: {'; '.join(bus_summaries)}")
    master = getattr(score, "master", None)
    if (
        master is not None
        and (
            abs(float(master.volume) - 1.0) > 1e-9
            or abs(float(master.pan)) > 1e-9
            or bool(getattr(master, "effects", None))
            or _has_automation(getattr(master, "automation", None))
        )
    ):
        auto = _automation_counts(getattr(master, "automation", None))
        auto_text = ",".join(f"{param}:{count}" for param, count in auto.items()) or "-"
        lines.append(
            f"master: volume={float(master.volume):g},pan={float(master.pan):g},"
            f"effects={_effect_types(getattr(master, 'effects', None)) or '-'},auto={auto_text}"
        )
    for ti, track in enumerate(score.tracks):
        lines.append(f"track[{ti}] name={track.name!r} program={track.instrument.program!r} "
                     f"volume={track.instrument.volume} notes={len(track.notes)}")
        parts = getattr(track, "parts", None)
        parts_need_summary = bool(parts) and (len(parts) > 1 or float(parts[0].start) != 0.0)
        auto = _automation_counts(getattr(track, "automation", None))
        if (
            str(getattr(track, "bus", "master") or "master") != "master"
            or bool(getattr(track, "sends", None))
            or bool(getattr(track, "folder", ""))
            or bool(auto)
            or parts_need_summary
        ):
            sends = json.dumps(
                {str(name): float(amount) for name, amount in (getattr(track, "sends", None) or {}).items()},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            meta = (
                f"  meta: bus={str(getattr(track, 'bus', 'master') or 'master')!r} "
                f"sends={sends} folder={str(getattr(track, 'folder', '') or '')!r} "
                f"auto={json.dumps(auto, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}"
            )
            if parts_need_summary:
                meta += f" parts={_parts_summary(parts)}"
            lines.append(meta)
        for i, n in enumerate(track.notes):
            if i >= _SUMMARY_NOTE_CAP:
                lines.append(f"  …共 {len(track.notes)} 音，其余省略")
                break
            lines.append(
                f"  [{i}] {midi_to_note_name(n.pitch_midi)}({int(n.pitch_midi)}) "
                f"start={n.start:.3f} end={n.end:.3f} dur={n.end - n.start:.3f} "
                f"vel={n.velocity:.2f} conf={n.confidence:.2f} dev={n.deviation_cents:.1f}"
            )
    return "\n".join(lines)


def tool_edit_score(args: dict) -> str:
    """对 Score 应用人工标注 + LLM 改谱（复用 tsov.analysis.edit，ADR-0009），落盘新 JSON。

    作用轨由 track 指定（索引或轨名；缺省 0）——多轨工程请显式指定（批A P12）。
    """
    score_path = args["score_path"]
    feedback = str(args.get("feedback", ""))
    annotations = args.get("annotations")  # 可选 [{index,action,value}]（确定性优先，不走 LLM）
    track_sel = args.get("track")
    out_path = args.get("output") or str(Path(score_path).parent / "agent-edited-score.json")

    from ..analysis.edit import edit_score as _edit_score

    score = _score_from_path(score_path)
    result = _edit_score(score, feedback=feedback, annotations=annotations, llm=True, track=track_sel)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result.new_score.to_dict(), f, ensure_ascii=False, indent=2)

    ti = result.track_index
    tname = result.new_score.tracks[ti].name if 0 <= ti < len(result.new_score.tracks) else "?"
    lines = [f"已写回：{out_path}", f"作用轨：track[{ti}] {tname!r}"]
    lines += [("  " + d) for d in result.diff_summary] or ["  (无改动)"]
    notes = result.new_score.tracks[ti].notes if 0 <= ti < len(result.new_score.tracks) else []
    lines.append(f"notes={len(notes)} keys={[k.key for k in result.new_score.key_candidates]}")
    if track_sel is None and len(result.new_score.tracks) > 1:
        lines.append("提示：多轨工程可用 track 参数指定作用轨（缺省 track 0）")
    if result.error:
        lines.append(f"error: {result.error}")
    return "\n".join(lines)


def tool_set_tempo(args: dict) -> str:
    """设置速度/拍号。remap=True（默认）时改 BPM 同步等比缩放全谱时间（Q47 变速重排：
    音符/书签/automation 一起动＝DAW 习惯）；remap=False 仅改谱面属性。
    写回新 score JSON（同 edit_score 约定，Web 端采纳 = 一个 commit）。"""
    score_path = args["score_path"]
    out_path = args.get("output") or str(Path(score_path).parent / "agent-edited-score.json")
    score = _score_from_path(score_path)
    tempo = args.get("tempo")
    sig = args.get("time_signature")
    remap = bool(args.get("remap", True))
    if tempo is None and sig is None:
        raise ValueError("set_tempo 至少需要 tempo 或 time_signature 之一")

    from ..core.score import parse_time_signature
    from ..host.command import EditBatch

    batch = EditBatch(label="set_tempo")
    changes: list[str] = []
    remapped = False
    if tempo is not None:
        try:
            t = float(tempo)
        except (TypeError, ValueError):
            raise ValueError(f"tempo 非法：{tempo!r}") from None
        old = float(score.tempo or 120.0)
        changes.append(f"tempo={round(t, 3)}")
        if remap and abs(t - old) > 1e-9:
            # 单命令原子（set_tempo_remap）：BPM 与音符缩放同生共死，不出现「缩放了但 tempo 没改」
            val = {"tempo": t}
            if sig is not None:
                val["time_signature"] = str(sig)
                changes.append(f"time_signature={str(sig).strip()}")
                sig = None
            batch.add("set_tempo_remap", value=val)
            changes.append(f"跟速重排（×{old / t:.6f}）")
            remapped = True
        else:
            batch.add("set_tempo", value={"tempo": t})
    if sig is not None:
        batch.add("set_tempo", value={"time_signature": str(sig)})
        changes.append(f"time_signature={str(sig).strip()}")

    new_score, result = batch.apply(score)
    if not result.ok:
        raise ValueError("；".join(result.errors))

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(new_score.to_dict(), f, ensure_ascii=False, indent=2)

    ts_num, ts_den = parse_time_signature(new_score.time_signature)
    bar_sec = (60.0 / float(new_score.tempo or 120.0)) * (4.0 * ts_num / ts_den)
    ends = [n.end for tr in new_score.tracks for n in tr.notes]
    t_end = max(ends) if ends else 0.0
    bars = math.ceil(t_end / bar_sec) if bar_sec > 0 else 0
    note_count = sum(len(tr.notes) for tr in new_score.tracks)
    remap_note = f"；已重排 {note_count} 音（含书签/automation）" if remapped else ""
    return (f"已写回：{out_path}（{', '.join(changes)}{remap_note}；"
            f"每小节≈{bar_sec:.3f}s，现有内容≈{bars} 小节，末尾 {t_end:.2f}s）")


def tool_render_wav(args: dict) -> str:
    """宿主离线渲染：Score JSON → 立体声 WAV（ADR-0013 HostEngine）。

    P62a（10-14）：渲染后静音体检——「有音符但无输出」的 VST3 轨以警告附在返回值里（推给用户处理）。
    2026-12-01：回显最终混音峰值 dB，超 -1.0 dB 时警告；附带音域越界诊断（P98）；默认立体声输出（P102）。
    """
    import math
    import numpy as np

    from ..host import HostEngine
    from ..host.cache import project_stem_store
    from ..host.diagnostics import (
        format_warnings_text,
        scan_range_warnings,
        scan_silent_instruments,
    )

    score_path = args["score_path"]
    out_wav = args.get("out_wav") or "output/agent-render.wav"
    engine = HostEngine()
    stats: dict = {}
    session = engine.load_score(score_path)
    try:
        audio = engine.render(
            session,
            out_wav=out_wav,
            stereo=True,
            cache=project_stem_store(score_path),
            stats=stats,
        )
        warns = scan_silent_instruments(session.score, stats.get("stem_peaks") or {})
        range_warns = scan_range_warnings(session.score)
    finally:
        session.close()
    arr = np.asarray(audio, dtype=np.float32) if audio is not None else np.zeros(0, dtype=np.float32)
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
    peak_db = (20.0 * math.log10(peak)) if peak > 1e-9 else -180.0
    ch_label = "立体声" if (arr.ndim == 2 and arr.shape[1] == 2) else "单声道"
    msg = f"已渲染：{out_wav}（{engine.samplerate}Hz/{ch_label}，宿主 HostEngine/RF2 音源；峰值={peak:.3f} / {peak_db:.1f} dB）"
    if peak_db > -1.0:
        msg += f"\n⚠ 混音峰值 {peak_db:.1f} dB 超过 -1.0 dB（有削波风险：建议挂载/检查 master-limiter 或下调轨音量）"
    all_warns = warns + range_warns
    if all_warns:
        msg += "\n" + format_warnings_text(all_warns)
    return msg


def tool_transcribe(args: dict) -> str:
    """音频 → Voice（GAME 管成品歌 / RMVPE 管哼唱），落盘 Voice JSON。"""
    from ..dsp import transcribe

    audio = args["audio"]
    backend = str(args.get("backend", "game"))
    out_path = args.get("output") or "output/agent-voice.json"
    voice = transcribe(audio, backend=backend)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(voice.to_dict(), f, ensure_ascii=False, indent=2)
    return (
        f"backend={voice.backend} notes={len(voice.notes)} bpm={voice.bpm:.1f} "
        f"segments={len(voice.segments)} duration={voice.notes[-1].end - voice.notes[0].start:.2f}s "
        f"voice 已写：{out_path}"
    )


def tool_understand(args: dict) -> str:
    """MOSS 参考曲理解（服务 127.0.0.1:8300，M5）。"""
    from ..analysis.moss import understand

    u = understand(args["audio"], url=str(args.get("url", "http://127.0.0.1:8300")))
    if u.get("error"):
        raise RuntimeError(u["error"])
    return f"描述：{u.get('description','')} 标签：{'、'.join(u.get('tags',[]))} 歌词：{(u.get('lyrics') or '')[:100]}"


def tool_list_dir(args: dict) -> str:
    """列出目录（默认 output/）下的 mid/json/wav 产物（供 agent 找素材）。"""
    path = args.get("path", "output")
    root = Path(path)
    if not root.is_dir():
        raise FileNotFoundError(path)
    lines = []
    for p in sorted(root.rglob("*"))[:200]:
        if p.is_file() and p.suffix.lower() in (".mid", ".midi", ".json", ".wav", ".mp3", ".m4a"):
            rel = p.relative_to(root)
            lines.append(f"{rel}  [{p.stat().st_size} bytes]")
    if not lines:
        return f"{path} 下没有 mid/json/wav 产物"
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 注册
# ---------------------------------------------------------------------------


def build_default_registry(skills: SkillLibrary | None = None) -> ToolRegistry:
    """agent 默认工具链（tsov CLI 能力的函数化）+ skill 机制（use_skill）。"""
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="load_score",
            description="读取 tsov 的 Score JSON（如 output/.../stage-04-score.json），返回标题/调性/音符表摘要",
            parameters={
                "type": "object",
                "properties": {
                    "score_path": {"type": "string", "description": "score json 路径（与 edit_score/render_wav 键名一致）"},
                    "path": {"type": "string", "description": "score json 路径（兼容别名，与 score_path 二选一）"},
                },
                "required": ["score_path"],
            },
            handler=tool_load_score,
        )
    )
    registry.register(
        ToolSpec(
            name="edit_score",
            description=("对 Score 应用人工标注和/或 LLM 改谱（自然语言反馈），写出新 score JSON 并返回 diff；"
                         "作用轨由 track 指定（缺省 track 0——多轨工程请显式指定）"),
            parameters={
                "type": "object",
                "properties": {
                    "score_path": {"type": "string"},
                    "feedback": {"type": "string", "description": "自然语言修改反馈（如 '改成 D 多利亚调式'）"},
                    "annotations": {"type": "array", "items": {"type": "object"},
                                    "description": "人工标注 [{index,action,value}]，确定性命中，可选"},
                    "track": {"description": "作用轨：轨索引或轨名（缺省 0；多轨工程请显式指定）"},
                    "output": {"type": "string", "description": "输出路径，缺省同目录 agent-edited-score.json"},
                },
                "required": ["score_path"],
            },
            handler=tool_edit_score,
        )
    )
    registry.register(
        ToolSpec(
            name="set_tempo",
            description=("设置工程时间参数：速度（BPM）与拍号（如 6/8）。改 BPM 默认「跟速重排」——"
                         "音符/书签/automation 等比缩放（音乐真的变快/变慢，Q47）；remap=false 仅改谱面属性。"
                         "写回 score JSON（同 edit_score 落盘约定）"),
            parameters={
                "type": "object",
                "properties": {
                    "score_path": {"type": "string"},
                    "tempo": {"type": "number", "description": "BPM（20-400）"},
                    "time_signature": {"type": "string", "description": "拍号，形如 6/8 / 3/4（可选）"},
                    "remap": {"type": "boolean",
                              "description": "改 BPM 时是否等比缩放全谱时间（默认 true＝跟速重排；false＝只改谱面属性，音符不动）"},
                    "output": {"type": "string", "description": "输出路径，缺省同目录 agent-edited-score.json"},
                },
                "required": ["score_path"],
            },
            handler=tool_set_tempo,
        )
    )
    registry.register(
        ToolSpec(
            name="render_wav",
            description="宿主离线渲染：Score JSON → 立体声 WAV（HostEngine，保留声像与立体声效果）",
            parameters={
                "type": "object",
                "properties": {
                    "score_path": {"type": "string"},
                    "out_wav": {"type": "string", "description": "输出 wav 路径，缺省 output/agent-render.wav"},
                },
                "required": ["score_path"],
            },
            handler=tool_render_wav,
        )
    )
    registry.register(
        ToolSpec(
            name="transcribe",
            description="音频 → Voice（game 管成品歌，rmvpe 管哼唱），落盘 Voice JSON",
            parameters={
                "type": "object",
                "properties": {
                    "audio": {"type": "string"},
                    "backend": {"type": "string", "enum": ["game", "rmvpe"], "default": "game"},
                    "output": {"type": "string"},
                },
                "required": ["audio"],
            },
            handler=tool_transcribe,
        )
    )
    registry.register(
        ToolSpec(
            name="understand",
            description="MOSS 参考曲理解（描述/标签/歌词，服务 127.0.0.1:8300）",
            parameters={
                "type": "object",
                "properties": {"audio": {"type": "string"}, "url": {"type": "string"}},
                "required": ["audio"],
            },
            handler=tool_understand,
        )
    )
    registry.register(
        ToolSpec(
            name="list_dir",
            description="列出目录下 mid/json/wav/mp3 产物（默认 output/），便于定位素材与产物",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string", "default": "output"}},
                "required": [],
            },
            handler=tool_list_dir,
        )
    )
    skills = skills or SkillLibrary()
    registry.register(
        ToolSpec(
            name="use_skill",
            description="加载技能全文（渐进披露：系统提示的「可用技能」目录里选一个，调用后按其中步骤执行）",
            parameters={
                "type": "object",
                "properties": {"name": {"type": "string", "description": "技能名（见系统提示技能目录）"}},
                "required": ["name"],
            },
            handler=tool_use_skill(skills),
        )
    )
    # M-V6 双任务工具链：作曲/工程工具（voice_to_score / create_track / write_notes / …）
    from .tools_compose import register_compose_tools

    register_compose_tools(registry)
    return registry
