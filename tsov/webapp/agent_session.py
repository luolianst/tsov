"""agent 会话线程（F5 自 tsov/web.py 拆出；行为逐行保留）。

- _stream_chat：流式 LLM 调用（OpenAI 兼容 SSE；思考/正文增量推 agent_delta）
  批B P20/P23：静默心跳 agent_wait / 工具参数进度 tool_args / 中途失败重试 agent_retry（一次）/
  读超时 90s / 终止轮次落痕 / 时延日志（output/agent-sessions/_stream-timing.jsonl）
- _run_agent_session：一次对话框会话（后台线程；编辑结果采用进工程）
- _retention_tick：轮末留存钩子（ADR-0019 / M-V7 D2）

运行期可调点经 `config` 动态读取；测试打桩点 = 本模块 `_stream_chat`（旧 tsov.web 打桩点作废）。
"""

from __future__ import annotations

import datetime
import json
import math
import threading
import time
from pathlib import Path

from ..core.score import Score
from ..host.diff import diff_notes
from ..host.state import ProjectState
from ..web_actions import (READ_TOOLS, SCORE_WRITING_TOOLS,
                           impact_of, summarize_args, tool_label, tool_stats)
from . import config
from .helpers import project_state
from .state import WebState


class _StopRequested(Exception):
    """用户请求停止（agent_stop 置位时流式读取中断抛出）。"""


