"""工程辅助（F5：自 tsov/web.py 拆出；state schema docs/05 §五）。"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import HTTPException

from ..core.score import Score
from ..host import Project


def project_state(proj: Project) -> dict:
    # 采用过程中会先换谱，再落撤销记录。状态读取必须与写入共享同一事务边界。
    with proj._lock:
        snapshot = _score_state(proj)
    snapshot["git_log"] = proj.log(20)
    snapshot["chat"] = _chat_info(proj.name)
    return snapshot


def _score_state(proj: Project) -> dict:
    # A revision alone can repeat after an external reload replaces the Project
    # object. Pair it with the on-disk mtime so stale browser targets never
    # become current by coincidence.
    project_rev = int(getattr(proj, "_rev", 0) or 0)
    disk_mtime = int(getattr(proj, "_disk_mtime", 0) or 0)
    return {
        "project": proj.name,
        "project_rev": project_rev,
        "project_version": f"{disk_mtime}:{project_rev}",
        "score": proj.score.to_dict(),
        "selection": {"track": 0, "indices": []},  # 选择集是前端所有，后端只回默认值
        "history": {"can_undo": proj.can_undo, "can_redo": proj.can_redo},
        "comparison_seq": next((e["seq"] for e in reversed(proj.journal.entries[:proj.journal.cursor])
                                if not e.get("stale")), None),
        "summary": proj.summary(),
        # M-V8 E6：总时长（含音频 clip 尾 +1s 释放；前端 fit/时长显示用——音频轨一等公民）
        "duration": score_duration(proj.score, proj.root),
        # M-V8 E6 段2：保存状态可见性——score.json 落盘时间（epoch 秒；顶栏「已保存 hh:mm:ss」）
        "saved_at": saved_at_of(proj),
        # ADR-0031：各冻结轨健康态（unfrozen 不占条目；仅含 {track_idx: "frozen"|"stale"|"missing"}）
        "freeze_statuses": _freeze_statuses(proj),
    }


def _freeze_statuses(proj: Project) -> dict[str, str]:
    tracks = getattr(proj.score, "tracks", None) or []
    if not any(getattr(t, "freeze", None) for t in tracks):
        return {}
    from ..host.cache import StemStore
    from ..host.freeze import freeze_state

    sr = int(float(os.environ.get("TSOV_LIVE_SAMPLE_RATE", "44100")))
    store = StemStore(proj.root)
    out: dict[str, str] = {}
    for idx, tr in enumerate(tracks):
        if getattr(tr, "freeze", None):
            out[str(idx)] = str(freeze_state(tr, proj.score, store, sr).get("state") or "frozen")
    return out


def _chat_info(project: str) -> dict | None:
    try:
        from .session_store import current_info
        return current_info(project)
    except Exception:  # noqa: BLE001 —— 会话资产面失败不影响状态载荷
        return None


def saved_at_of(proj: Project) -> float | None:
    """工程落盘时间（score.json mtime → epoch 秒）；未落盘返 None。"""
    try:
        p = Path(proj.root) / "score.json"
        return p.stat().st_mtime if p.exists() else None
    except OSError:
        return None


def score_duration(score: Score, root=None) -> float:
    """工程时长（含 1s 释放尾）：音符尾 + 音频轨 clip 尾。

    音频部分读文件头（soundfile.info）；文件缺失/未给 root 时忽略（渲染/加载时会报错）。
    """
    ends = [n.end for t in score.tracks for n in t.notes]
    if root is not None and score.tracks:
        import soundfile as sf

        base = Path(root)
        for t in score.tracks:
            if str(getattr(t, "kind", "midi") or "midi") != "audio":
                continue
            for cl in t.audio_clips():  # E6：多 clip；src_len=null → 到文件尾
                rel = str(cl.get("file") or "")
                if not rel:
                    continue
                try:
                    info = sf.info(str(base / rel))
                    dur = float(info.frames) / float(info.samplerate)
                    span = dur - float(cl.get("src_offset") or 0.0)
                    if cl.get("src_len") is not None:
                        span = min(float(cl["src_len"]), span)
                    ends.append(
                        float(cl.get("start") or 0.0)
                        + max(0.0, span) * float(cl.get("stretch") or 1.0)
                    )
                except Exception:  # noqa: BLE001 —— 文件缺失/损坏：时长忽略（load 时报错）
                    continue
    return round(max(ends) + 1.0, 3) if ends else 1.0  # 含 1s 释放尾（与 mix_graph 一致）


def _resolve_project_audio(proj, rel: str) -> Path:
    """工程内音频相对路径解析（E2 护栏：须在 <工程根>/audio/ 内，防穿越）。"""
    if not rel:
        raise HTTPException(400, "缺 file 参数")
    p = Path(str(rel))
    if p.is_absolute() or ".." in p.parts:
        raise HTTPException(400, f"非法音频路径：{rel!r}")
    root = proj.root.resolve()
    full = (proj.root / p).resolve()
    audio_dir = (root / "audio").resolve()
    if full != audio_dir and audio_dir not in full.parents:
        raise HTTPException(400, f"音频文件必须在工程 audio/ 内：{rel!r}")
    if not full.is_file():
        raise HTTPException(404, f"音频文件不存在：{rel!r}")
    return full


def _score_from_dict(data: dict) -> Score:
    try:
        return Score.from_dict(data)
    except Exception as e:  # noqa: BLE001 schema 不合法 → 400
        raise HTTPException(400, f"Score JSON 不合法：{type(e).__name__}: {e}") from e
