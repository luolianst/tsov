"""轨、文件夹、总线、书签与自动化道管理命令。"""

from __future__ import annotations

import copy
import uuid

from ...core.score import Bookmark, Bus, Score, Track, ensure_parts
from .notes_parts import _new_part_id, _remap_part_link_tracks, _sync_parts
from ..params import curve_specs
from ._types import EditCommand


# M-V8 E1：书签（三层结构数据）+ 文件夹归属（组织层）
# ======================================================================

_BOOKMARK_KINDS = ("section", "mark")


def _bookmark_scope_ok(score: Score, scope: str, ref: str) -> str | None:
    """作用域校验：folder/track 的 ref 必须已存在（folder 由轨道归属隐式定义）。"""
    if scope == "project":
        return None
    if scope == "track":
        if not ref:
            return "track 书签需要 ref（轨道名）"
        names = [t.name for t in score.tracks]
        if ref not in names:
            return f"未知轨道：{ref!r}（可用：{', '.join(names) or '无'}）"
        return None
    if scope == "folder":
        if not ref:
            return "folder 书签需要 ref（文件夹名）"
        folders = sorted({t.folder for t in score.tracks if getattr(t, "folder", "")})
        if ref not in folders:
            return f"未知文件夹：{ref!r}（可用：{', '.join(folders) or '无'}）"
        return None
    return f"未知 scope：{scope!r}（project / folder / track）"


def _apply_add_bookmark(score: Score, c: EditCommand) -> str | None:
    """value = {scope?, ref?, kind?, start, end?, label?, color?}；kind: mark（点）/ section（区间）。"""
    v = c.value
    if not isinstance(v, dict):
        return "add_bookmark value 需 {scope?, ref?, kind?, start, end?, label?}"
    scope = str(v.get("scope") or "project")
    ref = str(v.get("ref") or "")
    err = _bookmark_scope_ok(score, scope, ref)
    if err:
        return err
    kind = str(v.get("kind") or "mark")
    if kind not in _BOOKMARK_KINDS:
        return f"未知 kind：{kind!r}（section / mark）"
    try:
        start = float(v.get("start") or 0.0)
    except (TypeError, ValueError):
        return f"add_bookmark start 非法：{v.get('start')!r}"
    if start < 0:
        return f"add_bookmark start 越界：{start}"
    end = None
    if kind == "section":
        try:
            end = float(v["end"])
        except (KeyError, TypeError, ValueError):
            return "add_bookmark section 需要 end（秒）"
        if end <= start:
            return f"add_bookmark start>=end：{start}/{end}"
    score.bookmarks.append(
        Bookmark(
            scope=scope,
            ref=ref,
            kind=kind,
            start=round(start, 6),
            end=round(end, 6) if end is not None else None,
            label=str(v.get("label") or ""),
            color=str(v.get("color") or ""),
        )
    )
    return None


def _apply_remove_bookmark(score: Score, c: EditCommand) -> str | None:
    """index = score.bookmarks 下标。"""
    idx = c.index if c.index is not None else c.value
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return f"remove_bookmark 需要 index：{idx!r}"
    if not (0 <= idx < len(score.bookmarks)):
        return f"remove_bookmark 越界：index {idx}（共 {len(score.bookmarks)} 个）"
    score.bookmarks.pop(idx)
    return None


def _apply_set_bookmark(score: Score, c: EditCommand) -> str | None:
    """index = 书签下标；value = {scope?, ref?, kind?, start?, end?, label?, color?}（缺省保持原值）。"""
    idx = c.index
    if idx is None or not (0 <= idx < len(score.bookmarks)):
        return f"set_bookmark 越界：index {idx}（共 {len(score.bookmarks)} 个）"
    v = c.value
    if not isinstance(v, dict):
        return "set_bookmark value 需 {scope?, ref?, kind?, start?, end?, label?, color?}"
    bm = score.bookmarks[idx]
    scope = str(v.get("scope") or bm.scope)
    ref = str(v["ref"]) if v.get("ref") is not None else bm.ref
    err = _bookmark_scope_ok(score, scope, ref)
    if err:
        return err
    kind = str(v.get("kind") or bm.kind)
    if kind not in _BOOKMARK_KINDS:
        return f"未知 kind：{kind!r}（section / mark）"
    try:
        start = float(v.get("start", bm.start))
    except (TypeError, ValueError):
        return f"set_bookmark start 非法：{v.get('start')!r}"
    if start < 0:
        return f"set_bookmark start 越界：{start}"
    end = None
    if kind == "section":
        raw_end = v.get("end", bm.end)
        if raw_end is None:
            return "set_bookmark section 需要 end（秒）"
        try:
            end = float(raw_end)
        except (TypeError, ValueError):
            return f"set_bookmark end 非法：{raw_end!r}"
        if end <= start:
            return f"set_bookmark start>=end：{start}/{end}"
    bm.scope, bm.ref, bm.kind = scope, ref, kind
    bm.start = round(start, 6)
    bm.end = round(end, 6) if end is not None else None
    if v.get("label") is not None:
        bm.label = str(v["label"])
    if v.get("color") is not None:
        bm.color = str(v["color"])
    return None


