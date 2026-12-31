"""HostEngine：Python 侧离线音频引擎（ADR-0013）。

负责加载 Score/HostSession，并提供离线渲染与导出：
- `load(score)` / `load_score(score_path)` → HostSession（音轨图）
- `render(session, out_wav)` → 离线渲染
- `export(session, out_dir)` → 导出矩阵
- `render_score` / `export_score_file` → 一步式文件入口

这些入口服务离线导出、Freeze、MCP/Agent 评估与无声卡环境下的 headless 测试。
实时播放由 `tsov-host` sidecar 承担，不由 Python Host 发声。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from ..core.score import Score
from ..render.fluidsynth_backend import default_soundfont
from .cache import StemStore
from .device import write_wav
from .session import HostSession


class HostEngine:
    """宿主离线引擎：Score ↔ 音轨图 ↔ 音频。"""

    def __init__(self, soundfont: str | None = None, samplerate: int = 44100):
        self.soundfont = soundfont or default_soundfont()
        if not self.soundfont:
            raise RuntimeError("未找到 SoundFont——先下载到 vendor/soundfonts/FluidR3_GM.sf2（见 docs/ADR-0008）")
        self.samplerate = int(samplerate)

    # ------------------------------------------------------------------
    # 加载
    # ------------------------------------------------------------------

    def load(self, score: Score, base_dir=None, *, lazy: bool = True) -> HostSession:
        """Score → 会话。``base_dir``（工程根）：音频轨（kind=="audio"）解析 audio.file 相对路径用。

        ``lazy=True``（默认）：音源延迟实例化——stem 缓存全命中时不建 synth / 不拉 VST worker。
        """
        return HostSession.from_score(score, soundfont=self.soundfont, samplerate=self.samplerate,
                                      base_dir=base_dir, lazy=lazy)

    def load_score(self, score_path) -> HostSession:
        import json

        path = Path(score_path)
        score = Score.from_dict(json.loads(path.read_text(encoding="utf-8")))
        return self.load(score, base_dir=path.parent)

    # ------------------------------------------------------------------
    # 离线渲染
    # ------------------------------------------------------------------

    def render(self, session: HostSession, out_wav=None, stereo: bool = False,
               cache=None, stats: dict | None = None, on_progress=None, *,
               cancel_event=None, deadline: float | None = None) -> np.ndarray:
        """音轨图 → 音频（默认 mono；stereo=True 走总线混音立体声）；out_wav 给定时同时写 WAV。

        - `cache`（ADR-0018）：轨道级 freeze 库（命中即读、未命中渲后入库）；stats/on_progress 供进度上报
        """
        from .mix import render_buses

        if out_wav:
            from .export import continuous_session
            session = continuous_session(session, cache)
        audio = render_buses(session, samplerate=self.samplerate, stereo=stereo,
                             cache=cache, stats=stats, on_progress=on_progress,
                             cancel_event=cancel_event, deadline=deadline)
        if out_wav:
            write_wav(audio, out_wav, samplerate=self.samplerate)
        return audio

    def export(self, session: HostSession, out_dir, **opts) -> dict:
        """导出矩阵（M-V4）：master/bus/stems WAV + MIDI；返回报告 dict。"""
        from .export import export_matrix

        return export_matrix(session, out_dir, samplerate=self.samplerate, **opts)

    def render_score(self, score_path, out_wav) -> str:
        """Score JSON → WAV（一步式，agent 工具/CLI 常用）。"""
        session = self.load_score(score_path)
        try:
            cache = StemStore(Path(score_path).parent) if any(t.freeze for t in session.score.tracks) else None
            self.render(session, out_wav=out_wav, cache=cache)
        finally:
            session.close()
        return str(out_wav)

    def export_score_file(self, score_path, out_dir, **opts) -> dict:
        """Score JSON → 导出矩阵（一步式，CLI 用）。

        F2（2026-09-22）：自 host/export.py 迁入——解 engine↔export 双向引用，
        统一单方向（engine → export）。
        """
        session = self.load_score(score_path)
        try:
            if any(t.freeze for t in session.score.tracks):
                opts.setdefault("cache", StemStore(Path(score_path).parent))
            return self.export(session, out_dir, **opts)
        finally:
            session.close()
