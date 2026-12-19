"""P87：纯 Python 合成每轨独立 sfizz VST3 state（解锁多 SFZ 轨实时宿主）。

实测背景（2026-11-30 / 12-01 探针）：
- sfizz.vst3 v1.2+ 保存的 state 为无校验 JUCE `VC2!` + Base64 `<IComponent>` 格式；
- 前 8 字节为 uint64(5)，随后 uint32(len(sfz_utf8) + 1) + `sfz_path\\0` + 77 字节默认参数尾；
- 按规范化 SFZ 路径哈希隔离生成 `output/.tsov-editor/sfizz-auto-<sha1_12>.state`，
  避免所有 SFZ 轨共用同一 `editor_state_path(sfizz)` 互相覆盖。
- 2026-12-17 规避（sfizz 1.2.3 挂音回归 `sfizz-ui #132`）：含非零 `delay_random` / `delay` /
  `delay_cc*` / `delay_oncc*` 的 SFZ 在紧邻短音或音符短于延时层时，`noteOff` 会先于延时起音到达
  而被吞掉，导致带循环点的 sustain 采样持续长音；`ensure_sfizz_state()` 自动在同目录生成剔除
  note-level `delay*` opcode 且重映射采样路径的 `sfizz-safe-<sha1_12>.sfz` 代理文件，
  原外部音色库零改动（保留 `ampeg_delay` / `pitchlfo_delay` 等包络与 LFO opcode）。

本模块为纯工具层，仅依赖标准库与 `core.atomic`，不引入 FastAPI / Web 依赖（ADR-0020）。
"""

from __future__ import annotations

import hashlib
import os
import re
import struct
import tempfile
from pathlib import Path

_JUCE_B64 = ".ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+"
_JUCE_DEC = {ch: idx for idx, ch in enumerate(_JUCE_B64)}

# 从 D:\VST3\sfizz.vst3 默认 save_state() 提取的 77 字节默认参数尾
_SFIZZ_DEFAULT_TAIL = bytes.fromhex(
    "0000000040000000000000000020000001000000003c0000000000dc43000000"
    "0002000000010000000a000000030000000000ffffffff030000000700269349"
    "3f0a000000003f0b000000803f"
)

_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_STATE_DIR = _ROOT / "output" / ".tsov-editor"
_DEFAULT_SFIZZ_CANDIDATES = (
    Path("D:/VST3/sfizz.vst3"),
    Path("C:/Program Files/Common Files/VST3/sfizz.vst3"),
    _ROOT / "vendor" / "vst3" / "sfizz.vst3",
)
_ICOMP_RE = re.compile(r"<IComponent>([^<]+)</IComponent>")
_DELAY_OPCODE_RE = re.compile(
    r"(?<![A-Za-z0-9_])delay(?:_random|_(?:on)?cc\d+)?\s*=\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))",
    re.IGNORECASE,
)
_OPCODE_ASSIGN_RE = re.compile(r"(?<![A-Za-z0-9_])(sample|default_path)\s*=", re.IGNORECASE)
_NEXT_TOKEN_RE = re.compile(r"\s+(?:[A-Za-z_]\w*\s*=|<[A-Za-z_]\w*>)")
_INCLUDE_RE = re.compile(r'(#include\s*)(["\'])([^"\']+)\2', re.IGNORECASE)


def _valid_sfizz_vst3(path: str | Path) -> Path | None:
    """校验 VST3 单文件或 bundle；bundle 内必须存在 Windows VST3 二进制。"""
    candidate = Path(path).expanduser()
    if candidate.is_file() and candidate.suffix.lower() == ".vst3":
        return candidate.resolve()
    if candidate.is_dir() and candidate.suffix.lower() == ".vst3":
        if any(inner.is_file() for inner in candidate.glob("Contents/*/*.vst3")):
            return candidate.resolve()
    return None


def find_sfizz_vst3() -> Path | None:
    """定位可用的 sfizz.vst3；环境变量覆盖优先，默认路径按固定顺序探测。"""
    if os.environ.get("TSOV_SFZ_BUILTIN") == "1":
        return None

    override = os.environ.get("TSOV_SFIZZ_VST3", "").strip()
    if override:
        found = _valid_sfizz_vst3(override)
        if found is not None:
            return found

    for candidate in _DEFAULT_SFIZZ_CANDIDATES:
        found = _valid_sfizz_vst3(candidate)
        if found is not None:
            return found
    return None


