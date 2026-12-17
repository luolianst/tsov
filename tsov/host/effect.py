"""效果器链（ADR-0013「插件标准兼容」接口层；效果链落地）。

- ``EffectProcessor``：音频处理接口（``process(audio) -> audio``），与音源解耦
- ``EffectChain``：基于 **pedalboard 内置效果器** 的具体实现
  （免费、离线、确定性；不引入第三方付费插件）
- ``apply_effect_chain``：混音层（host/mix）调用点
- ``effect_tail_seconds``：空间类效果尾巴估算（渲染长度补偿，导出矩阵一致性前提）

约定：
- 效果链在混音层作用于 **pan 后** 的 stereo 缓冲（让 reverb 有真实立体声尾巴；
  mute/solo/推子先于效果生效，静音轨不会漏出残响）
- 未知效果类型：明确报错（失败要响）；未知参数键：丢弃并记录到
  ``dropped_params``（``strict=True`` 时直接报错——预设校验用）
- 参数值按已知范围钳制；同一链重复处理同一输入 = 逐样本一致（无随机性）
"""

from __future__ import annotations

import abc
import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np

from ..core.atomic import write_json_atomic
from ..core.score import Effect
from .params import effect_param_ranges

_VST3_LOCK = threading.Lock()
_VST3_QUEUE: queue.Queue | None = None
_VST3_THREAD_ID: int | None = None

_PROBE_MARKER = "__TSOV_FX_META__:"
_VST3_FX_META_CACHE: dict[tuple[str, int, int], dict] = {}
_VST3_NORMALIZED_PARAM_CACHE: dict[tuple[str, int, int, str, str], tuple[str, float] | None] = {}
_VST3_FX_CACHE_LOCK = threading.Lock()


def _ensure_vst3_thread() -> queue.Queue:
    """保证进程内全部 pedalboard VST3 load/process 落在同一专职线程，避免跨线程重载报错。"""
    global _VST3_QUEUE, _VST3_THREAD_ID
    with _VST3_LOCK:
        if _VST3_QUEUE is not None:
            return _VST3_QUEUE
        q: queue.Queue = queue.Queue()
        ready = threading.Event()

        def _loop() -> None:
            global _VST3_THREAD_ID
            _VST3_THREAD_ID = threading.get_ident()
            ready.set()
            while True:
                fn, ev, box = q.get()
                try:
                    box["val"] = fn()
                except BaseException as exc:  # noqa: BLE001
                    box["err"] = exc
                finally:
                    ev.set()

        t = threading.Thread(target=_loop, name="tsov-pedalboard-vst3", daemon=True)
        t.start()
        ready.wait()
        _VST3_QUEUE = q
        return q


def _run_on_vst3_thread(fn):
    q = _ensure_vst3_thread()
    if threading.get_ident() == _VST3_THREAD_ID:
        return fn()
    ev = threading.Event()
    box: dict = {}
    q.put((fn, ev, box))
    ev.wait()
    if "err" in box:
        raise box["err"]
    return box.get("val")


class _VST3Proxy:
    """将 VST3 插件 process() 固定转发到专职 VST3 线程，兼容 MCP 线程池并发调度。"""

    def __init__(self, plugin):
        self._plugin = plugin

    def process(self, audio, samplerate):
        return _run_on_vst3_thread(lambda: self._plugin.process(audio, samplerate))

# ------------------------------------------------------------------
# 效果类型注册表：kind → (pedalboard 类名, 参数白名单[键 → 钳制范围/None])
# v0.2 批C 前段（R1 地基件）：参数范围数据迁往 host/params.py（单一来源）；
# 本别名保持既有内部引用与外部导入零改动（形状完全一致）。
# ------------------------------------------------------------------

_PARAM_RANGES: dict[str, dict[str, tuple[float, float] | None]] = effect_param_ranges()

_PLUGIN_NAMES: dict[str, str] = {
    "reverb": "Reverb", "delay": "Delay", "compressor": "Compressor", "chorus": "Chorus",
    "distortion": "Distortion", "gain": "Gain", "highpass": "HighpassFilter",
    "lowpass": "LowpassFilter", "limiter": "Limiter", "brickwall": "BrickwallLimiter",
    "phaser": "Phaser",
}


def effect_kinds() -> list[str]:
    """已支持的效果类型列表（含 vst3 托管：path 指向内层二进制）。"""
    return sorted(list(_PARAM_RANGES) + ["vst3"])


def param_spec(kind: str) -> dict:
    """参数表（只读快照）：{key: [lo, hi] | None}；未知 kind → {}。"""
    return {k: (list(v) if v else None) for k, v in (_PARAM_RANGES.get(str(kind)) or {}).items()}


def param_defaults() -> dict[str, dict[str, float]]:
    """各 kind 的注册表参数默认值（读 pedalboard 默认构造实例；缺失/非数值 → 跳过该键）。

    v0.2 批C 后段（P26）：UI「重置」按钮的数据源（只读；vst3 无默认值表）。
    """
    out: dict[str, dict[str, float]] = {}
    for kind in _PARAM_RANGES:
        try:
            plugin = _plugin_class(kind)()
        except Exception:  # noqa: BLE001 —— 默认值缺失不阻断 meta
            continue
        vals: dict[str, float] = {}
        for key in _PARAM_RANGES[kind]:
            try:
                vals[key] = float(getattr(plugin, key))
            except (AttributeError, TypeError, ValueError):
                continue
        out[kind] = vals
    return out


