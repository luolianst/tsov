"""速度/重排、轨混音、自动化与效果链命令。"""

from __future__ import annotations

import copy
from dataclasses import replace

from ...core.score import Effect, Score, Track
from ..params import curve_specs
from ._types import EditCommand, _frozen_track_names


def _apply_set_tempo(score: Score, c: EditCommand) -> str | None:
    """value = {"tempo"?: number, "time_signature"?: "6/8"}（至少一个）。

    P0 A3：先全部解析/校验，后统一落值——被拒命令不得留下半改状态。
    """
    v = c.value
    if not isinstance(v, dict):
        return "set_tempo value 需 {tempo?, time_signature?}"
    if v.get("tempo") is None and v.get("time_signature") is None:
        return "set_tempo 至少需要 tempo 或 time_signature 之一"
    new_tempo = None
    if v.get("tempo") is not None:
        try:
            t = float(v["tempo"])
        except (TypeError, ValueError):
            return f"set_tempo 非法：{v['tempo']!r}"
        if not (20.0 <= t <= 400.0):
            return f"tempo 越界：{t}（20~400）"
        new_tempo = round(t, 3)
    new_ts = None
    if v.get("time_signature") is not None:
        from ...core.score import parse_time_signature

        raw = str(v["time_signature"]).strip()
        num, den = parse_time_signature(raw)
        if f"{num}/{den}" != raw:
            return f"time_signature 非法（形如 6/8 / 3/4）：{v['time_signature']!r}"
        new_ts = f"{num}/{den}"
    if new_tempo is not None:
        score.tempo = new_tempo
    if new_ts is not None:
        score.time_signature = new_ts
    return None


def _apply_set_track_mix(score: Score, track, c: EditCommand) -> str | None:
    """value = {"volume"?: 0~2, "pan"?: -1~1, "mute"?: bool, "solo"?: bool, "bus"?: name}。

    P0 A3：先解析全部字段并校验，通过后统一落值——后半段被拒不得留下前半段已改。
    """
    v = c.value
    if not isinstance(v, dict):
        return "set_track_mix value 需 {volume?, pan?, mute?, solo?, bus?}"
    known = ("volume", "pan", "mute", "solo", "bus", "sends")
    for k in v:
        if k not in known:
            return f"set_track_mix 未知键：{k!r}（可用：{', '.join(known)}）"
    patch: dict = {}
    if v.get("volume") is not None:
        try:
            vol = float(v["volume"])
        except (TypeError, ValueError):
            return f"volume 非法：{v['volume']!r}"
        if not (0.0 <= vol <= 2.0):
            return f"volume 越界：{vol}（0~2）"
        patch["volume"] = round(vol, 4)
    if v.get("pan") is not None:
        try:
            pan = float(v["pan"])
        except (TypeError, ValueError):
            return f"pan 非法：{v['pan']!r}"
        if not (-1.0 <= pan <= 1.0):
            return f"pan 越界：{pan}（-1~1）"
        patch["pan"] = round(pan, 4)
    if v.get("mute") is not None:
        patch["mute"] = bool(v["mute"])
    if v.get("solo") is not None:
        patch["solo"] = bool(v["solo"])
    if v.get("bus") is not None:
        name = str(v["bus"]).strip() or "master"
        known_buses = {"master"} | {b.name for b in getattr(score, "buses", []) or []}
        if name not in known_buses:
            return f"未知总线：{name!r}（可用：{', '.join(sorted(known_buses))}）"
        patch["bus"] = name
    # M-V8 E5：send 支路 {总线名: 量 0~1}；整体替换（量 0 = 视为移除该支路，不占位）
    if v.get("sends") is not None:
        raw = v["sends"]
        if not isinstance(raw, dict):
            return "set_track_mix sends 需为对象：{总线名: 量}"
        known_buses = {"master"} | {b.name for b in getattr(score, "buses", []) or []}
        sends: dict = {}
        for sname, amt in raw.items():
            s = str(sname).strip()
            if s not in known_buses:
                return f"未知总线：{s!r}（可用：{', '.join(sorted(known_buses))}）"
            try:
                a = float(amt)
            except (TypeError, ValueError):
                return f"sends[{s}] 量非法：{amt!r}"
            if not (0.0 <= a <= 1.0):
                return f"sends[{s}] 量越界：{a}（0~1）"
            if a > 0:
                sends[s] = round(a, 4)
        patch["sends"] = sends
    # —— 全部校验通过，统一落值 ——
    if "volume" in patch:
        track.instrument.volume = patch["volume"]
    if "pan" in patch:
        track.pan = patch["pan"]
    if "mute" in patch:
        track.mute = patch["mute"]
    if "solo" in patch:
        track.solo = patch["solo"]
    if "bus" in patch:
        track.bus = patch["bus"]
    if "sends" in patch:
        track.sends = patch["sends"]
    return None