def _apply_set_track_folder(score: Score, track, c: EditCommand) -> str | None:
    """value = {"folder": 名} 或字符串；空串 = 移出文件夹（单层，不嵌套）。"""
    v = c.value
    name = v.get("folder") if isinstance(v, dict) else v
    if name is None:
        return "set_track_folder value 需 {folder} 或字符串"
    name = str(name).strip()
    if len(name) > 64:
        return "文件夹名过长（≤64 字符）"
    track.folder = name
    return None


# v0.2 批C 后段（P4/P5 轨管理）：轨重排与文件夹块移动（书签 ref=轨名 → 重排天然安全）


def _dispatch_move(score: Score, idxs: list[int], to: int) -> None:
    """把 idxs（保序）整体移出后插到 to（**移除后**新数组口径）。"""
    keep = set(idxs)
    block = [score.tracks[i] for i in idxs]
    rest = [t for i, t in enumerate(score.tracks) if i not in keep]
    score.tracks = rest[:to] + block + rest[to:]


def _apply_move_track(score: Score, c: EditCommand) -> str | None:
    """value = {"to": int}——把 c.track 移到 to（移除后新数组里的插入位置，0..len-1）。

    语义 = 单个轨重排（P4 拖轨排序）；书签 track 层 ref=轨名，不受位置变化影响。
    """
    n = len(score.tracks)
    if not (0 <= c.track < n):
        return f"move_track 越界：track {c.track}（共 {n} 轨）"
    v = c.value if isinstance(c.value, dict) else {}
    try:
        to = int(v.get("to"))
    except (TypeError, ValueError):
        return f"move_track to 非法：{v.get('to')!r}"
    if not (0 <= to < n):
        return f"move_track to 越界：{to}（0..{n - 1}）"
    if to == c.track:
        return None
    from_i = c.track
    _dispatch_move(score, [c.track], to)
    def remap(old_i: int):
        if old_i == from_i:
            return to
        if from_i < to and from_i < old_i <= to:
            return old_i - 1
        if to <= old_i < from_i:
            return old_i + 1
        return old_i
    _remap_part_link_tracks(score, remap)
    return None


def _apply_move_folder(score: Score, c: EditCommand) -> str | None:
    """value = {"folder": name, "to": int}——该文件夹全体成员（**保序**）整块移动。

    to = 移除成员后的新数组插入位置（0..剩余数）；成员连续化 = 块移动的不变量（P5）。
    """
    v = c.value if isinstance(c.value, dict) else {}
    name = str(v.get("folder") or "").strip()
    if not name:
        return "move_folder 需要 folder"
    idxs = [i for i, t in enumerate(score.tracks) if (t.folder or "") == name]
    if not idxs:
        return f"move_folder 未找到文件夹：{name!r}"
    rest_n = len(score.tracks) - len(idxs)
    try:
        to = int(v.get("to"))
    except (TypeError, ValueError):
        return f"move_folder to 非法：{v.get('to')!r}"
    if not (0 <= to <= rest_n):
        return f"move_folder to 越界：{to}（0..{rest_n}）"
    old_tracks = list(score.tracks)
    _dispatch_move(score, idxs, to)
    index_after = {id(track): i for i, track in enumerate(score.tracks)}
    _remap_part_link_tracks(score, lambda old_i: index_after.get(id(old_tracks[old_i]))
                            if 0 <= old_i < len(old_tracks) else None)
    return None


# ======================================================================
# M-V8 E5 段2：自动化（三层点集整体替换）
# ======================================================================