def _clamp(kind: str, key: str, value) -> float:
    rng = _PARAM_RANGES[kind].get(key)
    v = float(value)
    if rng is None:
        return v
    lo, hi = rng
    return float(min(hi, max(lo, v)))


def _plugin_class(kind: str):
    import pedalboard

    name = _PLUGIN_NAMES.get(kind)
    if name is None or not hasattr(pedalboard, name):
        raise ValueError(
            f"不支持的效果类型：{kind!r}（可用：{', '.join(effect_kinds())}）"
        )
    return getattr(pedalboard, name)


def _resolve_vst3_binary(path: str | Path) -> str:
    """外层 .vst3 bundle 目录 → 内层平台二进制；单文件 .vst3 或普通文件原样返回。"""
    import os
    from pathlib import Path

    raw = str(path or "").strip()
    if not raw:
        return ""
    p = Path(raw)
    if os.path.isfile(raw):
        return raw
    if os.path.isdir(raw):
        for sub in ("x86_64-win", "Win64"):
            d = p / "Contents" / sub
            if not d.is_dir():
                continue
            exact = d / p.name
            if exact.is_file():
                return str(exact)
            cands = sorted(x for x in d.glob("*.vst3") if x.is_file())
            if cands:
                return str(cands[0])
    return raw


def resolve_vst3_binary(path: str | Path) -> str:
    """公开别名：将 VST3 bundle 目录解析为 pedalboard 可加载的内层二进制路径。"""
    return _resolve_vst3_binary(path)


def _coerce_vst3_param_spec(ptype_name: str, rng, valid, key: str, value):
    """按参数类型与元数据范围转换并校验单个 VST3 效果器参数值。"""
    import math

    if ptype_name == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            s = value.strip().lower()
            if s in ("true", "1", "on", "yes"):
                return True
            if s in ("false", "0", "off", "no"):
                return False
        raise ValueError(f"vst3 参数 {key!r} 需要布尔值（true/false），收到 {value!r}")
    if ptype_name == "str":
        sval = str(value)
        valid_list = list(valid or [])
        if valid_list and sval not in valid_list:
            raise ValueError(f"vst3 参数 {key!r} 取值非法 {sval!r}（可选：{', '.join(map(str, valid_list[:12]))}）")
        return sval
    try:
        fv = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"vst3 参数 {key!r} 需要数值，收到 {value!r}") from exc
    if not math.isfinite(fv):
        raise ValueError(f"vst3 参数 {key!r} 数值非法：{value!r}")
    if isinstance(rng, (tuple, list)) and len(rng) >= 2 and rng[0] is not None and rng[1] is not None:
        try:
            lo, hi = float(rng[0]), float(rng[1])
            if fv < lo - 1e-6 or fv > hi + 1e-6:
                raise ValueError(f"vst3 参数 {key!r}={fv} 超出范围 [{lo}, {hi}]")
            fv = min(hi, max(lo, fv))
        except (TypeError, ValueError) as exc:
            if "超出范围" in str(exc):
                raise
    return fv


def _coerce_vst3_param_value(prm, key: str, value):
    """按 pedalboard AudioProcessorParameter 类型转换并校验参数值。"""
    ptype = getattr(prm, "type", float)
    ptype_name = getattr(ptype, "__name__", str(ptype))
    return _coerce_vst3_param_spec(
        ptype_name,
        getattr(prm, "range", None),
        getattr(prm, "valid_values", None),
        key,
        value,
    )


def _set_vst3_param(plugin, key: str, value) -> None:
    """设置单个 VST3 效果器参数（支持 float / bool / 离散 str）。"""
    params = getattr(plugin, "parameters", None) or {}
    if key in params:
        typed_val = _coerce_vst3_param_value(params[key], key, value)
        try:
            setattr(plugin, key, typed_val)
            return
        except Exception as exc:  # noqa: BLE001
            if isinstance(typed_val, (int, float)):
                try:
                    params[key] = float(typed_val)
                    return
                except Exception:  # noqa: BLE001
                    pass
            raise ValueError(f"vst3 参数设置失败：{key}={value!r}（{exc}）") from exc
    if hasattr(plugin, key):
        try:
            setattr(plugin, key, float(value) if not isinstance(value, (bool, str)) else value)
            return
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"vst3 参数设置失败：{key}={value!r}（{exc}）") from exc
    cands = [k for k in params if key.lower() in k.lower()][:6]
    hint = f"（相近参数：{', '.join(cands)}）" if cands else ""
    raise ValueError(f"vst3 未知参数：{key!r}{hint}")


def _json_safe_scalar(val):
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    return str(val)