def _effect_target_list(score: Score, track, v: dict):
    """效果目标解析（E5 段2）：target = "track"（缺省）| "bus" | "master"；bus 经 ref 指定名。"""

    target = str(v.get("target") or "track").strip()
    if target == "track":
        return track.instrument.effects, None
    if target == "bus":
        name = str(v.get("ref") or "").strip()
        for b in getattr(score, "buses", []) or []:
            if b.name == name:
                return b.effects, None
        known = sorted({b.name for b in getattr(score, "buses", []) or []} | {"master"})
        return None, f"未知总线：{name!r}（可用：{', '.join(known)}；master 用 target=\"master\"）"
    if target == "master":
        master = getattr(score, "master", None)
        if master is None:
            return None, "master 不存在"
        return master.effects, None
    return None, f"未知 target：{target!r}（track / bus / master）"


def _apply_add_effect(score: Score, track, c: EditCommand) -> str | None:
    """value = {"type"?: kind, "source_id"?: "vst3:...", "params"?: {...}, "target"?: "track"|"bus"|"master", "ref"?: 总线名}。"""
    v = c.value
    if not isinstance(v, dict) or (not v.get("type") and not v.get("source_id")):
        return "add_effect value 需 {type 或 source_id, params?}"
    effects, err = _effect_target_list(score, track, v)
    if err:
        return f"add_effect {err}"
    params = v.get("params") or {}
    if not isinstance(params, dict):
        return "add_effect params 需为对象"
    params = dict(params)

    from ..effect import effect_kinds, resolve_vst3_binary, validate_effect

    sid = str(v.get("source_id") or "").strip()
    kind = str(v.get("type") or ("vst3" if sid else "")).strip()
    if sid:
        if kind != "vst3":
            return f"add_effect 传 source_id 时 type 须为 'vst3'（或省略），收到 {kind!r}"
        from ...sources import SourceError, SourceLibrary

        try:
            lib = SourceLibrary()
            src = lib.get(sid)
        except SourceError as exc:
            return str(exc)
        if src.missing:
            return f"效果插件已缺失：{src.name}（{src.id}）——先 relink 再挂载"
        if src.kind != "vst3":
            return f"add_effect source_id 仅支持 vst3 效果插件，收到 {src.kind}（{src.name}）"
        params["path"] = resolve_vst3_binary(src.path)
        try:
            lib.mark_recent(src.id)
            lib.save()
        except OSError:
            pass
    elif kind == "vst3" and params.get("path"):
        params["path"] = resolve_vst3_binary(params["path"])

    if kind not in effect_kinds():
        return f"未知效果类型：{kind!r}（可用：{', '.join(effect_kinds())}）"
    problems = validate_effect(Effect(type=kind, params=params))
    if problems:
        return "；".join(problems)
    effects.append(Effect(type=kind, params=params))
    return None


def _apply_remove_effect(score: Score, track, c: EditCommand) -> str | None:
    """index = 效果链下标（用 index 字段；也接受 value 传数字）；target/ref 同 add_effect。"""
    v = c.value if isinstance(c.value, dict) else {}
    effects, err = _effect_target_list(score, track, v)
    if err:
        return f"remove_effect {err}"
    idx = c.index if c.index is not None else (v.get("index") if isinstance(c.value, dict) else c.value)
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return f"remove_effect 需要 index：{idx!r}"
    if not (0 <= idx < len(effects)):
        return f"remove_effect 越界：index {idx}（共 {len(effects)} 个效果）"
    effects.pop(idx)
    return None