def _apply_add_bus(score: Score, c: EditCommand) -> str | None:
    """value = {"name"?, "volume"?, "pan"?}——新增混音总线（E5 段2 附：Send 前置）。
    缺省名自动编号 bus1、bus2…；master 为隐式总线（不可新增/占用）。"""

    v = c.value if isinstance(c.value, dict) else {}
    name = str(v.get("name") or "").strip()
    existing = {b.name for b in getattr(score, "buses", []) or []}
    if not name:
        i = 1
        while f"bus{i}" in existing:
            i += 1
        name = f"bus{i}"
    if name == "master":
        return "master 为隐式总线，不能新增同名总线"
    if name in existing:
        return f"总线已存在：{name!r}"
    bus = Bus(name=name)
    for key, lo, hi in (("volume", 0.0, 2.0), ("pan", -1.0, 1.0)):
        val = v.get(key)
        if val is None:
            continue
        try:
            f = float(val)
        except (TypeError, ValueError):
            return f"add_bus {key} 非法：{val!r}"
        if not (lo <= f <= hi):
            return f"add_bus {key} 越界（{lo}~{hi}）：{f}"
        setattr(bus, key, f)
    score.buses.append(bus)
    return None


def _apply_remove_bus(score: Score, c: EditCommand) -> str | None:
    """value = {"name": str}——移除总线；仍被轨道路由（track.bus）或 Send 引用时拒绝。"""

    v = c.value if isinstance(c.value, dict) else {}
    name = str(v.get("name") or "").strip()
    hit = next((b for b in getattr(score, "buses", []) or [] if b.name == name), None)
    if hit is None:
        return f"总线不存在：{name!r}"
    for t in score.tracks:
        if str(getattr(t, "bus", "master") or "master") == name:
            return f"总线被轨道路由引用（{t.name!r}）——先改 track.bus"
        if name in (getattr(t, "sends", None) or {}):
            return f"总线被 Send 引用（{t.name!r}）——先移除 Send"
    score.buses.remove(hit)
    return None


def _apply_set_bus_mix(score: Score, c: EditCommand) -> str | None:
    """value = {name | bus | ref, volume?, pan?, mute?}——设置普通总线或 master。

    先校验全部字段，再统一落值。``volume`` / ``pan`` 接受数值，``mute`` 必须是
    真正的布尔值；修改项至少给一个。``master`` 是 ``score.master`` 的隐式路由，
    不出现在 ``score.buses`` 中。
    """

    v = c.value
    if not isinstance(v, dict):
        return "set_bus_mix value 需 {name|bus|ref, volume?, pan?, mute?}"
    known = ("name", "bus", "ref", "volume", "pan", "mute")
    for key in v:
        if key not in known:
            return f"set_bus_mix 未知键：{key!r}（可用：{', '.join(known)}）"

    supplied_names = [
        str(v[key]).strip()
        for key in ("name", "bus", "ref")
        if key in v and v[key] is not None
    ]
    if not supplied_names:
        return "set_bus_mix 需要 name（兼容别名 bus / ref）"
    name = supplied_names[0]
    if not name:
        return "set_bus_mix name 不能为空"
    if any(candidate != name for candidate in supplied_names[1:]):
        return "set_bus_mix name / bus / ref 不一致"

    if name == "master":
        target = getattr(score, "master", None)
        if target is None:
            return "master 不存在"
    else:
        target = next(
            (bus for bus in (getattr(score, "buses", None) or []) if bus.name == name),
            None,
        )
        if target is None:
            available = ["master", *sorted(bus.name for bus in (getattr(score, "buses", None) or []))]
            return f"未知总线：{name!r}（可用：{', '.join(available)}）"

    mod_keys = ("volume", "pan", "mute")
    if not any(key in v for key in mod_keys):
        return "set_bus_mix 至少需要 volume / pan / mute 之一"

    patch: dict[str, float | bool] = {}
    for key, lo, hi in (("volume", 0.0, 2.0), ("pan", -1.0, 1.0)):
        if key not in v:
            continue
        raw = v[key]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return f"set_bus_mix {key} 非法：{raw!r}"
        value = float(raw)
        if not (lo <= value <= hi):
            return f"set_bus_mix {key} 越界（{lo}~{hi}）：{value}"
        patch[key] = round(value, 4)
    if "mute" in v:
        if not isinstance(v["mute"], bool):
            return f"set_bus_mix mute 非法：{v['mute']!r}"
        patch["mute"] = v["mute"]

    if "volume" in patch:
        target.volume = float(patch["volume"])
    if "pan" in patch:
        target.pan = float(patch["pan"])
    if "mute" in patch:
        # Bus currently has no persisted mute field (ADR-0005 schema); keep the
        # live object compatible with score_to_graph()'s getattr-based read.
        target.mute = bool(patch["mute"])
    return None



