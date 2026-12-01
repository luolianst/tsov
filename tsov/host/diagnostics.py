"""插件静音体检（P62a，2026-10-14）：渲染后检测「有音符但全零」的 VST3 轨。

- 判定三条件：`vst3:` 音源 ∧ 轨含 ≥1 音符 ∧ 渲染峰值 ≤ 噪声地板（默认 -120 dBFS）。
- 数据来源：`render_buses(stats=...)` 采集的 `stats["stem_peaks"]`——复用现成 stem 缓冲区，
  零额外渲染；mute / solo 门控 / 文件夹静音等「合法静音」轨根本不会被采集（天然排除）。
- 输出：结构化 warnings（`code=instrument_silent`），供 web 渲染响应 / MCP 工具文本 /
  后续 P62b 过桥通道共用。
- 指引文案（hint）：优先读 `presets/v3-maps/<slug>.json` 的 `meta.notes`（策展层，Q5 默认），
  缺省回退通用文案。
"""

from __future__ import annotations

import math
from pathlib import Path

from . import plugin_maps
from ..sources import infer_sfz_advisory_from_path

SILENCE_FLOOR_DBFS = -120.0

_DEFAULT_HINT = ("该插件当前无输出——若为催捐 / 授权 / 界面唤醒类插件，"
                 "请在插件界面里完成交互（如点击界面内按钮）后重新渲染。")


def _hint_from_map(m: dict | None) -> str | None:
    if not isinstance(m, dict):
        return None
    meta = m.get("meta")
    if isinstance(meta, dict) and isinstance(meta.get("notes"), str) and meta["notes"].strip():
        return meta["notes"].strip()
    notes = m.get("notes")
    if isinstance(notes, str) and notes.strip():
        return notes.strip()
    return None


def scan_silent_instruments(score, stem_peaks, *, floor_dbfs: float = SILENCE_FLOOR_DBFS) -> list[dict]:
    """扫描「有音符但全零」的 VST3 轨 → 结构化 warnings（按轨序）。

    `stem_peaks`：`{轨下标: 峰值}`（render_buses 的 stats["stem_peaks"]）。
    """
    floor = 10.0 ** (float(floor_dbfs) / 20.0)
    tracks = getattr(score, "tracks", None) or []
    out: list[dict] = []
    for key, peak in (stem_peaks or {}).items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        if not (0 <= idx < len(tracks)):
            continue
        tr = tracks[idx]
        inst = getattr(tr, "instrument", None)
        prog = str(getattr(inst, "program", "") or "")
        if not prog.startswith("vst3:"):
            continue
        n_notes = len(getattr(tr, "notes", None) or [])
        if n_notes == 0:
            continue
        try:
            pf = float(peak)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(pf) or pf > floor:
            continue
        plugin = prog[len("vst3:"):]
        m = plugin_maps.load_map(plugin)
        display = str((m or {}).get("plugin") or Path(plugin).stem or plugin) if isinstance(m, dict) else \
            (Path(plugin).stem or plugin)
        out.append({
            "code": "instrument_silent",
            "track": idx,
            "name": tr.name or f"track-{idx}",
            "plugin": plugin,
            "plugin_name": display,
            "notes_count": n_notes,
            "peak": round(pf, 12),
            "hint": _hint_from_map(m) or _DEFAULT_HINT,
        })
    out.sort(key=lambda w: w["track"])
    return out


