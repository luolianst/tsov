"""P100 预设卡应用与捕获桥接（乐器 + 效果器统一走命令层 EditBatch）。

本模块将 ``PresetCardLibrary``（数据层）与 ``EditBatch``（命令层）衔接，
供 MCP 工具（``fx`` / ``inspect_fx``）与 Web REST（``routes/presets.py``）走完全相同的动作路径（ADR-0017）。
"""

from __future__ import annotations

from pathlib import Path

from ..core.score import Effect, Score
from ..preset_cards import PresetCard, PresetCardError, PresetCardLibrary
from ..sources import SourceLibrary, infer_source_role
from .command import EditBatch
from .effect import capture_vst3_effect_state, resolve_vst3_binary


def _resolve_fx_slot_list(
    score: Score, *, target: str = "track", track: int | None = None, ref: str | None = None
) -> tuple[list[Effect], str]:
    tgt = str(target or "track").strip().lower()
    if tgt == "track":
        if track is None or not (0 <= int(track) < len(score.tracks)):
            raise ValueError(f"track 越界：{track!r}（共 {len(score.tracks)} 轨）")
        ti = int(track)
        return score.tracks[ti].instrument.effects, f"track[{ti}] {score.tracks[ti].name}"
    if tgt == "bus":
        bname = str(ref or "").strip()
        for b in getattr(score, "buses", []) or []:
            if b.name == bname:
                return b.effects, f"bus:{bname}"
        raise ValueError(f"未知总线：{bname!r}")
    if tgt == "master":
        return score.master.effects, "master"
    raise ValueError(f"未知 target：{tgt!r}（仅支持 track / bus / master）")


def _match_source_by_path(plugin_path: str, lib: SourceLibrary | None = None):
    if not plugin_path:
        return None
    slib = lib or SourceLibrary()
    raw_norm = str(Path(plugin_path)).lower()
    raw_stem = Path(plugin_path).stem.lower()
    for s in slib.sources.values():
        if s.kind != "vst3":
            continue
        sp = str(Path(s.path)).lower()
        if sp == raw_norm:
            return s
        try:
            if resolve_vst3_binary(s.path).lower() == raw_norm:
                return s
        except Exception:  # noqa: BLE001
            pass
    for s in slib.sources.values():
        if s.kind == "vst3" and Path(s.path).stem.lower() == raw_stem:
            return s
    return None


def _find_source_for_card(card: PresetCard, *, role: str, lib: SourceLibrary | None = None):
    slib = lib or SourceLibrary()
    if card.plugin_cid:
        for s in slib.sources.values():
            if s.missing or s.kind != "vst3":
                continue
            if s.id.lower() == card.plugin_cid.lower() and infer_source_role(s) == role:
                return s
    if card.plugin_name:
        target_stem = card.plugin_name.strip().lower()
        for s in slib.sources.values():
            if s.missing or s.kind != "vst3":
                continue
            if infer_source_role(s) != role:
                continue
            if s.name.strip().lower() == target_stem or Path(s.path).stem.strip().lower() == target_stem:
                return s
    return None


