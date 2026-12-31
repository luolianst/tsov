"""全局音源库（S4.1）：sources.json + 扫描 + 稳定 id + 缺失/relink。

设计口径（实时引擎任务书 S4）：
- **全局库**：本机 ``sources.json``（默认仓库根；``TSOV_SOURCES_PATH`` 可覆盖），
  不写入工程目录；路径/收藏/最近是**本机**状态。
- **稳定 id**：
  - VST3：外层条目含**目录 bundle** 与 **单文件 .vst3**（Windows 常见形态）两种。
    优先读取 ``Contents/Resources/moduleinfo.json`` 的 ``CID`` → ``vst3:<CID>``（移动不变）；
    无 moduleinfo 时：单文件用「文件名+大小」指纹 ``vst3:file:<hash16>``（跨目录移动仍可认亲），
    目录 bundle 退回路径指纹 ``vst3:path:<hash16>``（移动后无法自动认亲，需 relink）。
  - SFZ/SF2：文件内容 sha256 前 16 位 → ``sfz:<hash>`` / ``sf2:<hash>``（移动文件不变）。
- **增量扫描**：按 size+mtime 复用旧记录；内容变化/强制扫描才重算哈希。
- **缺失**：旧记录在扫描根下找不到 → ``missing=True`` 保留（供 relink），不静默删除。
- **relink**：显式把缺失记录绑到新路径；VST3 校验 class id，SFZ/SF2 校验内容哈希。

本模块只做数据/文件层，不依赖 FastAPI / host；mount 命令层与 UI 另行消费。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .core.atomic import write_json_atomic

SCHEMA_VERSION = 1
GLOBAL_FILE = "sources.json"
_REPO_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_ROOTS = [
    "C:/Program Files/Common Files/VST3",
    "D:/VST3",
    "D:/Sound source",
    "D:/VPO",
    "vendor/vst3",
    "vendor/soundfonts",
]

_KIND_BY_SUFFIX = {".vst3": "vst3", ".sfz": "sfz", ".sf2": "sf2", ".sf3": "sf2"}
_SFZ_KEY_RE = re.compile(r"(\w+)\s*=\s*")


def _sfz_sample_health(path: Path) -> tuple[int, int]:
    """SFZ 的 (可找到采样数, 总采样数)；用于同内容多副本时优先选完整包。

    sample= 值取到下一个 `key=` 之前（与 host/instrument._opcodes 一致），
    避免 VPO 的 '1st Violins' / 'Viola Section' 等带空格路径被截断而误判 0/N。
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0, 0
    present = total = 0
    for raw_line in text.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        matches = list(_SFZ_KEY_RE.finditer(line))
        for idx, match in enumerate(matches):
            if match.group(1).lower() != "sample":
                continue
            tail = line[match.end():]
            if tail.startswith('"') and '"' in tail[1:]:
                rel = tail[1:tail.index('"', 1)].strip()
            else:
                end = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
                rel = line[match.end():end].strip().strip('"').strip()
            if not rel:
                continue
            total += 1
            sample = (path.parent / rel.replace("\\", "/")).resolve()
            if sample.is_file():
                present += 1
    return present, total


class SourceError(RuntimeError):
    """音源库操作失败（可读信息，调用方转 HTTP 400 / 工具错误）。"""


def default_sources_path() -> Path:
    env = (os.environ.get("TSOV_SOURCES_PATH") or "").strip()
    if env:
        return Path(env)
    return _REPO_ROOT / GLOBAL_FILE


def _norm_path(path: str | Path) -> str:
    try:
        return str(Path(path).expanduser().resolve())
    except (OSError, RuntimeError):
        return str(path)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _clean_roots(roots: list[str] | tuple[str, ...]) -> list[str]:
    """去除空白项和等价重复路径，保留用户输入的首个路径文本。"""
    result: list[str] = []
    seen: set[str] = set()
    for raw in roots:
        value = str(raw or "").strip()
        if not value:
            continue
        key = os.path.normcase(os.path.normpath(value)).casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def _file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _vst3_meta(bundle: Path) -> tuple[str, str]:
    """bundle → (class_id, display_name)；moduleinfo 缺失/非法返回空串。"""
    candidates = (
        bundle / "Contents" / "Resources" / "moduleinfo.json",
        bundle / "Contents" / "moduleinfo.json",
        bundle / "moduleinfo.json",
    )
    for path in candidates:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # VST3 moduleinfo 常带尾随逗号，不强行 json.loads；CID 是固定 32 hex（或更长）
        m = re.search(r'"CID"\s*:\s*"([0-9A-Fa-f]+)"', text)
        cid = m.group(1).upper() if m else ""
        m2 = re.search(r'"Name"\s*:\s*"([^"]+)"', text)
        title = m2.group(1).strip() if m2 else ""
        if cid:
            return cid, title
    return "", ""


