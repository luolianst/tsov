"""P86h：Web 进程的 Project 缓存必须在「外部写入 score.json」后失效。

场景：dsh / 另一个 agent 进程用命令层直写 score.json（挂音源等），8790 的
WebState 手里还是旧 Project——不失效的话，下一次 UI 编辑会把旧谱面整份写回，
把对方的改动冲掉（洛怜报「让 dsh 挂音源不生效」）。
"""
from pathlib import Path
import uuid

import pytest

from tsov.host.project import Project
from tsov.core.score import Score
from tsov.webapp.state import WebState

from unit._cleanup import rmtree_force


def _payload():
    return {
        "title": "base", "tempo": 120.0, "time_signature": "4/4", "key_candidates": [],
        "tracks": [{
            "name": "m",
            "instrument": {"backend": "fluidsynth", "program": "piano", "volume": 0.8, "effects": []},
            "notes": [{"start": 0.0, "end": 0.5, "pitch_midi": 60, "pitch_hz": 261.63,
                       "velocity": 0.8, "confidence": 0.9, "deviation_cents": 0.0, "is_ornament": False}],
        }],
        "meta": {},
    }


@pytest.fixture()
def base_dir():
    d = Path("output") / f"cachereload-{uuid.uuid4().hex[:10]}"
    d.mkdir(parents=True, exist_ok=True)
    try:
        yield d
    finally:
        rmtree_force(d)


def test_project_cache_reloads_after_external_write(base_dir):
    proj = Project.create("p", Score.from_dict(_payload()), parent=base_dir)
    state = WebState(output_dir=base_dir)

    first = state.get_project("p")
    assert first.score.tracks[0].instrument.program == "piano"

    # 外部进程（模拟 dsh 脚本）：另开一个 Project 实例改音源并落盘
    other = Project.open(proj.root)
    other.score.tracks[0].instrument.program = "cello"
    other.save()
    assert other._disk_mtime != first._disk_mtime

    second = state.get_project("p")
    assert second is not first, "外部写入后必须重新加载，不能复用旧缓存"
    assert second.score.tracks[0].instrument.program == "cello"


def test_project_cache_keeps_instance_when_nothing_changed(base_dir):
    Project.create("q", Score.from_dict(_payload()), parent=base_dir)
    state = WebState(output_dir=base_dir)
    a = state.get_project("q")
    b = state.get_project("q")
    assert a is b, "没有外部写入时不应反复重载"