def juce_b64_encode(data: bytes) -> str:
    """将字节序列编码为 JUCE `MemoryBlock::toBase64Encoding` 格式（`<len>.<b64>`）。"""
    out: list[str] = []
    n = len(data)
    for i in range(0, n, 3):
        b0 = data[i]
        b1 = data[i + 1] if i + 1 < n else 0
        b2 = data[i + 2] if i + 2 < n else 0
        v = b0 | (b1 << 8) | (b2 << 16)
        out.append(_JUCE_B64[v & 63])
        out.append(_JUCE_B64[(v >> 6) & 63])
        if i + 1 < n:
            out.append(_JUCE_B64[(v >> 12) & 63])
        if i + 2 < n:
            out.append(_JUCE_B64[(v >> 18) & 63])
    return f"{n}." + "".join(out)


def juce_b64_decode(text: str) -> bytes:
    """解码 JUCE `MemoryBlock::fromBase64Encoding` 格式字符串。"""
    if "." not in text:
        raise ValueError("JUCE Base64 格式非法：缺少长度前缀 '.'")
    n_str, body = text.split(".", 1)
    n = int(n_str)
    if n < 0:
        raise ValueError(f"JUCE Base64 长度非法：{n}")
    out = bytearray()
    for i in range(0, len(body), 4):
        c0 = _JUCE_DEC[body[i]]
        c1 = _JUCE_DEC[body[i + 1]] if i + 1 < len(body) else 0
        c2 = _JUCE_DEC[body[i + 2]] if i + 2 < len(body) else 0
        c3 = _JUCE_DEC[body[i + 3]] if i + 3 < len(body) else 0
        v = c0 | (c1 << 6) | (c2 << 12) | (c3 << 18)
        out.extend((v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF))
    if len(out) < n:
        raise ValueError(f"JUCE Base64 数据截断：期望 {n} 字节，实得 {len(out)} 字节")
    return bytes(out[:n])


def build_sfizz_state(sfz_path: str | Path) -> bytes:
    """为指定 `.sfz` 路径合成 sfizz VST3 可加载的 `VC2!` 二进制状态。"""
    raw = str(sfz_path).strip()
    if not raw:
        raise ValueError("SFZ 路径不能为空")
    try:
        raw.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError(
            f"sfizz 不支持含非 ASCII / 中文字符的 SFZ 路径：{raw!r}（请将 SFZ 及采样移至纯 ASCII 路径）"
        ) from exc

    sfz_bytes = raw.encode("ascii") + b"\x00"
    comp = struct.pack("<QI", 5, len(sfz_bytes)) + sfz_bytes + _SFIZZ_DEFAULT_TAIL
    ic = juce_b64_encode(comp)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\r\n\r\n'
        f"<VST3PluginState>\r\n  <IComponent>{ic}</IComponent>\r\n</VST3PluginState>\r\n"
    ).encode("utf-8")
    return b"VC2!" + struct.pack("<I", len(xml)) + xml + b"\x00"


def parse_sfizz_state_path(state_bytes: bytes) -> str:
    """从合成或导出的 sfizz `VC2!` state 中提取内嵌 SFZ 路径（测试与校验用）。"""
    if len(state_bytes) < 12 or state_bytes[:4] != b"VC2!":
        raise ValueError("非法的 JUCE VC2! 状态头")
    xml_len = struct.unpack("<I", state_bytes[4:8])[0]
    xml_end = 8 + xml_len
    if xml_end > len(state_bytes):
        raise ValueError("VC2! XML 长度越界")
    xml_text = state_bytes[8:xml_end].decode("utf-8", errors="replace")
    m = _ICOMP_RE.search(xml_text)
    if not m:
        raise ValueError("VC2! 状态缺少 <IComponent> 节点")
    comp = juce_b64_decode(m.group(1).strip())
    if len(comp) < 13:
        raise ValueError("sfizz IComponent 数据过短")
    str_len = struct.unpack("<I", comp[8:12])[0]
    if str_len <= 0 or 12 + str_len > len(comp):
        raise ValueError("sfizz SFZ 路径长度字段非法")
    return comp[12 : 12 + str_len].rstrip(b"\x00").decode("utf-8", errors="replace")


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


def _resolve_sfz_rel_path(raw: str, base_dir: Path) -> str:
    cleaned = raw.strip()
    if not cleaned or cleaned.startswith("*"):
        return cleaned
    candidate = Path(cleaned.replace("\\", "/"))
    if candidate.is_absolute():
        return cleaned
    return str((base_dir / candidate).resolve())


