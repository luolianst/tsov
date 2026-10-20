"""P86 播放/编辑延迟探针（8790 实机；无副作用版）。

- Play 冷/热延迟：只播放+停止，不改工程数据。
- M/S 编辑延迟：在一次性工程 p86-ms-probe（task2 谱副本）上测，跑完删除。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8790"
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(path: str, body: dict | None = None, timeout: float = 300.0):
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"}, method="POST")
    t0 = time.perf_counter()
    try:
        with OP.open(req, timeout=timeout) as r:
            out = json.loads(r.read().decode())
        return time.perf_counter() - t0, out, None
    except urllib.error.HTTPError as exc:
        return time.perf_counter() - t0, None, f"HTTP {exc.code}: {exc.read().decode(errors='replace')[:200]}"
    except Exception as exc:  # noqa: BLE001
        return time.perf_counter() - t0, None, f"{type(exc).__name__}: {exc}"


def play_roundtrip(name: str) -> tuple[float, float, float]:
    """returns (cold_play, stop, warm_play)"""
    post(f"/api/projects/{name}/play/stop")
    cold, _out, err = post(f"/api/projects/{name}/play", {"start": 0.0})
    if err:
        raise RuntimeError(f"{name}: {err}")
    time.sleep(0.25)
    stop_dt, _o, _e = post(f"/api/projects/{name}/play/stop")
    warm, _o2, err2 = post(f"/api/projects/{name}/play", {"start": 0.0})
    if err2:
        raise RuntimeError(f"{name}: {err2}")
    time.sleep(0.2)
    post(f"/api/projects/{name}/play/stop")
    return cold, stop_dt, warm


def main() -> int:
    print("== Play（冷启动 / 停播 / 热重播）==")
    for name in ["night-passage-texture", "amazing-grace", "e4s3-demo", "synthwave02", "e1-8-senbon"]:
        cold, stop_dt, warm = play_roundtrip(name)
        print(f"{name:24s} play#1 {cold:5.2f}s | stop {stop_dt:4.2f}s | play#2 {warm:5.2f}s")

    # ---- M/S 编辑延迟（一次性工程：task2 谱副本）----
    from tsov.core.score import Score
    from tsov.host.project import Project

    src = json.loads((Path("output") / "task2" / "score.json").read_text(encoding="utf-8"))
    score = Score.from_dict(src)
    probe = Path("output") / "p86-ms-probe"
    if probe.exists():
        import shutil
        shutil.rmtree(probe, ignore_errors=True)
    Project.create("p86-ms-probe", score, parent=Path("output"))
    print("\n== M/S 编辑（p86-ms-probe = task2 谱副本，播放中）==")
    post("/api/projects/p86-ms-probe/play", {"start": 0.0})
    time.sleep(0.3)
    try:
        for i in range(3):
            dt_on, out_on, err_on = post("/api/projects/p86-ms-probe/batch", {
                "label": "P86 探针：静音",
                "commands": [{"op": "set_track_mix", "track": 0, "value": {"mute": True}}],
            })
            dt_off, out_off, err_off = post("/api/projects/p86-ms-probe/batch", {
                "label": "P86 探针：取消静音",
                "commands": [{"op": "set_track_mix", "track": 0, "value": {"mute": False}}],
            })
            ok = (out_on or {}).get("changed") and (out_off or {}).get("changed")
            print(f"round {i}: mute {dt_on * 1000:5.0f}ms | unmute {dt_off * 1000:5.0f}ms | changed={ok}"
                  + (f" | {err_on or err_off}" if (err_on or err_off) else ""))
    finally:
        post("/api/projects/p86-ms-probe/play/stop")
    # 删除一次性工程（移入 .trash）
    req = urllib.request.Request(BASE + "/api/projects/p86-ms-probe", method="DELETE")
    try:
        with OP.open(req, timeout=60) as r:
            print("cleanup:", json.loads(r.read().decode()).get("trashed_to"))
    except Exception as exc:  # noqa: BLE001
        print("cleanup failed:", exc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
