"""阶段 A 6 工程批量量化横评脚本（Gemini 原生能力上限测评）。

基于 `output/cards-v0/tools/score_report.py` 口径扩展，一次性扫描多个工程：
- 读取 `score.json`（轨数、总音符、时长、BPM/调性、轨均衡 CV、力度弧、密度弧、动机复现、声像/效果、底鼓-贝斯同格率）
- 读取 `render.wav`（或最新 `exports/*/mix.wav`）计算峰值 dB（可选 `--render` 调用 HostEngine 补渲并查静音轨）
- 读取 `.agent-actions/index.json` 统计 MCP 写步数、撤销数与创作耗时
- 输出可直接贴入任务书 §1.4 的 Markdown 横评表 + 每首体检明细

用法：
  tsov/.venv/Scripts/python.exe scripts/bench_compare.py night-platform-breeze
  tsov/.venv/Scripts/python.exe scripts/bench_compare.py bench-h-epic bench-h-jpop bench-h-numetal bench-h-gameedm bench-n-epic bench-n-jpop
  tsov/.venv/Scripts/python.exe scripts/bench_compare.py --auto            # 自动扫 output/bench-*
  tsov/.venv/Scripts/python.exe scripts/bench_compare.py --auto --render   # 缺 wav 时自动补渲
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import statistics
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_MATRIX = [
    "bench-h-epic",
    "bench-h-jpop",
    "bench-h-numetal",
    "bench-h-gameedm",
    "bench-n-epic",
    "bench-n-jpop",
]


def _notes_of(track: dict) -> list[dict]:
    out: list[dict] = []
    parts = track.get("parts") or []
    if parts:
        for part in parts:
            p0 = float(part.get("start") or 0.0)
            for n in part.get("notes") or []:
                out.append({
                    **n,
                    "start": float(n["start"]) + p0,
                    "end": float(n["end"]) + p0,
                })
    else:
        for n in track.get("notes") or []:
            out.append({**n, "start": float(n["start"]), "end": float(n["end"])})
    return sorted(out, key=lambda n: (n["start"], n["pitch_midi"]))


def _infer_model(name: str) -> str:
    low = name.lower()
    if low.startswith("bench-h-") or "-h-" in low:
        return "Hydrogen"
    if low.startswith("bench-n-") or "-n-" in low:
        return "Neon"
    if low == "night-platform-breeze":
        return "Gemini(基准)"
    return "—"


def _find_wav(proj_dir: Path) -> Path | None:
    render_wav = proj_dir / "render.wav"
    if render_wav.is_file():
        return render_wav
    exports = proj_dir / "exports"
    if exports.is_dir():
        mixes = sorted(exports.glob("*/mix.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
        if mixes:
            return mixes[0]
    return None


def _wav_peak_db(wav_path: Path | None) -> float | None:
    if wav_path is None or not wav_path.is_file():
        return None
    audio, _sr = sf.read(str(wav_path), dtype="float32")
    if audio.size == 0:
        return -120.0
    pk = float(np.max(np.abs(audio)))
    return -120.0 if pk <= 1e-9 else 20.0 * math.log10(pk)


def _motif_repeats(melodic_tracks: list[dict], bar_sec: float, bars: int) -> tuple[int, float]:
    """返回 (主旋律 4 小节块音程轮廓精确重复数, 全曲 16 分格小节指纹重复率%)."""
    # 1. 全曲小节指纹重复率
    step = bar_sec / 16.0
    fps = []
    for b in range(bars):
        t0, t1 = b * bar_sec, (b + 1) * bar_sec
        s = set()
        for t in melodic_tracks:
            for n in _notes_of(t):
                if t0 <= n["start"] < t1:
                    s.add((round((n["start"] - t0) / step), n["pitch_midi"]))
        fps.append(frozenset(s))
    bar_rep = (1.0 - len(set(fps)) / max(1, bars)) * 100.0

    # 2. 主旋律 4 小节块音程轮廓重复数
    lead = next(
        (t for t in melodic_tracks if any(k in t["name"].lower() for k in ("lead", "melody", "violin", "flute"))),
        None,
    )
    if lead is None and melodic_tracks:
        # 选平均音高最高且至少有 8 个音的旋律轨
        cands = [t for t in melodic_tracks if len(_notes_of(t)) >= 8]
        if cands:
            lead = max(cands, key=lambda t: statistics.mean(n["pitch_midi"] for n in _notes_of(t)))
    motif_pairs = 0
    if lead is not None:
        ln = _notes_of(lead)
        blocks = max(1, (bars + 3) // 4)
        contours: list[tuple[int, ...]] = []
        for bi in range(blocks):
            t0, t1 = bi * 4 * bar_sec, (bi + 1) * 4 * bar_sec
            bnotes = [n for n in ln if t0 <= n["start"] < t1]
            if len(bnotes) >= 4:
                ivs = tuple(bnotes[i + 1]["pitch_midi"] - bnotes[i]["pitch_midi"] for i in range(len(bnotes) - 1))
                contours.append(ivs)
        cnt = collections.Counter(contours)
        motif_pairs = sum(v - 1 for v in cnt.values() if v > 1)
    return motif_pairs, bar_rep


def _agent_action_stats(proj_dir: Path) -> tuple[int | None, int, float | None]:
    idx = proj_dir / ".agent-actions" / "index.json"
    if not idx.is_file():
        return None, 0, None
    data = json.loads(idx.read_text(encoding="utf-8"))
    entries = data.get("entries") or []
    undone = sum(1 for e in entries if e.get("undone"))
    tss = [float(e["ts"]) for e in entries if e.get("ts") is not None]
    mins = (max(tss) - min(tss)) / 60.0 if len(tss) >= 2 else 0.0
    return len(entries), undone, mins


def _analyze_project(target: str, *, render_missing: bool = False) -> dict:
    p = Path(target)
    if p.is_file() and p.name == "score.json":
        proj_dir = p.parent
    elif p.is_dir():
        proj_dir = p
    else:
        proj_dir = _REPO_ROOT / "output" / target
    name = proj_dir.name
    score_path = proj_dir / "score.json"
    if not score_path.is_file():
        return {"name": name, "model": _infer_model(name), "exists": False}

    d = json.loads(score_path.read_text(encoding="utf-8"))
    bpm = float(d.get("tempo") or 120.0)
    ts = str(d.get("time_signature") or "4/4")
    num = int(ts.split("/")[0]) if "/" in ts else 4
    den = int(ts.split("/")[1]) if "/" in ts else 4
    bar_sec = num * (4.0 / den) * (60.0 / bpm)

    tracks = d.get("tracks") or []
    track_counts = [len(_notes_of(t)) for t in tracks]
    total_notes = sum(track_counts)
    max_end = max((max((n["end"] for n in _notes_of(t)), default=0.0) for t in tracks), default=0.0)
    bars = max(1, round(max_end / bar_sec)) if max_end > 0 else 0
    bars_exact = max_end / bar_sec if bar_sec > 0 else 0.0

    mean_c = statistics.mean(track_counts) if track_counts else 0.0
    cv = (statistics.pstdev(track_counts) / mean_c) if (len(track_counts) >= 2 and mean_c > 0) else 0.0

    # 4 小节块的力度弧 & 密度弧
    blocks = max(1, (int(math.ceil(bars_exact - 1e-6)) + 3) // 4)
    vel_arc: list[float] = []
    den_arc: list[int] = []
    for bi in range(blocks):
        t0, t1 = bi * 4 * bar_sec, (bi + 1) * 4 * bar_sec
        vs = [float(n.get("velocity", 0.8)) for t in tracks for n in _notes_of(t) if t0 <= n["start"] < t1]
        den_arc.append(len(vs))
        if vs:
            vel_arc.append(statistics.mean(vs))

    melodic = [
        t for t in tracks
        if not (t.get("instrument") or {}).get("is_drum") and t["name"].lower() not in ("drums", "drum")
    ]
    motif_pairs, bar_rep = _motif_repeats(melodic, bar_sec, max(1, int(math.ceil(bars_exact - 1e-6))))

    # 调性（优先 score.json key_candidates）
    kcs = d.get("key_candidates") or []
    key_str = str(kcs[0].get("key")) if kcs and isinstance(kcs[0], dict) and kcs[0].get("key") else "?"

    # 声像与效果统计
    pans = [float(t.get("pan") or 0.0) for t in tracks]
    pan_spread = (max(pans) - min(pans)) if pans else 0.0
    fx_total = sum(len((t.get("instrument") or {}).get("effects") or []) for t in tracks)
    empty_tracks = [t["name"] for t, c in zip(tracks, track_counts) if c == 0]

    # 音频峰值（可选自动补渲）
    wav_path = _find_wav(proj_dir)
    silent_tracks: list[str] = []
    if (wav_path is None or render_missing) and render_missing and total_notes > 0:
        from tsov.host import HostEngine
        from tsov.host.diagnostics import scan_silent_instruments

        eng = HostEngine()
        stats: dict = {}
        sess = eng.load_score(str(score_path))
        try:
            out_wav = proj_dir / "render.wav"
            eng.render(sess, out_wav=str(out_wav), stats=stats)
            warns = scan_silent_instruments(sess.score, stats.get("stem_peaks") or {})
            silent_tracks = [w["track"] for w in warns]
            wav_path = out_wav
        finally:
            sess.close()

    peak_db = _wav_peak_db(wav_path)
    steps, undone, mins = _agent_action_stats(proj_dir)

    return {
        "name": name,
        "model": _infer_model(name),
        "exists": True,
        "tracks": len(tracks),
        "total_notes": total_notes,
        "track_counts": track_counts,
        "bars_exact": bars_exact,
        "sec": max_end,
        "bpm": bpm,
        "ts": ts,
        "key": key_str,
        "cv": cv,
        "vel_arc": vel_arc,
        "den_arc": den_arc,
        "motif_pairs": motif_pairs,
        "bar_rep": bar_rep,
        "peak_db": peak_db,
        "steps": steps,
        "undone": undone,
        "mins": mins,
        "pan_spread": pan_spread,
        "fx_total": fx_total,
        "empty_tracks": empty_tracks,
        "silent_tracks": silent_tracks,
    }


def _fmt_vel_arc(vals: list[float]) -> str:
    if not vals:
        return "—"
    if len(vals) == 1:
        return f"{vals[0]:.2f}"
    return f"{vals[0]:.2f}→{max(vals):.2f}→{vals[-1]:.2f}"


def _fmt_den_arc(vals: list[int]) -> str:
    if not vals:
        return "—"
    return "→".join(str(x) for x in vals)


def render_markdown(rows: list[dict]) -> str:
    lines = [
        "| 工程名 | 模型 | 轨数 / 总音符 | 长度(小节/秒) | BPM / 调性 | 轨均衡 CV | 力度弧(起→峰→落) | 密度弧 | 动机复现 | 峰值 dB | MCP 步数 / 报错 | 主观三问(记/呼/像) | 卡点归因 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        if not r["exists"]:
            lines.append(f"| `{r['name']}` | {r['model']} | （待跑） | | | | | | | | | | |")
            continue
        tr_n = f"{r['tracks']} / {r['total_notes']}"
        len_s = f"{r['bars_exact']:.1f} / {r['sec']:.1f}s"
        bpm_k = f"{r['bpm']:g} ({r['ts']}) / {r['key']}"
        cv_s = f"{r['cv']:.2f}"
        vel_s = _fmt_vel_arc(r["vel_arc"])
        den_s = _fmt_den_arc(r["den_arc"])
        mot_s = f"4小节对={r['motif_pairs']} / 重复{r['bar_rep']:.0f}%"
        pk_s = f"{r['peak_db']:+.1f} dB" if r["peak_db"] is not None else "缺wav"
        if r["steps"] is not None:
            step_s = f"{r['steps']}步({r['mins']:.0f}m) / 撤{r['undone']}"
        else:
            step_s = "—"
        flags = []
        if r["empty_tracks"]:
            flags.append(f"空轨:{','.join(r['empty_tracks'])}")
        if r["silent_tracks"]:
            flags.append(f"静音:{','.join(r['silent_tracks'])}")
        if r["peak_db"] is not None and r["peak_db"] > -1.0:
            flags.append("峰值>-1dB")
        attr = "；".join(flags)
        lines.append(
            f"| `{r['name']}` | {r['model']} | {tr_n} | {len_s} | {bpm_k} | {cv_s} | "
            f"{vel_s} | {den_s} | {mot_s} | {pk_s} | {step_s} | | {attr} |"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="tsov 阶段 A 批量量化横评脚本")
    parser.add_argument("projects", nargs="*", help="工程名（output/<name>）或路径")
    parser.add_argument("--auto", action="store_true", help="自动扫描 output/bench-* 工程")
    parser.add_argument("--render", action="store_true", help="缺 render.wav 时调用 HostEngine 渲染并体检静音轨")
    parser.add_argument("--out", type=str, default="", help="可选：把 Markdown 报告写入指定文件")
    args = parser.parse_args()

    targets = list(args.projects)
    if args.auto:
        found = sorted(
            p.name for p in (_REPO_ROOT / "output").glob("bench-*")
            if p.is_dir() and (p / "score.json").is_file()
        )
        targets = found or list(_DEFAULT_MATRIX)
    elif not targets:
        targets = list(_DEFAULT_MATRIX)

    rows = [_analyze_project(t, render_missing=args.render) for t in targets]
    md = render_markdown(rows)
    print(md)

    print("\n### 补充体检明细")
    for r in rows:
        if not r["exists"]:
            print(f"- `{r['name']}`：未找到 `score.json`")
            continue
        print(
            f"- `{r['name']}`：各轨音符={r['track_counts']} | "
            f"pan跨度={r['pan_spread']:.2f} | 效果器总数={r['fx_total']} | "
            f"空轨={r['empty_tracks'] or '无'} | 静音轨={r['silent_tracks'] or '无'}"
        )

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md + "\n", encoding="utf-8")
        print(f"\n已写入：{out_path}")


if __name__ == "__main__":
    main()
