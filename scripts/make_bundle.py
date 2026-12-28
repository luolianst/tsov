"""打包「tsov 一键开箱包」（Windows / 网盘分发版）——stdlib-only。

产物结构（<name> = tsov-v<version>-win64，最小可播包）：
  <name>/
    启动tsov.bat          双击入口（scripts/bundle-template/start-tsov.bat）
    bootstrap.py          启动引导（搬家修复/自检/起服务；每次启动幂等自愈）
    使用说明.txt
    THIRD_PARTY_NOTICES.md / licenses/  第三方许可与声明
    python-base/          CPython 运行时（来源 = tsov/.venv 的 pyvenv.cfg home 所指）
    tsov/                 程序本体（git 跟踪源码 + 最小闭合运行时 tsov/.venv）
    vendor/               最小音源：fluidsynth（DLL）+ soundfonts/FluidR3_GM.sf2
    native/tsov-host/build/bin/Release/tsov-host.exe  原生音频宿主
    scripts/ docs/ README* LICENSE pyproject.toml .env.example
    ffmpeg/               音频处理（ffmpeg.exe + ffprobe.exe + LICENSE/README）

用法：
  python scripts/make_bundle.py                    # 全流程：stage → 修复 → 自检 → zip
  python scripts/make_bundle.py --skip-zip         # 只出 stage（验收/调试用）
  python scripts/make_bundle.py --out <zip 路径>   # 自定义产物路径
  python scripts/make_bundle.py --stage <目录>     # 自定义 stage 目录
  python scripts/make_bundle.py --keep-stage       # 保留旧 stage（默认重建）

要点：
- 白名单复制（根级只带 README/LICENSE/pyproject/.env.example 等），**绝不带 .env**；
- **docs/ 只复制 git 跟踪（公开面）文件**——工作区里隐身留存的内部过程档案绝不进包；
- **tsov/ 只复制 git 跟踪源码**；`.venv` 不整包复制，而是按最小运行时闭包从开发 venv 取 46 个发行包
  （web 壳 + 示例播放/导出所需；不含 torch/转录模型/VST3/分离模型）；
- **vendor/ 白名单**：仅 fluidsynth/bin 四件 + FluidR3_GM.sf2，其余 AI 引擎与插件模型不进首版包；
- 排除 output/ knowledge/ tests/ handoff.md AGENTS.md .git，及 __pycache__；
- 打包前门禁：非公开面文件零容忍 + vendor 白名单 + 本机路径扫描 + 启动器 CRLF + 包内 bootstrap check。
"""

from __future__ import annotations

import argparse
import importlib.metadata as md
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / "scripts" / "bundle-template"
HOST_EXE = "native/tsov-host/build/bin/Release/tsov-host.exe"
DEFAULT_STAGE = REPO / "work" / "tmp" / "tsov-bundle"
DEFAULT_OUT_DIR = REPO / "work" / "verify" / "v03-bundle"
DESKTOP = Path(os.environ.get("USERPROFILE", "C:/")) / "Desktop"

# 根级白名单（绝不把 .env / output / knowledge / skills / samples / .git 带进去）
ROOT_DIRS = ["tsov", "vendor", "scripts", "docs", "presets"]
ROOT_FILES = ["README.md", "README.zh-CN.md", "LICENSE", "CONTRIBUTING.md", "pyproject.toml", ".env.example"]
SAMPLE_ZIP_REL = "docs/assets/carnival/Creation-Carnival.zip"
SAMPLE_ZIP_NAME = "示例工程-Creation-Carnival.zip"
SKIP_DIRNAMES = {"__pycache__", ".pytest_cache", ".ruff_cache", ".git", ".github", "knowledge", "tests"}
SKIP_FILENAMES = {".env", ".env.local", ".env.production"}

# 最小运行时根依赖（闭包 = 46 个发行包 / 136.6 MB；见 work/verify/v03-bundle/PLAN.md）
MIN_RUNTIME_ROOTS = [
    "fastapi", "uvicorn", "python-multipart", "numpy", "soundfile", "sounddevice",
    "pretty_midi", "pyfluidsynth", "pedalboard", "pillow", "mcp", "requests", "cryptography",
    "dawdreamer",
]

# vendor 最小白名单（相对仓库根）
VENDOR_FILES = [
    "vendor/fluidsynth/bin/fluidsynth.exe",
    "vendor/fluidsynth/bin/libfluidsynth-3.dll",
    "vendor/fluidsynth/bin/SDL3.dll",
    "vendor/fluidsynth/bin/sndfile.dll",
    "vendor/soundfonts/FluidR3_GM.sf2",
]

