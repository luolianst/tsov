"""MCP prompts（批F F3-4）：内置技能 → prompts（「宿主即知识源」路线）。

外部 agent 连上即有 tsov 领域知识（渐进披露同构：先见目录，需要时取全文）。
本地投放的多份 `*-knowledge` 簇级卡包在 MCP 列表侧折叠为单入口 `knowledge-packs`，
按 `cluster` 参数或总索引按需披露，并兼容直取旧名 `<簇>-knowledge`。
"""

from __future__ import annotations

import re
from pathlib import Path

import mcp_types as types

KNOWLEDGE_PACK_SUFFIX = "-knowledge"
KNOWLEDGE_PACKS_PROMPT = "knowledge-packs"
_READ_WHOLE_LIMIT_BYTES = 400_000
_KNOWLEDGE_PATH_RE = re.compile(r"knowledge/[^\s`'\"\)]+\.md")
_SOURCE_LINE_RE = re.compile(r"(?:^|；)\s*(?:-\s*)?来源\s*[：=]\s*([^；\n]+)", re.MULTILINE)


def _library():
    from ..agent.skills import SkillLibrary

    return SkillLibrary()


def _split_skills(lib) -> tuple[list, list]:
    """拆出常规操作技能与 `*-knowledge` 簇级知识卡包（均保持有序）。"""
    regular, knowledge = [], []
    for nm in lib.names():
        sk = lib.get(nm)
        if sk is None:
            continue
        if nm.endswith(KNOWLEDGE_PACK_SUFFIX):
            knowledge.append(sk)
        else:
            regular.append(sk)
    return regular, knowledge


def _resolve_knowledge_file(rel_path: str, skill_path: Path, repo_root: Path | None) -> Path | None:
    if not rel_path:
        return None
    candidates = []
    if repo_root is not None:
        candidates.append(Path(repo_root) / rel_path)
    if len(skill_path.parents) >= 2:
        candidates.append(skill_path.parents[1] / rel_path)
    candidates.append(Path(__file__).resolve().parents[2] / rel_path)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _extract_pack_meta(sk, repo_root: Path | None = None) -> dict:
    text = sk.load()
    cluster = sk.name[:-len(KNOWLEDGE_PACK_SUFFIX)] if sk.name.endswith(KNOWLEDGE_PACK_SUFFIX) else sk.name
    m_path = _KNOWLEDGE_PATH_RE.search(text)
    rel_path = m_path.group(0) if m_path else ""
    m_src = _SOURCE_LINE_RE.search(text)
    source = m_src.group(1).strip() if m_src else ""
    target = _resolve_knowledge_file(rel_path, sk.path, repo_root)
    size_bytes = target.stat().st_size if target is not None else None
    size_kb = round(size_bytes / 1024, 1) if size_bytes is not None else None
    segmented_only = bool(size_bytes is not None and size_bytes > _READ_WHOLE_LIMIT_BYTES)
    return {
        "cluster": cluster,
        "skill": sk.name,
        "path": rel_path,
        "size_kb": size_kb,
        "segmented_only": segmented_only,
        "source": source,
        "description": sk.description or "",
    }


def collect_knowledge_packs(lib=None, repo_root: Path | None = None) -> list[dict]:
    """提取所有本地 `*-knowledge` 簇级卡包元信息（供 prompts 与 `tsov://knowledge/packs` 共用）。"""
    lib = lib or _library()
    _, k_skills = _split_skills(lib)
    return [_extract_pack_meta(sk, repo_root=repo_root) for sk in k_skills]


