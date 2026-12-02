"""离线音频设备工具：多轨混合与 WAV 写出（ADR-0013）。

实时播放已迁移到 `tsov-host` sidecar；本模块只保留无音频设备的离线能力。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from .session import HostSession


def mix_graph(session: HostSession, samplerate: int | None = None) -> np.ndarray:
    """（兼容入口）把音轨图混合成一条 mono 音频。

    M-V4 起内部走总线化混音（host/mix.render_buses，stereo=False）——
    track → bus → master、volume/pan/mute/solo/automation；
    缺省数据（无 pan/mute/auto）下数值与旧实现逐位一致。
    - 时长 = session.duration + 1s 释放尾
    - 防削波：峰值 >1.0 时整体缩放（不 clip 削波）
    """
    from .mix import render_buses

    return render_buses(session, samplerate=samplerate, stereo=False)


def write_wav(audio: np.ndarray, path, samplerate: int = 44100, subtype: str = "PCM_16") -> str:
    """音频 → WAV（默认 PCM_16；E6 段2：subtype 可 PCM_24 / FLOAT〔32f〕）。"""
    import soundfile as sf

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), audio, samplerate, subtype=subtype)
    return str(path)