def _is_vst3_plugin(path: Path) -> bool:
    """外层 *.vst3 条目：目录 bundle 或单文件（Windows 单文件形态常见）。

    跳过 ``Contents/...`` 里的内层二进制——那是 bundle 内部实现，不是独立条目。
    """
    if path.suffix.lower() != ".vst3":
        return False
    if not (path.is_dir() or path.is_file()):
        return False
    return not any(part.lower() == "contents" for part in path.parts)


_EFFECT_NAME_HINTS = (
    "guitar rig",
    "neuralampmodeler",
    "neural amp modeler",
    "bx_",
    "harrison",
    "lindell",
    "tal-chorus",
    "surge xt effects",
    "dynomite",
)

_COLD_SILENT_HINTS = (
    ("mt-powerdrumkit", "免费版冷挂默认静音：需在插件界面点击 START 后才出声（可用 open_instrument_editor）"),
    ("mt power", "免费版冷挂默认静音：需在插件界面点击 START 后才出声（可用 open_instrument_editor）"),
    ("m-tron", "流式采样冷挂首遍可能衰减/静音：建议挂载预设或重渲热身"),
    ("kontakt", "空壳采样器：未载入音色库 state 前默认静音"),
    ("ssdsampler", "空壳鼓采样器：未载入鼓组 state 前默认静音"),
    ("bbc symphony", "空壳管弦采样器：未载入乐器 .state 预设前默认静音（须先 open_instrument_editor 选好声部存 .state 卡）"),
)

_SEARCH_ALIASES: tuple[tuple[str, str], ...] = (
    ("agml", "ample guitar m lite acoustic guitar martin steel string 木吉他 吉他"),
    ("abpl", "ample bass p lite electric bass 电贝斯 贝斯"),
    ("pianophysics", "finalencore acoustic piano upright grand 钢琴 原声钢琴"),
    ("bbc symphony", "spitfire bbc discover orchestra strings brass woodwinds percussion 管弦 弦乐"),
)


def _search_aliases_for(src: "Source") -> str:
    head = f"{src.name} {src.path}".lower()
    return " ".join(words for key, words in _SEARCH_ALIASES if key in head)


def infer_source_role(src: "Source") -> str:
    """推断音源条目角色：'effect'（效果插件）或 'instrument'（乐器/采样源）。"""
    if src.kind != "vst3":
        return "instrument"
    tags = {str(t).strip().lower() for t in (src.tags or []) if str(t).strip()}
    if "effect" in tags or "fx" in tags:
        return "effect"
    if "instrument" in tags:
        return "instrument"
    blob = f"{src.name} {Path(src.path).stem}".lower()
    if any(h in blob for h in _EFFECT_NAME_HINTS):
        return "effect"
    return "instrument"


def infer_source_trap(src: "Source") -> tuple[str, str] | None:
    """识别默认不可直响的音源陷阱，返回 (trap_code, hint) 或 None。"""
    nm = f"{src.name} {Path(src.path).stem}".lower()
    if src.kind == "sfz":
        if "ks-" in nm or "mod-wheel" in nm or "modwheel" in nm:
            return (
                "ks_or_modwheel",
                "需 Keyswitch 低音开关或 CC1 调制轮控制；直响请选 sustain / staccato / pizzicato 等常规版",
            )
        return None
    if src.kind == "vst3":
        for key, hint in _COLD_SILENT_HINTS:
            if key in nm:
                return ("cold_silent", hint)
    return None


