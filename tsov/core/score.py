"""核心数据模型：Effect / Instrument / Track / Score / KeyCandidate（ADR-0005，schema 冻结）。

字段名与类型严格按 ADR-0005；追加的 to_dict / from_dict 仅为 JSON 落盘镜像服务。

v0.2 批C2 增补（additive + 缺省旧数据同构）：
- Track.lanes（道实体）——见 docs/tasks/v0.2/v0.2-单轨工作台与道系统v2-设计-2026-10-08.md §3.1；
  None=未管理（旧数据同构）/ []=已管理且清空 / 列表=显式道（求值范围以此为准）。
- combine 口：道条目预留 combine="absolute" 缺省字段（他档不实现）。
- Score.folders（文件夹层 v1：音量乘子 + mute/solo + automation，VCA 式不动路由）——见同设计件 §3.4。

批L L1-3/L1-4 增补（additive + 缺省旧数据同构）：
- Instrument.params（VST3 参数 diff，{参数名: 归一 0..1}；SF2/SFZ 轨忽略）
- Instrument.preset（VST3 预设引用 {"kind": "vstpreset|fxp|state", "path": …}；相对路径=工程内）
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field, fields, is_dataclass, replace

from .notes import Note


def _asdict_value(value):
    """Copy model fields while converting nested dataclasses like asdict did."""
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _asdict_value(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, dict):
        return type(value)((_asdict_value(key), _asdict_value(item)) for key, item in value.items())
    if isinstance(value, list):
        return [_asdict_value(item) for item in value]
    if isinstance(value, tuple) and hasattr(value, "_fields"):
        return type(value)(*(_asdict_value(item) for item in value))
    if isinstance(value, tuple):
        return tuple(_asdict_value(item) for item in value)
    return copy.deepcopy(value)


def _item_to_dict(value):
    """Accept model objects and legacy dict-shaped values in model collections."""
    if isinstance(value, dict):
        return _asdict_value(value)
    return value.to_dict()


def parse_time_signature(sig: str | None) -> tuple[int, int]:
    """'6/8' → (6, 8)；非法/缺省 → (4, 4)（M-V6：Score.time_signature 的统一解析口径，MIDI 导出/工具共用）。"""
    try:
        num_s, den_s = str(sig or "").split("/", 1)
        num, den = int(num_s), int(den_s)
    except (ValueError, AttributeError):
        return 4, 4
    if not (1 <= num <= 16) or den not in (1, 2, 4, 8, 16):
        return 4, 4
    return num, den


def _audio_clip_id(file: str, start: float, src_offset: float) -> str:
    """旧形态（{file, offset}）迁移时派生确定性 clip id（同输入 → 同 id，跨加载稳定）。"""
    import hashlib

    blob = f"{file}|{start:.6f}|{src_offset:.6f}".encode("utf-8")
    return "c" + hashlib.sha1(blob).hexdigest()[:7]


def normalize_audio_clips(audio: dict | None) -> list[dict]:
    """Track.audio → 规范化 clip 列表（M-V8 E6 音频编辑刀）。

    - 新形态 ``{"clips": [...]}``：逐条补齐缺省字段（数值化；clip_id 缺失时按内容派生）。
    - 旧形态 ``{"file": …, "offset": …}``（E2 第一刀单 clip/轨）：迁移为单 clip
      ``{src_offset: 0, src_len: None, stretch: 1, fade_in: 0, fade_out: 0}``。
    - ``src_len=None`` 语义 =「到文件尾」——core 层不读文件，实际时长由渲染层按文件截断。
    - 空/未知 → []。
    """
    a = dict(audio or {})
    raw = a.get("clips")
    out: list[dict] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            src_len = item.get("src_len")
            clip = {
                "clip_id": str(item.get("clip_id") or ""),
                "file": str(item.get("file") or ""),
                "start": float(item.get("start") or 0.0),
                "src_offset": float(item.get("src_offset") or 0.0),
                "src_len": None if src_len is None else float(src_len),
                "stretch": float(item["stretch"]) if item.get("stretch") is not None else 1.0,
                "fade_in": float(item.get("fade_in") or 0.0),
                "fade_out": float(item.get("fade_out") or 0.0),
            }
            if not clip["clip_id"]:
                clip["clip_id"] = _audio_clip_id(clip["file"], clip["start"], clip["src_offset"])
            out.append(clip)
        return out
    rel = str(a.get("file") or "")
    if rel:
        start = float(a.get("offset") or 0.0)
        out.append(
            {
                "clip_id": _audio_clip_id(rel, start, 0.0),
                "file": rel,
                "start": start,
                "src_offset": 0.0,
                "src_len": None,
                "stretch": 1.0,
                "fade_in": 0.0,
                "fade_out": 0.0,
            }
        )
    return out


@dataclass
class Effect:
    type: str  # "reverb" / "compressor" / ...
    params: dict = field(default_factory=dict)  # 参数表

    def to_dict(self) -> dict:
        return {"type": self.type, "params": _asdict_value(self.params)}

    @classmethod
    def from_dict(cls, data: dict) -> "Effect":
        return cls(**data)


@dataclass
class Instrument:
    backend: str = "fluidsynth"  # "fluidsynth" / "kontakt" / ...
    program: str = ""  # 音色/预设标识
    volume: float = 1.0
    effects: list[Effect] = field(default_factory=list)  # 效果器链（第一版可为空）
    # ---- 批L L1-3/L1-4（additive；SF2/SFZ 轨忽略）----
    params: dict = field(default_factory=dict)  # VST3 参数 diff：{参数名: 归一 0..1}（预设之上叠加）
    preset: dict | None = None  # VST3 预设引用：{"kind": "vstpreset|fxp|state", "path": "工程内相对路径或绝对路径"}
    # ---- S4.1（additive）：全局音源库稳定 id（VST3 class id / SFZ/SF2 内容哈希）----
    source_id: str = ""
    # ---- S4.2（additive）：SF2 轨级 soundfont 覆盖（空 = 沿用工程/引擎默认）----
    soundfont: str = ""

    def to_dict(self) -> dict:
        return {
            "backend": self.backend,
            "program": self.program,
            "volume": self.volume,
            "effects": [_item_to_dict(effect) for effect in self.effects],
            "params": _asdict_value(self.params),
            "preset": _asdict_value(self.preset),
            "source_id": self.source_id,
            "soundfont": self.soundfont,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Instrument":
        return cls(
            backend=data["backend"],
            program=data["program"],
            volume=data["volume"],
            effects=[Effect.from_dict(e) for e in data["effects"]],
            params=dict(data.get("params") or {}),
            preset=dict(data["preset"]) if data.get("preset") else None,
            source_id=str(data.get("source_id") or ""),
            soundfont=str(data.get("soundfont") or ""),
        )


@dataclass
class Part:
    """片段（S3.1 P1 拥有型 Part）：一段可移动/复制/循环延伸的音符块。

    - ``start`` / ``length``：时间线秒；notes 为 **part-local** 时间（0 = part 起点）。
    - 默认迁移 Part start=0，此时 local == absolute，旧 Track.notes 与 part.notes 可共享同一列表。
    - ``id`` 在 track 内唯一；持久化时写入 ``Track.parts``。
    """

    id: str
    start: float = 0.0
    length: float = 0.0
    notes: list[Note] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "start": self.start,
            "length": self.length,
            "notes": [note.to_dict() for note in self.notes],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Part":
        return cls(
            id=str(data.get("id") or ""),
            start=float(data.get("start") or 0.0),
            length=float(data.get("length") or 0.0),
            notes=[Note.from_dict(n) for n in data.get("notes") or []],
        )


@dataclass
class Track:
    name: str = ""
    instrument: Instrument = field(default_factory=Instrument)
    notes: list[Note] = field(default_factory=list)
    # ---- M-V4 混音字段（ADR-0005 向后兼容增补；缺省值与旧数据行为一致）----
    bus: str = "master"          # 汇入哪条总线（Score.buses 的 name；未知/缺省 = master）
    pan: float = 0.0             # -1 全左 .. +1 全右（线性平衡律：对侧衰减）
    mute: bool = False
    solo: bool = False
    automation: dict = field(default_factory=dict)  # {"volume": [[t, 倍率], ...], "pan": [[t, -1..1], ...]}
    # ---- M-V8 E1：组织层文件夹归属（单层，向后兼容增补；与总线「混音路由」解耦）----
    folder: str = ""             # 空 = 不在任何文件夹
    # ---- M-V8 E2：音频轨（additive；kind="midi" 时与旧数据完全同构）----
    kind: str = "midi"           # "midi" | "audio"
    audio: dict = field(default_factory=dict)  # 音频轨元数据：{"file": "audio/xxx.flac", "offset": 0.0}（工程内相对路径；第一刀单 clip/轨）
    # ---- M-V8 E5：Send 支路（additive；post-fader × 量 → 汇入目标总线缓冲）----
    sends: dict = field(default_factory=dict)  # {总线名: 量 0~1}；缺省空 dict = 无支路（旧数据完全同构）
    # ---- v0.2 批C2（工作台 v2）：自动化道实体（additive；设计件 §3.1）----
    # None = 未显式管理（求值/UI 派生隐含道 = 现状等价）；[] = 已管理且清空（道全部失活）；
    # [{"id": "l1", "param": "volume"[, "name"]}, …] = 显式道列表（求值范围以此为准；
    # 曲线数据仍保留在 automation dict 中，非破坏——移除道即失活，重绑即复活）
    lanes: list[dict] | None = None
    # ---- S3.1 P1：拥有型片段（additive；None=旧平铺 notes 未迁移）----
    parts: list[Part] | None = None
    # ---- P83（additive）：显式冻结状态；None=未冻结 ----
    # {asset_id, content_hash, sample_rate, length, rendered_at}
    freeze: dict | None = None

    def __post_init__(self) -> None:
        # 直接构造 Track(parts=...)、未给 notes 时，旧读侧从 Part 展开；
        # 单默认 Part（start==0）保持共享同一列表引用（否则空轨时 not self.notes 为真
        # 会新建空列表切断别名，导致原地写 track.notes 全部静默丢失 —— P93）。
        if self.parts is not None and not self.notes:
            if len(self.parts) == 1 and float(self.parts[0].start) == 0.0:
                self.notes = self.parts[0].notes
            else:
                self.notes = self.flat_notes()

    def to_dict(self) -> dict:
        # Avoid asdict(self), which recursively serializes notes and every
        # nested model before the legacy flat-note/part representation replaces
        # those values below. Keep declared field order for score.json diffs.
        return {
            "name": self.name,
            "instrument": self.instrument.to_dict(),
            "notes": [note.to_dict() for note in
                      (self.flat_notes() if self.parts is not None else self.notes)],
            "bus": self.bus,
            "pan": self.pan,
            "mute": self.mute,
            "solo": self.solo,
            "automation": _asdict_value(self.automation),
            "folder": self.folder,
            "kind": self.kind,
            "audio": _asdict_value(self.audio),
            "sends": _asdict_value(self.sends),
            "lanes": _asdict_value(self.lanes),
            "parts": [part.to_dict() for part in self.parts] if self.parts is not None else None,
            "freeze": _asdict_value(self.freeze),
        }

    def flat_notes(self) -> list[Note]:
        """把 parts 展开成绝对时间 notes（旧代码/旧读侧兼容）。"""
        if self.parts is None:
            return list(self.notes)
        out: list[Note] = []
        for part in self.parts:
            for note in part.notes:
                if part.start == 0.0:
                    out.append(note)
                else:
                    out.append(replace(note, start=note.start + part.start,
                                       end=note.end + part.start))
        return out

    def assign_notes(self, notes: list[Note]) -> None:
        """替换平铺 notes，并同步默认 Part（S3.1 兼容旧编辑路径）。"""
        self.notes = notes
        if self.parts is not None and len(self.parts) == 1 and float(self.parts[0].start) == 0.0:
            self.parts[0].notes = notes
            self.parts[0].length = max((float(n.end) for n in notes), default=0.0)

    def sync_default_part_length(self) -> None:
        """原地修改 notes 后同步单默认 Part 引用与 length（只增不缩，保留用户显式加长）。"""
        if self.parts is not None and len(self.parts) == 1 and float(self.parts[0].start) == 0.0:
            if self.parts[0].notes is not self.notes:
                self.parts[0].notes = self.notes
            max_end = max((float(n.end) for n in self.notes), default=0.0)
            if max_end > float(self.parts[0].length):
                self.parts[0].length = round(max_end, 6)

    @classmethod
    def from_dict(cls, data: dict) -> "Track":
        lanes_raw = data.get("lanes")
        parts_raw = data.get("parts")
        parts: list[Part] | None = None
        if isinstance(parts_raw, list):
            parts = [Part.from_dict(p) for p in parts_raw if isinstance(p, dict)]
            if len(parts) == 1 and parts[0].start == 0.0:
                # 默认 Part：local == absolute，保持旧代码对同一 notes 列表的原地编辑
                notes = parts[0].notes
            else:
                notes = []
                for part in parts:
                    for note in part.notes:
                        notes.append(note if part.start == 0.0 else replace(
                            note, start=note.start + part.start, end=note.end + part.start))
        else:
            notes = [Note.from_dict(n) for n in data["notes"]]
        return cls(
            name=data["name"],
            instrument=Instrument.from_dict(data["instrument"]),
            notes=notes,
            bus=data.get("bus", "master") or "master",
            pan=float(data["pan"]) if data.get("pan") is not None else 0.0,
            mute=bool(data.get("mute", False)),
            solo=bool(data.get("solo", False)),
            automation=dict(data.get("automation") or {}),
            folder=str(data.get("folder") or ""),
            kind=str(data.get("kind") or "midi"),
            audio=dict(data.get("audio") or {}),
            sends={str(k): float(v) for k, v in (data.get("sends") or {}).items()},
            lanes=([dict(x) for x in lanes_raw if isinstance(x, dict)] if isinstance(lanes_raw, list) else None),
            parts=parts,
            freeze=(dict(data["freeze"]) if isinstance(data.get("freeze"), dict) else None),
        )

    def audio_clips(self) -> list[dict]:
        """规范化音频 clip 列表（M-V8 E6；兼容第一刀 {file, offset} 单字段形态）。"""
        return normalize_audio_clips(self.audio)


@dataclass
class Bus:
    """混音总线（M-V4）：若干 track 的汇聚点，经总线处理（volume/pan/mute/automation）后进 master。"""

    name: str = "master"
    volume: float = 1.0
    pan: float = 0.0
    mute: bool = False
    automation: dict = field(default_factory=dict)
    # ---- M-V8 E5：总线效果链（additive；处理序 效果 → 音量/automation → 声像）----
    effects: list[Effect] = field(default_factory=list)  # master 同 Bus 类，一并可用

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "volume": self.volume,
            "pan": self.pan,
            "mute": self.mute,
            "automation": _asdict_value(self.automation),
            "effects": [_item_to_dict(effect) for effect in self.effects],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Bus":
        return cls(
            name=data.get("name", "master") or "master",
            volume=float(data["volume"]) if data.get("volume") is not None else 1.0,
            pan=float(data["pan"]) if data.get("pan") is not None else 0.0,
            mute=bool(data.get("mute", False)),
            automation=dict(data.get("automation") or {}),
            effects=[Effect.from_dict(e) for e in data.get("effects") or []],
        )


@dataclass
class KeyCandidate:
    key: str  # 如 "C major" / "a minor"
    confidence: float  # 0-1

    def to_dict(self) -> dict:
        return {"key": self.key, "confidence": self.confidence}

    @classmethod
    def from_dict(cls, data: dict) -> "KeyCandidate":
        return cls(**data)


@dataclass
class Bookmark:
    """书签（M-V8 E1）：三层作用域的**结构数据**（段轨转正）。

    - scope: "project"（乐段/记号）| "folder"（文件夹层）| "track"（轨道层）
    - ref: folder/track 作用域的目标名（project 作用域 = 空串）
    - kind: "section"（区间，end 必填）| "mark"（时间点记号）
    - start / end: 秒；label: 显示名；color: 可选配色（前端缺省派色）
    """

    scope: str = "project"
    ref: str = ""
    kind: str = "mark"
    start: float = 0.0
    end: float | None = None
    label: str = ""
    color: str = ""

    def to_dict(self) -> dict:
        return {
            "scope": self.scope,
            "ref": self.ref,
            "kind": self.kind,
            "start": self.start,
            "end": self.end,
            "label": self.label,
            "color": self.color,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Bookmark":
        return cls(
            scope=str(data.get("scope") or "project"),
            ref=str(data.get("ref") or ""),
            kind=str(data.get("kind") or "mark"),
            start=float(data.get("start") or 0.0),
            end=float(data["end"]) if data.get("end") is not None else None,
            label=str(data.get("label") or ""),
            color=str(data.get("color") or ""),
        )


@dataclass
class Score:
    title: str = ""
    tempo: float = 120.0  # BPM
    time_signature: str = "4/4"  # 拍号（M-V6 增补，缺省 4/4；形如 "6/8"/"3/4"，向后兼容）
    key_candidates: list[KeyCandidate] = field(default_factory=list)  # 调性候选分布 {key, confidence}
    tracks: list[Track] = field(default_factory=list)
    meta: dict = field(default_factory=dict)  # 生成元信息（run-id / 时间 / 来源）
    # ---- M-V4 混音字段（向后兼容增补）----
    buses: list[Bus] = field(default_factory=list)  # 附加总线（master 隐式存在，不列在这里）
    master: Bus = field(default_factory=lambda: Bus(name="master"))
    # ---- M-V8 E1 字段（向后兼容增补）----
    bookmarks: list[Bookmark] = field(default_factory=list)  # 书签（项目/文件夹/轨道三层，段轨转正）
    # ---- v0.2 批C2（工作台 v2，F6）：文件夹层混音（additive；设计件 §3.4）----
    # {名称: {"volume": 1.0, "mute": false, "solo": false, "automation": {}}}；缺省 {} = 旧数据同构。
    # VCA 式：音量乘子 × 文件夹 automation 曲线（乘性级联）；mute/solo 作用于成员轨；**不改路由**。
    folders: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "tempo": self.tempo,
            "time_signature": self.time_signature,
            "key_candidates": [_item_to_dict(candidate) for candidate in self.key_candidates],
            "tracks": [track.to_dict() for track in self.tracks],
            "meta": _asdict_value(self.meta),
            "buses": [_item_to_dict(bus) for bus in self.buses],
            "master": _item_to_dict(self.master),
            "bookmarks": [_item_to_dict(bookmark) for bookmark in self.bookmarks],
            "folders": _asdict_value(self.folders),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Score":
        return cls(
            title=data["title"],
            tempo=data["tempo"],
            time_signature=data.get("time_signature") or "4/4",
            key_candidates=[KeyCandidate.from_dict(k) for k in data["key_candidates"]],
            tracks=[Track.from_dict(t) for t in data["tracks"]],
            meta=data["meta"],
            buses=[Bus.from_dict(b) for b in data.get("buses") or []],
            master=Bus.from_dict(data["master"]) if data.get("master") else Bus(name="master"),
            bookmarks=[Bookmark.from_dict(b) for b in data.get("bookmarks") or []],
            folders=dict(data.get("folders") or {}),
        )


SCHEMA_VERSION = 2


def _part_id(track: Track, index: int) -> str:
    """默认 Part 的确定性 id（同轨同序跨加载稳定）。"""
    import hashlib

    blob = f"{index}|{track.name}".encode("utf-8")
    return "p" + hashlib.sha1(blob).hexdigest()[:8]


def ensure_parts(score: Score) -> bool:
    """旧 score → 每轨一个默认 Part；幂等；写 schema_version=2。

    返回是否发生了结构迁移。默认 Part 的 notes 与 Track.notes 共享同一列表，
    因此在 S3.2 命令层落地前，旧编辑路径仍能保持一致（part.start=0 时 local==absolute）。
    """
    changed = False
    for index, track in enumerate(score.tracks):
        if track.parts is not None:
            continue
        length = max((float(n.end) for n in track.notes), default=0.0)
        track.parts = [Part(id=_part_id(track, index), start=0.0, length=length, notes=track.notes)]
        changed = True
    if score.meta.get("schema_version") != SCHEMA_VERSION:
        score.meta["schema_version"] = SCHEMA_VERSION
        changed = True
    return changed


def needs_parts_migration(data: dict) -> bool:
    """JSON 层判断：旧平铺 tracks 尚无 parts，或 schema_version < 2。"""
    if not isinstance(data, dict):
        return False
    meta = data.get("meta")
    version = meta.get("schema_version") if isinstance(meta, dict) else None
    try:
        if version is not None and int(version) >= SCHEMA_VERSION:
            pass
        else:
            return True
    except (TypeError, ValueError):
        return True
    for track in data.get("tracks") or []:
        if not isinstance(track, dict) or track.get("parts") is None:
            return True
    return False