def _render_packs_index(metas: list[dict]) -> str:
    clusters = " / ".join(m["cluster"] for m in metas)
    lines = [
        f"# 音乐风格簇知识卡包总索引（共 {len(metas)} 簇：{clusters}）",
        "",
        "## 统一检索用法（全簇普遍 >400 KB，禁止不带参数整读）",
        "- **看目录**：`read_text(path=\"<卡包路径>\", offset=1, limit=200)`",
        "- **搜卡名/关键词**：`read_text(path=\"<卡包路径>\", match=\"关键词\")`（返回命中行号，最多 50 条）",
        "- **读卡段原文**：`read_text(path=\"<卡包路径>\", offset=行号, limit=40)`（引用卡名须逐字）",
        "- **结构化清单资源**：`tsov://knowledge/packs`（或重新取本 Prompt 并传 `cluster=<簇名>` 看单簇摘要）",
        "",
        "## 可用卡包",
        "| 簇 | 卡包路径 | 体积 | 来源 / 说明 |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for m in metas:
        size_txt = f"{m['size_kb']} KB" if m["size_kb"] is not None else "-"
        info = m["source"] or m["description"]
        lines.append(f"| {m['cluster']} | `{m['path'] or m['skill']}` | {size_txt} | {info} |")
    lines += [
        "",
        "## 红线",
        "- 内部参考素材（教材拆书产物）：自用，不对外分发；对外创作/引用须改写变奏。",
    ]
    return "\n".join(lines)


def _render_single_pack(sk, meta: dict) -> str:
    body = sk.load().rstrip()
    if meta.get("segmented_only") and meta.get("path"):
        body += (
            f"\n\n> ⚠️ 读取提示：本卡包当前体积 {meta['size_kb']} KB > `read_text` 400 KB 整读上限，"
            f"请勿不带参数直接整读；看目录用 `read_text(path=\"{meta['path']}\", offset=1, limit=200)`，"
            f"检索用 `match=...`，读卡段用 `offset=行号, limit=40`。"
        )
    return body


def _match_cluster(cluster: str, k_skills: list, metas: list[dict]):
    key = cluster.strip()
    key_stem = key[:-len(KNOWLEDGE_PACK_SUFFIX)] if key.endswith(KNOWLEDGE_PACK_SUFFIX) else key
    key_short = key_stem[:-1] if key_stem.endswith("簇") else key_stem
    for sk, meta in zip(k_skills, metas):
        c_name = meta["cluster"]
        c_short = c_name[:-1] if c_name.endswith("簇") else c_name
        if key in (sk.name, c_name, c_short) or key_stem == c_name or key_short == c_short:
            return sk, meta
    return None, None


def list_prompts(lib=None) -> list[types.Prompt]:
    lib = lib or _library()
    regular, k_skills = _split_skills(lib)
    out = [
        types.Prompt(name=sk.name, description=(sk.description or "")[:220])
        for sk in regular
    ]
    if k_skills:
        clusters = [sk.name[:-len(KNOWLEDGE_PACK_SUFFIX)] for sk in k_skills]
        desc = f"音乐风格簇知识卡包总索引（共 {len(k_skills)} 簇：{'/'.join(clusters)}）——按需 match/offset 分段检索"
        out.append(
            types.Prompt(
                name=KNOWLEDGE_PACKS_PROMPT,
                description=desc[:220],
                arguments=[
                    types.PromptArgument(
                        name="cluster",
                        description=f"可选：指定风格簇（如 {clusters[0]}）；留空返回全部 {len(k_skills)} 簇总索引",
                        required=False,
                    )
                ],
            )
        )
    return out


def get_prompt(
    name: str,
    arguments: dict[str, str] | None = None,
    *,
    lib=None,
    repo_root: Path | None = None,
) -> types.GetPromptResult:
    lib = lib or _library()
    nm = str(name)
    if nm == KNOWLEDGE_PACKS_PROMPT:
        _, k_skills = _split_skills(lib)
        if not k_skills:
            visible = ", ".join(p.name for p in list_prompts(lib))
            raise ValueError(f"未知提示词：{name}（可选：{visible}）")
        metas = [_extract_pack_meta(sk, repo_root=repo_root) for sk in k_skills]
        cluster = str((arguments or {}).get("cluster") or "").strip()
        if cluster:
            sk, meta = _match_cluster(cluster, k_skills, metas)
            if sk is None:
                choices = ", ".join(m["cluster"] for m in metas)
                raise ValueError(f"未知知识簇：{cluster}（可选：{choices}）")
            return types.GetPromptResult(
                description=sk.description,
                messages=[
                    types.PromptMessage(
                        role="user",
                        content=types.TextContent(type="text", text=_render_single_pack(sk, meta)),
                    )
                ],
            )
        return types.GetPromptResult(
            description=f"音乐风格簇知识卡包总索引（共 {len(metas)} 簇）",
            messages=[
                types.PromptMessage(
                    role="user",
                    content=types.TextContent(type="text", text=_render_packs_index(metas)),
                )
            ],
        )

    sk = lib.get(nm)
    if sk is None:
        visible = ", ".join(p.name for p in list_prompts(lib))
        raise ValueError(f"未知提示词：{name}（可选：{visible}）")
    text = (
        _render_single_pack(sk, _extract_pack_meta(sk, repo_root=repo_root))
        if sk.name.endswith(KNOWLEDGE_PACK_SUFFIX)
        else sk.load()
    )
    return types.GetPromptResult(
        description=sk.description,
        messages=[
            types.PromptMessage(
                role="user",
                content=types.TextContent(type="text", text=text),
            )
        ],
    )
