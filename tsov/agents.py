"""工程上下文骨架 agents.md（M-V8 E4 段1 · Q1.5 + Q15 双层）。

- 工程级：`<工程根>/agents.md`——状态摘要（本模块**确定性生成**，TSOV-STATE 自动块）
  + 风格意图（手写）+ 历史与决策（段2 接线）+ 偏好占位（指针 → 全局）
- 全局级：`<仓库根>/agents-user.md`——跨工程偏好（建档；段2 接统计提炼）
- 原则：**写不可推导的，指向可推导的**；装配拼接喂三处（对话/调参/配器），冲突工程覆盖全局。

工程文件为工程伴生元数据（同 chain.json / .tsov-state.json 先例；不碰 score schema）。
写路径 = REST（webapp/routes/agents.py），UI 按钮与外部 agent 同径（ADR-0017）。
"""

from __future__ import annotations

from contextlib import contextmanager
import re
import time
from pathlib import Path

from .core.atomic import write_text_atomic

STATE_BEGIN = "<!-- TSOV-STATE:BEGIN -->"
STATE_END = "<!-- TSOV-STATE:END -->"

FILE = "agents.md"
USER_FILE = "agents-user.md"


def user_agents_path() -> Path:
    """全局偏好文件 = 仓库根 agents-user.md（tsov 包上一级；与 tsov-settings.json 同住）。"""
    return Path(__file__).resolve().parents[1] / USER_FILE


def _fmt_time(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts if ts is not None else time.time()))


def _key_text(score) -> str:
    """调性显示：优先系统既有 key_candidates；空则现场 detect（确定性，样本 <4 音不出结论）。"""
    cands = list(getattr(score, "key_candidates", []) or [])
    if not cands:
        try:
            from .core.key import detect_key

            notes = [n for t in (getattr(score, "tracks", []) or []) for n in (t.notes or [])]
            cands = detect_key(notes, top=1)
        except Exception:  # noqa: BLE001 —— 摘要生成不得因检测失败而中断
            cands = []
    if not cands:
        return "—"
    c0 = cands[0]
    key = getattr(c0, "key", None) or (c0.get("key") if isinstance(c0, dict) else None)
    conf = getattr(c0, "confidence", None)
    if conf is None and isinstance(c0, dict):
        conf = c0.get("confidence")
    return f"{key}（置信 {conf}）" if key else "—"


def build_state_block(score, *, name: str, ts: float | None = None) -> str:
    """确定性状态摘要块：同 score → 正文稳定（仅生成时间行变化）。"""
    tracks = list(getattr(score, "tracks", []) or [])
    total_notes = sum(len(t.notes or []) for t in tracks)
    ends = [n.end for t in tracks for n in (t.notes or [])]
    dur = round(max(ends), 1) if ends else 0.0
    tempo = float(getattr(score, "tempo", 120) or 120)
    sig = str(getattr(score, "time_signature", "") or "4/4")
    lines = [
        f"### 状态摘要（自动生成 · {_fmt_time(ts)}）",
        f"- 调性：{_key_text(score)} ｜ 速度：{tempo:g} BPM ｜ 拍号：{sig} ｜ 末音至 {dur:g}s",
        f"- 规模：{len(tracks)} 轨 · {total_notes} 音符",
        "- 编制：",
    ]
    for i, t in enumerate(tracks):
        nm = str(getattr(t, "name", "") or f"轨道 {i + 1}")
        suffix = " · 音频" if str(getattr(t, "kind", "midi") or "midi") == "audio" else ""
        inst = getattr(t, "instrument", None)
        prog = str(getattr(inst, "program", "") or "")
        if prog and prog not in ("0", "piano"):
            suffix += f"（音源 {prog}）"
        lines.append(f"  - {i} {nm}{suffix}")
    return "\n".join(lines)


