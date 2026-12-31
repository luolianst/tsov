"""音源挂载、VST3 参数/预设/开窗与轨级冻结命令。"""

from __future__ import annotations

import re

from ...core.score import Score, Track
from ._types import EditCommand
from ..editor_state import current_session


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
    if v.get("render_mode") == "fast":
        track.freeze["render_mode"] = "fast"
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
    prev_program = str(getattr(track.instrument, "program", "") or "").strip()
    track.instrument.program = program
    if "soundfont" in v:
        track.instrument.soundfont = str(v.get("soundfont") or "").strip()
    # S4.1：手动改 program = 脱离全局库身份；清掉旧 source_id，避免工程指向错误音源
    track.instrument.source_id = ""
    # P127：更换音源（program 改变）时清空旧 preset 与 params，避免残留 Kontakt 等旧 .state 污染新音源/SFZ
    if program != prev_program:
        track.instrument.preset = None
        track.instrument.params = {}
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


def _apply_save_instrument_state(track, c: EditCommand) -> str | None:
    """Persist a live/worker editor snapshot as the track's state preset.

    value = ``{"state_path": str, "kind"?: "state"}``.  The score schema stays
    unchanged: the reference is the existing ``instrument.preset`` field.
    """

    if _vst3_plugin_path(track) is None:
        return (
            "save_instrument_state 仅适用于 vst3: 音源轨"
            f"（当前 program={track.instrument.program!r}）"
        )
    v = c.value if isinstance(c.value, dict) else {}
    state_path = str(v.get("state_path") or "").strip()
    if not state_path:
        return "save_instrument_state 需要 state_path"
    kind = str(v.get("kind") or "state").strip()
    if kind != "state":
        return f"save_instrument_state 仅接受 kind='state'，收到 {kind!r}"
    track.instrument.preset = {"kind": "state", "path": state_path}
    return None


def _apply_set_effect_state(score: Score, c: EditCommand) -> str | None:
    """Persist a VST3 effect snapshot through the existing effect.params field."""

    v = c.value if isinstance(c.value, dict) else {}
    from .mix_fx import _effect_target_list

    target = str(v.get("target") or "track").strip()
    track = None
    if target == "track":
        if (
            c.track is None
            or isinstance(c.track, bool)
            or not isinstance(c.track, int)
            or not (0 <= c.track < len(score.tracks))
        ):
            return f"set_effect_state 轨下标非法：{c.track!r}"
        track = score.tracks[c.track]
    effects, err = _effect_target_list(score, track, v)
    if err:
        return f"set_effect_state {err}"
    idx = c.index if c.index is not None else v.get("index")
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return f"set_effect_state 需要 index：{idx!r}"
    if not (0 <= idx < len(effects)):
        return f"set_effect_state 越界：index {idx}（共 {len(effects)} 个效果）"
    eff = effects[idx]
    if str(getattr(eff, "type", "") or "") != "vst3":
        return f"set_effect_state 仅适用于 vst3 效果（槽 {idx} type={eff.type!r}）"
    state_path = str(v.get("state_path") or "").strip()
    if not state_path:
        return "set_effect_state 需要 state_path"
    params = dict(getattr(eff, "params", None) or {})
    params["state_path"] = state_path
    eff.params = params
    return None


def _apply_open_instrument_editor(score: Score, c: EditCommand) -> str | None:
    """Open a VST3 instrument editor, preferring the active live sidecar.

    A registered live provider can open multiple in-process sidecar windows while
    audio keeps playing.  When no live provider handles the track (headless CLI,
    worker-only Web startup, tests), the historical ``vst_worker`` bridge remains
    the seamless fallback.
    """
    ti = int(c.track or 0)
    if not (0 <= ti < len(score.tracks)):
        return f"open_instrument_editor：轨下标越界：{c.track}"
    prog = str(getattr(score.tracks[ti].instrument, "program", "") or "")
    if not prog.startswith("vst3:"):
        return f"open_instrument_editor 仅适用于 vst3: 音源轨（track[{ti}] program={prog!r}）"
    v = c.value if isinstance(c.value, dict) else {}
    from ..live_editor import LiveEditorUnavailable, get_live_editor_provider

    provider = get_live_editor_provider()
    live_reason: str | None = None
    if provider is not None:
        try:
            opened = provider.open_instrument_editor(score, ti)
            if isinstance(opened, dict):
                return None
            return "open_instrument_editor：live provider 未返回状态对象"
        except LiveEditorUnavailable as exc:
            live_reason = str(exc) or "LiveEditorUnavailable"
        except (NotImplementedError, AttributeError) as exc:
            live_reason = f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001 - live errors must stay readable
            return f"open_instrument_editor（live）：{exc}"

    from .. import vst_worker

    try:
        kwargs: dict = {"sr": int(v.get("sr") or 44100)}
        if v.get("state_path"):
            kwargs["state_path"] = str(v["state_path"])
        if session := current_session():
            session.prepare(score, "instrument", ti, 0)
        vst_worker.open_editor(prog[len("vst3:"):], **kwargs)
    except Exception as exc:  # noqa: BLE001 —— worker 侧错误 → 校验错误（同批语义）
        suffix = f"\n（live 回退原因：{live_reason}）" if live_reason else ""
        return f"open_instrument_editor：{exc}{suffix}"
    return None