VENDOR_README = """tsov 最小可播包 · vendor 说明
================================
本目录仅包含最小可播所需音源：
  fluidsynth/bin/*.dll   FluidSynth 2.x（LGPL-2.1+）及其依赖 SDL3（zlib）/ sndfile（LGPL-2.1+）
  soundfonts/FluidR3_GM.sf2  GM 音色库（MIT，Frank Wen）

未包含（体积/模型许可原因，首版不随包分发）：
  GAME 人声转录、RMVPE 哼唱转录、ADTOF/MT3 鼓与多轨转录、audio-separator 分离模型、VST3 插件。
  需要这些能力请使用源码预览版并参见 docs/setup-engines.md。
许可与声明见包根 THIRD_PARTY_NOTICES.md 与 licenses/。
"""


def read_version() -> str:
    for line in (REPO / "pyproject.toml").read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s.startswith("version") and "=" in s:
            return s.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("无法从 pyproject.toml 读取版本号")


def _ignore(dirpath: str, names: list[str]) -> set[str]:
    """复制过滤：排除缓存/垃圾；venv 内部保留 pyc（启动更快）。"""
    in_venv = ".venv" in dirpath.replace("/", os.sep)
    out: set[str] = set()
    for n in names:
        if n in SKIP_FILENAMES:
            out.add(n)
        elif not in_venv and (n in SKIP_DIRNAMES or n.endswith((".pyc", ".pyo"))):
            out.add(n)
    return out


def copy_tree(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, ignore=_ignore, symlinks=False, dirs_exist_ok=False)


def git_tracked_files() -> set[str]:
    """公开面 = git 跟踪的文件集（仓库相对路径；-z 防 CJK 八进制转义）。"""
    r = subprocess.run(["git", "-C", str(REPO), "-c", "core.quotePath=false", "ls-files", "-z"],
                       capture_output=True)
    if r.returncode != 0:
        raise SystemExit("git ls-files 失败——无法确定公开面，中止打包")
    return {p for p in r.stdout.decode("utf-8", "surrogateescape").split("\0") if p}


def copy_docs_public(dst: Path, tracked: set[str]) -> int:
    """docs/ 只复制公开面（git 跟踪）文件到 dst（相对路径原样保留）；返回复制件数。"""
    n = 0
    for rel in sorted(x for x in tracked if x.startswith("docs/") and not x.startswith(("docs/tasks/", "docs/archive/"))):
        src = REPO / rel
        if not src.is_file():
            print(f"      ⚠ 跟踪文件缺失，跳过：{rel}")
            continue
        t = dst / rel
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, t)
        n += 1
    return n


def copy_tracked_prefix(dst: Path, tracked: set[str], prefix: str) -> int:
    """把 git 跟踪的某前缀下文件按相对路径复制到 dst；返回件数。"""
    n = 0
    pref = prefix.rstrip("/") + "/"
    for rel in sorted(x for x in tracked if x.startswith(pref)):
        src = REPO / rel
        if not src.is_file():
            print(f"      ⚠ 跟踪文件缺失，跳过：{rel}")
            continue
        t = dst / rel
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, t)
        n += 1
    return n


def gate_stage(name_root: Path, tracked: set[str]) -> None:
    """门禁：stage 内（除自带件/运行时外）不得出现非公开面（git 跟踪）文件。"""
    allowed_extra = {"bootstrap.py", "启动tsov.bat", "使用说明.txt", "更新tsov.bat", "update_tsov.py", HOST_EXE,
                     "THIRD_PARTY_NOTICES.md", "vendor/README.txt", SAMPLE_ZIP_NAME}
    skip_heads = {"python-base", "vendor", "ffmpeg"}
    bad: list[str] = []
    for dirpath, dirnames, filenames in os.walk(name_root):
        rel_dir = os.path.relpath(dirpath, name_root).replace("\\", "/")
        if rel_dir != "." and rel_dir.split("/", 1)[0] in skip_heads:
            dirnames[:] = []
            continue
        dirnames[:] = [x for x in dirnames if x != ".venv"]
        for fn in filenames:
            if fn.endswith((".pyc", ".pyo")):
                continue
            rel = f"{rel_dir}/{fn}" if rel_dir != "." else fn
            if rel in allowed_extra or rel.startswith("licenses/"):
                continue
            if rel not in tracked:
                bad.append(rel)
    if bad:
        print(f"[gate] ✗ stage 含 {len(bad)} 个非公开面文件：")
        for b in sorted(bad)[:40]:
            print("      -", b)
        if len(bad) > 40:
            print(f"      … 共 {len(bad)} 个")
        raise SystemExit("[gate] 中止打包——非公开内容不得进分发包")
    print("[gate] ✓ 非公开面零残留")


