"""Manual portable updates. No installer, model-supplied source or shell commands.

The distribution owner publishes one audited win64 manifest per compatible
base version, plus content-addressed files on the same protected branch.
A tag alone is never an update. Offline tests inject a local reader.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.error import HTTPError
from urllib.request import urlopen

CHANNEL = "https://raw.githubusercontent.com/luolianst/tsov/portable-updates/win64/"
INIT = "tsov/__init__.py"
HOST = "native/tsov-host/build/bin/Release/tsov-host.exe"
MAX_PLAN = 2 << 20


def version(root):
    match = re.search(r"""^__version__\s*=\s*["'](\d+\.\d+\.\d+)["']""",
                      (root / INIT).read_text("utf-8"), re.MULTILINE)
    if not match:
        raise ValueError("无法识别便携版版本")
    return match[1]


def fetch(key, limit):
    try:
        with urlopen(CHANNEL + key, timeout=30) as r:
            if not r.geturl().startswith(CHANNEL):
                raise ValueError("更新源重定向超出许可范围")
            data = r.read(limit + 1)
    except HTTPError as exc:
        if exc.code == 404 and key.endswith(".json"):
            return None
        raise
    if len(data) > limit:
        raise ValueError("下载文件超出声明长度")
    return data


def _target(root, name):
    parts = name.split("/")
    if any(not re.fullmatch(r"[\w.+-]+", p) or p.endswith(".") or Path(p).is_reserved()
           for p in parts):
        raise ValueError("更新路径非法")
    if not (name == HOST or name == "bootstrap.py" or
            (name.startswith("tsov/") and (".venv" not in parts or
             name.startswith("tsov/.venv/Lib/site-packages/")))):
        raise ValueError("更新仅允许程序和包内依赖")
    dest = root.joinpath(*parts)
    if dest.resolve() != dest or any(p.is_symlink() or p.is_junction()
                                    for p in [dest, *dest.parents] if p.is_relative_to(root)):
        raise ValueError("更新路径包含链接")
    return dest


def _digest(path):
    if not path.exists():
        return None
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def update(root, read, check):
    root = Path(root).resolve()
    current = version(root)
    data = read(current + ".json", MAX_PLAN)
    if data is None:
        return None
    plan = json.loads(data)
    target = plan["target"]
    if (plan["platform"] != "win64" or plan["base"] != current
            or not re.fullmatch(r"\d+\.\d+\.\d+", target)
            or tuple(map(int, target.split("."))) <= tuple(map(int, current.split(".")))):
        raise ValueError("更新与本机版本不兼容")
    if not isinstance(plan["files"], list) or not 1 <= len(plan["files"]) <= 5000:
        raise ValueError("更新清单为空或过大")
    lock = root / ".tsov-update.lock"
    with lock.open("x") as stream:
        stream.write(current)
    scratch = None
    retain = False
    try:
        scratch = Path(tempfile.mkdtemp(prefix=".tsov-update-", dir=root))
        pending = []
        seen = set()
        total = 0
        for i, item in enumerate(plan["files"]):
            dest = _target(root, item["path"])
            if str(dest).casefold() in seen:
                raise ValueError("重复更新路径")
            seen.add(str(dest).casefold())
            old, new, size = item["before"], item["after"], item["size"]
            if old is not None and not re.fullmatch("[0-9a-f]{64}", old):
                raise ValueError("旧版本校验信息无效")
            if type(size) is not int or not 0 <= size <= 256 << 20:
                raise ValueError("更新长度非法")
            total += size
            if total > 1024 << 20 or _digest(dest) != old:
                raise ValueError("更新过大或本地文件有改动，请保留当前版本")
            staged = scratch / (str(i) + ".new")
            if new is not None:
                if not re.fullmatch("[0-9a-f]{64}", new):
                    raise ValueError("缺少更新校验信息")
                blob = read("objects/" + new, size)
                if blob is None or len(blob) != size or hashlib.sha256(blob).hexdigest() != new:
                    raise ValueError("文件不完整或校验失败")
                staged.write_bytes(blob)
            elif old is None or size:
                raise ValueError("无效删除记录")
            pending.append((dest, staged, old, new))
        if str(root / INIT).casefold() not in seen:
            raise ValueError("更新缺少程序版本")
        (scratch / "manifest.json").write_bytes(data)
        changed = []
        try:
            for dest, staged, old, new in pending:
                if _target(root, dest.relative_to(root).as_posix()) != dest or _digest(dest) != old:
                    raise RuntimeError("准备期间目标已变化")
                dest.parent.mkdir(parents=True, exist_ok=True)
                backup = staged.with_suffix(".old") if old else None
                if backup:
                    shutil.copy2(dest, backup)
                if new:
                    os.replace(staged, dest)
                else:
                    dest.unlink()
                changed.append((dest, backup))
                if _digest(dest) != new:
                    raise RuntimeError("更新后校验失败")
            if version(root) != target or not check():
                raise RuntimeError("新版本启动自检失败")
        except BaseException:
            failed = []
            for dest, backup in reversed(changed):
                try:
                    if backup:
                        os.replace(backup, dest)
                    else:
                        dest.unlink(missing_ok=True)
                except OSError:
                    failed.append(dest.name)
            if failed:
                retain = True
                raise RuntimeError(f"回滚未完成，保留备份 {scratch.name}，请勿启动程序")
            raise
        return target
    finally:
        if not retain:
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)
            lock.unlink(missing_ok=True)


def main():
    root = Path(__file__).resolve().parent
    def check():
        return subprocess.run([str(root / "python-base/python.exe"), str(root / "bootstrap.py"), "check"],
                              cwd=root, timeout=600, check=False).returncode == 0
    try:
        print("当前版本", version(root))
        updated = update(root, fetch, check)
        print("已更新至 " + updated if updated else "当前没有经过验证的兼容更新。")
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print("更新未完成", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