def _extract_vst3_meta(plugin, resolved: str) -> dict:
    is_inst = bool(getattr(plugin, "is_instrument", False))
    all_items: list[dict] = []
    if not is_inst:
        for k, prm in (getattr(plugin, "parameters", None) or {}).items():
            label = str(getattr(prm, "label", "") or "")
            ptype = getattr(prm, "type", float)
            ptype_name = getattr(ptype, "__name__", str(ptype))
            cur_val = _json_safe_scalar(getattr(plugin, k, None))
            entry: dict = {
                "name": str(k),
                "label": label,
                "type": ptype_name,
                "default_value": cur_val,
            }
            units = getattr(prm, "units", None)
            if units:
                entry["units"] = str(units)
            rng = getattr(prm, "range", None)
            if isinstance(rng, (tuple, list)) and len(rng) >= 2 and rng[0] is not None and rng[1] is not None:
                entry["range"] = [_json_safe_scalar(rng[0]), _json_safe_scalar(rng[1])]
            valid = list(getattr(prm, "valid_values", None) or [])
            if valid and (ptype_name in ("bool", "str") or len(valid) <= 12):
                entry["valid_values"] = [_json_safe_scalar(x) for x in valid]
            all_items.append(entry)
    return {
        "kind": "vst3",
        "plugin_name": str(getattr(plugin, "name", "") or resolved),
        "is_instrument": is_inst,
        "path": resolved,
        "params": all_items,
    }


def _cli_probe_vst3(resolved: str) -> None:
    """子进程入口：隔离探测单个 VST3 效果器元数据，崩溃不影响父进程。"""
    import pedalboard

    try:
        plugin = pedalboard.load_plugin(resolved)
        meta = _extract_vst3_meta(plugin, resolved)
        payload = {"ok": True, "meta": meta}
    except Exception as exc:  # noqa: BLE001
        payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print(_PROBE_MARKER + json.dumps(payload, ensure_ascii=False), flush=True)


def _probe_vst3_effect_meta_inproc(resolved: str) -> dict:
    def _probe() -> dict:
        import pedalboard

        try:
            plugin = pedalboard.load_plugin(resolved)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"vst3 加载失败：{resolved}（{exc}）") from exc
        return _extract_vst3_meta(plugin, resolved)

    return _run_on_vst3_thread(_probe)


def _probe_vst3_effect_meta_subprocess(resolved: str, *, timeout: float = 45.0) -> dict:
    code = "import sys; from tsov.host.effect import _cli_probe_vst3; _cli_probe_vst3(sys.argv[1])"
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code, resolved],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"vst3 效果自省超时（>{timeout:.0f}s）：{resolved}") from exc
    if proc.returncode != 0:
        rc = proc.returncode & 0xFFFFFFFF
        raise ValueError(f"vst3 效果自省崩溃（子进程已隔离，exit={rc:#x}）：{resolved}")
    for line in reversed((proc.stdout or "").splitlines()):
        if line.startswith(_PROBE_MARKER):
            try:
                msg = json.loads(line[len(_PROBE_MARKER):])
            except ValueError as exc:
                raise ValueError(f"vst3 效果自省输出解析失败：{resolved}") from exc
            if not msg.get("ok"):
                raise ValueError(f"vst3 加载失败：{resolved}（{msg.get('error') or '未知错误'}）")
            return dict(msg["meta"])
    raise ValueError(f"vst3 效果自省无有效输出：{resolved}")


def _get_vst3_effect_meta(raw_path: str) -> dict:
    """获取 VST3 效果器元数据：真实插件走子进程隔离 + 文件指纹缓存，防原生崩溃拖垮 MCP。"""
    import pedalboard

    resolved = _resolve_vst3_binary(raw_path)
    if not resolved or not os.path.isfile(resolved):
        raise ValueError(f"vst3 路径不存在：{raw_path}")

    load_fn = getattr(pedalboard, "load_plugin", None)
    inproc = (
        os.environ.get("TSOV_FX_INPROC") == "1"
        or not str(getattr(load_fn, "__module__", "")).startswith("pedalboard")
    )
    if inproc:
        return _probe_vst3_effect_meta_inproc(resolved)

    st = os.stat(resolved)
    cache_key = (resolved, int(st.st_mtime_ns), int(st.st_size))
    with _VST3_FX_CACHE_LOCK:
        cached = _VST3_FX_META_CACHE.get(cache_key)
    if cached is not None:
        return cached
    meta = _probe_vst3_effect_meta_subprocess(resolved)
    with _VST3_FX_CACHE_LOCK:
        _VST3_FX_META_CACHE[cache_key] = meta
    return meta


def _fallback_numeric_vst3_params(raw_params: dict | None) -> dict[str, float]:
    import math

    out: dict[str, float] = {}
    for key, value in dict(raw_params or {}).items():
        if key in ("path", "state_path"):
            continue
        if isinstance(value, (int, float)) and not isinstance(value, str):
            fv = float(value)
            if math.isfinite(fv):
                out[str(key)] = fv
    return out


def _is_real_vst3_binary(resolved: str) -> bool:
    if not resolved or not os.path.isfile(resolved):
        return False
    try:
        if os.path.getsize(resolved) < 4096:
            return False
        if os.name == "nt":
            with open(resolved, "rb") as fh:
                return fh.read(2) == b"MZ"
        return True
    except OSError:
        return False