def build_apply_card_batch(
    score: Score,
    card_id: str,
    *,
    target: str = "track",
    track: int | None = None,
    ref: str | None = None,
    index: int | None = None,
    source_id: str | None = None,
    replace: bool = False,
    library: PresetCardLibrary | None = None,
    source_library: SourceLibrary | None = None,
) -> tuple[EditBatch, PresetCard, bool]:
    """根据预设卡构造原子 ``EditBatch``，返回 ``(batch, card, is_append_effect)``。"""
    lib = library or PresetCardLibrary()
    slib = source_library or SourceLibrary()
    card = lib.get(card_id)
    blob_path = lib.resolve_blob_path(card)

    if card.role == "effect":
        effects, _label = _resolve_fx_slot_list(score, target=target, track=track, ref=ref)
        tgt = str(target or "track").strip().lower()
        ti = int(track) if (tgt == "track" and track is not None) else None
        params_payload = dict(card.param_diff or {})
        if blob_path is not None:
            params_payload["state_path"] = str(blob_path)

        batch = EditBatch(label=f"fx_apply_card:{card.card_id}")
        if index is not None:
            idx = int(index)
            if not (0 <= idx < len(effects)):
                raise ValueError(f"效果槽越界：index {idx}（共 {len(effects)} 个）")
            eff = effects[idx]
            cur_path = str((eff.params or {}).get("path") or "")
            matched = _match_source_by_path(cur_path, slib) if eff.type == "vst3" else None
            lib.check_compatibility(
                card,
                role="effect",
                effect_type=eff.type,
                plugin_cid=(matched.id if matched else ""),
                plugin_name=(matched.name if matched else (Path(cur_path).stem if cur_path else eff.type)),
            )
            if not params_payload:
                raise PresetCardError(f"预设卡 {card.card_id!r} 无可应用参数或二进制状态")
            val: dict = {"index": idx, "params": params_payload, "target": tgt}
            if ref is not None:
                val["ref"] = ref
            batch.add("set_effect_params", track=ti, value=val)
            return batch, card, False

        val_add: dict = {"target": tgt}
        if ref is not None:
            val_add["ref"] = ref
        if card.effect_type == "vst3":
            sid = str(source_id or "").strip()
            if not sid:
                src = _find_source_for_card(card, role="effect", lib=slib)
                if src is None:
                    raise PresetCardError(
                        f"预设卡 {card.card_id!r} 对应效果插件未在音源库中找到（{card.plugin_name or card.plugin_cid}）"
                    )
                sid = src.id
            else:
                src = slib.get(sid)
                lib.check_compatibility(
                    card,
                    role="effect",
                    effect_type="vst3",
                    plugin_cid=src.id,
                    plugin_name=src.name,
                )
            val_add["source_id"] = sid
        else:
            val_add["type"] = card.effect_type
        if params_payload:
            val_add["params"] = params_payload
        batch.add("add_effect", track=ti, value=val_add)
        return batch, card, True

    # role == "instrument" (A1=A)
    if track is None or not (0 <= int(track) < len(score.tracks)):
        raise ValueError(f"乐器预设卡需要合法 track 下标，收到 {track!r}")
    ti = int(track)
    tr = score.tracks[ti]
    cur_prog = str(getattr(tr.instrument, "program", "") or "")
    cur_vst3 = cur_prog[len("vst3:") :] if cur_prog.startswith("vst3:") else ""
    cur_sid = str(getattr(tr.instrument, "source_id", "") or "")

    batch = EditBatch(label=f"instrument_apply_card:{card.card_id}")
    need_mount = False
    if not cur_vst3:
        need_mount = True
    else:
        matched = _match_source_by_path(cur_vst3, slib)
        cur_cid = cur_sid or (matched.id if matched else "")
        cur_name = matched.name if matched else Path(cur_vst3).stem
        try:
            lib.check_compatibility(
                card,
                role="instrument",
                plugin_cid=cur_cid,
                plugin_name=cur_name,
            )
        except PresetCardError:
            if not replace:
                raise
            need_mount = True

    if need_mount:
        sid = str(source_id or "").strip()
        if sid:
            src = slib.get(sid)
            lib.check_compatibility(card, role="instrument", plugin_cid=src.id, plugin_name=src.name)
        else:
            src = _find_source_for_card(card, role="instrument", lib=slib)
            if src is None:
                raise PresetCardError(
                    f"预设卡 {card.card_id!r} 对应乐器插件未在音源库中找到（{card.plugin_name or card.plugin_cid}）"
                )
            sid = src.id
        batch.add("mount_source", track=ti, value={"source_id": sid})

    if blob_path is not None:
        ext = blob_path.suffix.lower()
        pkind = "vstpreset" if ext == ".vstpreset" else ("fxp" if ext == ".fxp" else "state")
        batch.add("load_instrument_preset", track=ti, value={"kind": pkind, "path": str(blob_path)})
    elif not need_mount and getattr(tr.instrument, "preset", None) is not None:
        batch.add("load_instrument_preset", track=ti, value=None)

    for pname, pval in (card.param_diff or {}).items():
        batch.add("set_instrument_param", track=ti, value={"name": str(pname), "value": pval})

    if not batch.commands:
        raise PresetCardError(f"乐器预设卡 {card.card_id!r} 没有可应用的内容")
    return batch, card, False