def _default_skeleton(name: str, block: str) -> str:
    return (
        f"# agents.md — {name} · 工程上下文（人 + LLM 双读）\n\n"
        "> tsov 维护：`TSOV-STATE` 块自动生成（勿手改）；其余区块随时手写/沉淀。\n"
        "> 用户级偏好（跨工程）见：`../../agents-user.md`。\n\n"
        f"{STATE_BEGIN}\n{block}\n{STATE_END}\n\n"
        "## 风格意图\n（手写：想要什么味道 / 参考曲 / 约束——调参与配器决策会读这段）\n\n"
        "## 历史与决策\n（待沉淀：段 2 接线后由 AI 从 journal 提炼关键决策与理由）\n\n"
        "## 偏好（工程特有）\n（工程内约定；跨工程偏好写全局 agents-user.md）\n"
    )


def _user_skeleton() -> str:
    return (
        "# agents-user.md — 用户级偏好（跨工程 · tsov）\n\n"
        "> 手写偏好与收尾时逐条确认的偏好。\n"
        "> 使用：tsov 在对话 / 调参 / 配器时读本文件 + 各工程 `agents.md`；冲突时**工程覆盖全局**。\n\n"
        "## 偏好\n（手写：混音口味 / 配器口味 / 评审偏好——如「贝斯别太高」「副歌要更炸」「不接受自动应用」）\n\n"
        "## 统计\n"
    )


def sync_project_agents(proj_root, score, *, name: str | None = None, ts: float | None = None) -> dict:
    """写/更新工程 agents.md 的状态块；保留其余内容（含手写区）。

    - 文件不在 → 建全套骨架（状态块 + 风格意图 + 历史与决策 + 偏好占位）
    - 文件在且含标记 → 只换标记区间
    - 文件在但无标记（用户自建）→ 自动块插在首个标题行之后
    """
    root = Path(proj_root)
    path = root / FILE
    nm = str(name or root.name)
    block = build_state_block(score, name=nm, ts=ts)
    created = not path.is_file()
    if created:
        text = _default_skeleton(nm, block)
    else:
        text = path.read_text(encoding="utf-8")
        if STATE_BEGIN in text or STATE_END in text:
            if (text.count(STATE_BEGIN) != 1 or text.count(STATE_END) != 1
                    or text.index(STATE_BEGIN) > text.index(STATE_END)):
                raise ValueError("工程摘要标记不完整或重复，请先检查 agents.md")
            pre, _, rest = text.partition(STATE_BEGIN)
            _, _, post = rest.partition(STATE_END)
            text = f"{pre}{STATE_BEGIN}\n{block}\n{STATE_END}{post}"
        else:
            lines = text.split("\n")
            at = 1 if lines and lines[0].startswith("#") else 0
            lines.insert(at, f"\n{STATE_BEGIN}\n{block}\n{STATE_END}\n")
            text = "\n".join(lines)
    write_text_atomic(path, text)
    return {"path": str(path), "file": FILE, "created": created, "updated": not created}


def ensure_user_agents(*, path=None) -> dict:
    """全局 agents-user.md 建档（幂等）。"""
    p = Path(path) if path else user_agents_path()
    created = not p.is_file()
    if created:
        p.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(p, _user_skeleton())
    return {"path": str(p), "file": USER_FILE, "created": created}


# ---------------------------------------------------------------------------
# 段2 接线：历史与决策（AI 提炼入口）+ 全局统计块（确定性累计）
# ---------------------------------------------------------------------------

HISTORY_HEADING = "## 历史与决策"
HISTORY_PLACEHOLDER = "（待沉淀：段 2 接线后由 AI 从 journal 提炼关键决策与理由）"
STATS_PLACEHOLDER = "（待沉淀：段 2 接线后由 AI 从前述 journal 事件提炼：采纳率 / 常用强度档 / 常改参数）"
STATS_BEGIN = "<!-- TSOV-STATS:BEGIN -->"
STATS_END = "<!-- TSOV-STATS:END -->"

_STATS_RE = re.compile(r"累计采纳建议：(\d+) 条（电平 (\d+) / 声像 (\d+) / 效果 (\d+)）")