def _extract_vst3_display_name(prm) -> str:
    text = str(prm)
    marker = 'name="'
    idx = text.find(marker)
    if idx < 0:
        return ""
    start = idx + len(marker)
    end = text.find('"', start)
    return text[start:end] if end >= 0 else ""


def _resolve_vst3_pairs_with_plugin(
    plugin, pairs: list[tuple[str, object]]
) -> list[tuple[str, float] | None]:
    import math

    pb_params = getattr(plugin, "parameters", None) or {}
    pb_items = list(pb_params.items())
    display_names = {pb_k: _extract_vst3_display_name(prm) for pb_k, prm in pb_items}
    pb_indices = {pb_k: int(getattr(prm, "index", idx)) for idx, (pb_k, prm) in enumerate(pb_items)}
    resolved_list: list[tuple[str, float] | None] = []

    for key, value in pairs:
        if key.isdigit():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                fv = float(value)
                if math.isfinite(fv):
                    resolved_list.append((key, min(1.0, max(0.0, fv))))
                    continue
            resolved_list.append(None)
            continue

        prm = pb_params.get(key)
        dname = display_names.get(key, "")
        use_pedalboard = (
            prm is not None
            and (
                key != dname
                or isinstance(value, (bool, str))
                or not isinstance(value, (int, float))
                or float(value) < 0.0
                or float(value) > 1.0
            )
        )
        if use_pedalboard and prm is not None:
            try:
                typed_val = _coerce_vst3_param_value(prm, key, value)
                raw_val = float(prm.get_raw_value_for(typed_val))
                if math.isfinite(raw_val):
                    raw_val = min(1.0, max(0.0, raw_val))
                    resolved_list.append((str(pb_indices[key]), raw_val))
                    continue
            except (ValueError, TypeError, AttributeError):
                # 越界/未知字符串值：若本身是数值且在 [0, 1] 才透传，否则跳过防宿主崩溃
                pass

        if isinstance(value, bool):
            resolved_list.append((key, 1.0 if value else 0.0))
        elif isinstance(value, (int, float)):
            fv = float(value)
            if math.isfinite(fv):
                resolved_list.append((key, fv))
            else:
                resolved_list.append(None)
        else:
            resolved_list.append(None)

    return resolved_list


def _cli_resolve_vst3_params() -> None:
    """子进程入口：批量将 pedalboard 物理/布尔/枚举参数映射到 JUCE 索引与归一化值。"""
    import pedalboard

    try:
        req = json.loads(sys.stdin.read() or "{}")
        resolved = str(req["resolved"])
        raw_pairs = req.get("pairs") or []
        pairs = [(str(item["k"]), item.get("v")) for item in raw_pairs]
        plugin = pedalboard.load_plugin(resolved)
        mapped = _resolve_vst3_pairs_with_plugin(plugin, pairs)
        payload = {"ok": True, "mapped": [list(x) if x is not None else None for x in mapped]}
    except Exception as exc:  # noqa: BLE001
        payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print(_PROBE_MARKER + json.dumps(payload, ensure_ascii=False), flush=True)