def _apply_set_effect_params(score: Score, track, c: EditCommand) -> str | None:
    """value = {"index": k, "params": {...}, "target"?, "ref"?}——部分更新第 k 个效果（E4 段2）。

    合并语义：只覆盖 params 给出的键；合并结果整体过 validate_effect（未知键拒）。
    """
    v = c.value if isinstance(c.value, dict) else {}
    effects, err = _effect_target_list(score, track, v)
    if err:
        return f"set_effect_params {err}"
    idx = c.index if c.index is not None else v.get("index")
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return f"set_effect_params 需要 index：{idx!r}"
    if not (0 <= idx < len(effects)):
        return f"set_effect_params 越界：index {idx}（共 {len(effects)} 个效果）"
    params = v.get("params")
    if not isinstance(params, dict) or not params:
        return "set_effect_params params 需为非空对象"
    from ..effect import validate_effect

    eff = effects[idx]
    merged = {**dict(eff.params or {}), **params}
    if "state_path" in params and not str(params.get("state_path") or "").strip():
        merged.pop("state_path", None)
    problems = validate_effect(Effect(type=eff.type, params=merged))
    if problems:
        return "；".join(problems)
    eff.params = merged
    return None



# v0.2 批C 前段（R1 地基件）：自动化参数域由 host/params.py 单源派生——键集/钳制/顺序同源。
# v0.2 批C 后段（挂道族）：白名单扩至曲线全族——volume / pan（mix）+ bend / cc1 / cc11 / cc64（perf）。
_AUTOMATION_PARAMS = {pid: (spec.lo, spec.hi) for pid, spec in curve_specs().items()}
_AUTOMATION_NAMES = " / ".join(_AUTOMATION_PARAMS)
_AUTOMATION_DOMAINS = {pid: spec.domain for pid, spec in curve_specs().items()}


def _apply_set_automation(score: Score, c: EditCommand) -> str | None:
    """value = {"target"?: "track"|"bus"|"master", "ref"?: 总线名, "param": "volume"|"pan",
    "points": [[t, v], …]}——目标参数的整个点集替换（空数组 = 清除；t≥0 严格递增；v 按参数域校验）。"""

    v = c.value
    if not isinstance(v, dict):
        return "set_automation value 需 {target?, ref?, param, points}"
    target = str(v.get("target") or "track").strip()
    if target == "track":
        if not (0 <= c.track < len(score.tracks)):
            return f"set_automation 越界：track {c.track}（共 {len(score.tracks)} 轨）"
        host = score.tracks[c.track]
        if getattr(host, "freeze", None):
            param_hint = str(v.get("param") or "")
            if param_hint not in ("volume", "pan"):
                return f"轨道「{host.name}」已冻结：只允许 volume/pan 自动化（{param_hint!r} 需先解冻）"
    elif target == "bus":
        name = str(v.get("ref") or "").strip()
        host = next((b for b in getattr(score, "buses", []) or [] if b.name == name), None)
        if host is None:
            known = sorted({b.name for b in getattr(score, "buses", []) or []} | {"master"})
            return f"未知总线：{name!r}（可用：{', '.join(known)}；master 用 target=\"master\"）"
    elif target == "master":
        host = getattr(score, "master", None)
        if host is None:
            return "master 不存在"
    else:
        return f"未知 target：{target!r}（track / bus / master）"
    param = str(v.get("param") or "").strip()
    if param not in _AUTOMATION_PARAMS:
        return f"未知 param：{param!r}（{_AUTOMATION_NAMES}）"
    if _AUTOMATION_DOMAINS.get(param) == "perf" and target != "track":
        return f"set_automation {param} 仅支持轨道层（perf 域）"
    raw = v.get("points")
    if raw is None:
        return "set_automation 需要 points（数组；空数组=清除）"
    if not isinstance(raw, (list, tuple)):
        return "set_automation points 需为数组 [[t, v], …]"
    lo, hi = _AUTOMATION_PARAMS[param]
    pts: list[list[float]] = []
    prev = None
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            return f"set_automation 点非法（需 [t, v]）：{item!r}"
        try:
            t = float(item[0])
            val = float(item[1])
        except (TypeError, ValueError):
            return f"set_automation 点非法：{item!r}"
        if t < 0:
            return f"set_automation 时间点越界：{t}"
        if prev is not None and t <= prev:
            return f"set_automation 时间点须严格递增：{prev} → {t}"
        if not (lo <= val <= hi):
            return f"set_automation {param} 值越界：{val}（{lo}~{hi}）"
        pts.append([round(t, 6), round(val, 4)])
        prev = t
    automation = dict(getattr(host, "automation", None) or {})
    if pts:
        automation[param] = pts
    else:
        automation.pop(param, None)
    host.automation = automation
    return None


