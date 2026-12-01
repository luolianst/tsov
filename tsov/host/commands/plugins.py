"""音源挂载、VST3 参数/预设/开窗与轨级冻结命令。"""

from __future__ import annotations

import re

from ...core.score import Score, Track
from ._types import EditCommand


def _apply_freeze_track(track: Track, c: EditCommand) -> str | None:
    """P83：写入显式冻结状态（资产/渲染由服务层准备；命令层只校验与落状态）。"""
    if str(getattr(track, "kind", "midi") or "midi") != "midi":
        return "只能冻结 MIDI/插件轨（音频轨不支持）"
    if not track.notes:
        return "空轨不能冻结（没有可渲染内容）"
    program = str(getattr(track.instrument, "program", "") or "")
    if program.startswith("vst2:") or program.lower().endswith(".dll"):
        return "VST2 轨不支持冻结（可离线导出）"
    v = c.value
    if not isinstance(v, dict):
        return "freeze_track value 需 {asset_id, content_hash, sample_rate, length, …}"
    asset_id = str(v.get("asset_id") or "").strip()
    content_hash = str(v.get("content_hash") or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{8,64}", asset_id):
        return f"freeze_track asset_id 非法：{asset_id!r}"
    if not re.fullmatch(r"[0-9a-fA-F]{8,64}", content_hash):
        return f"freeze_track content_hash 非法：{content_hash!r}"
    try:
        sample_rate = int(v.get("sample_rate"))
        length = float(v.get("length"))
    except (TypeError, ValueError):
        return "freeze_track 需要正数 sample_rate / length"
    if sample_rate <= 0 or length <= 0:
        return "freeze_track 需要正数 sample_rate / length"
    if getattr(track, "freeze", None) and not bool(v.get("force")):
        return f"轨道「{track.name}」已冻结（如需重冻请传 force=true）"
    track.freeze = {
        "asset_id": asset_id,
        "content_hash": content_hash,
        "sample_rate": sample_rate,
        "length": round(length, 6),
        "rendered_at": str(v.get("rendered_at") or ""),
    }
    return None


def _apply_unfreeze_track(track: Track, c: EditCommand) -> str | None:
    if not getattr(track, "freeze", None):
        return f"轨道「{track.name}」未冻结"
    track.freeze = None
    return None



def _apply_set_instrument(track, c: EditCommand) -> str | None:
    """value = {"program": str, "soundfont"?: str}；空串=默认音色。

    program 为 GM 名 / vst3:<路径> / sfz:<路径>；soundfont 仅对 SF2 轨有意义（S4.2 模板应用）。
    """
    v = c.value
    if not isinstance(v, dict) or v.get("program") is None:
        return "set_instrument value 需 {program}"
    program = str(v["program"]).strip()
    if program and not program.startswith(("vst3:", "sfz:")):
        from ...midi.export import GM_PROGRAMS

        if program not in GM_PROGRAMS:
            return f"未知音色名 {program!r}（GM 名 / vst3:<路径> / sfz:<路径>，或空串=默认）"
    track.instrument.program = program
    if "soundfont" in v:
        track.instrument.soundfont = str(v.get("soundfont") or "").strip()
    # S4.1：手动改 program = 脱离全局库身份；清掉旧 source_id，避免工程指向错误音源
    track.instrument.source_id = ""
    # S4.2：切到 VST3/SFZ 时 SF2 soundfont 不再适用；GM 程序保留轨级 soundfont
    if program.startswith(("vst3:", "sfz:")):
        track.instrument.soundfont = ""
    return None


def _apply_mount_source(track, c: EditCommand) -> str | None:
    """S4.2：按全局音源库稳定 id 挂载 VST3 / SFZ 到轨。

    value = {"source_id": str, "path"?: str(仅 relink 后旧工程使用)}
      - source_id 必须在 sources.json 中且非 missing；
      - VST3 → program="vst3:<bundle path>"，清除旧 params/preset（换源不是换预设）；
      - SFZ  → program="sfz:<sfz path>"；
      - SF2  → 轨级 soundfont=<sf2 path>；program 保持空/合法 GM 名（默认钢琴，drums=打击乐）。
    """
    v = c.value if isinstance(c.value, dict) else {}
    sid = str(v.get("source_id") or "").strip()
    if not sid:
        return "mount_source value 需 {source_id}"
    from ...sources import SourceError, SourceLibrary, infer_source_role

    try:
        lib = SourceLibrary()
        src = lib.get(sid)
    except SourceError as exc:
        return str(exc)
    if src.missing:
        return f"音源已缺失：{src.name}（{src.id}）——先 relink 再挂载"
    if infer_source_role(src) == "effect":
        return (f"「{src.name}」是效果器插件，不能挂载到乐器音源槽——"
                f"请改用 fx（action=\"add\", source_id={src.id!r}）挂到效果链")
    if src.kind == "vst3":
        program = f"vst3:{src.path}"
    elif src.kind == "sfz":
        program = f"sfz:{src.path}"
    elif src.kind == "sf2":
        from ...midi.export import GM_PROGRAMS

        program = str(getattr(track.instrument, "program", "") or "")
        if program and program not in GM_PROGRAMS:
            program = ""
    else:
        return f"未知音源类型：{src.kind}（{src.name}）"
    track.instrument.program = program
    track.instrument.source_id = src.id
    track.instrument.params = {}
    track.instrument.preset = None
    track.instrument.soundfont = src.path if src.kind == "sf2" else ""
    try:
        lib.mark_recent(src.id)
        lib.save()
    except OSError:
        pass
    return None




_PRESET_KINDS = ("vstpreset", "fxp", "state")


def _vst3_plugin_path(track) -> str | None:
    """轨的 VST3 插件路径；非 vst3: 音源 → None。"""
    prog = str(getattr(track.instrument, "program", "") or "")
    return prog[len("vst3:"):] if prog.startswith("vst3:") else None


def _apply_set_instrument_param(track, c: EditCommand) -> str | None:
    """value = {"name": 参数名/中文别名/下标, "value"?: 归一 0..1}；不给 value=清除该参数（回默认）。

    校验：仅 VST3 轨；值域 [0,1]；**有参数表**（presets/v3-maps/<slug>.json）时名称须能解析
    （防拼写失配；无表则透传，渲染期由严格校验兜底）。
    """
    plugin = _vst3_plugin_path(track)
    if plugin is None:
        return f"set_instrument_param 仅适用于 vst3: 音源轨（当前 program={track.instrument.program!r}）"
    v = c.value
    if not isinstance(v, dict) or v.get("name") in (None, ""):
        return "set_instrument_param value 需 {name, value?}"
    from ..plugin_maps import resolve_param_name

    canonical, err = resolve_param_name(plugin, str(v["name"]))
    if err:
        return f"set_instrument_param {err}"
    key = canonical if canonical is not None else str(v["name"]).strip()
    params = dict(track.instrument.params or {})
    if v.get("value") is not None:
        try:
            val = float(v["value"])
        except (TypeError, ValueError):
            return f"参数值非法：{v['value']!r}"
        if not (0.0 <= val <= 1.0):
            return f"参数值需归一化 0..1：{val}"
        params[key] = round(val, 6)
    else:
        params.pop(key, None)
    track.instrument.params = params
    return None


def _apply_load_instrument_preset(track, c: EditCommand) -> str | None:
    """value = {"kind": "vstpreset"|"fxp"|"state", "path": str}；空/None = 清除引用。

    预设 = 基座（载入后参数 diff 叠加其上）；相对路径按工程根解析、绝对路径为只读系统引用。
    文件存在性/可载性在渲染时判定（失败报错要响——「失配可检测」）。
    """
    plugin = _vst3_plugin_path(track)
    if plugin is None:
        return f"load_instrument_preset 仅适用于 vst3: 音源轨（当前 program={track.instrument.program!r}）"
    v = c.value
    if v in (None, {}, ""):
        track.instrument.preset = None
        return None
    if not isinstance(v, dict):
        return "load_instrument_preset value 需 {kind, path}"
    kind = str(v.get("kind") or "").strip()
    path = str(v.get("path") or "").strip()
    if kind not in _PRESET_KINDS:
        return f"未知预设类型 {kind!r}（{' / '.join(_PRESET_KINDS)}）"
    if not path:
        return "预设需要 path（相对=工程内；绝对=只读引用）"
    track.instrument.preset = {"kind": kind, "path": path}
    return None


def _apply_open_instrument_editor(score: Score, c: EditCommand) -> str | None:
    """P62b：打开 vst3: 音源轨的插件编辑器窗口（过桥；不写谱——副作用在 worker 侧）。

    worker 单窗口锁 / 非 vst3 轨 / worker 不可用 → 错误文本（命令层批语义）。
    """
    ti = int(c.track or 0)
    if not (0 <= ti < len(score.tracks)):
        return f"open_instrument_editor：轨下标越界：{c.track}"
    prog = str(getattr(score.tracks[ti].instrument, "program", "") or "")
    if not prog.startswith("vst3:"):
        return f"open_instrument_editor 仅适用于 vst3: 音源轨（track[{ti}] program={prog!r}）"
    from .. import vst_worker

    v = c.value if isinstance(c.value, dict) else {}
    try:
        vst_worker.open_editor(prog[len("vst3:"):], sr=int(v.get("sr") or 44100))
    except Exception as exc:  # noqa: BLE001 —— worker 侧错误 → 校验错误（同批语义）
        return f"open_instrument_editor：{exc}"
    return None