def append_history(proj_root, entry: str, *, ts: float | None = None) -> dict:
    """在工程 agents.md「## 历史与决策」区追加一条（首条替换占位行；无区块 → 建区块）。

    文件不存在 → ValueError（调用方先 sync_project_agents）。
    """
    path = Path(proj_root) / FILE
    if not path.is_file():
        raise ValueError("工程 agents.md 不存在（先 sync）")
    line = str(entry or "").strip().replace("\n", " ")
    if not line:
        raise ValueError("历史条目为空")
    block = f"- {line}"
    text = path.read_text(encoding="utf-8")
    if HISTORY_PLACEHOLDER in text:
        text = text.replace(HISTORY_PLACEHOLDER, block)
    else:
        idx = text.find(HISTORY_HEADING)
        if idx == -1:
            text = text.rstrip("\n") + f"\n\n{HISTORY_HEADING}\n{block}\n"
        else:
            eol = text.find("\n", idx)
            text = text + "\n" + block + "\n" if eol == -1 else (
                text[: eol + 1] + "\n" + block + "\n" + text[eol + 1:])
    write_text_atomic(path, text)
    return {"path": str(path), "appended": True}


def update_user_stats(*, delta: dict | None = None, path=None, ts: float | None = None) -> dict:
    """更新全局 agents-user.md「统计」块（确定性累计）：累计采纳建议数（按类型）。

    delta = {"level": n, "pan": n, "effect": n}（增量）；块不存在 → 用占位行位置建块。
    返回累计数 {path, total, level, pan, effect, last}。
    """
    p = Path(path) if path else user_agents_path()
    if not p.is_file():
        ensure_user_agents(path=p)
    text = p.read_text(encoding="utf-8")
    d = {k: int((delta or {}).get(k) or 0) for k in ("level", "pan", "effect")}
    total = lv = pn = ef = 0
    m = _STATS_RE.search(text)
    if m:
        total, lv, pn, ef = (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
    total += sum(d.values())
    lv += d["level"]
    pn += d["pan"]
    ef += d["effect"]
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts if ts is not None else time.time()))
    block = (f"{STATS_BEGIN}\n"
             f"- 累计采纳建议：{total} 条（电平 {lv} / 声像 {pn} / 效果 {ef}）｜最近：{stamp}\n"
             f"{STATS_END}")
    if STATS_BEGIN in text and STATS_END in text:
        pre, _, rest = text.partition(STATS_BEGIN)
        _, _, post = rest.partition(STATS_END)
        text = f"{pre}{block}{post}"
    elif STATS_PLACEHOLDER in text:
        text = text.replace(STATS_PLACEHOLDER, block)
    else:
        text = text.rstrip("\n") + f"\n{block}\n"
    write_text_atomic(p, text)
    return {"path": str(p), "total": total, "level": lv, "pan": pn, "effect": ef, "last": stamp}

# 仅允许向具名工程写结构化历史。读版本绑定目录，空白工程之间也不可复用。
KINDS = {"intent": "创作者原话", "proposal": "Agent 提案", "decision": "共同确认",
         "applied": "已落地", "preference": "已确认偏好",
         "inferred": "本曲偏好推断", "candidate": "跨曲偏好候选"}


def _version(path, text):
    import hashlib
    return hashlib.sha256((str(path.resolve()) + "\0" + text).encode()).hexdigest()


def _document(path):
    if path.is_symlink() or path.resolve().parent != path.parent.resolve():
        raise ValueError("上下文文件不能指向其他位置")
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def context_read(root):
    path = Path(root) / FILE
    text = _document(path)
    return {"project": path.parent.name, "project_md": text or None, "version": _version(path, text)}


def preference_lines(user_path=None):
    """Only the preference section is shared. Exclude statistics and project drafts."""
    path = Path(user_path) if user_path is not None else user_agents_path()
    rows = []
    inside = False
    for line in _document(path).splitlines():
        if line.startswith("## "):
            inside = line.strip() == "## 偏好"
        elif inside and line.startswith("- ") and line[2:].strip():
            rows.append(line[2:].strip())
    return rows


class ContextConflict(ValueError):
    pass


@contextmanager
def _exclusive(path):
    """Web / MCP 共用短临界区，冲突时要求重新读取。"""
    lock = path.with_name("." + path.name + ".lock")
    try:
        stream = lock.open("x")
    except FileExistsError as exc:
        raise ContextConflict("上下文正在更新，请重读后重试") from exc
    try:
        with stream:
            yield
    finally:
        lock.unlink(missing_ok=True)


