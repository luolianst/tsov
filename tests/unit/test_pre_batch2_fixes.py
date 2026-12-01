"""第二批测试前优化回归与双通道验收（P96 / P97 / P98 / master-limiter / fx 按需注入）。"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from tsov.agent.tools import tool_render_wav
from tsov.agent.tools_compose import (
    tool_fx,
    tool_inspect_fx,
    tool_list_instrument_params,
    tool_list_sources,
    tool_write_notes,
)
from tsov.core.notes import Note
from tsov.core.score import Bus, Effect, Instrument, Score, Track
from tsov.host.command import EditBatch
from tsov.host.diagnostics import format_warnings_text, scan_range_warnings
from tsov.host.effect import (
    EffectChain,
    inspect_effect_params,
    resolve_vst3_binary,
    validate_effect,
)
from tsov.host.project import Project
from tsov.mcp.server import build_server
from tsov.mcp.sessions import ProjectStore
from tsov.presets import apply_effect_preset, load_library as load_preset_library
from tsov.sources import Source, SourceLibrary

from unit._cleanup import rmtree_force

_TAL_BUNDLE = Path("vendor/vst3/TAL-Chorus-LX.vst3")
_TAL_BIN = Path("vendor/vst3/TAL-Chorus-LX.vst3/Contents/x86_64-win/TAL-Chorus-LX.vst3")


def _ws() -> Path:
    d = Path("output") / f"preb2-{uuid.uuid4().hex[:10]}"
    d.mkdir(parents=True, exist_ok=True)
    return d


@asynccontextmanager
async def _mcp_client(store: ProjectStore):
    from mcp import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    server = build_server(store)
    async with create_client_server_memory_streams() as (cstreams, sstreams):
        task = asyncio.create_task(
            server.run(sstreams[0], sstreams[1], server.create_initialization_options())
        )
        try:
            async with ClientSession(cstreams[0], cstreams[1]) as session:
                await session.initialize()
                yield session
        finally:
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass


def _base_score() -> Score:
    return Score(
        title="preb2",
        tempo=120.0,
        time_signature="4/4",
        tracks=[Track(name="lead", instrument=Instrument(program="piano"))],
        buses=[Bus(name="fx_bus")],
    )


# ---------------------------------------------------------------------------
# P96: write_notes MIDI 0-127 力度归一化
# ---------------------------------------------------------------------------


def test_write_notes_p96_velocity_normalization(tmp_path):
    sp = tmp_path / "score.json"
    sp.write_text(json.dumps(_base_score().to_dict(), ensure_ascii=False), encoding="utf-8")

    # 1. 常规 0..1 保持原样
    msg_norm = tool_write_notes({
        "score_path": str(sp),
        "output": str(sp),
        "track": 0,
        "notes": [
            {"bar": 1, "grid": 1, "len": 2, "note": "C4", "velocity": 0.45},
            {"bar": 1, "grid": 3, "len": 2, "note": "D4", "velocity": 1.0},
        ],
    })
    assert "归一化" not in msg_norm
    sc1 = Score.from_dict(json.loads(sp.read_text(encoding="utf-8")))
    assert [n.velocity for n in sc1.tracks[0].notes] == [0.45, 1.0]

    # 2. 任一值 >1.0 触发整批按 MIDI 0-127 /127.0 归一化
    msg_midi = tool_write_notes({
        "score_path": str(sp),
        "output": str(sp),
        "track": 0,
        "mode": "replace",
        "notes": [
            {"bar": 1, "grid": 1, "len": 2, "note": "E4", "velocity": 64},
            {"bar": 1, "grid": 3, "len": 2, "note": "F4", "velocity": 127},
        ],
    })
    assert "MIDI 0-127 自动归一化" in msg_midi
    sc2 = Score.from_dict(json.loads(sp.read_text(encoding="utf-8")))
    vels = [n.velocity for n in sc2.tracks[0].notes]
    assert vels[0] == pytest.approx(64 / 127.0, abs=0.002)
    assert vels[1] == 1.0

    # 3. 越界直接报错（失败要响）
    for bad_vel in (-0.1, 128):
        with pytest.raises(ValueError, match="velocity"):
            tool_write_notes({
                "score_path": str(sp),
                "output": str(sp),
                "track": 0,
                "notes": [{"bar": 1, "grid": 1, "len": 2, "note": "C4", "velocity": bad_vel}],
            })


# ---------------------------------------------------------------------------
# P97: list_sources 角色分类、陷阱过滤与 mount_source 反向门禁
# ---------------------------------------------------------------------------


def test_p97_list_sources_roles_traps_and_mount_gate(tmp_path, monkeypatch):
    src_path = tmp_path / "sources.json"
    lib = SourceLibrary(path=src_path, roots=[])
    lib.sources = {
        "sfz:ok": Source(id="sfz:ok", kind="sfz", name="cello-sustain", path="D:/VPO/cello-sustain.sfz"),
        "sfz:ks": Source(id="sfz:ks", kind="sfz", name="viola-SEC-KS-C2", path="D:/VPO/viola-SEC-KS-C2.sfz"),
        "sfz:mw": Source(id="sfz:mw", kind="sfz", name="1st-violin-SEC-normal-mod-wheel", path="D:/VPO/vln-mw.sfz"),
        "vst3:vital": Source(id="vst3:vital", kind="vst3", name="Vital", path="C:/VST3/Vital.vst3"),
        "vst3:mt": Source(id="vst3:mt", kind="vst3", name="MT-PowerDrumKit", path="D:/VST3/MT-PowerDrumKit.vst3"),
        "vst3:gr7": Source(id="vst3:gr7", kind="vst3", name="Guitar Rig 7", path="C:/VST3/Guitar Rig 7.vst3"),
        "vst3:bx": Source(id="vst3:bx", kind="vst3", name="bx_console N", path="C:/VST3/bx_console N.vst3"),
    }
    lib.save()
    monkeypatch.setenv("TSOV_SOURCES_PATH", str(src_path))

    # 默认过滤陷阱（KS / mod-wheel / cold-silent）
    d_default = json.loads(tool_list_sources({}))
    assert d_default["filtered_traps"] == 3
    names_default = {it["name"] for it in d_default["items"]}
    assert names_default == {"cello-sustain", "Vital", "Guitar Rig 7", "bx_console N"}

    # role="instrument" 排除效果器；role="effect" 只留效果器
    d_inst = json.loads(tool_list_sources({"role": "instrument"}))
    assert {it["name"] for it in d_inst["items"]} == {"cello-sustain", "Vital"}
    d_fx = json.loads(tool_list_sources({"role": "effect"}))
    assert {it["name"] for it in d_fx["items"]} == {"Guitar Rig 7", "bx_console N"}

    # include_traps=True 可显式查看陷阱与提示
    d_traps = json.loads(tool_list_sources({"include_traps": True}))
    assert d_traps["filtered_traps"] == 0
    ks_item = next(it for it in d_traps["items"] if it["id"] == "sfz:ks")
    assert ks_item["trap"] == "ks_or_modwheel" and ks_item["hint"]

    # mount_source 拒绝已知效果器
    sc = _base_score()
    _, res = EditBatch(label="bad-mount").add("mount_source", track=0, value={"source_id": "vst3:gr7"}).apply(sc)
    assert not res.ok
    assert any("效果器插件" in e for e in res.errors)


# ---------------------------------------------------------------------------
# P98: ABPL 音域边界诊断 + master-limiter brickwall + render_wav 峰值回显
# ---------------------------------------------------------------------------


def test_p98_abpl_range_warning_and_render_wav_peak_echo(tmp_path, monkeypatch):
    abpl_prog = r"vst3:C:\Program Files\Common Files\VST3\ABPL.vst3"
    sc = Score(
        title="abpl-check",
        tempo=120.0,
        tracks=[
            Track(
                name="bass",
                instrument=Instrument(program=abpl_prog),
                notes=[
                    Note(start=0.0, end=0.5, pitch_midi=35, pitch_hz=61.7, velocity=0.8),
                    Note(start=0.5, end=1.0, pitch_midi=38, pitch_hz=73.4, velocity=0.8),
                    Note(start=1.0, end=1.5, pitch_midi=45, pitch_hz=110.0, velocity=0.8),
                ],
            )
        ],
    )
    warns = scan_range_warnings(sc)
    assert len(warns) == 1
    assert warns[0]["code"] == "note_out_of_range"
    assert warns[0]["out_of_range_count"] == 2
    assert warns[0]["playable_range"] == [40, 64]
    txt = format_warnings_text(warns)
    assert "note_out_of_range" in txt and "ABPL" in txt

    # list_instrument_params 附带插件音域提示
    sp = tmp_path / "score.json"
    sp.write_text(json.dumps(sc.to_dict(), ensure_ascii=False), encoding="utf-8")
    p_info = tool_list_instrument_params({"score_path": str(sp), "track": 0})
    assert "40" in p_info and "64" in p_info

    # tool_render_wav 峰值回显 + 超 -1.0 dB 警示 + range_warns
    class _FakeEngine:
        samplerate = 44100

        def load_score(self, _p):
            return SimpleNamespace(score=sc, close=lambda: None)

        def render(self, _sess, out_wav=None, stereo=False, cache=None, stats=None):
            assert stereo is True
            if stats is not None:
                stats["stem_peaks"] = {0: 0.25}
            return np.array([0.0, 0.95, -0.95], dtype=np.float32)  # ~ -0.45 dB > -1.0 dB

    import tsov.host as host_pkg
    monkeypatch.setattr(host_pkg, "HostEngine", _FakeEngine)
    out = tool_render_wav({"score_path": str(sp), "out_wav": str(tmp_path / "out.wav")})
    assert "峰值=0.950" in out
    assert "超过 -1.0 dB" in out
    assert "note_out_of_range" in out


def test_master_limiter_brickwall_ceiling():
    sc = _base_score()
    sc2 = apply_effect_preset(sc, None, "master-limiter", library=load_preset_library(), target="master")
    assert [e.type for e in sc2.master.effects] == ["highpass", "brickwall"]
    # 推高电平经过 master-limiter 后峰值不得突破 -0.95 dB
    hot = (np.sin(np.linspace(0, 80 * np.pi, 8000)) * 2.5).astype(np.float32)
    stereo = np.stack([hot, hot], axis=1)
    out = EffectChain(sc2.master.effects).process(stereo, 44100)
    peak_db = 20.0 * float(np.log10(np.max(np.abs(out))))
    assert peak_db <= -0.95


# ---------------------------------------------------------------------------
# 单效果器底层门禁 + bundle 解析 + MCP 双通道闭环
# ---------------------------------------------------------------------------


def test_validate_effect_rejects_vst3_instrument(tmp_path, monkeypatch):
    fake_vst = tmp_path / "Synth.vst3"
    fake_vst.write_bytes(b"vst3")

    import pedalboard
    monkeypatch.setattr(pedalboard, "load_plugin", lambda _p: SimpleNamespace(is_instrument=True, parameters={}))
    probs = validate_effect(Effect(type="vst3", params={"path": str(fake_vst)}))
    assert probs and "is_instrument=True" in probs[0]


@pytest.mark.skipif(not _TAL_BIN.is_file(), reason="TAL-Chorus-LX 未就位（vendor/vst3/）")
def test_vst3_fx_dual_channel_mcp_and_command(monkeypatch):
    ws = _ws()
    try:
        # 1. 验证外层 bundle 自动解包内层二进制
        resolved = Path(resolve_vst3_binary(_TAL_BUNDLE))
        assert resolved.resolve() == _TAL_BIN.resolve()

        # 2. 注册进临时音源库（传外层 bundle 路径）
        src_path = ws / "sources.json"
        lib = SourceLibrary(path=src_path, roots=[])
        tal_sid = "vst3:tal-chorus-lx-test"
        lib.sources = {
            tal_sid: Source(
                id=tal_sid,
                kind="vst3",
                name="TAL-Chorus-LX",
                path=str(_TAL_BUNDLE.resolve()),
                tags=["effect"],
            )
        }
        lib.save()
        monkeypatch.setenv("TSOV_SOURCES_PATH", str(src_path))

        # 3. 准备两份完全一样的测试工程：ch_mcp vs ch_cmd
        base = Score(
            title="fx-dual",
            tempo=120.0,
            tracks=[Track(name="synth", instrument=Instrument(program="piano"), notes=[
                Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8),
            ])],
        )
        out_root = ws / "output"
        out_root.mkdir(parents=True, exist_ok=True)
        Project.create("ch-mcp", base, parent=out_root)
        proj_cmd = Project.create("ch-cmd", Score.from_dict(base.to_dict()), parent=out_root)

        # ---- 通道 1A：MCP 只读面（无 fx，有 inspect_fx + Resource） ----
        ro_store = ProjectStore(ws, allow_write=False, web_guard="off")

        async def case_ro():
            async with _mcp_client(ro_store) as s:
                t_names = {t.name for t in (await s.list_tools()).tools}
                assert "inspect_fx" in t_names
                assert "fx" not in t_names
                rk = await s.read_resource("tsov://effects/kinds")
                assert "brickwall" in rk.contents[0].text
                rs = await s.read_resource(f"tsov://effects/source/{tal_sid}")
                assert "volume" in rs.contents[0].text
                ri = await s.call_tool("inspect_fx", {"project": "ch-mcp"})
                assert not ri.is_error

        asyncio.run(case_ro())

        # ---- 通道 1B：MCP 写面 fx(add → set_params) + 回执按需注入 ----
        rw_store = ProjectStore(ws, allow_write=True, web_guard="off")

        async def case_rw():
            async with _mcp_client(rw_store) as s:
                r_src = await s.call_tool("list_sources", {"role": "effect", "query": "TAL"})
                sid = json.loads(r_src.content[0].text)["items"][0]["id"]
                assert sid == tal_sid

                r_add = await s.call_tool("fx", {
                    "project": "ch-mcp", "action": "add", "track": 0, "source_id": sid,
                })
                assert not r_add.is_error
                add_data = json.loads(r_add.content[0].text)
                assert add_data["ok"] is True
                # 核心：挂载成功回执内按需注入参数上下文
                assert "可调参数" in add_data.get("message", "")
                assert "volume" in add_data["message"]

                r_set = await s.call_tool("fx", {
                    "project": "ch-mcp", "action": "set_params", "track": 0,
                    "index": 0, "params": {"volume": 7.5},
                })
                assert not r_set.is_error

                # 工程效果资源读取
                re = await s.read_resource("tsov://projects/ch-mcp/effects")
                assert "volume" in re.contents[0].text

                # 渲染验证出声且峰值回显
                r_wav = await s.call_tool("render_wav", {
                    "score_path": str((out_root / "ch-mcp" / "score.json").resolve()),
                    "out_wav": str((out_root / "ch-mcp" / "render.wav").resolve()),
                })
                assert not r_wav.is_error
                assert "峰值=" in r_wav.content[0].text

        asyncio.run(case_rw())

        # ---- 通道 2：命令层同一动作路径 ----
        res_cmd = proj_cmd.apply_batch(
            EditBatch(label="cmd-fx")
            .add("add_effect", track=0, value={"source_id": tal_sid})
            .add("set_effect_params", track=0, value={"index": 0, "params": {"volume": 7.5}})
        )
        assert res_cmd["ok"] and not res_cmd["errors"], res_cmd

        mcp_score = Score.from_dict(json.loads((out_root / "ch-mcp" / "score.json").read_text("utf-8")))
        assert mcp_score.tracks[0].instrument.effects == proj_cmd.score.tracks[0].instrument.effects

        # 验证 MCP undo 与 fx(remove)
        async def case_undo_remove():
            async with _mcp_client(rw_store) as s:
                await s.call_tool("undo", {"project": "ch-mcp"})
                s_after_undo = json.loads((out_root / "ch-mcp" / "score.json").read_text("utf-8"))
                # 回滚最后一步 set_params，volume 应恢复缺省（不再是 7.5）
                assert "volume" not in s_after_undo["tracks"][0]["instrument"]["effects"][0]["params"]
                r_rm = await s.call_tool("fx", {
                    "project": "ch-mcp", "action": "remove", "track": 0, "index": 0,
                })
                assert not r_rm.is_error
                s_after_rm = json.loads((out_root / "ch-mcp" / "score.json").read_text("utf-8"))
                assert s_after_rm["tracks"][0]["instrument"]["effects"] == []

        asyncio.run(case_undo_remove())
    finally:
        rmtree_force(ws)


# ---------------------------------------------------------------------------
# Stage 1 实测复盘修复（2026-12-01 晚）：子进程防爆 + compact 写谱 + source_id + 契约路径
# ---------------------------------------------------------------------------


def test_vst3_fx_probe_subprocess_isolation_and_cache(tmp_path, monkeypatch):
    import tsov.host.effect as eff_mod

    fake_vst = tmp_path / "CrashyFX.vst3"
    fake_vst.write_bytes(b"vst3")
    eff_mod._VST3_FX_META_CACHE.clear()

    # 1) 模拟子进程原生崩溃 0xc0000409：宿主进程不崩，返回可读错误
    monkeypatch.setattr(
        eff_mod.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0xC0000409, stdout="", stderr=""),
    )
    with pytest.raises(ValueError, match="子进程已隔离"):
        inspect_effect_params(Effect(type="vst3", params={"path": str(fake_vst)}))
    probs = validate_effect(Effect(type="vst3", params={"path": str(fake_vst)}))
    assert probs and "子进程已隔离" in probs[0]

    # 2) 正常输出（含前置噪声日志 + 标记 JSON）走缓存，二次查询与校验不再重起子进程
    calls = {"n": 0}
    meta = {
        "kind": "vst3",
        "plugin_name": "DemoFX",
        "is_instrument": False,
        "path": str(fake_vst),
        "params": [
            {"name": "drive", "label": "Drive", "type": "float", "default_value": 1.0, "range": [0.0, 10.0]},
            {"name": "bypass", "label": "Bypass", "type": "bool", "default_value": False},
        ],
    }

    def _ok_run(*_a, **_kw):
        calls["n"] += 1
        stdout = "Initializing LSRLib...\n" + eff_mod._PROBE_MARKER + json.dumps({"ok": True, "meta": meta}) + "\n"
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(eff_mod.subprocess, "run", _ok_run)
    info1 = inspect_effect_params(Effect(type="vst3", params={"path": str(fake_vst)}))
    info2 = inspect_effect_params(Effect(type="vst3", params={"path": str(fake_vst), "drive": 4.5}))
    assert calls["n"] == 1
    assert info1["plugin_name"] == "DemoFX"
    assert info2["params"][0]["value"] == 4.5
    assert validate_effect(Effect(type="vst3", params={"path": str(fake_vst), "drive": 4.5})) == []
    bad = validate_effect(Effect(type="vst3", params={"path": str(fake_vst), "drive": 99.0}))
    assert bad and "超出范围" in bad[0]
    assert calls["n"] == 1


def test_write_notes_compact_and_mcp_path(tmp_path):
    sc = _base_score()
    sp = tmp_path / "score.json"
    sp.write_text(json.dumps(sc.to_dict(), ensure_ascii=False), encoding="utf-8")

    msg = tool_write_notes({
        "score_path": str(sp),
        "output": str(sp),
        "track": 0,
        "compact": "1,1,1,36,104; 1,5,2,E4,64\n2,1,4,40",
    })
    assert "3 音" in msg
    assert "自动归一化" in msg
    loaded = Score.from_dict(json.loads(sp.read_text(encoding="utf-8")))
    assert [n.pitch_midi for n in loaded.tracks[0].notes] == [36, 64, 40]
    assert loaded.tracks[0].notes[0].velocity == pytest.approx(104 / 127.0, abs=0.002)
    assert loaded.tracks[0].notes[2].velocity == pytest.approx(0.8, abs=0.002)

    with pytest.raises(ValueError, match="不能为空"):
        tool_write_notes({"score_path": str(sp), "track": 0})

    # MCP 通道下验证 compact 不需要传 notes 数组也能过 schema 与命令层落定
    ws = _ws()
    try:
        out_root = ws / "output"
        out_root.mkdir(parents=True, exist_ok=True)
        Project.create("compact-mcp", _base_score(), parent=out_root)
        rw_store = ProjectStore(ws, allow_write=True, web_guard="off")

        async def _run():
            async with _mcp_client(rw_store) as s:
                res = await s.call_tool("write_notes", {
                    "project": "compact-mcp",
                    "track": 0,
                    "compact": "1,1,2,40,100;1,3,2,47,90",
                })
                assert not res.is_error, res.content[0].text
                data = json.loads(res.content[0].text)
                assert data["ok"] is True

        asyncio.run(_run())
        saved = Score.from_dict(json.loads((out_root / "compact-mcp" / "score.json").read_text("utf-8")))
        assert [n.pitch_midi for n in saved.tracks[0].notes] == [40, 47]
    finally:
        rmtree_force(ws)


def test_list_instrument_params_accepts_source_id(tmp_path, monkeypatch):
    from tsov.host import plugin_maps

    synth_bin = tmp_path / "MockSynth.vst3"
    synth_bin.write_bytes(b"vst3")
    src_path = tmp_path / "sources.json"
    lib = SourceLibrary(path=src_path, roots=[])
    sid = "vst3:mock-synth-123"
    lib.sources = {
        sid: Source(id=sid, kind="vst3", name="MockSynth", path=str(synth_bin)),
    }
    lib.save()
    monkeypatch.setenv("TSOV_SOURCES_PATH", str(src_path))
    monkeypatch.setattr(
        plugin_maps,
        "load_map",
        lambda _p: {"params": [{"index": 0, "name": "Filter 1 Cutoff", "default_text": "0.5"}]},
    )

    by_sid = tool_list_instrument_params({"source_id": sid, "query": "Filter"})
    by_plugin_sid = tool_list_instrument_params({"plugin": sid, "query": "Filter"})
    assert "Filter 1 Cutoff" in by_sid
    assert "Filter 1 Cutoff" in by_plugin_sid


def test_mcp_server_instructions_doc_exists():
    srv = build_server(ProjectStore(Path(".")))
    assert "docs/tasks/v0.2/MCP接口-契约-2026-10-12.md" in (srv.instructions or "")
    assert Path("docs/tasks/v0.2/MCP接口-契约-2026-10-12.md").is_file()


def test_fx_master_and_bus_with_track_none_and_empty_tracks(tmp_path):
    """回归：tool_fx(target='master'|'bus') 传 track=None（含空轨）不再触发 TypeError。"""
    from tsov.agent.tools_compose import tool_fx
    from tsov.core.score import Bus

    empty_score = Score(tempo=120.0, time_signature="4/4", tracks=[], buses=[Bus(name="drum_bus")])
    sp = tmp_path / "score.json"
    sp.write_text(json.dumps(empty_score.to_dict(), ensure_ascii=False), encoding="utf-8")

    out_m = tool_fx({"score_path": str(sp), "output": str(sp), "action": "add", "target": "master", "type": "limiter"})
    assert "master 已追加效果" in out_m
    out_p = tool_fx({
        "score_path": str(sp), "output": str(sp), "action": "set_params", "target": "master",
        "index": 0, "params": {"threshold_db": -1.5},
    })
    assert "已更新参数" in out_p
    out_b = tool_fx({
        "score_path": str(sp), "output": str(sp), "action": "add", "target": "bus", "ref": "drum_bus",
        "type": "gain", "params": {"gain_db": -2.0},
    })
    assert "总线 drum_bus 已追加效果" in out_b
    out_rm = tool_fx({"score_path": str(sp), "output": str(sp), "action": "remove", "target": "master", "index": 0})
    assert "（空）" in out_rm

    # 非法的 track=None（当 target="track" 时）返回明确越界错误而非 TypeError
    out, res = EditBatch().add("add_effect", track=None, value={"type": "gain"}).apply(_base_score())
    assert not res.ok and "越界" in res.errors[0]


def test_p102_render_wav_outputs_stereo_preserving_pan(tmp_path, monkeypatch):
    """P102 回归：tool_render_wav 默认输出立体声 (n, 2) WAV，保留混音声像 pan 与空间宽度。"""
    import wave

    import tsov.host.mix as host_mix

    sc = Score(
        title="p102-stereo-pan",
        tempo=120.0,
        tracks=[
            Track(
                name="right_pan",
                pan=0.8,
                instrument=Instrument(program="piano"),
                notes=[Note(start=0.0, end=0.5, pitch_midi=64, pitch_hz=329.6, velocity=0.8)],
            )
        ],
    )
    sp = tmp_path / "score.json"
    sp.write_text(json.dumps(sc.to_dict(), ensure_ascii=False), encoding="utf-8")

    def fake_render_track_source(_ht, samplerate, n_frames):
        t = np.arange(n_frames, dtype=np.float32) / float(samplerate)
        mono = (0.3 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
        return np.column_stack([mono, mono])

    monkeypatch.setattr(host_mix, "render_track_source", fake_render_track_source)

    out_wav = tmp_path / "render.wav"
    msg = tool_render_wav({"score_path": str(sp), "out_wav": str(out_wav)})
    assert "立体声" in msg and out_wav.is_file()

    with wave.open(str(out_wav), "rb") as wf:
        assert wf.getnchannels() == 2
        frames = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).reshape(-1, 2)
    rms_l = float(np.sqrt(np.mean(frames[:, 0].astype(np.float64) ** 2)))
    rms_r = float(np.sqrt(np.mean(frames[:, 1].astype(np.float64) ** 2)))
    assert rms_r > rms_l * 2.0, f"pan=0.8 右声道应明显高于左声道：rms_l={rms_l}, rms_r={rms_r}"