def infer_sfz_advisory_from_path(path_or_name: str) -> dict | None:
    """只读派生 SFZ 声部切换点与音域建议（P103；不修改 sources.json schema）。"""
    nm = str(path_or_name or "").lower()
    if not nm:
        return None
    if "choir-mixed" in nm:
        return {
            "register_split_midi": 67,
            "register_split_note": "G4",
            "below_label": "男声合唱（<G4）",
            "above_label": "女声合唱（>=G4）",
            "note": (
                "混声合唱在 G4（MIDI 67）切换采样：<G4 为男声、>=G4 为女声；"
                "如需纯女声旋律请用 choir-FEMALE-sustain，纯男声请用 choir-MALE-sustain（本机未内置独唱人声）"
            ),
        }
    if "choir-female" in nm:
        return {
            "playable_midi_min": 60,
            "playable_midi_max": 84,
            "note": "女声合唱采样（非独唱人声；常用声域 C4–C6）",
        }
    if "choir-male" in nm:
        return {
            "playable_midi_min": 45,
            "playable_midi_max": 67,
            "note": "男声合唱采样（非独唱人声；常用声域 A2–G4）",
        }
    return None


def infer_source_advisory(src: "Source") -> dict | None:
    """为全局库条目派生只读声部/音域提示（目前覆盖 SFZ 合唱声部切换点）。"""
    if src.kind != "sfz":
        return None
    return infer_sfz_advisory_from_path(f"{src.name} {src.path}")


_VOCAL_QUERY_WORDS = ("vocal", "voice", "singer", "choir", "人声", "独唱", "合唱", "女声", "男声", "主唱")
_GUITAR_QUERY_WORDS = ("guitar", "吉他")


def infer_query_gap_hint(query: str, role: str, matched_items: list["Source"]) -> str | None:
    """当查询独唱人声或电吉他但本机缺独立直响乐器时，给出明确缺口与替代建议（P103）。"""
    q = str(query or "").strip().lower()
    if not q or str(role or "").strip().lower() == "effect":
        return None
    if any(w in q for w in _VOCAL_QUERY_WORDS):
        has_solo_vocal = any(
            infer_source_role(s) == "instrument"
            and "solo" in f"{s.name} {s.path}".lower()
            and any(k in f"{s.name} {s.path}".lower() for k in ("vocal", "voice", "singer", "choir"))
            for s in matched_items
        )
        if not has_solo_vocal:
            return (
                "本机当前未内置独唱人声（Solo Vocal）音源，仅含 VPO 合唱采样；"
                "注意 choir-MIXED-* 在 G4（MIDI 67）切换男/女声，纯女声请优先选 choir-FEMALE-sustain（C4–C6），"
                "纯男声请选 choir-MALE-sustain（A2–G4）"
            )
    if any(w in q for w in _GUITAR_QUERY_WORDS):
        is_electric = "electric" in q or "电吉他" in q
        has_direct_guitar = any(
            infer_source_role(s) == "instrument" and s.kind in ("vst3", "sfz")
            and (
                "guitar" in f"{s.name} {s.path}".lower()
                or (not is_electric and "agml" in f"{s.name} {s.path}".lower())
            )
            for s in matched_items
        )
        if not has_direct_guitar:
            return (
                "本机当前未内置独立电吉他采样或吉他 VSTi 乐器（Guitar Rig 7 / NeuralAmpModeler 属于效果器插件，"
                "需通过 fx(action='add') 挂载）；可暂用 GM guitar_clean / guitar_overdrive / guitar_distortion 配电吉他声部"
            )
    return None


@dataclass
class Source:
    id: str
    kind: str                         # vst3 / sfz / sf2
    name: str
    path: str                         # 绝对路径（本机）
    root: str = ""                    # 发现它的扫描根（相对/绝对原样）
    class_id: str = ""
    content_hash: str = ""
    size: int = 0
    mtime: float = 0.0
    missing: bool = False
    favorite: bool = False
    last_seen: float = 0.0
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Source":
        return cls(
            id=str(data.get("id") or ""),
            kind=str(data.get("kind") or ""),
            name=str(data.get("name") or ""),
            path=str(data.get("path") or ""),
            root=str(data.get("root") or ""),
            class_id=str(data.get("class_id") or ""),
            content_hash=str(data.get("content_hash") or ""),
            size=int(data.get("size") or 0),
            mtime=float(data.get("mtime") or 0.0),
            missing=bool(data.get("missing")),
            favorite=bool(data.get("favorite")),
            last_seen=float(data.get("last_seen") or 0.0),
            tags=[str(x) for x in (data.get("tags") or [])],
        )