def _field(value, limit):
    if (not isinstance(value, str) or not 0 < len(value.strip()) <= limit
            or len(value.splitlines()) != 1 or "<!--" in value or " · " in value
            or "TSOV-" in value or any(ord(c) < 32 for c in value)):
        raise ValueError(f"请输入单行文本，最多 {limit} 字，不能含自动块标记或分隔符")
    return value.strip()


def context_action(proj, data, *, user_path=None):
    path = Path(proj.root) / FILE
    op = data.get("action")
    fields = {"sync": set(), "append": {"kind", "text", "source"},
              "direction": {"text"}, "closeout": set(),
              "confirm": {"candidate", "candidates", "confirmed"}}
    if not isinstance(op, str) or op not in fields or set(data) - (fields[op] | {"version", "action"}):
        raise ValueError("未知上下文动作或多余参数")
    with _exclusive(path):
        current = context_read(proj.root)
        text = current["project_md"] or ""
        if op == "append":
            kind = data.get("kind")
            if not isinstance(kind, str) or kind not in KINDS:
                raise ValueError("未知工程记录类型")
            source = _field(data.get("source"), 60)
            value = _field(data.get("text"), 500)
            suffix = f" · {source} · {KINDS[kind]} · {value}"
            if any(line.startswith("- ") and line.endswith(suffix) for line in text.splitlines()):
                return {**current, "appended": False}
        if data.get("version") != current["version"]:
            raise ContextConflict("工程上下文已变更或工程不匹配，请重读后重试")
        if op == "direction":
            label = _field(data.get("text"), 32)
            with proj._lock:
                result = proj.favorite(label)
                if result.get("ok"):
                    saved = proj.score_at(result["tag"])
                    if saved is None or saved.to_dict() != proj.score.to_dict():
                        return {"ok": False, "error": "无法验证当前谱面留档，请先保留现有方案"}
                return result
        if op == "sync":
            result = sync_project_agents(proj.root, proj.score, name=proj.name)
            return {**context_read(proj.root), "summary": result}
        if op == "append":
            if not path.is_file():
                sync_project_agents(proj.root, proj.score, name=proj.name)
            append_history(proj.root, _fmt_time() + suffix)
            return {**context_read(proj.root), "appended": True}

        # 仅列显式的跨曲候选，工程推断与试案留在本曲。
        user = Path(user_path) if user_path is not None else user_agents_path()
        old = _document(user)
        options = {}
        for line in text.splitlines():
            parts = line.split(" · ")
            if (len(parts) == 4 and parts[2] in (KINDS["preference"], KINDS["candidate"])
                    and re.fullmatch(r"- \d{4}-\d\d-\d\d \d\d:\d\d", parts[0])):
                preference = _field(parts[-1], 500)
                if f"- {preference}" not in old.splitlines():
                    token = _version(user, old + "\0" + current["version"] + "\0" + preference)
                    options[token] = preference
        if op == "closeout":
            return {"project": proj.name, "version": current["version"], "candidates": options}
        if data.get("confirmed") is not True:
            raise ValueError("需逐项取得创作者确认")
        ids = data.get("candidates", [data.get("candidate")])
        if ("candidate" in data and "candidates" in data or not isinstance(ids, list)
                or not ids or not all(isinstance(i, str) for i in ids) or len(ids) != len(set(ids))):
            raise ValueError("请提交不重复的已确认候选")
        if not all(i in options for i in ids):
            raise ContextConflict("候选不存在、已写入或偏好有变更，请重新收尾")
        lines = "".join(f"- {options[i]}\n" for i in ids)
        with _exclusive(user):
            if _document(user) != old:
                raise ContextConflict("全局偏好已变更，请重新收尾")
            updated = old or _user_skeleton()
            heading = "## 偏好\n"
            if heading in updated:
                updated = updated.replace(heading, heading + lines, 1)
            else:
                updated = updated.rstrip() + "\n\n## 偏好\n" + lines
            write_text_atomic(user, updated)
        return {"project": proj.name, "saved": True}
