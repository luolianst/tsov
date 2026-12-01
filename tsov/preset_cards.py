"""用户级 VST 预设卡与双载体体系（P100）。

设计口径（2026-12-01 洛怜拍板）：
- 零仓库内重资产：所有用户卡、索引与二进制状态落用户目录（默认 ``~/.tsov/presets/``，
  可用环境变量 ``TSOV_PRESETS_DIR`` 覆盖供测试隔离）；
- 双载体兼容：
  1. 原始二进制载体（``.rawstate`` / ``.state`` / ``.vstpreset`` / ``.fxp``）落 ``blobs/<sha16><ext>``；
  2. 纯文本 JSON 参数补丁卡（``cards/<card_id>.json``），含 ``plugin_cid`` / ``param_diff`` / ``tags`` / ``notes``；
- 乐器（``role="instrument"``）与效果器（``role="effect"``）共用一套库与兼容性校验。

本模块仅依赖标准库与 ``tsov.core.atomic``，遵守 ADR-0020 单向依赖。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .core.atomic import write_json_atomic

SCHEMA_VERSION = 1
_CARD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


class PresetCardError(RuntimeError):
    """预设卡存取、匹配或安全校验失败。"""


def default_presets_dir() -> Path:
    """用户预设卡根目录（环境变量 `TSOV_PRESETS_DIR` 优先，默认 `~/.tsov/presets`）。"""
    env = (os.environ.get("TSOV_PRESETS_DIR") or "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".tsov" / "presets"


def _validate_card_id(card_id: str) -> str:
    cid = str(card_id or "").strip()
    if not cid or ".." in cid or not _CARD_ID_RE.fullmatch(cid):
        raise PresetCardError(
            f"预设卡 card_id 非法：{card_id!r}（仅允许字母/数字/._-，首字符须为字母或数字，最长 80）"
        )
    return cid


def _slugify(name: str, fallback: str = "card") -> str:
    raw = re.sub(r"[^A-Za-z0-9._-]+", "-", str(name or "").strip()).strip(".-_")
    return (raw[:48] or fallback).lower()


def _norm_plugin_name(name: str) -> str:
    s = Path(str(name or "").strip()).stem or str(name or "").strip()
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@dataclass
class PresetCard:
    """单张 VST / 效果器预设卡（可纯 param_diff、可纯二进制 blob、或二者叠加）。"""

    card_id: str
    name: str
    role: str  # "effect" | "instrument"
    plugin_cid: str = ""
    plugin_name: str = ""
    effect_type: str = "vst3"
    base_preset: dict | None = None
    param_diff: dict = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    notes: str = ""
    created_at: str = ""

    def __post_init__(self) -> None:
        self.role = str(self.role or "").strip().lower()
        if self.role not in ("effect", "instrument"):
            raise PresetCardError(f"PresetCard role 须为 'effect' 或 'instrument'，收到 {self.role!r}")
        self.name = str(self.name or "").strip() or str(self.card_id or "").strip()
        self.plugin_cid = str(self.plugin_cid or "").strip()
        self.plugin_name = str(self.plugin_name or "").strip()
        if self.role == "instrument":
            self.effect_type = "vst3"
        else:
            self.effect_type = str(self.effect_type or "vst3").strip() or "vst3"
        self.param_diff = dict(self.param_diff or {})
        self.tags = [str(t).strip() for t in (self.tags or []) if str(t).strip()]
        self.notes = str(self.notes or "")
        if self.base_preset is not None:
            self.base_preset = dict(self.base_preset)
        if not self.created_at:
            self.created_at = _utc_now_iso()

    def to_dict(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "card_id": self.card_id,
            "name": self.name,
            "role": self.role,
            "plugin_cid": self.plugin_cid,
            "plugin_name": self.plugin_name,
            "effect_type": self.effect_type,
            "base_preset": dict(self.base_preset) if self.base_preset is not None else None,
            "param_diff": dict(self.param_diff),
            "tags": list(self.tags),
            "notes": self.notes,
            "created_at": self.created_at,
        }

    def summary_dict(self) -> dict:
        bp = self.base_preset or {}
        return {
            "card_id": self.card_id,
            "name": self.name,
            "role": self.role,
            "plugin_cid": self.plugin_cid,
            "plugin_name": self.plugin_name,
            "effect_type": self.effect_type,
            "has_blob": bool(bp.get("blob") or bp.get("path")),
            "blob_kind": str(bp.get("kind") or "") if bp else "",
            "param_count": len(self.param_diff),
            "tags": list(self.tags),
            "notes": self.notes,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "PresetCard":
        if not isinstance(data, dict):
            raise PresetCardError("PresetCard JSON 须为对象")
        return cls(
            card_id=str(data.get("card_id") or "").strip(),
            name=str(data.get("name") or "").strip(),
            role=str(data.get("role") or "effect"),
            plugin_cid=str(data.get("plugin_cid") or ""),
            plugin_name=str(data.get("plugin_name") or ""),
            effect_type=str(data.get("effect_type") or "vst3"),
            base_preset=data.get("base_preset"),
            param_diff=dict(data.get("param_diff") or {}),
            tags=list(data.get("tags") or []),
            notes=str(data.get("notes") or ""),
            created_at=str(data.get("created_at") or ""),
        )


class PresetCardLibrary:
    """用户目录 `~/.tsov/presets/` 下的双载体预设卡索引库。"""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else default_presets_dir().resolve()
        self.index_path = self.root / "index.json"
        self.cards_dir = self.root / "cards"
        self.blobs_dir = self.root / "blobs"
        self._index: dict[str, dict] = {}
        self._load_index()

    def _load_index(self) -> None:
        if not self.index_path.is_file():
            self._index = {}
            return
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PresetCardError(f"预设卡索引读取失败：{self.index_path}（{exc}）") from exc
        cards = raw.get("cards") if isinstance(raw, dict) else {}
        if isinstance(cards, dict):
            self._index = {str(k): dict(v) for k, v in cards.items() if isinstance(v, dict)}
        else:
            self._index = {}

    def _save_index(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            self.index_path,
            {"schema_version": SCHEMA_VERSION, "cards": self._index},
        )

    def _card_path(self, card_id: str) -> Path:
        cid = _validate_card_id(card_id)
        p = (self.cards_dir / f"{cid}.json").resolve()
        if not p.is_relative_to(self.cards_dir.resolve()):
            raise PresetCardError(f"card_id 越界：{card_id!r}")
        return p

    def get(self, card_id: str) -> PresetCard:
        path = self._card_path(card_id)
        if not path.is_file():
            raise PresetCardError(f"预设卡不存在：{card_id!r}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PresetCardError(f"预设卡读取失败：{card_id!r}（{exc}）") from exc
        return PresetCard.from_dict(data)

    def list_cards(
        self,
        *,
        query: str = "",
        role: str | None = None,
        plugin_cid: str | None = None,
        plugin_name: str | None = None,
        tag: str | None = None,
        limit: int = 100,
    ) -> list[PresetCard]:
        q = str(query or "").strip().lower()
        r_filter = str(role).strip().lower() if role else ""
        cid_filter = str(plugin_cid).strip().lower() if plugin_cid else ""
        pname_filter = _norm_plugin_name(plugin_name) if plugin_name else ""
        tag_filter = str(tag).strip().lower() if tag else ""
        cap = max(1, min(int(limit or 100), 500))

        matched: list[PresetCard] = []
        for cid in sorted(self._index):
            meta = self._index[cid]
            if r_filter and str(meta.get("role") or "").lower() != r_filter:
                continue
            if cid_filter and str(meta.get("plugin_cid") or "").lower() != cid_filter:
                continue
            if pname_filter and _norm_plugin_name(str(meta.get("plugin_name") or "")) != pname_filter:
                continue
            if tag_filter and tag_filter not in [str(x).lower() for x in (meta.get("tags") or [])]:
                continue
            if q:
                blob = " ".join(
                    [
                        cid,
                        str(meta.get("name") or ""),
                        str(meta.get("plugin_name") or ""),
                        str(meta.get("effect_type") or ""),
                        str(meta.get("notes") or ""),
                        " ".join(str(x) for x in (meta.get("tags") or [])),
                    ]
                ).lower()
                if q not in blob:
                    continue
            try:
                matched.append(self.get(cid))
            except PresetCardError:
                continue
        matched.sort(key=lambda c: c.created_at, reverse=True)
        return matched[:cap]

    def resolve_blob_path(self, card: PresetCard) -> Path | None:
        bp = card.base_preset
        if not bp:
            return None
        if bp.get("blob"):
            rel = str(bp["blob"]).strip()
            target = (self.root / rel).resolve()
            if not target.is_relative_to(self.root):
                raise PresetCardError(f"预设卡 {card.card_id!r} 的 blob 路径越界：{rel!r}")
            if not target.is_file():
                raise PresetCardError(f"预设卡 {card.card_id!r} 关联二进制缺失：{target}")
            return target
        if bp.get("path"):
            p = Path(str(bp["path"])).expanduser().resolve()
            if not p.is_file():
                raise PresetCardError(f"预设卡 {card.card_id!r} 引用预设文件缺失：{p}")
            return p
        return None

    def save_card(
        self,
        card: PresetCard,
        *,
        blob_bytes: bytes | None = None,
        blob_ext: str = ".rawstate",
        blob_kind: str = "raw_state",
        source_file: str | Path | None = None,
    ) -> PresetCard:
        if not card.card_id:
            seed = f"{card.role}:{card.plugin_cid or card.plugin_name}:{card.name}:{card.created_at}"
            short_h = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:6]
            card.card_id = f"{_slugify(card.name)}-{short_h}"
        cid = _validate_card_id(card.card_id)
        card.card_id = cid

        raw_bytes = blob_bytes
        ext = str(blob_ext or ".rawstate").strip()
        if not ext.startswith("."):
            ext = "." + ext
        if source_file is not None:
            sf = Path(source_file).expanduser().resolve()
            if not sf.is_file():
                raise PresetCardError(f"预设源二进制文件不存在：{sf}")
            raw_bytes = sf.read_bytes()
            if sf.suffix:
                ext = sf.suffix.lower()

        if raw_bytes is not None:
            if not raw_bytes:
                raise PresetCardError("预设二进制载体不能为空")
            digest = hashlib.sha256(raw_bytes).hexdigest()[:16]
            rel_blob = f"blobs/{digest}{ext}"
            blob_dest = (self.root / rel_blob).resolve()
            if not blob_dest.is_file() or blob_dest.read_bytes() != raw_bytes:
                _write_bytes_atomic(blob_dest, raw_bytes)
            card.base_preset = {"kind": str(blob_kind or "raw_state"), "blob": rel_blob}

        self.cards_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self._card_path(cid), card.to_dict())
        self._index[cid] = card.summary_dict()
        self._save_index()
        return card

    def delete_card(self, card_id: str) -> bool:
        cid = _validate_card_id(card_id)
        path = self._card_path(cid)
        existed = path.is_file() or (cid in self._index)
        if path.is_file():
            path.unlink()
        if cid in self._index:
            self._index.pop(cid, None)
            self._save_index()
        return existed

    @staticmethod
    def check_compatibility(
        card: PresetCard,
        *,
        role: str = "",
        plugin_cid: str = "",
        plugin_name: str = "",
        effect_type: str = "",
    ) -> None:
        if role and card.role != str(role).strip().lower():
            raise PresetCardError(
                f"预设卡 {card.card_id!r} 角色为 {card.role!r}，不能应用于 {role!r}"
            )
        if card.role == "effect" and effect_type and card.effect_type and card.effect_type != effect_type:
            raise PresetCardError(
                f"预设卡 {card.card_id!r} 适用于效果类型 {card.effect_type!r}，与目标槽 {effect_type!r} 不匹配"
            )
        c_cid = card.plugin_cid.strip().lower()
        t_cid = str(plugin_cid or "").strip().lower()
        if c_cid and t_cid:
            if c_cid != t_cid:
                raise PresetCardError(
                    f"预设卡 {card.card_id!r} 绑定插件 {card.plugin_cid!r}，与目标 {plugin_cid!r} 不匹配"
                )
            return
        c_name = _norm_plugin_name(card.plugin_name)
        t_name = _norm_plugin_name(plugin_name)
        if c_name and t_name and c_name != t_name:
            raise PresetCardError(
                f"预设卡 {card.card_id!r} 绑定插件 {card.plugin_name!r}，与目标 {plugin_name!r} 不匹配"
            )
