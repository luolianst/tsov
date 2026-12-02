"""离线导出与缓存域路由：cache-gc / export（F5 自 tsov/web.py 拆出）。

M-V7 D1：轨道级 freeze + 统一 stem 库（ADR-0018）。
浏览器 WAV 试听与旧 `/render` 预览链路已退役，实时播放走 `tsov-host` sidecar。
"""

from __future__ import annotations

from datetime import datetime

from fastapi import FastAPI, HTTPException

from ...host.cache import StemStore, score_keys   # M-V7 D1（ADR-0018）：轨道级 freeze / stem 库
from ...host.diagnostics import scan_range_warnings, scan_silent_instruments   # P62a/P98/P103：插件静音与音域/声部切换体检
from ..models import ExportIn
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
        """导出矩阵（master / 总线 / 每轨 stems + MIDI）→ 工程 exports/<时间戳>/。"""
        proj = st().get_project(name)
        proj.save()
        engine = st().engine()
        # P62a（10-14）：导出前强制体检——命中静音 VST3 轨 → 拦下（推卡）；allow_silent=true 可强制
        if not body.allow_silent:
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
        out_dir = proj.root / "exports" / datetime.now().strftime("%Y%m%d-%H%M%S")
        session = engine.load(proj.score, base_dir=proj.root)
        try:
            report = engine.export(session, out_dir,
                                   mix=body.mix, buses=body.buses, stems=body.stems,
                                   midi=body.midi, midi_stems=body.midi_stems,
                                   bit_depth=body.bit_depth, range=body.range,
                                   cache=StemStore(proj.root))
        except ValueError as e:   # E6 段2：位深/选段参数非法 → 400（契约 §五 {"error": ...}）
            raise HTTPException(400, str(e))
        except RuntimeError as e:  # P83：冻结资产缺失/过期 → 409（不静默改走插件）
            if "冻结轨" in str(e):
                raise HTTPException(409, {"error": str(e), "stale": True})
            raise
        finally:
            session.close()
        return report

    # ---------------- P62b：插件编辑器状态（前端轮询用） ----------------

    @app.get("/api/projects/{name}/instrument/editor-status")
    def instrument_editor_status(name: str) -> dict:
        """插件编辑器窗口状态（live 多窗口优先，worker 兜底；不拉起进程）。"""
        st().get_project(name)   # 工程存在性校验（与其余端点 404 语义一致）
        from ...host.live_editor import resolve_live_or_worker_editor_status

        return resolve_live_or_worker_editor_status(name)