# ======================================================================
# M-V8 小修包（2026-09-21）：变速重排（Q47） + 轨道管理（G5 遗留）
# ======================================================================


def _scale_automation(automation: dict, factor: float) -> int:
    """automation {key: [[t, v], ...]} → t 等比缩放；返回缩放点数。"""
    count = 0
    for pts in (automation or {}).values():
        for p in pts:
            p[0] = round(float(p[0]) * factor, 6)
            count += 1
    return count


def scale_score_times(score: Score, factor: float) -> dict:
    """全谱时间等比缩放（Q47 变速重排）：音符 + 书签 + 三层 automation（track/bus/master）。

    新时间 = 旧时间 × factor（factor = 旧tempo ÷ 新tempo；>1 变慢、<1 变快）。
    等比缩放下音符与网格的相对关系不变（旧对齐 = 新对齐，仅整体时间轴缩放）。
    返回统计 {"notes", "bookmarks", "automation_points"}。
    """
    stats = {"notes": 0, "bookmarks": 0, "automation_points": 0}
    for track in score.tracks:
        for n in track.notes:
            n.start = round(n.start * factor, 6)
            n.end = round(n.end * factor, 6)
            stats["notes"] += 1
        stats["automation_points"] += _scale_automation(track.automation, factor)
    for bus in getattr(score, "buses", []) or []:
        stats["automation_points"] += _scale_automation(bus.automation, factor)
    master = getattr(score, "master", None)
    if master is not None:
        stats["automation_points"] += _scale_automation(master.automation, factor)
    for bm in score.bookmarks:
        bm.start = round(bm.start * factor, 6)
        if bm.end is not None:
            bm.end = round(bm.end * factor, 6)
        stats["bookmarks"] += 1
    return stats



def _apply_scale_time(score: Score, c: EditCommand) -> str | None:
    """value = {"factor": >0}（也接受裸数字）；全谱时间 × factor。"""
    frozen = _frozen_track_names(score)
    if frozen:
        return "存在冻结轨，不能整体缩放时间（请先解冻：" + "、".join(frozen) + "）"
    v = c.value
    raw = v.get("factor") if isinstance(v, dict) else v
    if raw is None:
        return "scale_time value 需 {factor}（>0；新时长=旧×factor）"
    try:
        factor = float(raw)
    except (TypeError, ValueError):
        return f"scale_time factor 非法：{raw!r}"
    if not (0.01 <= factor <= 100.0):
        return f"scale_time factor 越界：{factor}（0.01~100）"
    scale_score_times(score, factor)
    return None


def _apply_set_tempo_remap(score: Score, c: EditCommand) -> str | None:
    """value = {"tempo": x, "time_signature"?: "n/d"}；改 BPM 并按 旧/新 全谱等比缩放（Q47 变速重排）。

    单命令原子：任一部分校验不通过 → 整体拒绝，不会出现「缩放了但 tempo 没改」的分裂状态。
    """
    frozen = _frozen_track_names(score)
    if frozen:
        return "存在冻结轨，不能变速重排（请先解冻：" + "、".join(frozen) + "）"
    v = c.value
    if not isinstance(v, dict) or v.get("tempo") is None:
        return "set_tempo_remap value 需 {tempo, time_signature?}"
    # 1) 全部校验（不动 score）
    try:
        t = float(v["tempo"])
    except (TypeError, ValueError):
        return f"set_tempo_remap tempo 非法：{v['tempo']!r}"
    if not (20.0 <= t <= 400.0):
        return f"set_tempo_remap tempo 越界：{t}（20~400）"
    ts_norm = None
    if v.get("time_signature") is not None:
        from ...core.score import parse_time_signature

        raw = str(v["time_signature"]).strip()
        num, den = parse_time_signature(raw)
        if f"{num}/{den}" != raw:
            return f"set_tempo_remap time_signature 非法（形如 6/8 / 3/4）：{v['time_signature']!r}"
        ts_norm = f"{num}/{den}"
    # 2) 校验通过 → 一次性执行（tempo + 拍号 + 缩放）
    old = float(score.tempo or 120.0)
    score.tempo = round(t, 3)
    if ts_norm is not None:
        score.time_signature = ts_norm
    if abs(t - old) > 1e-9:
        scale_score_times(score, old / t)
    return None