def gate_vendor_minimal(name_root: Path) -> None:
    """门禁：vendor/ 只能出现最小白名单文件（禁止 GAME/RMVPE/模型/VST3 等混入）。"""
    expected = set(VENDOR_FILES) | {"vendor/README.txt"}
    vendor = name_root / "vendor"
    actual: set[str] = set()
    if vendor.exists():
        for f in vendor.rglob("*"):
            if f.is_file():
                actual.add(f.relative_to(name_root).as_posix())
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing or extra:
        if missing:
            print("[gate/vendor] ✗ 缺失：", ", ".join(missing))
        if extra:
            print("[gate/vendor] ✗ 多出：", ", ".join(extra[:20]))
        raise SystemExit("[gate/vendor] 中止打包——vendor 超最小白名单")
    print(f"[gate/vendor] ✓ 最小音源白名单 {len(actual)} 件")


def gate_no_private_paths(name_root: Path) -> None:
    """门禁：扫描文本文件中的本机用户名/仓库绝对路径残留。"""
    needles: set[bytes] = set()
    try:
        user_name = Path.home().name
        if user_name:
            needles.add(user_name.encode("utf-8", "replace"))
    except Exception:
        pass
    for text in (str(REPO), str(REPO).replace("\\", "/")):
        if text:
            needles.add(text.encode("utf-8", "replace"))
    text_exts = {".py", ".txt", ".md", ".json", ".toml", ".cfg", ".pth", ".bat", ".example",
                 ".yml", ".yaml", ".js", ".css", ".html", ".ini", ".xml"}
    hits: list[str] = []
    for dirpath, dirnames, filenames in os.walk(name_root):
        dirnames[:] = [d for d in dirnames if d not in ("__pycache__",)]
        for fn in filenames:
            p = Path(dirpath) / fn
            if p.suffix.lower() not in text_exts:
                continue
            try:
                if p.stat().st_size > 20 * 1024 * 1024:
                    continue
                data = p.read_bytes()
            except OSError:
                continue
            for needle in needles:
                if needle and needle in data:
                    hits.append(f"{p.relative_to(name_root).as_posix()}: {needle.decode('utf-8', 'replace')}")
                    break
    if hits:
        print(f"[gate/private] ✗ 文本残留 {len(hits)} 处：")
        for h in hits[:30]:
            print("      -", h)
        raise SystemExit("[gate/private] 中止打包——含本机路径/用户名")
    print("[gate/private] ✓ 文本扫描无本机路径残留")


def sanitize_portable_paths(name_root: Path) -> None:
    """压缩前抹掉 stage 绝对路径（首次启动 bootstrap.fixup 会按当前目录自愈重写）。"""
    venv = name_root / "tsov" / ".venv"
    cfg = venv / "pyvenv.cfg"
    if cfg.is_file():
        lines = [ln for ln in cfg.read_text(encoding="utf-8", errors="replace").splitlines()
                 if not ln.strip().lower().startswith("home")]
        cfg.write_text("home = python-base\n" + "\n".join(lines) + "\n", encoding="utf-8")
    pth = venv / "Lib" / "site-packages" / "_editable_impl_tsov.pth"
    if pth.is_file():
        pth.write_text("# rewritten by bootstrap.py on first launch\n", encoding="utf-8")
    for du in (venv / "Lib" / "site-packages").glob("tsov-*.dist-info/direct_url.json"):
        try:
            du.unlink()
        except OSError:
            pass
    work_dir = name_root / "work"
    if work_dir.is_dir() and not any(work_dir.iterdir()):
        work_dir.rmdir()
    print("      ✓ 便携路径已抹（首次启动由 bootstrap.fixup 重写）")