class SourceLibrary:
    """本机全局音源库（读写 sources.json；不缓存扫描结果到模块全局）。"""

    def __init__(self, path: str | Path | None = None, roots: list[str] | None = None):
        self.path = Path(path) if path is not None else default_sources_path()
        self._roots_were_provided = roots is not None
        self.roots = _clean_roots(roots or [])
        self.sources: dict[str, Source] = {}
        self.recent: list[str] = []
        self.errors: list[str] = []
        self.last_scan: dict | None = None
        self.load()

    # ---- 持久化 ----

    def load(self) -> "SourceLibrary":
        data = _read_json(self.path)
        raw_roots = data.get("roots")
        if self._roots_were_provided:
            self.roots = _clean_roots(self.roots)
        elif isinstance(raw_roots, list):
            # [] 是用户明确清空后的合法状态；只有字段缺失时才使用内置默认值。
            self.roots = _clean_roots(raw_roots)
        else:
            self.roots = list(DEFAULT_ROOTS)
        self.sources = {}
        for item in data.get("sources") or []:
            if not isinstance(item, dict):
                continue
            src = Source.from_dict(item)
            if src.id:
                self.sources[src.id] = src
        self.recent = [str(x) for x in (data.get("recent") or []) if str(x) in self.sources]
        self.errors = [str(x) for x in (data.get("errors") or [])]
        raw_scan = data.get("last_scan")
        if isinstance(raw_scan, dict):
            try:
                self.last_scan = {
                    "added": max(0, int(raw_scan.get("added", 0))),
                    "updated": max(0, int(raw_scan.get("updated", 0))),
                    "missing": max(0, int(raw_scan.get("missing", 0))),
                    "total": max(0, int(raw_scan.get("total", 0))),
                    "errors": [str(x) for x in (raw_scan.get("errors") or [])],
                    "scanned_at": max(0.0, float(raw_scan.get("scanned_at", 0.0) or 0.0)),
                }
            except (TypeError, ValueError):
                self.last_scan = None
        else:
            self.last_scan = None
        return self

    def save(self) -> None:
        """原子写 sources.json（本机档；不含工程数据）。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "roots": list(self.roots),
            "sources": [self.sources[k].to_dict() for k in sorted(self.sources)],
            "recent": list(self.recent[:30]),
            "errors": list(self.errors[-50:]),
            "last_scan": dict(self.last_scan) if self.last_scan is not None else None,
        }
        write_json_atomic(self.path, payload, indent=1)

    # ---- 路径 / 查找 ----

    def _root_path(self, root: str) -> Path:
        p = Path(root)
        return p if p.is_absolute() else (_REPO_ROOT / p)

    def get(self, source_id: str) -> Source:
        src = self.sources.get(source_id)
        if src is None:
            raise SourceError(f"音源不存在：{source_id}")
        return src

    def search(self, query: str = "", kind: str | None = None,
               favorites_only: bool = False, limit: int = 200,
               role: str | None = None, include_traps: bool = True) -> list[Source]:
        q = str(query or "").strip().lower()
        role_norm = str(role or "").strip().lower()
        rows: list[Source] = []
        for src in self.sources.values():
            if kind and src.kind != kind:
                continue
            if role_norm and role_norm != "all" and infer_source_role(src) != role_norm:
                continue
            if not include_traps and infer_source_trap(src) is not None:
                continue
            if favorites_only and not src.favorite:
                continue
            blob = " ".join((src.name, src.path, src.class_id, " ".join(src.tags), _search_aliases_for(src))).lower()
            if q and q not in blob:
                continue
            rows.append(src)
        recent_rank = {sid: i for i, sid in enumerate(self.recent)}
        rows.sort(key=lambda s: (
            0 if s.favorite else 1,
            0 if not s.missing else 1,
            recent_rank.get(s.id, 9999),
            s.name.lower(),
            s.id,
        ))
        return rows[:max(0, int(limit))]

    def mark_recent(self, source_id: str) -> None:
        self.get(source_id)
        self.recent = [source_id] + [x for x in self.recent if x != source_id]
        self.recent = self.recent[:30]

    def set_favorite(self, source_id: str, on: bool = True) -> Source:
        src = self.get(source_id)
        src.favorite = bool(on)
        return src

    # ---- 扫描 ----

    def _discover(self, root: Path) -> list[tuple[str, Path]]:
        """发现 root 下的 vst3 bundle / sfz / sf2；返回 (kind, path)。"""
        found: list[tuple[str, Path]] = []
        if not root.is_dir():
            self.errors.append(f"扫描根不存在：{root}")
            return found
        try:
            entries = root.rglob("*")
            for path in entries:
                suffix = path.suffix.lower()
                kind = _KIND_BY_SUFFIX.get(suffix)
                if kind == "vst3":
                    if _is_vst3_plugin(path):
                        found.append(("vst3", path))
                elif kind in ("sfz", "sf2") and path.is_file():
                    found.append((kind, path))
        except OSError as exc:
            self.errors.append(f"扫描失败：{root}（{exc}）")
        return found

    def _identity(self, kind: str, path: Path, old: Source | None = None,
                  force: bool = False) -> tuple[str, str, str, int, float]:
        """返回 (id, class_id, content_hash, size, mtime)；能复用旧哈希时复用。"""
        st = path.stat()
        size, mtime = int(st.st_size), float(st.st_mtime)
        if (old is not None and not force and old.size == size
                and abs(old.mtime - mtime) < 1e-6 and old.id):
            # 只复用“内容身份”字段；名称/路径由调用方更新
            return old.id, old.class_id, old.content_hash, size, mtime
        if kind == "vst3":
            cid, title = _vst3_meta(path)
            name = title or path.stem
            if cid:
                return f"vst3:{cid.lower()}", cid, "", size, mtime
            if path.is_file():
                # 单文件 VST3 无 moduleinfo：用「文件名+大小」指纹（跨目录移动仍可认亲）
                digest = hashlib.sha1(
                    f"{path.name.lower()}:{size}".encode("utf-8")).hexdigest()[:16]
                return f"vst3:file-{digest}", "", "", size, mtime
            # 目录 bundle 无 moduleinfo：路径指纹兜底（同一路径稳定；移动后无法自动认亲）
            digest = hashlib.sha1(_norm_path(path).lower().encode("utf-8")).hexdigest()[:16]
            return f"vst3:path-{digest}", "", "", size, mtime
        digest = _file_hash(path)
        return f"{kind}:{digest[:16]}", "", digest, size, mtime

    def _display_name(self, kind: str, path: Path) -> str:
        if kind == "vst3":
            _cid, title = _vst3_meta(path)
            if title:
                return title
        return path.stem or path.name

    def scan(self, roots: list[str] | None = None, *, force: bool = False) -> dict:
        """增量扫描并原子落盘；返回统计（added/updated/missing/total/errors）。"""
        if roots is not None:
            self.roots = _clean_roots(roots)
        self.errors = []
        old_by_path = {_norm_path(s.path): s for s in self.sources.values()}
        old_by_id = dict(self.sources)
        discovered: dict[str, Source] = {}
        added = updated = 0
        for root_s in self.roots:
            root = self._root_path(root_s)
            for kind, path in self._discover(root):
                ap = _norm_path(path)
                old = old_by_path.get(ap)
                try:
                    sid, cid, chash, size, mtime = self._identity(kind, path, old, force)
                except OSError as exc:
                    self.errors.append(f"读取失败：{path}（{exc}）")
                    continue
                name = self._display_name(kind, path)
                if sid in discovered:
                    existing = discovered[sid]
                    # 同内容多副本（VPO 常见：extracted 目录缺采样、完整包在另一处）：
                    # SFZ 优先保留采样更完整的副本，避免库指向只会静音/报错的包。
                    if kind == "sfz":
                        latest_health = _sfz_sample_health(path)
                        existing_health = _sfz_sample_health(Path(existing.path))
                        better_health = latest_health[0] > existing_health[0]
                        ascii_tiebreak = (
                            latest_health[0] == existing_health[0]
                            and not existing.path.isascii()
                            and ap.isascii()
                        )
                        if better_health or ascii_tiebreak:
                            discovered[sid] = Source(
                                id=sid, kind=kind, name=name, path=ap, root=root_s,
                                class_id=cid, content_hash=chash, size=size, mtime=mtime,
                                missing=False, favorite=existing.favorite, last_seen=_now(),
                                tags=list(existing.tags),
                            )
                            reason = (
                                f"改用采样更完整的 {path}（{latest_health[0]}/{latest_health[1]}，原 {existing.path}）"
                                if better_health
                                else f"改用纯 ASCII 路径 {path}（原 {existing.path}）"
                            )
                            self.errors.append(f"重复音源 id {sid}：{reason}")
                            continue
                    # 同 class id 的多个安装：保留第一条，记录在 errors 便于排查
                    self.errors.append(f"重复音源 id {sid}：{path}（保留 {existing.path}）")
                    continue
                prior = old or old_by_id.get(sid)   # 同内容移动路径：id 不变，继承收藏
                if prior is None:
                    added += 1
                    src = Source(id=sid, kind=kind, name=name, path=ap, root=root_s,
                                 class_id=cid, content_hash=chash, size=size, mtime=mtime,
                                 last_seen=_now())
                else:
                    updated += 1
                    src = Source(id=sid, kind=kind, name=name, path=ap, root=root_s,
                                 class_id=cid, content_hash=chash, size=size, mtime=mtime,
                                 missing=False, favorite=prior.favorite, last_seen=_now(),
                                 tags=list(prior.tags))
                discovered[sid] = src
        # 保留未发现的旧记录并标 missing（不删；供 relink）
        for sid, old in self.sources.items():
            if sid not in discovered:
                old.missing = True
                old.last_seen = old.last_seen or _now()
                discovered[sid] = old
        self.sources = discovered
        self.recent = [x for x in self.recent if x in self.sources]
        missing = sum(1 for s in self.sources.values() if s.missing)
        result = {
            "added": added, "updated": updated, "missing": missing,
            "total": len(self.sources), "errors": list(self.errors),
        }
        self.last_scan = {**result, "scanned_at": _now()}
        self.save()
        return result

    # ---- relink ----

    def relink(self, source_id: str, new_path: str | Path) -> Source:
        """把缺失/移动的音源绑到新路径；身份不符则拒绝（不偷换音色）。"""
        src = self.get(source_id)
        p = Path(new_path).expanduser()
        if not p.exists():
            raise SourceError(f"relink 路径不存在：{p}")
        kind = src.kind
        if kind == "vst3":
            if not _is_vst3_plugin(p):
                raise SourceError(f"relink 目标不是 VST3 插件（bundle 或单文件）：{p}")
            cid, title = _vst3_meta(p)
            if src.class_id and cid and cid.upper() != src.class_id.upper():
                raise SourceError(f"relink 身份不符：class id {cid} ≠ {src.class_id}")
            src.path, src.class_id = _norm_path(p), cid or src.class_id
            src.name = title or p.stem
        elif kind in ("sfz", "sf2"):
            if not p.is_file() or _KIND_BY_SUFFIX.get(p.suffix.lower()) != kind:
                raise SourceError(f"relink 目标类型不符：{p}（期望 {kind}）")
            if src.content_hash:
                actual = _file_hash(p)
                if actual != src.content_hash:
                    raise SourceError("relink 内容哈希不符（拒绝偷换音源）")
                src.content_hash = actual
            src.path = _norm_path(p)
            src.name = p.stem
        else:
            raise SourceError(f"未知音源类型：{kind}")
        st = p.stat()
        src.size, src.mtime, src.missing = int(st.st_size), float(st.st_mtime), False
        src.last_seen = _now()
        self.save()
        return src

    def summary(self) -> dict:
        counts = {"vst3": 0, "sfz": 0, "sf2": 0}
        missing = 0
        for s in self.sources.values():
            counts[s.kind] = counts.get(s.kind, 0) + 1
            missing += 1 if s.missing else 0
        return {
            "schema_version": SCHEMA_VERSION,
            "path": str(self.path),
            "roots": list(self.roots),
            "counts": counts,
            "missing": missing,
            "total": len(self.sources),
            "errors": list(self.errors[-20:]),
            "last_scan": dict(self.last_scan) if self.last_scan is not None else None,
        }


def _now() -> float:
    import time
    return time.time()


def load_library(path: str | Path | None = None) -> SourceLibrary:
    return SourceLibrary(path=path)
