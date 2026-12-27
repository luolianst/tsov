"""安全的本机目录快捷命令（P148）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Location:
    category: str
    label: str
    path: Path
    open_path: Path
    path_kind: str
    safe: bool = True

    def to_dict(self) -> dict[str, object]:
        try:
            exists = self.safe and self.path.exists()
            openable = self.safe and self.open_path.is_dir()
        except OSError:
            exists = openable = False
        return {
            "category": self.category,
            "label": self.label,
            "path": str(self.path),
            "path_kind": self.path_kind,
            "exists": exists,
            "openable": openable,
            "reason": "outside_project" if not self.safe else ("missing" if not openable else ""),
        }


def _within(root: Path, target: Path) -> bool:
    try:
        resolved = target.resolve()
    except (OSError, RuntimeError):
        return False
    return resolved == root or root in resolved.parents


def _presets_dir() -> Path:
    raw = (os.environ.get("TSOV_PRESETS_DIR") or "").strip()
    return (Path(raw).expanduser() if raw else Path.home() / ".tsov" / "presets").resolve()


def _sources_file() -> Path:
    raw = (os.environ.get("TSOV_SOURCES_PATH") or "").strip()
    repo_root = Path(__file__).resolve().parents[2]
    return (Path(raw).expanduser() if raw else repo_root / "sources.json").resolve()


def list_locations(project_root: str | Path) -> list[dict[str, object]]:
    """按固定类别生成当前工程与全局数据目录，调用者不能提交任意路径。"""
    root = Path(project_root).expanduser().resolve()
    if not (root / "score.json").is_file():
        raise FileNotFoundError(f"工程目录不存在或缺少 score.json：{root}")

    source_file = _sources_file()
    presets_dir = _presets_dir()
    log_file = Path(
        os.environ.get("TSOV_STARTUP_LOG") or (Path(__file__).resolve().parents[2] / "启动日志.txt")
    ).expanduser().resolve()
    rows = (
        Location("project", "当前工程", root, root, "directory", _within(root, root)),
        Location("exports", "导出产物", root / "exports", root / "exports", "directory",
                 _within(root, root / "exports")),
        Location("presets", "预设卡", presets_dir, presets_dir, "directory"),
        Location("sources", "音源库配置", source_file, source_file.parent, "file"),
        Location("cache", "工程缓存", root / ".stem-cache", root / ".stem-cache", "directory",
                 _within(root, root / ".stem-cache")),
        Location("logs", "启动日志", log_file, log_file.parent, "file"),
    )
    return [row.to_dict() for row in rows]


def _open_in_explorer(path: Path) -> None:
    if os.name != "nt" or not hasattr(os, "startfile"):
        raise OSError("打开本机目录仅支持 Windows 桌面环境")
    os.startfile(str(path))  # type: ignore[attr-defined]


def open_location(category: str, project_root: str | Path) -> dict[str, object]:
    """打开白名单类别对应的目录；路径由 list_locations 生成，不接受路径参数。"""
    wanted = str(category or "").strip()
    rows = list_locations(project_root)
    row = next((item for item in rows if item["category"] == wanted), None)
    if row is None:
        raise ValueError(f"未知目录类别：{wanted!r}")
    path = Path(str(row["path"]))
    open_path = path.parent if row["path_kind"] == "file" else path
    if row.get("reason") == "outside_project" or (
        wanted in {"project", "exports", "cache"}
        and not _within(Path(project_root).expanduser().resolve(), open_path)
    ):
        raise ValueError("目录链接指向当前工程以外的位置，已拒绝打开。")
    if not open_path.is_dir():
        raise FileNotFoundError(f"目录尚未创建：{open_path}")
    _open_in_explorer(open_path)
    return row