def _apply_open_effect_editor(score: Score, c: EditCommand) -> str | None:
    """Open a track/master VST3 effect editor through live-first routing.

    value = ``{"target": "track"|"master", "index": int}``.  Bus effects are
    deliberately reported as unsupported by the live editor instead of silently
    falling back to a different target.
    """

    v = c.value if isinstance(c.value, dict) else {}
    target = str(v.get("target") or "track").strip()
    if target == "bus":
        return "open_effect_editor：总线效果器暂不支持实时编辑器（仅支持轨道/Master VST3）"
    if target not in ("track", "master"):
        return f"open_effect_editor：未知 target={target!r}（track / master）"

    idx_raw = c.index if c.index is not None else v.get("index")
    try:
        fx_idx = int(idx_raw)
    except (TypeError, ValueError):
        return f"open_effect_editor 需要 index：{idx_raw!r}"

    if target == "track":
        if c.track is None or isinstance(c.track, bool) or not isinstance(c.track, int):
            return f"open_effect_editor：非法轨下标 {c.track!r}"
        if not (0 <= c.track < len(score.tracks)):
            return f"open_effect_editor：轨下标越界：{c.track}"
        track_idx = int(c.track)
        effects = score.tracks[track_idx].instrument.effects
        label = f"track[{track_idx}] {score.tracks[track_idx].name}"
    else:
        track_idx = int(c.track or 0)
        effects = getattr(getattr(score, "master", None), "effects", None)
        if effects is None:
            return "open_effect_editor：master 不存在"
        label = "master"

    if not (0 <= fx_idx < len(effects)):
        return f"open_effect_editor：效果槽越界 index {fx_idx}（{label} 共 {len(effects)} 个）"
    eff = effects[fx_idx]
    if str(getattr(eff, "type", "") or "") != "vst3":
        return (
            f"open_effect_editor 仅适用于 VST3 效果器"
            f"（{label} / 槽 {fx_idx} type={eff.type!r}；内置效果仅离线导出生效）"
        )

    from ..live_editor import LiveEditorUnavailable, get_live_editor_provider

    provider = get_live_editor_provider()
    live_reason: str | None = None
    if provider is not None:
        try:
            opened = provider.open_effect_editor(score, target, track_idx, fx_idx)
            if isinstance(opened, dict):
                return None
            return "open_effect_editor：live provider 未返回状态对象"
        except LiveEditorUnavailable as exc:
            live_reason = str(exc) or "LiveEditorUnavailable"
        except (NotImplementedError, AttributeError) as exc:
            live_reason = f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001
            return f"open_effect_editor（live）：{exc}"

    params = dict(getattr(eff, "params", None) or {})
    plugin = str(params.get("path") or "").strip()
    if not plugin:
        return f"open_effect_editor：VST3 效果缺少 path（{label} / 槽 {fx_idx}）"
    from .. import vst_worker

    try:
        kwargs: dict = {"sr": int(v.get("sr") or 44100)}
        if v.get("state_path"):
            kwargs["state_path"] = str(v["state_path"])
        if session := current_session():
            session.prepare(score, "master" if target == "master" else "effect", track_idx, fx_idx)
        vst_worker.open_editor(plugin, **kwargs)
    except Exception as exc:  # noqa: BLE001
        suffix = f"\n（live 回退原因：{live_reason}）" if live_reason else ""
        return f"open_effect_editor：无实时编辑器且 standalone plugin-editor 不可用：{exc}{suffix}"
    return None