def _apply_remove_track(score: Score, c: EditCommand) -> str | None:
    """track = 索引；删轨并同步清理引用（该轨 track 层书签；文件夹变空时连 folder 书签）。"""
    track = score.tracks[c.track]
    name = track.name
    folder = getattr(track, "folder", "") or ""
    score.tracks.pop(c.track)
    removed_i = c.track
    _remap_part_link_tracks(score, lambda old_i: None if old_i == removed_i
                            else (old_i if old_i < removed_i else old_i - 1))
    if score.bookmarks:
        folders_after = {t.folder for t in score.tracks if getattr(t, "folder", "")}
        score.bookmarks = [
            bm for bm in score.bookmarks
            if not (bm.scope == "track" and bm.ref == name)
            and not (bm.scope == "folder" and folder and bm.ref == folder and folder not in folders_after)
        ]
    return None


def _apply_rename_track(score: Score, track, c: EditCommand) -> str | None:
    """value = {"name": str} 或字符串；重名拒绝；同步更新该轨 track 层书签 ref。"""
    v = c.value
    name = v.get("name") if isinstance(v, dict) else v
    if name is None:
        return "rename_track value 需 {name} 或字符串"
    name = str(name).strip()
    if not name:
        return "rename_track 名称不能为空"
    if len(name) > 64:
        return "rename_track 名称过长（≤64 字符）"
    if name == track.name:
        return None
    if any(t is not track and t.name == name for t in score.tracks):
        return f"rename_track 名称已存在：{name!r}"
    old = track.name
    track.name = name
    for bm in score.bookmarks:
        if bm.scope == "track" and bm.ref == old:
            bm.ref = name
    return None



def _apply_set_folder_mix(score: Score, c: EditCommand) -> str | None:
    """value = {folder, volume?, mute?, solo?}；volume 0~2 钳制；mute/solo bool。

    条目缺省 {volume:1.0, mute:false, solo:false, automation:{}}；文件夹名为键（与轨道 folder 归属同词）。"""
    v = c.value if isinstance(c.value, dict) else {}
    name = str(v.get("folder") or "").strip()
    if not name:
        return "set_folder_mix 需 {folder: 名称}"
    if len(name) > 64:
        return "set_folder_mix 文件夹名过长（≤64）"
    folders = getattr(score, "folders", None)
    if not isinstance(folders, dict):
        folders = {}
    entry = folders.get(name)
    if not isinstance(entry, dict):
        entry = {"volume": 1.0, "mute": False, "solo": False, "automation": {}}
    if v.get("volume") is not None:
        try:
            vol = float(v["volume"])
        except (TypeError, ValueError):
            return f"set_folder_mix volume 非法：{v.get('volume')!r}"
        entry["volume"] = max(0.0, min(2.0, vol))
    if "mute" in v:
        entry["mute"] = bool(v["mute"])
    if "solo" in v:
        entry["solo"] = bool(v["solo"])
    folders[name] = entry
    score.folders = folders
    return None


def _lane_next_id(lanes: list) -> str:
    used = {str(l.get("id") or "") for l in lanes if isinstance(l, dict)}
    k = 1
    while f"l{k}" in used:
        k += 1
    return f"l{k}"


def _materialize_lanes(track: Track) -> None:
    """首次显式管理（加/删道）时把 automation dict 现存键**全量**物化为 lanes（volume/pan 在前）。

    此后以 lanes 为准（求值范围 = lanes；曲线数据保留在 dict 中——「移除即失活」天然非破坏）。"""
    if getattr(track, "lanes", None) is not None:
        return
    auto = track.automation or {}
    keys = sorted(auto.keys(), key=lambda k: (0 if k == "volume" else 1 if k == "pan" else 2, str(k)))
    track.lanes = [{"id": f"l{i}", "param": str(k)} for i, k in enumerate(keys, start=1)]


def _apply_add_lane(score: Score, track: Track, c: EditCommand) -> str | None:
    """value = {param, name?}；param 须 ∈ 注册表 automation 域（automatable）；重复绑定拒绝。

    首次显式管理 → 先物化现存键（见 _materialize_lanes）；被拒时零副作用（不提前物化）。"""
    v = c.value if isinstance(c.value, dict) else {}
    param = str(v.get("param") or "").strip()
    allowed = [s.id for s in curve_specs().values() if s.automatable]
    if param not in allowed:
        return f"add_lane 未知/不可自动化参数：{param!r}（可用：{allowed}）"
    lanes = track.lanes
    if lanes is None:
        if param in {str(k) for k in (track.automation or {})}:
            return f"add_lane 重复绑定：{param!r} 已在道中"
        _materialize_lanes(track)
        lanes = track.lanes or []
    if any(str(l.get("param")) == param for l in lanes):
        return f"add_lane 重复绑定：{param!r} 已在道中"
    entry: dict = {"id": _lane_next_id(lanes), "param": param}
    name = str(v.get("name") or "").strip()
    if name:
        entry["name"] = name[:64]
    lanes.append(entry)
    track.lanes = lanes
    return None


