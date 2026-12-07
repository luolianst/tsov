# tsov 架构地图（ADR-0030）

> **用途**：新会话快速认路与架构红线速查（单文件真值；替代已封存的外部 `normify-tsov`）。
> **自动守护**：`tests/unit/test_architecture.py`（AST 静态校验 5 层方向、顶层 0 环、包内棘轮白名单、本文件双向同步与 ≤ 120 行预算）。

## 1. 五层边界与单向依赖

依赖只允许**同层或自上而下**（`importer_layer <= target_layer`），严禁底层反向 `import` 上层（涵盖顶层、函数内延迟导入与 `TYPE_CHECKING`）：

| 层级 | 名称 | 定位与红线 |
|---|---|---|
| L0 | `entry` | 入口与薄编排壳（CLI / Web / MCP / Pipeline）；承载接口适配，不承载底层音频或状态实现 |
| L1 | `domain` | 领域智能与业务编排（Agent / 编曲 / 分析 / 调音 / 链 / 评估 / 预设） |
| L2 | `host` | 工程宿主、命令事务层（EditBatch）、混音/效果/冻结、实时 sidecar 客户端 |
| L3 | `primitives` | 底层专业能力原语（DSP 转录 / 离线渲染 / MIDI / LLM 客户端 / 音源与模板卡） |
| L4 | `foundation` | 零业务底座与纯数据模型（`Score`/`Track`/`Note`、环境加载）；**禁止依赖任何上层或宿主状态** |

## 2. Python 核心域与入口速查（25 顶层模块）

### L0 · `entry`（入口编排层）

| 路径 | 职责与关键入口 |
|---|---|
| `tsov/cli.py` | 命令行薄壳（`tsov` CLI 主入口：`main()`，分派 web / mcp / pipeline / 渲染等命令） |
| `tsov/web.py` | Web 服务薄壳（仅组装 FastAPI 应用与 `tsov web` 启动入口，业务不回填此文件） |
| `tsov/web_actions.py` | 「工具即控件」动作呈现层（工具中文标签、参数摘要、score 影响范围与读写分类） |
| `tsov/webapp/` | Web 后端分域实现（`app.py`、`state.py`、`live_transport.py`、`agent_session.py` 及 `routes/` 分域路由） |
| `tsov/mcp/` | stdio MCP 服务端入口（`server.py`、`sessions.py` 工程会话锁与创作/渲染工具面） |
| `tsov/pipeline.py` | 哼唱→转录→分析→MIDI→回放离线端到端流水线编排 |

### L1 · `domain`（领域业务层）

| 路径 | 职责与关键入口 |
|---|---|
| `tsov/agent/` | 自建 Agent Loop、工具注册表与技能体系（`loop.py`、`tools.py`、`tools_compose.py`、`skills.py`） |
| `tsov/agents.py` | 多角色与编曲人格配置及构造入口 |
| `tsov/arrange/` | 伴奏编曲管线（和声、织体、风格库、生成与回写：`generate.py`、`apply.py`） |
| `tsov/analysis/` | 乐谱/参考曲理解、语义数据集构建与 LLM 分析改谱（`moss.py`、`dataset.py`、`edit.py`） |
| `tsov/tune/` | 人声/旋律精细修音与参数化调整流程 |
| `tsov/chain/` | 效果链与处理链编排执行器（`runner.py`、`apply.py`、`tools.py`） |
| `tsov/staging.py` | 暂存区与草稿预览态管理 |
| `tsov/eval/` | 客观评估与基准指标接口（`reference.py`、`self_contained.py`，ADR-0006） |
| `tsov/presets.py` | 工程/编曲/效果预设装配与管理逻辑 |

### L2 · `host`（宿主与命令层）

| 路径 | 职责与关键入口 |
|---|---|
| `tsov/host/` | 工程持久化与事务核心（`project.py`、`command.py` + `commands/` 六域、`mix.py`、`effect.py`、`freeze.py`、`cache.py`、`host_client.py`、`live_editor.py`、`vst_worker.py`） |

### L3 · `primitives`（能力原语层）

| 路径 | 职责与关键入口 |
|---|---|
| `tsov/dsp/` | 音频预处理、节拍/切分/量化与多后端转录插件（`transcribe.py`、`backends/{game,rmvpe,adtof,mt3}.py`） |
| `tsov/render/` | 离线音频渲染引擎与后端注册表（`backend.py`、`fluidsynth_backend.py`，用于导出/Freeze/评估） |
| `tsov/midi/` | MIDI 导入、导出与音符/控制器/弯音事件映射 |
| `tsov/llm_client.py` | 统一 LLM API 调用适配与重试封装 |
| `tsov/sources.py` | 本地音源库扫描、健康体检与解析（SFZ / SF2 / VST3） |
| `tsov/track_templates.py` | 轨道模板定义与默认配置加载 |
| `tsov/preset_cards.py` | 双载体 VST/效果预设卡（`.state` + JSON 元数据）读写原语 |

### L4 · `foundation`（底座模型层）

| 路径 | 职责与关键入口 |
|---|---|
| `tsov/core/` | 六类数据模型与纯函数工具（`score.py`、`notes.py`、`key.py`、`units.py`、`snap.py`、`validate.py`、`atomic.py`） |
| `tsov/env.py` | 环境变量与本机路径/配置读取底座 |

## 3. 侧车与非 Python 资产边界

| 路径 | 定位与边界 |
|---|---|
| `native/tsov-host/Source/` | C++ JUCE 实时音频宿主 sidecar（`Main.cpp`、`MixEngine.*`、`PluginHost.*`、`BuiltinEffect.*`、`SF2Synth.*`），经 stdin/stdout JSON IPC 与 `tsov/host/host_client.py` 通信 |
| `tsov/web/static/` | 零构建 vanilla ESM 前端工作台（`js/main.js`、`state.js`、`events.js`、钢琴卷帘与混音台 UI，挂靠 `window.__tsovState`） |
| `knowledge/` | 本地乐理/风格知识卡库（如 `geyun/` 簇库），供 Agent 按需分段检索 |
| `skills/` | 仓根创作知识技能壳（供 Agent 与 MCP 会话按需挂载） |
| `presets/` | 静态编曲、效果链、映射与样式预设数据 |

## 4. 保留核心纪律（ADR-0017 / ADR-0020 / ADR-0030）

1. **共享动作路径（ADR-0017）**：`cli` / `web` / `mcp` / `agent` 四条编排入口不合并，所有改谱与工程变更必须统一经由 `tsov/host/command.py` + `Project.apply_batch`（EditBatch 事务），禁止旁路直写 `score.json`。
2. **Web 薄壳定案（ADR-0020）**：`tsov/web.py` 仅作入口组装，所有新端点与状态逻辑落 `tsov/webapp/` 对应域模块。
3. **同包环棘轮（ADR-0030）**：顶层包严格 0 环；包内豁免 `__init__.py` 注册表自导入，4 组存量包内延迟互引锁定于 `test_architecture.py` 白名单（只许减不许增）。
4. **日常自检**：增删顶层模块或调整跨层边界后同步更新本文件，并运行 `.\tsov\.venv\Scripts\python.exe -m pytest tests/unit/test_architecture.py -p no:cacheprovider -q`。
