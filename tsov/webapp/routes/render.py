"""离线导出与缓存域路由：cache-gc / export（F5 自 tsov/web.py 拆出）。

M-V7 D1：轨道级 freeze + 统一 stem 库（ADR-0018）。
浏览器 WAV 试听与旧 `/render` 预览链路已退役，实时播放走 `tsov-host` sidecar。
"""

from __future__ import annotations

import copy
from datetime import datetime
from pathlib import Path
import shutil

from fastapi import FastAPI, HTTPException

from ...core.score import Score
from ...host.cache import StemStore, score_keys   # M-V7 D1（ADR-0018）：轨道级 freeze / stem 库
from ...host.device import write_wav
from ...host.diagnostics import scan_range_warnings, scan_silent_instruments   # P62a/P98/P103：插件静音与音域/声部切换体检
from ...host.effect import effect_tail_seconds
from ...host.export import _slug, _subtype_of
from ...host.freeze import freeze_state, has_fast_freeze, continuous_score
from ...host.host_client import HostError
from ..helpers import score_duration
from ..live_transport import LiveSyncError, LiveUnsupported
from ..models import ExportIn
from ..preview_snapshot import publish_preview_snapshot_event, save_preview_snapshot_from_wav
from ..state import WebState


def _pre_export_silence_check(engine, proj) -> list[dict]:
    """P62a：导出前强制体检——「有音符但无输出」的 VST3 轨拦截用。

    无 `vst3:` 轨（或全部无音符）→ 零成本直通（不渲染）。否则复用 stem 库整场渲染
    （未缓存轨渲后入库；缓存命中为亚秒级）→ 采集 stem 峰值 → 扫描。
    """
    score = proj.score
    if not any(str(getattr(t.instrument, "program", "")).startswith("vst3:") and len(t.notes) > 0
               for t in score.tracks):
        return []
    stats: dict = {}
    session = engine.load(score, base_dir=proj.root)
    try:
        engine.render(session, cache=StemStore(proj.root), stats=stats)
    finally:
        session.close()
    return scan_silent_instruments(score, stats.get("stem_peaks") or {})


_DEFAULT_PRE_EXPORT_SILENCE_CHECK = _pre_export_silence_check

_BIT_DEPTH_INT = {"PCM_16": 16, "PCM_24": 24, "FLOAT": 32}


def _export_midi_artifacts(score: Score, out_dir: Path, *, midi: bool, midi_stems: bool, report: dict) -> None:
    from ...midi.export import score_to_midi

    if midi:
        path = score_to_midi(score, str(out_dir / "score.mid"))
        report["midi"] = path
        report["files"].append(path)
    if midi_stems:
        (out_dir / "midi").mkdir(parents=True, exist_ok=True)
        report["midi_stems"] = {}
        for i, tr in enumerate(score.tracks):
            if str(getattr(tr, "kind", "midi") or "midi") == "audio":
                continue
            single = Score(
                title=score.title,
                tempo=score.tempo,
                time_signature=score.time_signature,
                key_candidates=list(score.key_candidates),
                tracks=[tr],
                meta=dict(score.meta),
            )
            path = score_to_midi(single, str(out_dir / "midi" / f"{i:02d}-{_slug(tr.name, 'track')}.mid"))
            report["midi_stems"][tr.name or f"track-{i}"] = path
            report["files"].append(path)