def minimal_runtime_closure() -> list[md.Distribution]:
    """从开发 venv 的 site-packages 解析最小运行时发行包闭包（stdlib-only 解析 requirements）。"""
    sp = REPO / "tsov" / ".venv" / "Lib" / "site-packages"
    def norm(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    dists: dict[str, md.Distribution] = {}
    for d in md.distributions(path=[str(sp)]):
        key = norm(d.metadata.get("Name") or "")
        if key:
            dists[key] = d
    seen: dict[str, md.Distribution] = {}
    todo = [norm(x) for x in MIN_RUNTIME_ROOTS]
    while todo:
        key = todo.pop()
        if key in seen or key not in dists:
            continue
        d = dists[key]
        seen[key] = d
        for req in d.requires or []:
            if re.search(r";.*\bextra\s*==", req):
                continue
            if ";" in req:
                marker = req.split(";", 1)[1]
                if "sys_platform != 'win32'" in marker or "platform_system != 'Windows'" in marker:
                    continue
            m = re.match(r"\s*([A-Za-z0-9_.\-]+)", req)
            if m:
                todo.append(norm(m.group(1)))
    return sorted(seen.values(), key=lambda d: norm(d.metadata.get("Name") or ""))


def build_minimal_runtime(name_root: Path) -> tuple[int, int]:
    """把最小运行时装进 <stage>/tsov/.venv：只复制闭包发行包文件 + 标准 venv 启动器。"""
    src_sp = REPO / "tsov" / ".venv" / "Lib" / "site-packages"
    venv_dst = name_root / "tsov" / ".venv"
    sp_dst = venv_dst / "Lib" / "site-packages"
    scripts_dst = venv_dst / "Scripts"
    sp_dst.mkdir(parents=True, exist_ok=True)
    scripts_dst.mkdir(parents=True, exist_ok=True)

    dists = minimal_runtime_closure()
    n_files = 0
    total = 0
    for d in dists:
        for f in d.files or []:
            rel = Path(str(f))
            if ".." in rel.parts or rel.name == "direct_url.json":
                continue
            src = src_sp / rel
            if not src.is_file():
                continue
            dst = sp_dst / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            n_files += 1
            total += src.stat().st_size

    stubs = name_root / "python-base" / "Lib" / "venv" / "scripts" / "nt"
    for name in ("python.exe", "pythonw.exe"):
        stub = stubs / name
        if not stub.is_file():
            raise SystemExit(f"缺少标准 venv 启动器：{stub}")
        shutil.copy2(stub, scripts_dst / name)

    base = name_root / "python-base"
    (venv_dst / "pyvenv.cfg").write_text(
        f"home = {base}\n"
        "implementation = CPython\n"
        "version_info = 3.12\n"
        "include-system-site-packages = false\n"
        "prompt = tsov\n",
        encoding="utf-8",
    )
    (sp_dst / "_editable_impl_tsov.pth").write_text(str(name_root) + "\n", encoding="utf-8")
    print(f"      ✓ 最小运行时：{len(dists)} 个发行包 / {n_files} 文件 / {total / 1e6:.1f} MB")
    return len(dists), total


def write_notices(name_root: Path, dists: list[md.Distribution]) -> None:
    """生成 THIRD_PARTY_NOTICES.md + licenses/（外部组件声明 + Python 包许可文件）。"""
    licenses_dir = name_root / "licenses"
    src_lic = TEMPLATE / "licenses"
    licenses_dir.mkdir(parents=True, exist_ok=True)
    for f in sorted(src_lic.glob("*")):
        if f.is_file():
            shutil.copy2(f, licenses_dir / f.name)

    def norm(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    rows: list[tuple[str, str, str]] = []
    copied = 0
    for d in dists:
        name = d.metadata.get("Name") or "?"
        ver = d.version or "?"
        lic = (d.metadata.get("License-Expression") or d.metadata.get("License") or "").strip()
        if not lic:
            for c in d.metadata.get_all("Classifier") or []:
                if c.startswith("License :: OSI Approved ::"):
                    lic = c.rsplit("::", 1)[-1].strip()
                    break
        if not lic or len(lic) > 120 or "\n" in lic:
            lic = "见 licenses/python/ 或发行包元数据"
        rows.append((name, ver, lic.replace("|", "/")))
        folder = licenses_dir / "python" / f"{norm(name)}-{ver}"
        for f in d.files or []:
            rel = Path(str(f))
            if ".." in rel.parts:
                continue
            low = rel.name.lower()
            if not (low.startswith(("license", "copying", "notice", "authors")) or "licenses" in {p.lower() for p in rel.parts}):
                continue
            src = REPO / "tsov" / ".venv" / "Lib" / "site-packages" / rel
            if not src.is_file():
                continue
            dst = folder / rel.name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1

    lines = [
        "# Third-Party Notices — tsov 最小可播包",
        "",
        "本文件汇总随包分发的第三方组件与许可；完整许可文本见 `licenses/`。",
        "",
        "## 外部组件 / 运行时",
        "",
        "- FluidSynth / sndfile：LGPL-2.1+（`licenses/LGPL-2.1.txt`）",
        "- SDL3：zlib License（`licenses/EXTERNAL_COMPONENTS.md`）",
        "- FluidR3_GM.sf2：MIT，Copyright (c) 2000-2002, 2008 Frank Wen（`licenses/FluidR3_GM_MIT.txt`）",
        "- FFmpeg / FFprobe：GPLv3（`ffmpeg/LICENSE`、`ffmpeg/README.txt`；Gyan.dev full_build 8.1.2）",
        "- Python 3.12：PSF License（`python-base/LICENSE.txt`）",
        "- tsov 本体：AGPL-3.0（`LICENSE`）；tsov-host.exe 内含 JUCE（见 `licenses/EXTERNAL_COMPONENTS.md`）",
        "",
        "详细外部组件声明见 `licenses/EXTERNAL_COMPONENTS.md`。",
        "",
        "## Python 依赖包（最小运行时）",
        "",
        "| 包 | 版本 | 许可 |",
        "|---|---|---|",
    ]
    for name, ver, lic in rows:
        lines.append(f"| {name} | {ver} | {lic} |")
    lines.append("")
    lines.append(f"许可文件副本：`licenses/python/`（共 {copied} 个文件）。")
    lines.append("")
    (name_root / "THIRD_PARTY_NOTICES.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"      ✓ 许可声明：THIRD_PARTY_NOTICES.md + licenses/（python 许可文件 {copied} 份）")


def copy_vendor_minimal(name_root: Path) -> None:
    for rel in VENDOR_FILES:
        src = REPO / rel
        if not src.is_file():
            raise SystemExit(f"缺少最小音源文件：{rel}")
        dst = name_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    (name_root / "vendor" / "README.txt").write_text(VENDOR_README, encoding="utf-8")
    print(f"      ✓ vendor 最小白名单 {len(VENDOR_FILES)} 件 + README")


def locate_base_python() -> Path:
    """从 tsov/.venv/pyvenv.cfg 的 home 读基座 python 目录（真目录）。"""
    cfg = REPO / "tsov" / ".venv" / "pyvenv.cfg"
    for line in cfg.read_text(encoding="utf-8").splitlines():
        if line.strip().lower().startswith("home"):
            p = Path(line.split("=", 1)[1].strip())
            if p.is_dir():
                return p.resolve()
    raise SystemExit(f"找不到基座 Python（读 {cfg} 的 home 行失败）")


def locate_ffmpeg() -> tuple[Path, Path]:
    """定位 ffmpeg + ffprobe（ffprobe 优先取 ffmpeg 同目录=同发行版配套）。

    2026-10-09 修复：v0.1.5 只打了 ffmpeg.exe，链路 probe_duration 裸调 ffprobe →
    目标机 WinError 2（用户实报）。两件必须成对进包。
    """
    exe = shutil.which("ffmpeg")
    if not exe:
        raise SystemExit("PATH 里找不到 ffmpeg（打包需要它）")
    ff = Path(exe)
    probe = ff.with_name("ffprobe.exe")
    if not probe.is_file():
        p2 = shutil.which("ffprobe")
        if p2:
            probe = Path(p2)
    if not probe.is_file():
        raise SystemExit("找不到 ffprobe.exe（应在 ffmpeg 同目录；缺它目标机跑链报 WinError 2）——中止打包")
    return ff, probe


def run_check(name_root: Path) -> None:
    """用包内 python-base 跑 bootstrap.py check（不过则中止）。"""
    base_py = name_root / "python-base" / "python.exe"
    boot = name_root / "bootstrap.py"
    r = subprocess.run([str(base_py), str(boot), "check"], text=True, encoding="utf-8",
                       errors="replace", cwd=str(name_root))
    if r.returncode != 0:
        raise SystemExit("包内自检未通过 —— 中止打包（先修问题再重跑）")


def gate_bat(name_root: Path) -> None:
    """启动器字节门禁：批处理必须全 CRLF —— LF-only 会被 cmd 绞碎逐段当命令执行。"""
    data = (name_root / "启动tsov.bat").read_bytes()
    crlf = data.count(b"\r\n")
    lone_lf = data.count(b"\n") - crlf
    if crlf == 0 or lone_lf > 0:
        raise SystemExit(f"启动器行尾非法：CRLF={crlf} 孤LF={lone_lf}（必须全 CRLF）—— 中止打包")
    print(f"      ✓ 启动器行尾 CRLF×{crlf}")


def _user_needle() -> bytes:
    r"""本机用户名 = 装机绝对路径（C:\Users\<name>\…）的特征串——运行时动态取值（不硬编码用户名）。"""
    try:
        name = Path.home().name or os.environ.get("USERNAME", "")
    except Exception:
        name = os.environ.get("USERNAME", "")
    return name.encode("utf-8", errors="replace") if name else b"\x00\x00\x00"


def gate_no_trampoline(name_root: Path) -> None:
    """门禁：venv 的 python 启动器不得是 uv trampoline（嵌死装机路径，换机拉不起子进程）。"""
    needle = _user_needle()
    must = [("tsov/.venv/Scripts/python.exe", True), ("tsov/.venv/Scripts/pythonw.exe", True),
            ("python-base/python.exe", True), ("python-base/pythonw.exe", False)]
    # 完整包（含 GAME）时一并检查；最小包无 GAME venv 跳过
    for rel in ("vendor/GAME/.venv/Scripts/python.exe", "vendor/GAME/.venv/Scripts/pythonw.exe"):
        if (name_root / rel).is_file():
            must.append((rel, True))
    bad = []
    for rel, required in must:
        p = name_root / rel
        if not p.is_file():
            if required:
                bad.append(f"缺 {rel}")
            continue
        head = p.read_bytes()[:65536]
        if b"uv trampoline" in head or needle in head:
            bad.append(rel)
    if bad:
        raise SystemExit("启动器门禁未过（uv trampoline / 装机路径残留）：" + "；".join(bad))
    n = 0
    for d in ("tsov/.venv/Scripts", "vendor/GAME/.venv/Scripts"):
        folder = name_root / d
        if not folder.is_dir():
            continue
        for p in folder.glob("*.exe"):
            try:
                if needle in p.read_bytes():
                    n += 1
            except OSError:
                pass
    if n:
        print(f"      ℹ 另有 {n} 个脚本 exe 嵌装机路径（存量·不在运行链，未处理）")
    print("      ✓ 启动器无 uv trampoline / 装机路径")


def run_bat_smoke(name_root: Path) -> None:
    """真跑一遍「启动tsov.bat check」—— 门禁必须覆盖 bat 本体的 cmd 解析层。"""
    r = subprocess.run(["cmd.exe", "/c", r".\启动tsov.bat", "check"],
                       capture_output=True, stdin=subprocess.DEVNULL,
                       cwd=str(name_root), timeout=600, creationflags=0x08000000)
    raw = r.stdout + r.stderr
    if ("不是内部或外部命令".encode("gbk") in raw or
            "不是内部或外部命令".encode("utf-8") in raw):
        raise SystemExit("启动器冒烟：cmd 解析碎裂（出现「不是内部或外部命令」）—— 中止打包")
    if not ("全部通过".encode("utf-8") in raw or "全部通过".encode("gbk") in raw):
        raise SystemExit("启动器冒烟：未见自检通过标记 —— 中止打包\n"
                         + raw.decode("utf-8", errors="replace")[-2000:])
    print("      ✓ 启动器本体冒烟（cmd 解析 + 自检标记）")


def cleanup_stage_runtime_artifacts(name_root: Path) -> dict[str, int]:
    """移除包内自检生成的现场日志和源码 pycache；保留 venv 预编译缓存。"""
    removed_log = 0
    log_path = name_root / "启动日志.txt"
    try:
        removed_log = int(log_path.is_file())
        log_path.unlink(missing_ok=True)
    except OSError as exc:
        raise SystemExit(f"打包清理失败：无法移除自检日志 {log_path}: {exc}") from exc

    removed_caches = 0
    for dirpath, dirnames, filenames in os.walk(name_root, topdown=True):
        rel = Path(dirpath).relative_to(name_root).parts
        if rel and (rel[0] == "python-base" or rel[:2] == ("tsov", ".venv")):
            dirnames[:] = []
            continue
        for dirname in list(dirnames):
            if dirname == "__pycache__":
                cache = Path(dirpath) / dirname
                shutil.rmtree(cache)
                dirnames.remove(dirname)
                removed_caches += 1
        for filename in filenames:
            if filename.endswith((".pyc", ".pyo")):
                try:
                    (Path(dirpath) / filename).unlink()
                    removed_caches += 1
                except FileNotFoundError:
                    pass
    return {"logs": removed_log, "caches": removed_caches}


def verify_zip_bat(out: Path, folder: str) -> None:
    """zip 级静态预验：包内启动器必须全 CRLF（打完 zip 再对一次账）。"""
    with zipfile.ZipFile(out) as zf:
        entry = None
        for i in zf.infolist():
            n = i.filename
            if n == f"{folder}/启动tsov.bat":
                entry = i
                break
            try:
                alt = n.encode("cp437").decode("gbk")  # 兼容旧 bsdtar 无 UTF-8 标志包
            except Exception:
                alt = n
            if alt == f"{folder}/启动tsov.bat":
                entry = i
                break
        if entry is None:
            raise SystemExit(f"zip 预验：包内找不到 {folder}/启动tsov.bat —— 中止交付")
        data = zf.read(entry)
    if not (entry.flag_bits & 0x800):
        raise SystemExit("zip 预验：中文文件名缺少 UTF-8 标志（Windows 资源管理器会乱码）—— 中止交付")
    crlf = data.count(b"\r\n")
    if crlf == 0 or data.count(b"\n") - crlf > 0:
        raise SystemExit("zip 预验：包内启动器行尾非法 —— 中止交付")
    print(f"      ✓ zip 预验：启动器 CRLF×{crlf} 在包")


def make_zip(stage: Path, folder: str, out: Path) -> None:
    """用 Python zipfile 打包（UTF-8 文件名自动带 0x800 标志，Windows 资源管理器中文不乱码）。

    旧版用 Windows bsdtar 生成的 zip 中文名无 UTF-8 标志，资源管理器按 ANSI 解码会显示乱码
    （如「启动tsov.bat」显示成残名、「使用说明.txt」显示成 `'  __  .txt`）——改走 zipfile。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    print(f"[zip] zipfile(deflate level 1, UTF-8) → {out}")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as zf:
        root = stage / folder
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            for fn in sorted(filenames):
                p = Path(dirpath) / fn
                zf.write(p, p.relative_to(stage).as_posix())


def main() -> int:
    ap = argparse.ArgumentParser(description="打包 tsov 一键开箱包（最小可播包）")
    ap.add_argument("--out", default=None, help="zip 产物路径（默认：work/verify/v03-bundle/）")
    ap.add_argument("--stage", default=str(DEFAULT_STAGE), help="stage 目录")
    ap.add_argument("--skip-zip", action="store_true", help="只出 stage，不压 zip")
    ap.add_argument("--keep-stage", action="store_true", help="保留旧 stage（默认重建）")
    args = ap.parse_args()

    version = read_version()
    folder = f"tsov-v{version}-win64"
    stage = Path(args.stage).resolve()
    name_root = stage / folder
    out = Path(args.out).resolve() if args.out else DEFAULT_OUT_DIR / f"{folder}.zip"

    print(f"[1/7] 版本 {version} · 产物 {folder}")
    if name_root.exists():
        if not args.keep_stage:
            print(f"[2/7] 清理旧 stage：{name_root}")
            shutil.rmtree(name_root)
        else:
            raise SystemExit(f"stage 已存在（--keep-stage）：{name_root}")
    else:
        print("[2/7] stage 全新")
    stage.mkdir(parents=True, exist_ok=True)

    print("[3/7] 复制公开源码 / 文档 / 启动模板 …")
    if not (REPO / HOST_EXE).is_file():
        raise SystemExit(f"缺少 {HOST_EXE}，请先构建 Release 宿主")
    (name_root / HOST_EXE).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO / HOST_EXE, name_root / HOST_EXE)
    tracked = git_tracked_files()
    for d in ROOT_DIRS:
        if d == "docs":
            n = copy_docs_public(name_root, tracked)
            print(f"      ✓ docs（公开面 {n} 件）")
        elif d == "vendor":
            copy_vendor_minimal(name_root)
        else:
            n = copy_tracked_prefix(name_root, tracked, d)
            print(f"      ✓ {d}（公开面 {n} 件）")
    for f in ROOT_FILES:
        src = REPO / f
        if src.is_file():
            shutil.copy2(src, name_root / f)
    shutil.copy2(TEMPLATE / "bootstrap.py", name_root / "bootstrap.py")
    shutil.copy2(TEMPLATE / "start-tsov.bat", name_root / "启动tsov.bat")
    shutil.copy2(TEMPLATE / "update_tsov.py", name_root / "update_tsov.py")
    update_bat = (TEMPLATE / "update-tsov.bat").read_text(encoding="utf-8")
    (name_root / "更新tsov.bat").write_bytes(update_bat.replace("\n", "\r\n").encode("utf-8"))
    (name_root / "使用说明.txt").write_text(
        (TEMPLATE / "readme-cn.txt").read_text(encoding="utf-8").replace("{VERSION}", version),
        encoding="utf-8")
    sample_zip = REPO / SAMPLE_ZIP_REL
    if not sample_zip.is_file():
        raise SystemExit(f"缺少公开示例工程压缩包：{SAMPLE_ZIP_REL}")
    shutil.copy2(sample_zip, name_root / SAMPLE_ZIP_NAME)
    print(f"      ✓ 启动器 / 使用说明 / bootstrap / 示例工程（{SAMPLE_ZIP_NAME}）")

    print("[4/7] 自带运行时：python-base + ffmpeg + 最小 venv …")
    base_src = locate_base_python()
    copy_tree(base_src, name_root / "python-base")
    base_lic = base_src / "LICENSE.txt"
    if base_lic.is_file():
        shutil.copy2(base_lic, name_root / "python-base" / "LICENSE.txt")
    print(f"      ✓ python-base ← {base_src}")
    ff_src, fp_src = locate_ffmpeg()
    (name_root / "ffmpeg").mkdir(exist_ok=True)
    shutil.copy2(ff_src, name_root / "ffmpeg" / "ffmpeg.exe")
    shutil.copy2(fp_src, name_root / "ffmpeg" / "ffprobe.exe")
    ff_lic = ff_src.parent.parent / "LICENSE"
    ff_readme = ff_src.parent.parent / "README.txt"
    if not ff_lic.is_file():
        raise SystemExit(f"ffmpeg 发行目录缺少 LICENSE：{ff_lic}——中止打包（GPL 合规）")
    shutil.copy2(ff_lic, name_root / "ffmpeg" / "LICENSE")
    if ff_readme.is_file():
        shutil.copy2(ff_readme, name_root / "ffmpeg" / "README.txt")
    print(f"      ✓ ffmpeg ← {ff_src}（{ff_src.stat().st_size:,}B）")
    print(f"      ✓ ffprobe ← {fp_src}（{fp_src.stat().st_size:,}B）")
    n_dists, rt_bytes = build_minimal_runtime(name_root)
    write_notices(name_root, minimal_runtime_closure())

    print("[5/7] 搬家修复 + 门禁 + 包内自检 …")
    sys.path.insert(0, str(name_root))
    import bootstrap  # noqa: E402 —— 用包内模板做同款修复（bootstrap.ROOT 已由 __file__ 决定）
    bootstrap.fixup()
    gate_stage(name_root, tracked)
    gate_vendor_minimal(name_root)
    gate_bat(name_root)
    gate_no_trampoline(name_root)
    run_check(name_root)
    run_bat_smoke(name_root)
    cleanup = cleanup_stage_runtime_artifacts(name_root)
    print(f"      ✓ 自检残物清理（启动日志 {cleanup['logs']} 件，源码缓存 {cleanup['caches']} 件）")
    gate_stage(name_root, tracked)
    sanitize_portable_paths(name_root)
    gate_no_private_paths(name_root)
    print("[5/7] 自检通过 ✓")

    if args.skip_zip:
        print(f"[6/7] --skip-zip：完成。stage = {name_root}")
        print(f"[7/7] 跳过压缩（zip 目标 = {out}）")
        return 0
    print("[6/7] 压缩 zip（约 0.5–1 GB，耐心等）…")
    t0 = datetime.now()
    make_zip(stage, folder, out)
    verify_zip_bat(out, folder)
    dt = (datetime.now() - t0).total_seconds()
    print(f"[6/7] 完成 ✓ {out}（{out.stat().st_size:,}B，{dt:.0f}s）")
    print(f"[7/7] 完成。zip 内含顶层目录 {folder}/；解压后双击「启动tsov.bat」即可")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