def _read_json_safe(path: Path) -> dict | None:
    """读 JSON（批B：动作快照用）；文件不存在/损坏 → None（快照失败不阻塞 agent 会话）。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _cumulative_note_diff(preseed: dict | None, post_snap: dict | None) -> dict | None:
    """批B2（P41）：本轮累计音符级 diff（track 0，与 apply_score/diff_notes 同源）。

    基线 = 轮首预置（preseed）——随工具步进单调增长，供卷帘叠层/徽章「边做边长」。
    无基线（预置失败）→ None（调用方退回该工具的增量 diff）。
    """
    if not preseed or not post_snap:
        return None
    try:
        pre = Score.from_dict(preseed)
        post = Score.from_dict(post_snap)
        pre_notes = pre.tracks[0].notes if pre.tracks else []
        post_notes = post.tracks[0].notes if post.tracks else []
        return diff_notes(pre_notes, post_notes).to_dict()
    except Exception:  # noqa: BLE001 累计 diff 失败不阻塞（调用方退回增量）
        return None


def _adopt_mid_round(proj, project_name: str, bus, preseed: dict | None,
                     post_snap: dict, label: str, *, merge_base: dict | None = None,
                     action: dict | None = None, receipt: dict | None = None) -> bool:
    """批B2（P41）逐工具下放：把工作副本中间态同步采用到宿主（返回值 = 是否实际采用）。

    三方合并（上次成功采用的工作副本 / 当前宿主 / agent 结果），累计 diff 仍从轮首算。
    同位置冲突 → 放弃本次采用并推提示（轮末仍会再试一次）。
    - ok → 发 diff_applied（累计口径 + live 标志）+ state_updated，返回实际采用的 seq。
    - 失败静默（轮末兜底仍在；中间态下放绝不阻塞会话）
    """
    try:
        from ..core.merge import three_way_merge

        cur = proj.score.to_dict()
        base = merge_base if merge_base is not None else preseed
        if base is None:
            base = cur
        merged, conflicts = three_way_merge(base, cur, post_snap)
        if conflicts:
            bus.publish(project_name, "agent_tool", {
                "tool": "apply_score",
                "observation": ("跳过中间态采用：检测到与用户手改的冲突（"
                                + "；".join(conflicts[:3])
                                + ("…" if len(conflicts) > 3 else "") + "）"),
            })
            return False
        result = proj.apply_score(Score.from_dict(merged), label, source="agent",
                                  expected_score=cur, action=action)
        if not result.get("ok"):
            return False
        if receipt is not None:
            receipt["seq"] = result.get("seq")
        payload = _cumulative_note_diff(preseed, post_snap) or result.get("diff") or {}
        bus.publish(project_name, "diff_applied",
                    {**payload, "commit": None, "seq": result.get("seq"), "live": True})
        bus.publish(project_name, "state_updated", project_state(proj))
        return True
    except Exception:  # noqa: BLE001
        return False


def _load_session_messages(jsonl_path: Path) -> list[dict]:
    """读会话 JSONL → wire 消息列表（role/content/tool_calls/tool_call_id）。"""
    msgs: list[dict] = []
    if jsonl_path.is_file():
        for line in jsonl_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            msgs.append({k: entry[k] for k in ("role", "content", "tool_calls", "tool_call_id") if k in entry})
    return msgs


# ---------------------------------------------------------------------------
# 批B（P20/P23）：流式调用治理——心跳 / 参数进度 / 超时 / 重试 / 时延日志
# ---------------------------------------------------------------------------

_READ_TIMEOUT_S = 90.0     # P23：读超时（原 300s；心跳 15s 可见化 + 重试一次兜底）
_WAIT_HEARTBEAT_S = 15.0   # P20：静默心跳阈值（agent_wait 事件）
_TOOL_ARGS_STEP = 400      # P20：工具参数进度步长（字）


class _StreamMidFail(Exception):
    """流中途失败（已有增量）——可重试一次（P23）。"""

    def __init__(self, err: Exception):
        super().__init__(str(err))
        self.err = err


class _StreamTicker:
    """P20：流等待心跳——静默 ≥interval 推 agent_wait（每 interval 一条；增量 touch 复位）。"""

    def __init__(self, bus, project: str, session_id: str, interval: float | None = None):
        self.bus = bus
        self.project = project
        self.session_id = session_id
        self.interval = float(interval or _WAIT_HEARTBEAT_S)
        self.phase = "waiting"          # waiting / streaming（首增量后翻转）
        self._last = time.monotonic()
        self._stop = threading.Event()
        self._th = threading.Thread(target=self._run, daemon=True, name="tsov-stream-heartbeat")

    def start(self) -> None:
        self._th.start()

    def touch(self) -> None:
        """收到增量——静默计时复位。"""
        self._last = time.monotonic()

    def _run(self) -> None:
        while not self._stop.is_set():
            wait_s = max(0.05, min(1.0, self.interval / 3.0))
            if self._stop.wait(wait_s):
                return
            silent = time.monotonic() - self._last
            if silent >= self.interval:
                try:
                    self.bus.publish(self.project, "agent_wait",
                                     {"session_id": self.session_id,
                                      "silent_s": int(round(silent)), "phase": self.phase})
                except Exception:  # noqa: BLE001 心跳失败静默
                    pass
                self._last = time.monotonic()

    def stop(self) -> None:
        self._stop.set()


def _append_stream_timing(session_id: str, timing: dict, t0: float) -> None:
    """P23 层③：时延日志（首字节/最大静默/尝试数/错误）——攒数据再定是否绕代理。失败静默。"""
    try:
        path = Path(config.AGENT_SESSION_DIR) / "_stream-timing.jsonl"
        row = {
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
            "session_id": session_id,
            "attempts": timing.get("attempts"),
            "first_delta_s": timing.get("first_delta_s"),
            "max_gap_s": timing.get("max_gap_s"),
            "total_s": round(time.monotonic() - t0, 2),
            "deltas": timing.get("deltas"),
            "error": timing.get("error"),
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 日志失败不阻塞
        pass


def _stream_once(bus, project: str, session_id: str, messages: list[dict],
                 tools: list[dict] | None, stop_event: threading.Event,
                 ticker: "_StreamTicker", timing: dict) -> dict:
    """单次流式尝试（自原 _stream_chat 主体迁出；语义逐行保留 + P20 增量治理）。"""
    import requests

    from ..agent.llm import _json_decision
    from ..llm_client import resolve_api_key, resolve_endpoint, resolve_model  # F4：常量迁 llm_client；E2：动态解析（设置档）

    api_key = resolve_api_key()
    if not api_key:
        raise RuntimeError("缺少 LLM key（TSOV_LLM_API_KEY / DEEPSEEK_API_KEY，agent 会话无法启动）——可在 WebUI ⚙ 设置 → 对话 / LLM 里填写")

    payload = {"model": resolve_model(), "messages": messages, "temperature": 0.2, "stream": True}
    if tools:
        payload["tools"] = tools
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    deltas = 0
    last_ts = time.monotonic()
    t_start = last_ts

    def _mark() -> None:   # P20：统一增量记账（心跳复位 + 时延统计）
        nonlocal deltas, last_ts
        deltas += 1
        timing["deltas"] = (timing.get("deltas") or 0) + 1
        now = time.monotonic()
        if timing.get("first_delta_s") is None:
            timing["first_delta_s"] = round(now - t_start, 2)
        gap = now - last_ts
        if gap > (timing.get("max_gap_s") or 0.0):
            timing["max_gap_s"] = round(gap, 2)
        last_ts = now
        ticker.touch()

    try:
        resp = requests.post(resolve_endpoint(), json=payload, headers=headers,
                             timeout=(10, _READ_TIMEOUT_S), stream=True)
        resp.raise_for_status()
        resp.encoding = "utf-8"   # SSE 响应无 charset，requests 默认 ISO-8859-1，必须强制 UTF-8
        content_acc: list[str] = []
        tool_acc: dict[int, dict] = {}
        for raw in resp.iter_lines(decode_unicode=True):
            if stop_event.is_set():
                raise _StopRequested()
            if not raw or not raw.startswith("data:"):
                continue
            data = raw[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            rc = delta.get("reasoning_content")
            if rc:
                _mark()
                ticker.phase = "streaming"
                bus.publish(project, "agent_delta", {"session_id": session_id, "kind": "thinking", "text": rc})
            piece = delta.get("content")
            if piece:
                _mark()
                ticker.phase = "streaming"
                content_acc.append(piece)
                bus.publish(project, "agent_delta", {"session_id": session_id, "kind": "content", "text": piece})
            for tcd in delta.get("tool_calls") or []:
                idx = int(tcd.get("index", 0))
                slot = tool_acc.setdefault(idx, {"id": "", "name": "", "args": "", "pub_len": 0, "pub_ts": 0.0})
                if tcd.get("id"):
                    slot["id"] = tcd["id"]
                fn = tcd.get("function") or {}
                if fn.get("name"):
                    slot["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["args"] += fn["arguments"]
                    _mark()
                    # P20：工具参数生成进度（节流：+400 字 或 每 1s）
                    now = time.monotonic()
                    n = len(slot["args"])
                    if n - slot["pub_len"] >= _TOOL_ARGS_STEP or (now - slot["pub_ts"] >= 1.0 and n > slot["pub_len"]):
                        slot["pub_len"] = n
                        slot["pub_ts"] = now
                        bus.publish(project, "agent_delta",
                                    {"session_id": session_id, "kind": "tool_args",
                                     "tool": slot["name"] or "?", "chars": n})
    except _StopRequested:
        raise
    except Exception as e:  # noqa: BLE001 连接/协议失败
        if deltas == 0:
            from ..agent.llm import chat as llm_chat

            return llm_chat(messages, tools=tools)   # 零增量 → 非流式回退（既有语义；失败原样抛出）
        raise _StreamMidFail(e)

    content = "".join(content_acc)
    tool_calls: list[dict] = []
    for idx in sorted(tool_acc):
        slot = tool_acc[idx]
        if not slot["name"]:
            continue
        try:
            args = json.loads(slot["args"] or "{}")
        except json.JSONDecodeError:
            args = {}
        tool_calls.append({"id": slot["id"] or f"call-{idx + 1}", "name": slot["name"],
                           "arguments": args if isinstance(args, dict) else {}})

    if not content and not tool_calls:
        from ..agent.llm import chat as llm_chat

        return llm_chat(messages, tools=tools)  # 空流（思考型模型正文可能为空）→ 非流式兜底

    if not tool_calls:
        decision = _json_decision(content)
        if decision.get("tool"):
            name = str(decision["tool"])
            args = decision.get("arguments") if isinstance(decision.get("arguments"), dict) else {}
            tool_calls.append({"id": "json-1", "name": name, "arguments": args})

    wire = [{"id": tc["id"], "type": "function",
             "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"], ensure_ascii=False)}}
            for tc in tool_calls]
    message: dict = {"role": "assistant", "content": content}
    if wire:
        message["tool_calls"] = wire
    return {"content": content, "tool_calls": tool_calls, "message": message}


def _stream_chat(bus, project: str, session_id: str, messages: list[dict],
                 tools: list[dict] | None, stop_event: threading.Event) -> dict:
    """流式 LLM 调用（批B P20/P23 治理版）。

    - 心跳：静默 ≥15s 推 agent_wait；工具参数生成每 +400 字/1s 推 agent_delta(tool_args)。
    - 重试：流中途失败（已有增量）→ 推 agent_retry（前端重置流式卡）→ 重发一次；再失败抛错。
    - deltas==0 的失败沿用非流式回退（既有语义，不占重试额度）。
    - 每次调用结束（含异常）写一行时延日志（output/agent-sessions/_stream-timing.jsonl）。
    """
    ticker = _StreamTicker(bus, project, session_id)
    ticker.start()
    t0 = time.monotonic()
    timing: dict = {"attempts": 0, "first_delta_s": None, "max_gap_s": 0.0, "deltas": 0, "error": None}
    try:
        for attempt in (1, 2):
            timing["attempts"] = attempt
            try:
                return _stream_once(bus, project, session_id, messages, tools, stop_event, ticker, timing)
            except _StopRequested:
                timing["error"] = "stopped"
                raise
            except _StreamMidFail as f:
                if attempt == 1:
                    bus.publish(project, "agent_retry",
                                {"session_id": session_id, "reason": f"{type(f.err).__name__}: {f.err}"})
                    ticker.touch()
                    continue
                timing["error"] = f"{type(f.err).__name__}: {f.err}"
                raise RuntimeError(f"流式 LLM 中途失败：{type(f.err).__name__}: {f.err}") from f.err
            except Exception as e:  # noqa: BLE001 其余（回退失败 / key 缺失等）原样抛出（记 timing）
                timing["error"] = f"{type(e).__name__}: {e}"
                raise
        raise RuntimeError("流式 LLM 调用未产生结果")   # 理论不可达
    finally:
        ticker.stop()
        _append_stream_timing(session_id, timing, t0)


def _retention_tick(state: WebState, project_name: str, *, agent_turns: int = 0) -> None:
    """留存钩子（ADR-0019 / M-V7 D2）：迭代计数 → 阈值自动收藏；定时档惰性检查。

    - 调用点：agent 轮末（finally，正常/停止/异常都过）+ 用户写操作（/batch 等）。
    - 计数口径：自上次 git 点以来的 agent 迭代轮数（手势不计入）；HEAD 变化 → 自动归零。
    - 自动收藏：计数 ≥ 阈值且有改动 → commit + `fav/<ts>-auto`；无改动保留计数（防空收）。
    - 定时档：默认关；开启后（惰性检查）距上次检查 ≥ 间隔且有改动 → `fav/<ts>-time`。
    - 失败静默（由调用方兜底），本函数内不抛。
    """
    proj = state.get_project(project_name)
    ps = ProjectState(proj.root)
    ps.sync_git_point(proj.head_hash())          # 任何 HEAD 变化（收藏/回滚…）→ 计数归零
    if agent_turns:
        ps.add_turns(int(agent_turns))

    settings = ps.settings()
    threshold = max(1, int(settings.get("auto_favorite_iters", 40)))
    if ps.counter >= threshold and proj.is_dirty():
        iters = ps.counter
        r = proj.favorite(auto=True)
        if r.get("ok"):
            ps.reset_counter()
            ps.data["last_commit"] = proj.head_hash() or ps.last_commit
            state.bus.publish(project_name, "favorite",
                              {"tag": r["tag"], "source": "auto", "iters": iters})

    tf = settings.get("timed_favorite") or {}
    if bool(tf.get("enabled")):
        interval = max(60.0, float(tf.get("interval_min", 30)) * 60.0)
        now = time.time()
        if now - ps.last_timed_check >= interval:
            ps.mark_timed_check(now)
            if proj.is_dirty():
                r = proj.favorite(timed=True)
                if r.get("ok"):
                    ps.reset_counter()
                    ps.data["last_commit"] = proj.head_hash() or ps.last_commit
                    state.bus.publish(project_name, "favorite", {"tag": r["tag"], "source": "time"})
    ps.save()


def build_refs_note(score, refs: list[dict] | None, *, max_refs: int = 16, max_indices: int = 24) -> str:
    """【对象引用】块（v0.2 批D P6）：发送时现场解析拖入的寻址载荷（不信任前端显示态）。

    形如：
    【对象引用】（用户拖入，明确指代以下对象）
    - 轨道 track[2]「melody」：program='violin' · 音符 57 · vol 1.00 / pan 0.00
    - 音符 track[2] [3,4,5]（3 个）：[3] bar3.2 G4 vel 0.80 · …
    - 效果器 track[2]「melody」.fx[0] 'reverb'：room_size 0.5 · wet_level 0.3
    失效兜底：对象已不存在 → 该条渲染「（引用已失效：…）」；不拒绝消息。上限：引用 ≤16、音符索引 ≤24。
    """
    if not refs:
        return ""
    from ..core.names import midi_to_note_name

    tracks = list(getattr(score, "tracks", None) or [])
    tempo = float(getattr(score, "tempo", 120.0) or 120.0)
    beat_s = 60.0 / tempo if tempo > 0 else 0.5
    bpb = 4.0
    try:
        _n, _d = str(getattr(score, "time_signature", "4/4") or "4/4").split("/")
        bpb = (4.0 * float(_n)) / float(_d)
    except (ValueError, ZeroDivisionError):
        bpb = 4.0
    bar_s = beat_s * bpb

    def _bar_beat(t: float) -> str:
        t = max(0.0, float(t))
        return f"bar{int(t // bar_s) + 1}.{int((t % bar_s) // beat_s) + 1}"

    lines = ["【对象引用】（用户拖入，明确指代以下对象）"]
    for r in list(refs)[:max_refs]:
        if not isinstance(r, dict):
            continue
        kind = str(r.get("kind") or "")
        if kind == "track":
            ti = r.get("track")
            tr = tracks[ti] if isinstance(ti, int) and 0 <= ti < len(tracks) else None
            if tr is None:
                lines.append(f"- （引用已失效：轨道 track[{ti}] 不存在）")
                continue
            inst = getattr(tr, "instrument", None)
            prog = (getattr(inst, "program", "") or "default") if inst is not None else "default"
            vol = float(getattr(inst, "volume", 1.0) or 1.0) if inst is not None else 1.0
            pan = float(getattr(tr, "pan", 0.0) or 0.0)
            lines.append(f"- 轨道 track[{ti}]「{tr.name}」：program='{prog}' · 音符 {len(tr.notes)}"
                         f" · vol {vol:.2f} / pan {pan:+.2f}")
        elif kind == "notes":
            ti = r.get("track")
            tr = tracks[ti] if isinstance(ti, int) and 0 <= ti < len(tracks) else None
            if tr is None:
                lines.append(f"- （引用已失效：轨道 track[{ti}] 不存在（音符引用））")
                continue
            raw = list(r.get("indices") or [])
            idxs = [int(i) for i in raw if isinstance(i, (int, float))][:max_indices]
            parts: list[str] = []
            for i in idxs:
                n = tr.notes[i] if 0 <= i < len(tr.notes) else None
                if n is None:
                    parts.append(f"[{i}]（已失效）")
                    continue
                parts.append(f"[{i}] {_bar_beat(float(n.start))} {midi_to_note_name(int(n.pitch_midi))}"
                             f" vel {float(n.velocity):.2f}")
            shown = " · ".join(parts[:8]) + (" · …" if len(parts) > 8 else "")
            lines.append(f"- 音符 track[{ti}] [{','.join(str(i) for i in idxs)}]（{len(idxs)} 个）：{shown}")
        elif kind == "fx":
            scope = str(r.get("scope") or "track")
            fx_list = None
            host = ""
            if scope == "track":
                ti = r.get("track")
                tr = tracks[ti] if isinstance(ti, int) and 0 <= ti < len(tracks) else None
                if tr is not None:
                    fx_list = (getattr(tr.instrument, "effects", None) or []) if getattr(tr, "instrument", None) else []
                    host = f"track[{ti}]「{tr.name}」"
                else:
                    host = f"track[{ti}]"
            elif scope == "bus":
                name = str(r.get("ref") or "")
                bus = next((b for b in (getattr(score, "buses", None) or []) if b.name == name), None)
                if bus is not None:
                    fx_list = bus.effects or []
                host = f"bus「{name}」"
            elif scope == "master":
                m = getattr(score, "master", None)
                if m is not None:
                    fx_list = m.effects or []
                host = "master"
            idx = r.get("index")
            fx = None
            if fx_list is not None and isinstance(idx, int) and 0 <= idx < len(fx_list):
                fx = fx_list[idx]
            if fx is None:
                lines.append(f"- （引用已失效：{host} 的效果器 #{idx} 不存在）")
                continue
            params = list((fx.params or {}).items())[:4]
            ptxt = " · ".join(f"{k} {v}" for k, v in params) or "默认参数"
            lines.append(f"- 效果器 {host}.fx[{idx}] '{fx.type}'：{ptxt}")
        else:
            lines.append(f"- （未知引用类型：{kind!r}）")
    return "\n".join(lines) + "\n"


def _apply_annotation_groups(score, annotations):
    """按「挂起轨」分组确定性应用人工标注（v0.2 批C 后段 P40）。

    返回 (new_score, summaries, error)：error 非空 = 拒绝整条（new_score 不采用）。
    旧数据无 track 键 → 归 0 轨（向后兼容）；多轨混挂逐轨串行应用（顺序 = 轨号升序）。
    """
    from ..analysis.edit import edit_score as _edit_annotations

    groups: dict[int, list[dict]] = {}
    for a in annotations or []:
        try:
            t = int(a.get("track")) if a.get("track") is not None else 0
        except (TypeError, ValueError):
            t = 0
        groups.setdefault(t, []).append({k: v for k, v in a.items() if k != "track"})
    work = score
    summaries: list[str] = []
    for t in sorted(groups):
        res = _edit_annotations(work, annotations=groups[t], llm=False, track=t)
        if res.error:
            return work, summaries, res.error
        work = res.new_score
        summaries.extend(res.diff_summary[:6])
    return work, summaries, ""


def _creative_context_tool(proj):
    """内置助手仅可在当前工程追加偏好和收藏，跨工程审批保留在收尾 UI。"""
    from .. import agents
    from ..agent.registry import ToolSpec

    def run(args):
        if set(args) - {"action", "text", "version"}:
            raise ValueError("多余参数")
        op = args.get("action")
        if op == "read":
            return json.dumps({**agents.context_read(proj.root),
                               "host_preferences": agents.preference_lines()}, ensure_ascii=False)
        if op not in ("direction", "inferred", "candidate"):
            raise ValueError("未知创作记录操作")
        data = dict(args)
        if op != "direction":
            data.update(action="append", kind=op, source="Agent")
        return json.dumps(agents.context_action(proj, data), ensure_ascii=False)

    return ToolSpec("creative_context",
        "先 read 本曲记录取得 version。inferred 自动记本曲推断，candidate 仅作跨曲候选，"
        "留待用户收尾统一确认。切换编曲方向前 direction 收藏当前方案，text 为当前方向名，"
        "失败需告知。普通微调不收藏。",
        {"type": "object", "additionalProperties": False, "required": ["action"],
         "properties": {"action": {"type": "string", "enum": ["read", "direction", "inferred", "candidate"]},
                        "text": {"type": "string"}, "version": {"type": "string"}}}, run)


def _validated_workbench_context(proj, project_name: str, workbench: dict | None) -> dict | None:
    """Accept a browser context only for the exact project content it observed."""
    if not isinstance(workbench, dict) or workbench.get("project") != project_name:
        return None
    revision = int(getattr(proj, "_rev", 0) or 0)
    version = f"{int(getattr(proj, '_disk_mtime', 0) or 0)}:{revision}"
    if workbench.get("project_revision") != revision or workbench.get("project_version") != version:
        return None
    tracks = proj.score.tracks
    ti = workbench.get("selected_track")
    selected_tracks = workbench.get("selected_tracks")
    if (type(ti) is not int or not 0 <= ti < len(tracks) or not isinstance(selected_tracks, list)
            or any(type(i) is not int or not 0 <= i < len(tracks) for i in selected_tracks)):
        return None
    raw = workbench.get("selection")
    if not isinstance(raw, dict):
        return None
    track, indices = raw.get("track"), raw.get("indices", [])
    if (track != ti or not isinstance(indices, list) or len(indices) > 256
            or any(type(i) is not int or not 0 <= i < len(tracks[track].notes) for i in indices)):
        return None
    part = workbench.get("part_selection")
    if part is not None:
        if (not isinstance(part, dict) or part.get("project", project_name) != project_name
                or type(part.get("track")) is not int or part.get("track") != ti
                or not 0 <= part["track"] < len(tracks)
                or part.get("project_revision") != revision or part.get("project_version") != version
                or not isinstance(part.get("ids"), list) or not part["ids"]
                or not isinstance(part.get("content_version"), str)):
            return None
        known = {p.id for p in (tracks[part["track"]].parts or [])}
        if any(part_id not in known for part_id in part["ids"]):
            return None
    playhead = workbench.get("playhead", 0)
    if type(playhead) not in (int, float) or not math.isfinite(playhead) or playhead < 0:
        return None
    return {
        "project": project_name, "project_revision": revision, "project_version": version,
        "selected_track": ti, "selected_track_name": tracks[ti].name,
        "selected_tracks": list(dict.fromkeys(selected_tracks)),
        "selection": {"track": track, "indices": list(dict.fromkeys(indices))},
        "part_selection": part, "playhead": float(playhead),
        "playing": bool(workbench.get("playing", False)),
    }


def _run_agent_session_inner(state: WebState, project_name: str, task: str, session_id: str, base_rev: str = "HEAD",
                             annotations: list[dict] | None = None, selection: dict | None = None,
                             user_actions: list[str] | None = None, refs: list[dict] | None = None,
                             workbench: dict | None = None) -> None:
    """一次对话框 agent 会话（后台线程跑；agent_lock 由外层 _run_agent_session 统一释放）。

    base_rev（议题 ④）：编辑目标版本标识，注入 brief；A 路下始终 = 用户当前工作版本（HEAD），
    仅用于让 LLM 明确「我改的是哪个版本」，不改变工程采纳逻辑。

    M-V3（交互闭环）：annotations = 用户人工标注（确定性先行应用，ADR-0009 最高优先级、不走 LLM），
    失败则拒绝整条消息（谱不变）；selection = 当前选区（注入 brief 供指代）。
    """
    from ..agent import AgentSession, build_default_registry
    from ..agent.prompt import build_system_prompt
    from ..agent.skills import SkillLibrary

    bus = state.bus
    proj = state.get_project(project_name)
    root = proj.root
    edited_path = root / config.EDITED_SCORE_NAME
    round_key = f"{session_id}:{int(time.time())}"   # 本对话轮标识（agent 窗口淘汰口径）
    # 批B P22：工作副本不再轮首删除——在人工标注应用后预置为「本轮起点」副本（见下方 preseed）

    # ---- M-V3：人工标注确定性先行（最高优先级；ADR-0009「不走 LLM」）----
    # 失败（非法标注 / 空结果守卫）→ 拒绝整条消息、谱不变；成功 → 落盘 + 快照窗口条目（M-V7 D2：零 commit）
    ann_note = ""
    if annotations:
        try:
            # v0.2 批C 后段（P40）：按「挂起轨」分组应用（旧数据无 track → 0 轨，向后兼容）
            work_score, ann_summaries, ann_error = _apply_annotation_groups(proj.score, annotations)
            if ann_error:
                bus.publish(project_name, "agent_error",
                            {"session_id": session_id, "error": f"人工标注非法（拒绝）：{ann_error}"})
                return
            adopted = proj.apply_score(work_score, f"人工标注（{len(annotations)} 条）")
            if adopted["ok"]:
                bus.publish(project_name, "diff_applied", {**adopted["diff"], "commit": adopted["commit"], "seq": adopted.get("seq")})
                bus.publish(project_name, "state_updated", project_state(proj))
                ann_note = (
                    f"- 用户人工标注已确定性应用（{adopted['diff']['summary']}，快照 #{adopted.get('seq')}）："
                    + "；".join(ann_summaries[:6])
                    + "\n  这些是用户精确指定的修改：请在结果中保留、不得回退\n"
                )
        except Exception as e:  # noqa: BLE001 标注应用异常 → 拒绝消息（锁由外层 finally 释放）
            bus.publish(project_name, "agent_error",
                        {"session_id": session_id, "error": f"人工标注应用失败：{type(e).__name__}: {e}"})
            return

    # 批B P22：预置工作副本 = 本轮起点（当前谱副本；含已应用的人工标注）——原子写。
    # 效果：agent 侧草稿恒存在（不再出现「被宿主回收」）；轮末「与预置一致 = 未改」跳过采用。
    preseed: dict | None = None
    _preseed_tmp = edited_path.with_name(edited_path.name + ".tmp")
    try:
        preseed = proj.score.to_dict()
        _preseed_tmp.write_text(json.dumps(preseed, ensure_ascii=False), encoding="utf-8")
        _preseed_tmp.replace(edited_path)
    except Exception:  # noqa: BLE001 预置失败 → 退回清残留（旧行为）
        preseed = None
        try:
            _preseed_tmp.unlink()
        except Exception:  # noqa: BLE001
            pass
        try:
            edited_path.unlink()
        except FileNotFoundError:
            pass

    score_path = root / "score.json"
    render_path = root / config.RENDER_WAV_NAME
    current_workbench = _validated_workbench_context(proj, project_name, workbench)
    if current_workbench is None:
        # Old web clients sent the selection only in this chat request. Keep the
        # contextual hint for compatibility; new edit tools still require a
        # project_version token before they can act on those indices.
        legacy = selection if workbench is None and isinstance(selection, dict) else None
        legacy_track = legacy.get("track") if legacy else None
        legacy_indices = legacy.get("indices") if legacy else None
        if (type(legacy_track) is int and 0 <= legacy_track < len(proj.score.tracks)
                and isinstance(legacy_indices, list) and len(legacy_indices) <= 256
                and all(type(i) is int and 0 <= i < len(proj.score.tracks[legacy_track].notes)
                        for i in legacy_indices)):
            selection = {"track": legacy_track, "indices": list(dict.fromkeys(legacy_indices))}
            idxs = "、".join(str(i) for i in selection["indices"][:24])
            workbench_note = (f"- 当前工程：{project_name}；选中轨道：{legacy_track}（旧版同请求上下文）\n"
                              f"- 用户当前选区：track {legacy_track} 音符 [{idxs}]；旧版索引未绑定工程版本，"
                              "需在任何编辑动作前重新核对当前内容。\n")
        else:
            selection = None
            workbench_note = ("- 工作台状态不可用或对应工程内容已变化；不要沿用旧音符/片段索引，"
                              "需要定位时先调用 workbench_status 或请用户重新选择。\n")
    else:
        selection = current_workbench["selection"]
        selected_tracks = "、".join(
            f"{i}（{proj.score.tracks[i].name}）" for i in current_workbench["selected_tracks"][:16]
        ) or "无"
        workbench_note = (
            f"- 当前工作台工程：{project_name}；内容版本：{current_workbench['project_version']}\n"
            f"- 选中轨道：{selected_tracks}；播放头：{current_workbench['playhead']:.3f} 秒；"
            f"{'播放中' if current_workbench['playing'] else '已停止'}\n"
        )
        if selection["indices"]:
            idxs = "、".join(str(i) for i in selection["indices"][:24])
            workbench_note += (f"- 用户当前选区：track {selection['track']} 音符 [{idxs}]；"
                               "Agent 内部选择需保持独立。\n")
        part = current_workbench.get("part_selection")
        if part:
            part_ids = "、".join(part["ids"][:16])
            workbench_note += (f"- 用户当前片段选区：track {part['track']}，片段 [{part_ids}]，"
                               f"内容标识 {part['content_version']}。\n")
    ua_note = ""
    if user_actions:
        ua_note = ("- 用户手动操作（自上次对话以来，命令层已落盘；用户说\"我刚改了什么\"时以这些为准）："
                   + "；".join(str(x) for x in list(user_actions)[:10]) + "\n")
    refs_note = build_refs_note(proj.score, refs)   # v0.2 批D（P6）：对象引用现场解析（发送时；不信任前端显示态）
    brief = (
        f"{task}\n\n"
        f"【工程上下文】\n"
        f"- 当前工程名：{proj.name}；工程 score 路径：{score_path}\n"
        f"- 编辑目标版本：{base_rev}（工程 git 版本标识；请勿自行 git 回滚/切分支，版本切换由宿主负责）\n"
        f"{ann_note}{workbench_note}{refs_note}{ua_note}"
        f"- 工作副本（{config.EDITED_SCORE_NAME}）每轮开头由宿主重置为本轮起点（当前谱副本）；"
        f"若发现「被回收/重置」，属正常机制，直接继续改谱\n"
        f"- 改谱：用 edit_score 工具（score_path 用上面的工程 score 路径，feedback 写用户的修改要求），"
        f"工具会把新谱自动落盘为同目录的 {config.EDITED_SCORE_NAME}\n"
        f"- 改完谱自查：用 load_score 读 {config.EDITED_SCORE_NAME}，检查全部音高是否属于目标调式音阶"
        f"（如 D 多利亚 = D E F G A B C）；不纯（含调外音）就再用 edit_score 修一轮，直到纯净\n"
        "- 选中音符或片段的精确修改用 note_selection，先 select_notes 取得 handle。失效后重读，避免整轨重写。\n"
        "- 使用 creative_context 读取本曲偏好，推断单独记录，不在创作时询问跨曲偏好。"
        "明显改变编曲方向前先收藏当前方案，普通微调直接编辑。\n"
        "- 局部回听用 workbench_control 的 audition，默认最近改动与两侧衔接。"
        "多处用 ranges，音色诊断用 tracks 独听。用户明确要求全曲才用 full=true。\n"
        f"- 正式全曲渲染用 render_wav（score_path={edited_path}，out_wav={render_path}）\n"
        f"- 完成后用中文一句话汇报改动要点（含调式与音阶名）"
    )

    skills_lib = SkillLibrary()   # skill 机制（M-V4）：目录进系统提示，正文按需 use_skill 加载
    jsonl_path = Path(config.AGENT_SESSION_DIR) / f"{session_id}.jsonl"
    session = AgentSession(task=task, session_dir=config.AGENT_SESSION_DIR, session_id=session_id)
    if jsonl_path.is_file():
        session.messages = _load_session_messages(jsonl_path)  # 续接：同一 JSONL 多轮上下文
    else:
        session.add("system", build_system_prompt(skills_lib))

    # 首轮带工程上下文；后续轮只发用户消息（上下文已在会话历史里）
    if any(m.get("role") == "user" for m in session.messages):
        user_msg = task + "\n" + workbench_note
    else:
        user_msg = brief
    session.add("user", user_msg)

    tool_count = 0
    turns = 0
    stopped = False
    adopted_any = False   # 批B2（P41）：本轮任一次采用（逐工具下放或轮末）——agent_answer 口径
    # P144：只推进已经采用的 agent 分支。宿主可能合入了工作副本中没有的手改。
    merge_base = preseed
    try:
        registry = build_default_registry(skills=skills_lib)
        if hasattr(state, "workbench"):
            registry.register(_creative_context_tool(proj))
            from ..agent.selection import selection_spec
            registry.register(selection_spec(lambda _, args: state.workbench(project_name, args)))
            from ..agent.workbench import comparison_spec, history_spec
            registry.register(comparison_spec(lambda _, args: state.workbench(project_name, args)))
            registry.register(history_spec(lambda _, args: state.workbench(project_name, args)))
            from ..agent.workbench import specs
            for spec in specs(lambda _, data: state.workbench(project_name, data)):
                registry.register(spec)

        answer = ""
        for turn in range(1, config.AGENT_MAX_TURNS + 1):
            turns = turn
            if state.agent_stop.is_set():
                stopped = True
                break
            out = _stream_chat(bus, project_name, session_id, session.api_messages,
                               registry.openai_tools(), state.agent_stop)
            bus.publish(
                project_name,
                "agent_turn",
                {
                    "session_id": session_id,
                    "turn": turn,
                    "content": out["content"] or "",
                    "tool_calls": [{"name": tc["name"], "arguments": tc["arguments"],
                                    "id": tc.get("id")} for tc in out["tool_calls"]],
                },
            )
            if not out["tool_calls"]:
                session.add("assistant", out["content"])
                answer = out["content"]
                break
            session.add("assistant", out["content"], tool_calls=out["message"].get("tool_calls"))
            for tc in out["tool_calls"]:
                if state.agent_stop.is_set():
                    stopped = True
                    break
                tool_name = tc["name"]
                targs = tc["arguments"] if isinstance(tc["arguments"], dict) else {}
                # 批B（ADR-0017）：动作前快照——scratch 不存在 = 轮首，取工程当前谱
                pre_snap = _read_json_safe(edited_path) or proj.score.to_dict()
                direct_receipt = {}
                try:
                    if (tool_name in ("note_selection", "compare_tracks") and merge_base is not None
                            and pre_snap != merge_base):
                        raise ValueError("工作副本含未采用改动，请先处理冲突")
                    observation = registry.get(tool_name).handler(tc["arguments"])
                    if tool_name in ("note_selection", "compare_tracks"):
                        direct = json.loads(observation)
                        if direct.get("ok") and direct.get("changed") and direct.get("seq"):
                            # Workbench edits already committed through Project. Refresh the
                            # scratch baseline so later tools cannot silently undo this edit.
                            from ..core.atomic import write_text_atomic
                            direct_receipt["seq"] = direct["seq"]
                            adopted_any = True
                            with proj._lock:
                                snapshot = proj.score.to_dict()
                                write_text_atomic(edited_path, json.dumps(snapshot, ensure_ascii=False))
                                merge_base = snapshot
                except Exception as e:  # noqa: BLE001 工具出错也作为观测回喂（与 AgentLoop 同策略）
                    observation = f"工具 {tool_name} 错误: {type(e).__name__}: {e}"
                tool_count += 1
                # 批B：动作后快照 → 影响范围（"改了哪些轨/几个音/哪个参数"）+ 动作日志（可撤销）
                post_snap = _read_json_safe(edited_path)
                impact = impact_of(pre_snap, post_snap) if (post_snap and tool_name in SCORE_WRITING_TOOLS) else None
                tstats = tool_stats(tool_name, targs, impact) if tool_name in SCORE_WRITING_TOOLS else {}
                receipt = direct_receipt
                if direct_receipt and post_snap:
                    impact = impact_of(pre_snap, post_snap)
                if impact is not None and impact.get("text") and tool_name in SCORE_WRITING_TOOLS:
                    action = dict(session_id=session_id, turn=turn, round=round_key, tool=tool_name,
                                  args=summarize_args(tool_name, targs), impact=impact, stats=tstats)
                    if _adopt_mid_round(proj, project_name, bus, preseed, post_snap,
                                        f"agent：{tool_label(tool_name)}", merge_base=merge_base,
                                        action=action, receipt=receipt):
                        merge_base = post_snap
                        adopted_any = True
                    else:
                        observation = f"宿主未采用，请先回读工程。以下仅为工作副本结果：{observation}"
                bus.publish(
                    project_name,
                    "agent_tool",
                    {
                        "session_id": session_id, "tool": tool_name, "observation": observation,
                        # ---- 动作卡 v2 字段（批B B1-1；旧字段保留 = SSE 兼容）----
                        "tool_call_id": tc.get("id"),
                        "turn": turn,
                        "round": round_key,     # 对话产物流 B 件：轮聚合键
                        "stats": tstats,        # 对话产物流 B 件：结构化计数
                        "action_id": f"{session_id}:{turn}:{tc.get('id') or tool_count}",
                        "label": tool_label(tool_name),
                        "summary": summarize_args(tool_name, targs),
                        "impact": impact,
                        "read_only": tool_name in READ_TOOLS,
                        "seq": receipt.get("seq"),
                        "undoable": bool(receipt.get("seq")),
                    },
                )
                session.add("tool", observation, tool_call_id=tc["id"])
        else:
            answer = f"已达最大轮次（{config.AGENT_MAX_TURNS}）未形成最终回答；会话已落盘。"
        if stopped:
            answer = "会话已被用户停止（已落盘的修改保留，未完成的轮次中断）。"
            try:   # 批B P23：终止轮次落痕（append-only；下一轮 LLM 亦可见中断说明）
                session.add("system", f"[轮次终止] 原因=用户停止；已完成轮次={turns}；工具调用={tool_count}；中断轮不产生采用")
            except Exception:  # noqa: BLE001
                pass

        # 仅兜底尚未采用的工作副本，避免重复合并或覆盖最后一次采用之后的手改。
        adopted: dict | None = None
        if edited_path.is_file():
            try:
                edited_dict = json.loads(edited_path.read_text(encoding="utf-8"))
                if merge_base is not None and edited_dict == merge_base:
                    new_score = None
                else:
                    # P0 A6：三方合并——用户轮中手改与 agent 改动各归其位；冲突则不采用
                    from ..core.merge import three_way_merge

                    cur = proj.score.to_dict()
                    base = merge_base if merge_base is not None else cur
                    merged, conflicts = three_way_merge(base, cur, edited_dict)
                    if conflicts:
                        bus.publish(project_name, "agent_tool", {
                            "session_id": session_id, "tool": "apply_score",
                            "observation": ("轮末采用跳过：检测到与用户手改的冲突（"
                                            + "；".join(conflicts[:3])
                                            + ("…" if len(conflicts) > 3 else "") + "）；手改已保留"),
                        })
                        new_score = None
                    elif merged == cur:
                        new_score = None
                    else:
                        new_score = Score.from_dict(merged)
                if new_score is not None:
                    result = proj.apply_score(new_score, f"agent：{task[:40]}", source="agent", expected_score=cur)
                    if not result.get("ok"):
                        bus.publish(project_name, "agent_tool", {"session_id": session_id, "tool": "apply_score",
                                    "observation": "轮末采用失败：" + "；".join(map(str, result.get("errors", [])))})
                    adopted = result if result["ok"] else None
            except Exception as e:  # noqa: BLE001 坏文件不阻塞回答
                bus.publish(
                    project_name,
                    "agent_tool",
                    {"session_id": session_id, "tool": "apply_score",
                     "observation": f"编辑结果采用失败：{type(e).__name__}: {e}"},
                )
            if adopted:
                bus.publish(project_name, "diff_applied", {**adopted["diff"], "commit": adopted["commit"], "seq": adopted.get("seq")})
                bus.publish(project_name, "state_updated", project_state(proj))

        bus.publish(
            project_name,
            "agent_answer",
            {
                "session_id": session_id,
                "content": answer,
                "turns": turns,
                "tool_calls_made": tool_count,
                "adopted": bool(adopted) or adopted_any,
                "stopped": stopped,
            },
        )
    except _StopRequested:
        try:   # 批B P23：终止轮次落痕（流式中断）
            session.add("system", f"[轮次终止] 原因=用户停止（流式中断）；已完成轮次={turns}；工具调用={tool_count}；中断轮不产生采用")
        except Exception:  # noqa: BLE001
            pass
        bus.publish(
            project_name,
            "agent_answer",
            {"session_id": session_id, "content": "会话已被用户停止（流式中断）。",
             "turns": turns, "tool_calls_made": tool_count, "adopted": adopted_any, "stopped": True},
        )
    except Exception as e:  # noqa: BLE001 LLM/致命错误 → agent_error 事件（锁在 finally 释放）
        try:   # 批B P23：终止轮次落痕（异常）
            session.add("system", f"[轮次终止] 原因={type(e).__name__}: {e}；已完成轮次={turns}；工具调用={tool_count}；中断轮不产生采用")
        except Exception:  # noqa: BLE001
            pass
        bus.publish(project_name, "agent_error", {"session_id": session_id, "error": f"{type(e).__name__}: {e}"})
    finally:
        # M-V7 D2（ADR-0019）：轮末留存钩子——迭代计数 + 阈值自动收藏 + 定时档惰性（失败静默）
        try:
            _retention_tick(state, project_name, agent_turns=turns)
        except Exception:  # noqa: BLE001 留存钩子失败不影响主流程
            pass
        try:   # 批I：轮末会话元数据（P14 短名 / 轮数 / 更新时间；失败静默）
            from . import session_store as _ss
            _ss.touch_session(session_id, project=project_name)
        except Exception:  # noqa: BLE001
            pass
    # 注意：agent_lock 由外层 _run_agent_session 的 finally 释放（本函数只负责业务）


def _run_agent_session(state: WebState, project_name: str, task: str, session_id: str, base_rev: str = "HEAD",
                       annotations: list[dict] | None = None, selection: dict | None = None,
                       user_actions: list[str] | None = None, refs: list[dict] | None = None,
                       workbench: dict | None = None) -> None:
    """agent 会话入口：锁只在这里释放——准备段异常/早退/正常结束都不会漏锁。"""
    try:
        _run_agent_session_inner(state, project_name, task, session_id, base_rev,
                                 annotations, selection, user_actions, refs, workbench)
    finally:
        try:
            state.agent_lock.release()
        except RuntimeError:
            pass