def scan_range_warnings(score) -> list[dict]:
    """扫描音符落出 v3-map `meta.playable_midi_min/max` 范围或跨越 SFZ 声部切换点的轨。"""
    tracks = getattr(score, "tracks", None) or []
    out: list[dict] = []
    for idx, tr in enumerate(tracks):
        if getattr(tr, "mute", False):
            continue
        inst = getattr(tr, "instrument", None)
        prog = str(getattr(inst, "program", "") or "")
        notes = getattr(tr, "notes", None) or []
        if not notes:
            continue
        pitches = [int(n.pitch_midi) for n in notes]

        if prog.startswith("sfz:"):
            sfz_path = prog[len("sfz:"):]
            adv = infer_sfz_advisory_from_path(sfz_path)
            if not isinstance(adv, dict):
                continue
            display = Path(sfz_path).stem or sfz_path
            split = adv.get("register_split_midi")
            if split is not None:
                split_i = int(split)
                below_count = sum(1 for p in pitches if p < split_i)
                above_count = len(pitches) - below_count
                if below_count > 0 and above_count > 0:
                    out.append({
                        "code": "register_split_crossing",
                        "track": idx,
                        "name": tr.name or f"track-{idx}",
                        "plugin": sfz_path,
                        "plugin_name": display,
                        "split_midi": split_i,
                        "split_note": str(adv.get("register_split_note") or f"MIDI {split_i}"),
                        "below_count": below_count,
                        "above_count": above_count,
                        "notes_count": len(notes),
                        "pitch_range": [min(pitches), max(pitches)],
                        "hint": str(adv.get("note") or ""),
                    })
            lo = adv.get("playable_midi_min")
            hi = adv.get("playable_midi_max")
            if lo is not None or hi is not None:
                lo_i = int(lo) if lo is not None else None
                hi_i = int(hi) if hi is not None else None
                bad = [
                    n for n in notes
                    if (lo_i is not None and int(n.pitch_midi) < lo_i)
                    or (hi_i is not None and int(n.pitch_midi) > hi_i)
                ]
                if bad:
                    default_hint = f"常用声域 MIDI [{lo_i if lo_i is not None else 0}..{hi_i if hi_i is not None else 127}]"
                    out.append({
                        "code": "note_out_of_range",
                        "track": idx,
                        "name": tr.name or f"track-{idx}",
                        "plugin": sfz_path,
                        "plugin_name": display,
                        "out_of_range_count": len(bad),
                        "notes_count": len(notes),
                        "pitch_range": [min(pitches), max(pitches)],
                        "playable_range": [lo_i, hi_i],
                        "hint": str(adv.get("note") or default_hint),
                    })
            continue

        if not prog.startswith("vst3:"):
            continue
        plugin = prog[len("vst3:"):]
        m = plugin_maps.load_map(plugin)
        if not isinstance(m, dict):
            continue
        meta = m.get("meta")
        if not isinstance(meta, dict):
            continue
        lo = meta.get("playable_midi_min")
        hi = meta.get("playable_midi_max")
        if lo is None and hi is None:
            continue
        lo_i = int(lo) if lo is not None else None
        hi_i = int(hi) if hi is not None else None
        bad = [
            n for n in notes
            if (lo_i is not None and int(n.pitch_midi) < lo_i)
            or (hi_i is not None and int(n.pitch_midi) > hi_i)
        ]
        if not bad:
            continue
        display = str(m.get("plugin") or Path(plugin).stem or plugin)
        default_hint = f"可发声 MIDI 范围 [{lo_i if lo_i is not None else 0}..{hi_i if hi_i is not None else 127}]"
        out.append({
            "code": "note_out_of_range",
            "track": idx,
            "name": tr.name or f"track-{idx}",
            "plugin": plugin,
            "plugin_name": display,
            "out_of_range_count": len(bad),
            "notes_count": len(notes),
            "pitch_range": [min(pitches), max(pitches)],
            "playable_range": [lo_i, hi_i],
            "hint": _hint_from_map(m) or default_hint,
        })
    return out


def format_warnings_text(warnings: list[dict]) -> str:
    """warnings → 可读多行文本（agent 工具输出用）。空列表 → 空串。"""
    if not warnings:
        return ""
    silent = [w for w in warnings if w.get("code") == "instrument_silent"]
    splits = [w for w in warnings if w.get("code") == "register_split_crossing"]
    others = [w for w in warnings if w.get("code") not in ("instrument_silent", "register_split_crossing")]
    lines: list[str] = []
    if silent:
        lines.append(f"⚠ 插件静音提示（{len(silent)} 轨「有音符但无输出」；可能需在插件界面交互后重渲）：")
        for w in silent:
            lines.append(f"· {w['code']} track[{w['track']}] {w['name']}（{w['plugin_name']}，"
                         f"{w['notes_count']} 音符）：{w['hint']}")
    if splits:
        lines.append(f"⚠ 采样声部切换提示（{len(splits)} 轨跨越声部切换点）：")
        for w in splits:
            lines.append(
                f"· {w['code']} track[{w['track']}] {w['name']}（{w['plugin_name']}，"
                f"切换点 {w.get('split_note', w.get('split_midi'))}：<{w.get('split_midi')} 有 {w.get('below_count')} 音、"
                f">={w.get('split_midi')} 有 {w.get('above_count')} 音）：{w['hint']}"
            )
    if others:
        lines.append(f"⚠ 插件音域提示（{len(others)} 轨存在超出插件可发声域的音符）：")
        for w in others:
            pr = w.get("playable_range") or [0, 127]
            lines.append(
                f"· {w['code']} track[{w['track']}] {w['name']}（{w['plugin_name']}，"
                f"{w['out_of_range_count']}/{w['notes_count']} 音落出可发声域 [{pr[0]}..{pr[1]}]）：{w['hint']}"
            )
    return "\n".join(lines)