def _rewrite_sfz_line_paths(code: str, sfz_dir: Path, sample_base: Path) -> tuple[str, Path]:
    """重写单行 SFZ 代码中的 `#include`、`default_path=` 与 `sample=` 为绝对路径。"""
    def _repl_include(match: re.Match[str]) -> str:
        prefix, quote, rel = match.group(1), match.group(2), match.group(3)
        return f"{prefix}{quote}{_resolve_sfz_rel_path(rel, sfz_dir)}{quote}"

    line = _INCLUDE_RE.sub(_repl_include, code)
    out_parts: list[str] = []
    pos = 0
    while True:
        match = _OPCODE_ASSIGN_RE.search(line, pos)
        if match is None:
            out_parts.append(line[pos:])
            break
        key = match.group(1).lower()
        val_start = match.end()
        if val_start < len(line) and line[val_start] in ('"', "'"):
            quote = line[val_start]
            end_quote = line.find(quote, val_start + 1)
            if end_quote != -1:
                raw_val = line[val_start + 1 : end_quote]
                val_end = end_quote + 1
                quoted = quote
            else:
                raw_val = line[val_start:]
                val_end = len(line)
                quoted = ""
        else:
            nxt = _NEXT_TOKEN_RE.search(line, val_start)
            val_end = nxt.start() if nxt is not None else len(line)
            raw_val = line[val_start:val_end]
            quoted = ""

        if key == "default_path":
            # 吸收 default_path 到后续 sample 解析基路径，避免与绝对路径重复拼接
            stripped_val = raw_val.strip()
            if stripped_val:
                cand = Path(stripped_val.replace("\\", "/"))
                sample_base = cand.resolve() if cand.is_absolute() else (sfz_dir / cand).resolve()
            else:
                sample_base = sfz_dir
            out_parts.append(line[pos : match.start()].rstrip())
            pos = val_end
            continue

        trailing_ws = ""
        if not quoted:
            stripped_r = raw_val.rstrip()
            trailing_ws = raw_val[len(stripped_r) :]
            raw_val = stripped_r
        rewritten = _resolve_sfz_rel_path(raw_val, sample_base)
        out_parts.append(line[pos : match.end()])
        out_parts.append(f"{quoted}{rewritten}{quoted}{trailing_ws}")
        pos = val_end

    return "".join(out_parts), sample_base


def sanitize_sfz_for_sfizz(text: str, sfz_dir: Path) -> str | None:
    """若 SFZ 含非零 `delay` / `delay_random` / `delay_cc*`，返回剔除该族 opcode 且路径绝对化的代理文本；否则返回 None。"""
    stripped_any = False
    sample_base = sfz_dir.resolve()
    out_lines: list[str] = []

    for raw_line in text.splitlines():
        if "//" in raw_line:
            code, comment = raw_line.split("//", 1)
            comment_suffix = "//" + comment
        else:
            code, comment_suffix = raw_line, ""

        def _strip_delay_opcode(match: re.Match[str]) -> str:
            nonlocal stripped_any
            try:
                val = float(match.group(1))
            except ValueError:
                return match.group(0)
            if val == 0.0:
                return match.group(0)
            stripped_any = True
            return ""

        new_code = _DELAY_OPCODE_RE.sub(_strip_delay_opcode, code)
        if new_code != code:
            new_code = re.sub(r"[ \t]{2,}", " ", new_code).strip()
            if new_code and comment_suffix:
                new_code += " "

        new_code, sample_base = _rewrite_sfz_line_paths(new_code, sfz_dir, sample_base)
        out_lines.append(new_code + comment_suffix)

    if not stripped_any:
        return None
    return "\n".join(out_lines) + "\n"


def _write_if_changed(path: Path, data: bytes) -> None:
    if path.is_file():
        try:
            if path.read_bytes() == data:
                return
        except OSError:
            pass
    _write_bytes_atomic(path, data)


def ensure_sfizz_state(sfz_path: str | Path, out_dir: Path | None = None) -> Path:
    """确保目标 `.sfz` 拥有专属 sfizz `.state` 文件并按路径哈希幂等缓存。"""
    resolved = Path(sfz_path).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"SFZ 文件不存在：{resolved}")

    # 校验源路径 ASCII（sfizz 不支持非 ASCII 路径；代理文本内嵌采样路径也会继承该前缀）
    try:
        str(resolved).encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError(
            f"sfizz 不支持含非 ASCII / 中文字符的 SFZ 路径：{str(resolved)!r}（请将 SFZ 及采样移至纯 ASCII 路径）"
        ) from exc

    target_dir = Path(out_dir) if out_dir is not None else _DEFAULT_STATE_DIR
    digest = hashlib.sha1(str(resolved).lower().encode("utf-8")).hexdigest()[:12]

    effective_sfz = resolved
    proxy_payload: tuple[Path, bytes] | None = None
    raw_text = resolved.read_text(encoding="utf-8", errors="replace")
    sanitized = sanitize_sfz_for_sfizz(raw_text, resolved.parent)
    if sanitized is not None:
        proxy_sfz = (target_dir / f"sfizz-safe-{digest}.sfz").resolve()
        proxy_payload = (proxy_sfz, sanitized.encode("utf-8"))
        effective_sfz = proxy_sfz

    payload = build_sfizz_state(str(effective_sfz))
    if proxy_payload is not None:
        _write_if_changed(*proxy_payload)
    out = target_dir / f"sfizz-auto-{digest}.state"
    _write_if_changed(out, payload)
    return out