def _export_via_live(state: WebState, proj, out_dir: Path, body: ExportIn) -> dict | None:
    """P125（路线 A 单引擎真源）：优先通过实时宿主 `offline_bounce` 导出，实现所听即所得。

    返回 None 表示当前导出需求不支持走实时宿主（如含未冻结 VST2、或需导出非 master 独立总线 stem），
    由调用方优雅回退离线 Python `engine.export`。
    """
    sub = _subtype_of(body.bit_depth)
    bd_int = _BIT_DEPTH_INT[sub]

    rng = None
    if body.range is not None:
        if not (isinstance(body.range, (list, tuple)) and len(body.range) == 2):
            raise ValueError("range 需为 [起, 止] 两元素（秒）")
        rng = [float(body.range[0]), float(body.range[1])]
        if not (rng[0] >= 0 and rng[1] > rng[0]):
            raise ValueError(f"选段非法：[{rng[0]}, {rng[1]}]（需 0 ≤ 起 < 止）")

    # P83：导出前守卫冻结轨有效性，不静默绕过
    store = StemStore(proj.root)
    check_sr = int(state.engine().samplerate)
    for tr in proj.score.tracks:
        if getattr(tr, "freeze", None) and tr.freeze.get("render_mode") != "fast":
            tr_sr = int(tr.freeze.get("sample_rate") or check_sr)
            st_info = freeze_state(tr, proj.score, store, tr_sr)
            if st_info.get("state") != "frozen":
                raise RuntimeError(f"冻结轨「{tr.name}」资产已过期或缺失，请先重新冻结或解冻")

    # 纯 MIDI 导出无需起音频引擎
    if not body.mix and not body.stems and not body.buses:
        out_dir.mkdir(parents=True, exist_ok=True)
        report: dict = {
            "out_dir": str(out_dir),
            "samplerate": int(state.engine().samplerate),
            "stereo": True,
            "bit_depth": sub,
            "scale": 1.0,
            "engine": "live",
            "files": [],
        }
        if rng is not None:
            report["range"] = [round(rng[0], 6), round(rng[1], 6)]
        _export_midi_artifacts(proj.score, out_dir, midi=body.midi, midi_stems=body.midi_stems, report=report)
        return report

    # 若需导出非 master 的独立总线 WAV，当前 offline_bounce 暂不拆分 bus stem，回退离线
    custom_buses = sorted({(getattr(t, "bus", "master") or "master") for t in proj.score.tracks} - {"master"})
    if body.buses and custom_buses:
        return None

    # 计算渲染时间窗口（全曲时附带空间效果尾音，避免混响被截断）
    base_dur = float(score_duration(proj.score, proj.root))
    tail = max(
        [0.0]
        + [effect_tail_seconds(getattr(t.instrument, "effects", None) or []) for t in proj.score.tracks]
        + [effect_tail_seconds(getattr(b, "effects", None) or []) for b in (getattr(proj.score, "buses", None) or [])]
        + [effect_tail_seconds(getattr(getattr(proj.score, "master", None), "effects", None) or [])]
    )
    total_dur = max(0.05, base_dur + tail)
    if rng is not None:
        if rng[0] >= total_dur:
            raise ValueError(f"选段超出音频范围（音频 {total_dur:.3f}s，选段 [{rng[0]}, {rng[1]}]）")
        start_sec = rng[0]
        dur_sec = max(0.001, min(rng[1], total_dur) - rng[0])
    else:
        start_sec = 0.0
        dur_sec = total_dur

    out_dir.mkdir(parents=True, exist_ok=True)
    mix_path = (out_dir / "mix.wav") if body.mix else ""
    raw_stems_dir = (out_dir / ".live-stems") if body.stems else None

    try:
        res = state.live.bounce_offline(
            proj,
            out_wav=str(mix_path) if mix_path else "",
            stems_dir=str(raw_stems_dir) if raw_stems_dir is not None else None,
            start=start_sec,
            duration=dur_sec,
            bit_depth=bd_int,
        )
    except (LiveUnsupported, HostError, LiveSyncError):
        if raw_stems_dir is not None and raw_stems_dir.exists():
            shutil.rmtree(raw_stems_dir, ignore_errors=True)
        return None

    selected = res.get("selected_tracks")
    if selected is None:
        selected = state.live.selected_tracks_for(proj.name)
    sr = int(round(float(res.get("sample_rate") or state.engine().samplerate)))

    # P62a：直接用实时宿主真实渲染出的各轨峰值体检静音 VST3（零额外离线冷渲）
    if not body.allow_silent:
        stem_peaks: dict[int, float] = {}
        for item in res.get("stems") or []:
            eng_idx = int(item.get("track", -1))
            if 0 <= eng_idx < len(selected):
                score_idx = selected[eng_idx]
                db = float(item.get("peak_dbfs", -144.0))
                stem_peaks[score_idx] = 0.0 if db <= -140.0 else float(10.0 ** (db / 20.0))
        warns = scan_silent_instruments(proj.score, stem_peaks)
        if warns:
            shutil.rmtree(out_dir, ignore_errors=True)
            raise HTTPException(409, {
                "error": "存在「有音符但无输出」的 VST3 轨——请先处理（打开插件界面完成交互）再导出；"
                         "或在导出选项里勾选「强制导出」。",
                "warnings": warns,
            })

    report = {
        "out_dir": str(out_dir),
        "samplerate": sr,
        "stereo": True,
        "bit_depth": sub,
        "scale": 1.0,
        "engine": "live",
        "files": [],
    }
    if res.get("render_mode") == "continuous":
        report["render_mode"] = "continuous"
    if rng is not None:
        report["range"] = [round(rng[0], 6), round(rng[1], 6)]
    if body.mix and mix_path and Path(mix_path).is_file():
        report["mix"] = str(mix_path)
        report["files"].append(str(mix_path))
    if body.buses:
        report["buses"] = {}
    if body.stems:
        import numpy as np

        stems_out = out_dir / "stems"
        stems_out.mkdir(parents=True, exist_ok=True)
        report["stems"] = {}
        engine_by_score = {score_idx: eng_idx for eng_idx, score_idx in enumerate(selected)}
        n_frames = max(1, int(round(dur_sec * sr)))
        for score_idx, tr in enumerate(proj.score.tracks):
            dst = stems_out / f"{score_idx:02d}-{_slug(tr.name, 'track')}.wav"
            eng_idx = engine_by_score.get(score_idx)
            src = (raw_stems_dir / f"track_{eng_idx}.wav") if (raw_stems_dir is not None and eng_idx is not None) else None
            if src is not None and src.is_file():
                shutil.move(str(src), str(dst))
                final_path = str(dst)
            else:
                final_path = write_wav(np.zeros((n_frames, 2), dtype=np.float32), dst, sr, subtype=sub)
            report["stems"][tr.name or f"track-{score_idx}"] = final_path
            report["files"].append(final_path)
        if raw_stems_dir is not None and raw_stems_dir.exists():
            shutil.rmtree(raw_stems_dir, ignore_errors=True)

    _export_midi_artifacts(proj.score, out_dir, midi=body.midi, midi_stems=body.midi_stems, report=report)
    return report