def _probe_resolve_vst3_params_subprocess(
    resolved: str, pairs: list[tuple[str, object]], *, timeout: float = 45.0
) -> list[tuple[str, float] | None]:
    code = "from tsov.host.effect import _cli_resolve_vst3_params; _cli_resolve_vst3_params()"
    stdin_payload = json.dumps(
        {
            "resolved": resolved,
            "pairs": [{"k": k, "v": v} for k, v in pairs],
        },
        ensure_ascii=False,
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        rc = proc.returncode & 0xFFFFFFFF
        raise ValueError(f"vst3 参数归一化子进程崩溃（exit={rc:#x}）：{resolved}")
    for line in reversed((proc.stdout or "").splitlines()):
        if line.startswith(_PROBE_MARKER):
            msg = json.loads(line[len(_PROBE_MARKER):])
            if not msg.get("ok"):
                raise ValueError(msg.get("error") or "vst3 param resolve failed")
            return [
                (str(item[0]), float(item[1])) if item is not None else None
                for item in (msg.get("mapped") or [])
            ]
    raise ValueError(f"vst3 参数归一化子进程无有效输出：{resolved}")


def _param_cache_val_key(value: object) -> str:
    if isinstance(value, bool):
        return f"b:{int(value)}"
    if isinstance(value, (int, float)):
        return f"n:{float(value)!r}"
    return f"s:{value!r}"


def _is_normalized_display_param(key: str, value: object) -> bool:
    """判断参数是否已是 JUCE 归一化显示名/索引，无需 pedalboard 物理量映射。"""
    import math

    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    fv = float(value)
    if not math.isfinite(fv):
        return False
    return key.isdigit() or (
        0.0 <= fv <= 1.0
        and (not key.isidentifier() or key != key.lower())
    )


def _vst3_param_cache_path() -> Path:
    configured = os.environ.get("TSOV_VST3_PARAM_CACHE_PATH")
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "tmp" / "vst3-param-cache.json"


def _read_vst3_param_disk_cache(
    path: Path,
) -> dict[tuple[str, int, int, str, str], tuple[str, float] | None]:
    """读取持久化参数映射缓存；格式异常或 I/O 失败时按空缓存处理。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise ValueError("unsupported vst3 param cache")
        raw_entries = payload.get("entries")
        if not isinstance(raw_entries, list):
            raise ValueError("invalid vst3 param cache entries")

        out: dict[tuple[str, int, int, str, str], tuple[str, float] | None] = {}
        for raw_entry in raw_entries:
            if not isinstance(raw_entry, list) or len(raw_entry) != 2:
                continue
            raw_key, raw_mapped = raw_entry
            if not isinstance(raw_key, list) or len(raw_key) != 5:
                continue
            resolved, mtime_ns, size, key, value_key = raw_key
            if (
                not isinstance(resolved, str)
                or not isinstance(key, str)
                or not isinstance(value_key, str)
                or not isinstance(mtime_ns, int)
                or isinstance(mtime_ns, bool)
                or not isinstance(size, int)
                or isinstance(size, bool)
            ):
                continue
            if raw_mapped is None:
                mapped = None
            elif (
                isinstance(raw_mapped, list)
                and len(raw_mapped) == 2
                and isinstance(raw_mapped[0], str)
            ):
                try:
                    mapped = (raw_mapped[0], float(raw_mapped[1]))
                except (TypeError, ValueError):
                    continue
                if not 0.0 <= mapped[1] <= 1.0:
                    continue
            else:
                continue
            out[(resolved, mtime_ns, size, key, value_key)] = mapped
        return out
    except (OSError, ValueError):
        return {}


def _write_vst3_param_disk_cache(
    path: Path,
    cache: dict[tuple[str, int, int, str, str], tuple[str, float] | None],
) -> None:
    """原子写入持久化参数映射缓存；失败时静默保留纯内存行为。"""
    try:
        entries = []
        for cache_key, mapped in cache.items():
            entries.append(
                [
                    list(cache_key),
                    list(mapped) if mapped is not None else None,
                ]
            )
        write_json_atomic(
            path,
            {"version": 1, "entries": entries},
            indent=0,
            ensure_ascii=False,
            sort_keys=True,
        )
    except (OSError, ValueError):
        pass


def resolve_vst3_params_batch(
    requests: list[tuple[str, dict | None]]
) -> list[dict[str, float]]:
    """将若干 VST3 效果/乐器的 pedalboard 风格参数批量转为 tsov-host 归一化参数字典。

    - 对测试/占位假文件（<4KB 或非二进制）及 ``TSOV_LIVE_SKIP_VST3_PARAM_MAP=1`` 直接回退数值透传。
    - 对真实 VST3 二进制，按插件路径聚合后单次子进程隔离加载，并将每个 (键, 值) 缓存到内存。
    - 保留直接以 JUCE 显示名/数字索引传入的归一化参数（如 ``{"Mix": 0.35}``）。
    """
    import math
    import pedalboard

    if os.environ.get("TSOV_LIVE_SKIP_VST3_PARAM_MAP") == "1":
        return [_fallback_numeric_vst3_params(raw) for _, raw in requests]

    load_fn = getattr(pedalboard, "load_plugin", None)
    inproc = (
        os.environ.get("TSOV_FX_INPROC") == "1"
        or not str(getattr(load_fn, "__module__", "")).startswith("pedalboard")
    )
    use_disk_cache = (
        not inproc
        and os.environ.get("TSOV_VST3_PARAM_CACHE_DISABLE") != "1"
    )
    cache_path = _vst3_param_cache_path() if use_disk_cache else None
    disk_cache: dict[tuple[str, int, int, str, str], tuple[str, float] | None] | None = None
    disk_updates: dict[
        tuple[str, int, int, str, str], tuple[str, float] | None
    ] = {}

    per_req_items: list[tuple[tuple[str, int, int] | None, list[tuple[str, object]]]] = []
    uncached_by_ver: dict[tuple[str, int, int], dict[tuple[str, str], tuple[str, object]]] = {}

    for raw_path, raw_params in requests:
        items = [
            (str(k), v)
            for k, v in dict(raw_params or {}).items()
            if k not in ("path", "state_path") and v is not None
        ]
        if not items:
            per_req_items.append((None, []))
            continue
        resolved = _resolve_vst3_binary(raw_path)
        if not _is_real_vst3_binary(resolved):
            per_req_items.append((None, items))
            continue
        try:
            st = os.stat(resolved)
        except OSError:
            per_req_items.append((None, items))
            continue
        ver = (resolved, int(st.st_mtime_ns), int(st.st_size))
        per_req_items.append((ver, items))
        for k, v in items:
            if _is_normalized_display_param(k, v):
                continue
            vk = _param_cache_val_key(v)
            ckey = (*ver, k, vk)
            with _VST3_FX_CACHE_LOCK:
                hit = ckey in _VST3_NORMALIZED_PARAM_CACHE
            if not hit and use_disk_cache and cache_path is not None:
                if disk_cache is None:
                    disk_cache = _read_vst3_param_disk_cache(cache_path)
                if ckey in disk_cache:
                    with _VST3_FX_CACHE_LOCK:
                        _VST3_NORMALIZED_PARAM_CACHE.setdefault(ckey, disk_cache[ckey])
                        hit = ckey in _VST3_NORMALIZED_PARAM_CACHE
            if not hit:
                uncached_by_ver.setdefault(ver, {})[(k, vk)] = (k, v)

    for ver, keyed_pairs in uncached_by_ver.items():
        resolved = ver[0]
        pairs_list = list(keyed_pairs.values())
        vk_list = list(keyed_pairs.keys())
        try:
            if inproc:
                mapped = _run_on_vst3_thread(
                    lambda r=resolved, ps=pairs_list: _resolve_vst3_pairs_with_plugin(
                        pedalboard.load_plugin(r), ps
                    )
                )
            else:
                mapped = _probe_resolve_vst3_params_subprocess(resolved, pairs_list)
        except Exception as exc:  # noqa: BLE001 —— 探针失败不得阻塞实时宿主
            print(f"[live] vst3 param normalize fallback ({resolved}): {exc}", flush=True)
            continue
        with _VST3_FX_CACHE_LOCK:
            for (k, vk), res in zip(vk_list, mapped):
                ckey = (*ver, k, vk)
                _VST3_NORMALIZED_PARAM_CACHE[ckey] = res
                if use_disk_cache:
                    disk_updates[ckey] = res

    if use_disk_cache and disk_updates and cache_path is not None:
        if disk_cache is None:
            disk_cache = _read_vst3_param_disk_cache(cache_path)
        disk_cache.update(disk_updates)
        _write_vst3_param_disk_cache(cache_path, disk_cache)

    results: list[dict[str, float]] = []
    for (raw_path, raw_params), (ver, items) in zip(requests, per_req_items):
        if not items:
            results.append({})
            continue
        if ver is None:
            results.append(_fallback_numeric_vst3_params(raw_params))
            continue
        out: dict[str, float] = {}
        for k, v in items:
            if _is_normalized_display_param(k, v):
                out[k] = min(1.0, max(0.0, float(v)))
                continue
            vk = _param_cache_val_key(v)
            with _VST3_FX_CACHE_LOCK:
                found = _VST3_NORMALIZED_PARAM_CACHE.get((*ver, k, vk), _UNSET_SENTINEL)
            if found is _UNSET_SENTINEL:
                if isinstance(v, (int, float)) and not isinstance(v, str) and math.isfinite(float(v)):
                    out[k] = float(v)
            elif found is not None:
                target_k, norm_v = found
                out[target_k] = norm_v
        results.append(out)
    return results


_UNSET_SENTINEL = object()


def resolve_vst3_params_for_host(plugin_path: str, raw_params: dict | None) -> dict[str, float]:
    """单个 VST3 效果/乐器的参数映射到实时宿主归一化字典。"""
    return resolve_vst3_params_batch([(plugin_path, raw_params)])[0]


def validate_effect(effect: Effect) -> list[str]:
    """校验单个效果：返回问题列表（空 = 通过）。供预设入库与命令层检查用。

    vst3（E5）：支持外层 bundle 自动解包内层二进制，校验可加载且非乐器插件（is_instrument=False）。
    """
    problems: list[str] = []
    kind = getattr(effect, "type", None)
    if kind == "vst3":
        raw_params = dict(getattr(effect, "params", None) or {})
        raw_path = str(raw_params.pop("path", "") or "").strip()
        raw_state = str(raw_params.pop("state_path", "") or "").strip()
        if not raw_path:
            problems.append("vst3 需要 path（或通过 source_id 挂载）")
            return problems
        if raw_state:
            sp = Path(raw_state)
            if not sp.is_file() or sp.stat().st_size <= 0:
                problems.append(f"vst3 state_path 不存在或为空：{raw_state!r}")
                return problems
        try:
            meta = _get_vst3_effect_meta(raw_path)
        except ValueError as exc:
            problems.append(str(exc))
            return problems
        if meta.get("is_instrument"):
            problems.append(f"vst3 效果需要效果插件（不能挂载乐器插件 is_instrument=True）：{raw_path}")
            return problems
        params_map = {p["name"]: p for p in meta.get("params") or []}
        for k, v in raw_params.items():
            if k not in params_map:
                cands = [pk for pk in params_map if k.lower() in pk.lower()][:6]
                hint = f"（相近：{', '.join(cands)}）" if cands else ""
                problems.append(f"vst3 未知参数键 {k!r}{hint}")
                continue
            prm = params_map[k]
            try:
                _coerce_vst3_param_spec(
                    str(prm.get("type") or "float"),
                    prm.get("range"),
                    prm.get("valid_values"),
                    k,
                    v,
                )
            except ValueError as exc:
                problems.append(str(exc))
        return problems
    if kind not in _PARAM_RANGES:
        problems.append(f"未知效果类型：{kind!r}")
        return problems
    for key in (effect.params or {}):
        if key not in _PARAM_RANGES[kind]:
            problems.append(f"{kind}: 未知参数键 {key!r}")
    return problems


def inspect_effect_params(effect: Effect, *, query: str = "", limit: int = 30) -> dict:
    """只读自省单个效果器的可调参数、范围、物理单位与当前值（供按需注入上下文）。"""
    kind = str(getattr(effect, "type", "") or "").strip()
    q = str(query or "").strip().lower()
    cap = max(1, min(int(limit or 30), 100))

    if kind == "vst3":
        raw_params = dict(getattr(effect, "params", None) or {})
        raw_path = str(raw_params.pop("path", "") or "").strip()
        raw_state = str(raw_params.pop("state_path", "") or "").strip()
        if not raw_path:
            raise ValueError("vst3 效果缺少 path")
        meta = _get_vst3_effect_meta(raw_path)
        if meta.get("is_instrument"):
            raise ValueError(f"该插件为乐器插件（is_instrument=True），非效果器：{raw_path}")
        all_items: list[dict] = []
        for p in meta.get("params") or []:
            k = str(p.get("name") or "")
            label = str(p.get("label") or "")
            if q and q not in k.lower() and q not in label.lower():
                continue
            entry: dict = {
                "name": k,
                "label": label,
                "type": p.get("type", "float"),
                "value": raw_params.get(k, p.get("default_value")),
            }
            if p.get("units"):
                entry["units"] = p["units"]
            if p.get("range") is not None:
                entry["range"] = list(p["range"])
            if p.get("valid_values") is not None:
                entry["valid_values"] = list(p["valid_values"])
            all_items.append(entry)
        return {
            "kind": "vst3",
            "plugin_name": str(meta.get("plugin_name") or raw_path),
            "path": str(meta.get("path") or _resolve_vst3_binary(raw_path)),
            "has_state": bool(raw_state),
            "total": len(all_items),
            "returned": min(len(all_items), cap),
            "params": all_items[:cap],
        }

    if kind not in _PARAM_RANGES:
        raise ValueError(f"未知效果类型：{kind!r}（可用：{', '.join(effect_kinds())}）")
    defaults = param_defaults().get(kind, {})
    cur = dict(getattr(effect, "params", None) or {})
    all_items = []
    for key, rng in _PARAM_RANGES[kind].items():
        if q and q not in key.lower():
            continue
        all_items.append({
            "name": key,
            "type": "float",
            "range": list(rng) if rng else None,
            "default": defaults.get(key),
            "value": cur.get(key, defaults.get(key)),
        })
    return {
        "kind": kind,
        "plugin_name": _PLUGIN_NAMES.get(kind, kind),
        "total": len(all_items),
        "returned": min(len(all_items), cap),
        "params": all_items[:cap],
    }


class EffectProcessor(abc.ABC):
    """效果器处理器接口：音频 in → 音频 out（保留采样率与帧数）。"""

    name: str = "abstract"

    @abc.abstractmethod
    def process(self, audio: np.ndarray, samplerate: int) -> np.ndarray:
        """（mono/stereo float32）→ 处理后的音频（同形）。"""


class EffectChain(EffectProcessor):
    """pedalboard 内置效果器的串联链（按列表顺序处理）。

    ``process`` 接受 ``(n,)`` mono 或 ``(n, 2)`` 立体声，返回同形；
    内部按 pedalboard 约定转为 ``(channels, n)`` 再处理。
    """

    name = "pedalboard-chain"

    def __init__(self, effects: list[Effect], *, strict: bool = False):
        self.effects = list(effects)
        self.dropped_params: list[str] = []
        self._plugins: list = []
        for e in self.effects:
            kind = getattr(e, "type", None)
            if kind == "vst3":
                self._plugins.append(self._load_vst3(e))
                continue
            if kind not in _PARAM_RANGES:
                raise ValueError(
                    f"不支持的效果类型：{kind!r}（可用：{', '.join(effect_kinds())}）"
                )
            params: dict[str, float] = {}
            for key, value in (getattr(e, "params", None) or {}).items():
                if key not in _PARAM_RANGES[kind]:
                    if strict:
                        raise ValueError(f"{kind}: 未知参数键 {key!r}")
                    self.dropped_params.append(f"{kind}.{key}")
                    continue
                params[key] = _clamp(kind, key, value)
            self._plugins.append(_plugin_class(kind)(**params))

    def _load_vst3(self, e: Effect):
        """加载 vst3 效果插件（支持 bundle 自动解包内层二进制、state_path 状态基座及逐项设参）。

        加载失败/是乐器插件 → ValueError（失败要响，不静默）。
        """
        params = dict(getattr(e, "params", None) or {})
        raw_path = str(params.pop("path", "") or "").strip()
        state_path = str(params.pop("state_path", "") or "").strip()
        if not raw_path:
            raise ValueError("vst3 效果缺少 path（内层二进制路径）")
        path = _resolve_vst3_binary(raw_path)

        def _load():
            import pedalboard

            try:
                plugin = pedalboard.load_plugin(path)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"vst3 加载失败：{path}（{exc}）") from exc
            if getattr(plugin, "is_instrument", False):
                raise ValueError(f"vst3 效果需要效果插件（is_instrument=True）：{path}")
            if state_path:
                sp = Path(state_path)
                if not sp.is_file():
                    raise ValueError(f"vst3 状态文件不存在：{state_path}")
                _apply_vst3_state_file(plugin, sp)
            for key, value in params.items():
                _set_vst3_param(plugin, key, value)
            return _VST3Proxy(plugin)

        return _run_on_vst3_thread(_load)

    def process(self, audio: np.ndarray, samplerate: int) -> np.ndarray:
        arr = np.ascontiguousarray(np.asarray(audio, dtype=np.float32))
        if arr.ndim == 1:
            out = arr[None, :]
            for plugin in self._plugins:
                out = plugin.process(out, samplerate)
            return np.ascontiguousarray(out[0], dtype=np.float32)
        if arr.ndim == 2:
            ch, n = arr.shape
            out = np.ascontiguousarray(arr.T, dtype=np.float32)
            for plugin in self._plugins:
                out = plugin.process(out, samplerate)
            return np.ascontiguousarray(out.T, dtype=np.float32)
        raise ValueError(f"不支持的音频形状：{arr.shape}")


def _apply_vst3_state_file(plugin, state_file: Path) -> None:
    """将二进制状态/预设文件加载进已实例化的 pedalboard VST3Plugin。"""
    ext = state_file.suffix.lower()
    if ext in (".vstpreset", ".fxp") and hasattr(plugin, "load_preset"):
        try:
            plugin.load_preset(str(state_file))
            return
        except Exception:  # noqa: BLE001 若 load_preset 拒收，回退 raw_state 字节注入
            pass
    try:
        data = state_file.read_bytes()
    except OSError as exc:
        raise ValueError(f"vst3 状态读取失败：{state_file}（{exc}）") from exc
    if not data:
        raise ValueError(f"vst3 状态文件为空：{state_file}")
    if not hasattr(plugin, "raw_state"):
        raise ValueError(f"该 VST3 插件不支持 raw_state 状态注入：{getattr(plugin, 'name', '')}")
    try:
        plugin.raw_state = data
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"vst3 状态加载失败：{state_file}（{exc}）") from exc


def capture_vst3_effect_state(effect: Effect) -> tuple[bytes, dict]:
    """在专职 VST3 线程加载效果槽、套用当前 state/参数并捕获 raw_state 与参数快照。"""
    if str(getattr(effect, "type", "") or "").strip() != "vst3":
        raise ValueError("仅 vst3 效果槽支持捕获二进制 raw_state")
    params = dict(getattr(effect, "params", None) or {})
    raw_path = str(params.pop("path", "") or "").strip()
    state_path = str(params.pop("state_path", "") or "").strip()
    if not raw_path:
        raise ValueError("vst3 效果缺少 path")
    resolved = _resolve_vst3_binary(raw_path)

    def _capture():
        import pedalboard

        try:
            plugin = pedalboard.load_plugin(resolved)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"vst3 加载失败：{resolved}（{exc}）") from exc
        if getattr(plugin, "is_instrument", False):
            raise ValueError(f"该插件为乐器插件（is_instrument=True）：{resolved}")
        if state_path:
            sp = Path(state_path)
            if not sp.is_file():
                raise ValueError(f"vst3 状态文件不存在：{state_path}")
            _apply_vst3_state_file(plugin, sp)
        for key, value in params.items():
            _set_vst3_param(plugin, key, value)
        raw = getattr(plugin, "raw_state", None)
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            raise ValueError(f"该插件未返回有效的 raw_state：{resolved}")
        snap: dict = {}
        for k in (getattr(plugin, "parameters", None) or {}):
            val = _json_safe_scalar(getattr(plugin, k, None))
            if val is not None:
                snap[str(k)] = val
        return bytes(raw), snap

    return _run_on_vst3_thread(_capture)


def apply_effect_chain(
    audio: np.ndarray, samplerate: int, effects: list[Effect] | None
) -> np.ndarray:
    """便捷入口：空链原样返回（零拷贝）；否则按顺序处理。"""
    if not effects:
        return audio
    return EffectChain(list(effects)).process(np.asarray(audio, dtype=np.float32), samplerate)


def effect_tail_seconds(effects: list[Effect] | None) -> float:
    """估算空间类效果的尾巴时长（渲染长度补偿；非空间类返回 0）。

    reverb：``1 + 4*room_size`` 经验近似；delay：按反馈次数估算（封顶 8s）。
    """
    tail = 0.0
    for e in effects or []:
        kind = getattr(e, "type", None)
        p = getattr(e, "params", None) or {}
        if kind == "reverb":
            room = _clamp("reverb", "room_size", p.get("room_size", 0.5))
            tail = max(tail, 1.0 + 4.0 * room)
        elif kind == "delay":
            d = _clamp("delay", "delay_seconds", p.get("delay_seconds", 0.0))
            fb = _clamp("delay", "feedback", p.get("feedback", 0.0))
            tail = max(tail, min(8.0, d * (1.0 + 10.0 * fb)))
    return float(min(8.0, tail))