def _apply_remove_lane(score: Score, track: Track, c: EditCommand) -> str | None:
    """value = {id} 或 {param}；从 lanes 移除即**失活**（曲线数据保留在 automation dict，非破坏）。

    未找到时零副作用（不提前物化）。"""
    v = c.value if isinstance(c.value, dict) else {}
    key = str(v.get("id") or v.get("param") or "").strip()
    if not key:
        return "remove_lane 需 {id} 或 {param}"
    lanes = track.lanes
    if lanes is None:
        # 物化形态预览（不落盘）：未管理时 id 与 param 同词（volume/pan/…），命中才物化
        if not any(str(k) == key for k in (track.automation or {})):
            return f"remove_lane 未找到道：{key!r}"
        _materialize_lanes(track)
        lanes = track.lanes or []
    for i, l in enumerate(lanes):
        if isinstance(l, dict) and (str(l.get("id")) == key or str(l.get("param")) == key):
            del lanes[i]
            track.lanes = lanes
            return None
    return f"remove_lane 未找到道：{key!r}"


def _apply_add_track(score: Score, c: EditCommand) -> str | None:
    """value = {name?, folder?, at?, unique?}；插入一条空白 MIDI 轨（手绘/编辑/转谱进工程共用）。

    - name 缺省 = 「轨道 N」（N = 现轨数 + 1）
    - unique 缺省 true：与现有轨重名 → 自动加序号（2, 3, …）；
      unique=false：允许重名（「转谱进工程」原始轨「与源同名」场景）
    - at：插入位置（0..len；缺省=末尾追加）——「排在源轨正下方」用
    - folder 可选：组织层文件夹归属（单层；空 = 无归属）
    """
    v = c.value if isinstance(c.value, dict) else {}
    name = str(v.get("name") or "").strip() or f"轨道 {len(score.tracks) + 1}"
    if len(name) > 64:
        return "add_track 名称过长（≤64 字符）"
    if bool(v.get("unique", True)):
        existing = {t.name for t in score.tracks}
        base, i = name, 2
        while name in existing:
            name = f"{base} {i}"
            i += 1
    at_raw = v.get("at")
    if at_raw is None:
        at = len(score.tracks)
    else:
        try:
            at = int(at_raw)
        except (TypeError, ValueError):
            return f"add_track at 非法：{at_raw!r}"
        if not (0 <= at <= len(score.tracks)):
            return f"add_track at 越界：{at}（允许 0..{len(score.tracks)}）"
    tr = Track(name=name)
    folder = str(v.get("folder") or "").strip()
    if folder:
        tr.folder = folder[:64]
    score.tracks.insert(at, tr)
    _remap_part_link_tracks(score, lambda old_i: old_i if old_i < at else old_i + 1)
    ensure_parts(score)  # S3.1：新轨也带默认 Part
    return None


def _apply_duplicate_track(score: Score, c: EditCommand) -> str | None:
    """复制整轨（含 Part/音源/效果/道/混音）；副轨不继承冻结缓存或关联组。"""
    source = score.tracks[c.track]
    if str(getattr(source, "kind", "midi") or "midi") != "midi":
        return "duplicate_track 目前只支持 MIDI 轨"
    ensure_parts(score)
    cloned = copy.deepcopy(source)
    base = source.name or f"轨道 {c.track + 1}"
    existing = {str(t.name) for t in score.tracks}
    suffix = " copy"
    name = base[:64 - len(suffix)] + suffix
    number = 2
    while name in existing:
        suffix = f" copy {number}"
        name = base[:64 - len(suffix)] + suffix
        number += 1
    cloned.name = name
    cloned.freeze = None  # 冻结缓存归原轨所有；副本从音符和音源配置独立渲染。
    for part in cloned.parts or []:
        part.id = _new_part_id(cloned)
    _sync_parts(cloned)
    at = c.track + 1
    score.tracks.insert(at, cloned)
    _remap_part_link_tracks(score, lambda old_i: old_i if old_i < at else old_i + 1)
    return None