def save_card_from_score(
    score: Score,
    *,
    role: str = "effect",
    target: str = "track",
    track: int | None = None,
    ref: str | None = None,
    index: int | None = None,
    name: str = "",
    card_id: str = "",
    tags: list[str] | None = None,
    notes: str = "",
    capture_state: bool = True,
    state_override: str | Path | None = None,
    library: PresetCardLibrary | None = None,
    source_library: SourceLibrary | None = None,
) -> PresetCard:
    """从工程当前效果槽或 VST3 乐器轨抽取参数/二进制状态并保存进用户库。"""
    lib = library or PresetCardLibrary()
    slib = source_library or SourceLibrary()
    r = str(role or "effect").strip().lower()

    if r == "effect":
        effects, label = _resolve_fx_slot_list(score, target=target, track=track, ref=ref)
        if index is None:
            raise ValueError("保存效果预设卡需要 index（效果槽下标）")
        idx = int(index)
        if not (0 <= idx < len(effects)):
            raise ValueError(f"效果槽越界：index {idx}（共 {len(effects)} 个）")
        eff = effects[idx]
        raw_params = dict(eff.params or {})
        eff_path = str(raw_params.pop("path", "") or "").strip()
        eff_state_path = str(raw_params.pop("state_path", "") or "").strip()

        plugin_cid = ""
        plugin_name = eff.type
        blob_bytes: bytes | None = None
        blob_ext = ".rawstate"
        blob_kind = "raw_state"
        source_file: Path | None = None
        override = (
            Path(state_override).expanduser().resolve()
            if capture_state and state_override
            else None
        )

        if eff.type == "vst3":
            matched = _match_source_by_path(eff_path, slib)
            if matched is not None:
                plugin_cid = matched.id
                plugin_name = matched.name
            elif eff_path:
                plugin_name = Path(eff_path).stem
            if override is not None and override.is_file() and override.stat().st_size > 0:
                blob_bytes = override.read_bytes()
                blob_ext = override.suffix.lower() or ".state"
                blob_kind = "raw_state"
            elif capture_state:
                try:
                    blob_bytes, _snap = capture_vst3_effect_state(eff)
                except ValueError:
                    if eff_state_path and Path(eff_state_path).is_file():
                        source_file = Path(eff_state_path)
                    elif not raw_params:
                        raise
            elif eff_state_path and Path(eff_state_path).is_file():
                source_file = Path(eff_state_path)

        card_name = str(name or "").strip() or f"{plugin_name} ({label})"
        card = PresetCard(
            card_id=str(card_id or "").strip(),
            name=card_name,
            role="effect",
            plugin_cid=plugin_cid,
            plugin_name=plugin_name,
            effect_type=eff.type,
            param_diff=raw_params,
            tags=list(tags or []),
            notes=str(notes or ""),
        )
        return lib.save_card(
            card,
            blob_bytes=blob_bytes,
            blob_ext=blob_ext,
            blob_kind=blob_kind,
            source_file=source_file,
        )

    if r == "instrument":
        if track is None or not (0 <= int(track) < len(score.tracks)):
            raise ValueError(f"保存乐器预设卡需要合法 track 下标，收到 {track!r}")
        ti = int(track)
        tr = score.tracks[ti]
        prog = str(getattr(tr.instrument, "program", "") or "")
        if not prog.startswith("vst3:"):
            raise ValueError(f"仅 vst3 乐器轨支持保存预设卡（track[{ti}] program={prog!r}）")
        plugin_path = prog[len("vst3:") :]
        matched = _match_source_by_path(plugin_path, slib)
        plugin_cid = str(getattr(tr.instrument, "source_id", "") or "") or (matched.id if matched else "")
        plugin_name = matched.name if matched else Path(plugin_path).stem

        source_file = None
        blob_kind = "state"
        override = (
            Path(state_override).expanduser().resolve()
            if capture_state and state_override
            else None
        )
        preset = getattr(tr.instrument, "preset", None) or {}
        if capture_state and override is not None and override.is_file():
            source_file = override
        elif capture_state and isinstance(preset, dict) and preset.get("path"):
            p = Path(str(preset["path"])).expanduser()
            if p.is_file():
                source_file = p
                blob_kind = str(preset.get("kind") or "state")

        card_name = str(name or "").strip() or f"{plugin_name} ({tr.name})"
        card = PresetCard(
            card_id=str(card_id or "").strip(),
            name=card_name,
            role="instrument",
            plugin_cid=plugin_cid,
            plugin_name=plugin_name,
            effect_type="vst3",
            param_diff=dict(getattr(tr.instrument, "params", None) or {}),
            tags=list(tags or []),
            notes=str(notes or ""),
        )
        return lib.save_card(card, blob_kind=blob_kind, source_file=source_file)

    raise PresetCardError(f"不支持的预设卡 role：{role!r}（仅支持 effect / instrument）")