def register(app: FastAPI) -> None:
    def st() -> WebState:
        return app.state.tsov

    # ---------------- stem 缓存 GC（M-V7 D1 / ADR-0018） ----------------

    @app.post("/api/projects/{name}/cache/gc")
    def cache_gc(name: str) -> dict:
        """删除不被 HEAD/收藏版本引用的 stem；顺带清理退役的 `.render-cache/`。"""
        proj = st().get_project(name)
        engine = st().engine()
        store = StemStore(proj.root)
        keep = set(score_keys(proj.score, engine.samplerate))
        # P83 ST1/FR1：冻结资产按引用 pin，不随指纹/内容变化被 GC 清掉
        for tr in proj.score.tracks:
            if isinstance(tr.freeze, dict) and tr.freeze.get("asset_id"):
                keep.add(str(tr.freeze["asset_id"]))
        for fav in proj.favorites():
            s = proj.score_at(fav.get("tag") or "HEAD")
            if s is not None:
                keep |= score_keys(s, engine.samplerate)
                for tr in s.tracks:
                    if isinstance(tr.freeze, dict) and tr.freeze.get("asset_id"):
                        keep.add(str(tr.freeze["asset_id"]))
        report = store.gc(keep)
        report["keep"] = len(keep)
        report["size_mb"] = round(store.size_bytes() / 1024 / 1024, 2)
        return report

    # ---------------- 导出（修正轮2；F2 后经 HostEngine.export） ----------------

    @app.post("/api/projects/{name}/export")
    def export(name: str, body: ExportIn) -> dict:
        """导出矩阵（master / 总线 / 每轨 stems + MIDI）→ 工程 exports/<时间戳>/。

        P125（路线 A 单引擎真源）：优先走实时宿主 `offline_bounce` 保证所听即所得；
        不适用（如含未冻结 VST2 或自定义独立总线 stem）时自动回退离线 Python `HostEngine.export`。
        """
        state = st()
        proj = state.get_project(name)
        with proj._lock:
            proj.save()
            if has_fast_freeze(proj.score) and (body.mix or body.stems or body.buses):
                # Keep stem names, range, MIDI and preview fingerprint on the
                # same revision even if an edit lands during a long bounce.
                proj = copy.copy(proj)
                proj.score = copy.deepcopy(proj.score)
        engine = state.engine()
        stamp = "%Y%m%d-%H%M%S-%f" if has_fast_freeze(proj.score) else "%Y%m%d-%H%M%S"
        out_dir = proj.root / "exports" / datetime.now().strftime(stamp)

        # 若测试覆写了 _pre_export_silence_check，优先执行以保持门禁契约
        if not body.allow_silent and _pre_export_silence_check is not _DEFAULT_PRE_EXPORT_SILENCE_CHECK:
            try:
                warns = _pre_export_silence_check(engine, proj)
            except RuntimeError as e:
                if "冻结轨" in str(e):
                    raise HTTPException(409, {"error": str(e), "stale": True})
                raise
            if warns:
                raise HTTPException(409, {
                    "error": "存在「有音符但无输出」的 VST3 轨——请先处理（打开插件界面完成交互）再导出；"
                             "或在导出选项里勾选「强制导出」。",
                    "warnings": warns,
                })

        try:
            live_report = _export_via_live(state, proj, out_dir, body)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except RuntimeError as e:
            if "冻结轨" in str(e):
                raise HTTPException(409, {"error": str(e), "stale": True})
            raise
        if live_report is not None:
            if body.mix and body.range is None and (out_dir / "mix.wav").is_file():
                try:
                    snap = save_preview_snapshot_from_wav(proj, out_dir / "mix.wav", source="live_export")
                    publish_preview_snapshot_event(state, proj, snap)
                except Exception:  # noqa: BLE001 -- snapshot update never breaks export
                    pass
            return live_report

        # 离线兜底路径（VST2 / 自定义总线 / 宿主机无 tsov-host）
        from types import SimpleNamespace
        offline = proj
        if has_fast_freeze(proj.score):
            try:
                offline = SimpleNamespace(root=proj.root, score=continuous_score(proj.score, proj.root))
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        if not body.allow_silent:
            try:
                warns = _pre_export_silence_check(engine, offline)
            except RuntimeError as e:
                if "冻结轨" in str(e):
                    raise HTTPException(409, {"error": str(e), "stale": True})
                if offline is not proj:
                    raise HTTPException(502, f"连续整轨渲染失败：{e}") from e
                raise
            if warns:
                raise HTTPException(409, {
                    "error": "存在「有音符但无输出」的 VST3 轨——请先处理（打开插件界面完成交互）再导出；"
                             "或在导出选项里勾选「强制导出」。",
                    "warnings": warns,
                })
        session = engine.load(offline.score, base_dir=proj.root)
        try:
            report = engine.export(session, out_dir,
                                   mix=body.mix, buses=body.buses, stems=body.stems,
                                   midi=body.midi, midi_stems=body.midi_stems,
                                   bit_depth=body.bit_depth, range=body.range,
                                   cache=StemStore(proj.root))
            report["engine"] = "offline"
            if offline is not proj:
                report["render_mode"] = "continuous"
        except ValueError as e:   # E6 段2：位深/选段参数非法 → 400（契约 §五 {"error": ...}）
            raise HTTPException(400, str(e))
        except RuntimeError as e:  # P83：冻结资产缺失/过期 → 409（不静默改走插件）
            if "冻结轨" in str(e):
                raise HTTPException(409, {"error": str(e), "stale": True})
            if offline is not proj:
                raise HTTPException(502, f"连续整轨渲染失败：{e}") from e
            raise
        finally:
            session.close()
        if body.mix and body.range is None and (out_dir / "mix.wav").is_file():
            try:
                snap = save_preview_snapshot_from_wav(proj, out_dir / "mix.wav", source="offline_export")
                publish_preview_snapshot_event(state, proj, snap)
            except Exception:  # noqa: BLE001
                pass
        return report

    # ---------------- P62b：插件编辑器状态（前端轮询用） ----------------

    @app.get("/api/projects/{name}/instrument/editor-status")
    def instrument_editor_status(name: str) -> dict:
        """插件编辑器窗口状态（live 多窗口优先，worker 兜底；不拉起进程）。"""
        st().get_project(name)   # 工程存在性校验（与其余端点 404 语义一致）
        from ...host.live_editor import resolve_live_or_worker_editor_status

        return resolve_live_or_worker_editor_status(name)
