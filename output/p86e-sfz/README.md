# P86e 挂上 VPO 音源后「无法播放」（2026-10-21 15:xx）

洛怜：**挂上音源后报错无法播放**。

## 三个独立问题（串在一起）

### 1. SFZ 解析器把带空格的采样路径截断（主因）

`tsov/host/instrument.py::_parse_sfz` 用 `_OPCODE_RE = (\w+)\s*=\s*("[^"]*"|[^\s"]+)` 取值——**值到第一个空白就停**。VPO 的 `viola-SEC-sustain.sfz` 里：

```
sample=..\libs\VSCO2-CE\Strings\Viola Section\susvib\ViolaEns_susvib_A3_v2_1-PB-loop.wav
```

被解析成 `..\libs\VSCO2-CE\Strings\Viola`（在 `Viola` 后截断）→ 该路径不存在 → 27 个 region 里 12 个"采样缺失" → 试听报
`SFZ 采样文件缺失：...\Strings\Viola（SFZ: viola-SEC-sustain.sfz）`。

**修**：新增 `_opcodes(line)`——值取「到下一个 `key=` 之前」的整段（不是到第一个空白），引号值仍然剥引号。

验证（同一份真实 sfz）：修前 `regions 27 / missing 12` → 修后 `regions 27 / missing 0`。
新增单测 `tests/unit/host/test_host_sources.py::test_sfz_sample_path_with_spaces`。

### 2. Contrabass 轨指向一个**没有采样**的 VPO 副本

`D:\Sound source\` 下有两份 VPO：
- `VPO\Virtual-Playing-Orchestra3\`（完整：`libs/VSCO2-CE`、`Mattias-Westlund`…）
- `Packages\官网自取\VPO\extracted\Virtual-Playing-Orchestra3\`（**只有 `libs/Iowa`**，采样缺失）

`sources.json` 里 `bass-SOLO-sustain` 唯一条目指向前者**之外**的那份残缺副本（`sfz:4a5b2ef73d70423a`），于是第二层报错：
`SFZ 采样文件全部缺失（检查解压/relink）：...extracted\...\bass-SOLO-sustain.sfz`。

**修**（走命令层，不直写 score.json）：`EditBatch.set_instrument` 把 Contrabass 指回完整副本
`sfz:D:\Sound source\VPO\Virtual-Playing-Orchestra3\Strings\bass-SOLO-sustain.sfz`。

### 3. 「宿主」对 SFZ 工程必然 409，而错误信息只剩一行红字

`LiveTransport._manifest_for` 对 `sfz:` 轨要求 **sfizz 编辑器 state**（manifest 只能带插件路径+state，带不了"加载哪个 .sfz"）。
night-passage 有 7 条 SFZ 轨、`output/.tsov-editor/` 里只有 ABPL 的 state → 宿主直接
`实时引擎不支持该工程：SFZ 轨缺少 sfizz 状态：Choir lead（旧 wav 播放已停用）`。

**修（UX 兜底）**：`playHost()` 捕获「实时引擎不支持」→ 明确 toast + **自动切到离线试听**（同一条 render/wav 通路，缓存命中即秒开），不再只留一条死红字。
顺带修 `api.js`：FastAPI 的 `HTTPException` 原因在 `detail`，以前只看 `error` → 4xx 一律退化成「HTTP 4xx」。

## 验证

```
POST /api/projects/night-passage/render
→ rendered: [Contrabass, Piano, Timpani, Viola tremolo, Guitar, Bass, Drums]
→ cached:   [Choir lead, Cello lead, Choir pad, Cello drone]
→ duration 53.92s，27.5s 完成
```

`render.wav` 15:53:45 刷新 → 「试听」可播。
宿主 `POST /play` 仍是 409（设计与现状），但前端现在会自动回落到试听。

`pytest tests/unit/host/test_host_sources.py` → **9 passed**。

## 仍未解决（记录在案）

1. **MT-PowerDrumKit 静音**：免费版每次会话要在插件窗里点 START 解锁，否则 peak 0（S1 就存在的限制，渲染已给 `instrument_silent` 警告）。
2. **SFZ 实时宿主**：需要「每轨一份 sfizz state」+ 无 GUI 生成 state 的能力；现在 `editor_state_path` 是**按插件路径**（所有 SFZ 轨共用一份）→ 多 SFZ 工程不可能正确实时播放。候选 P87。
3. **音源库重复条目**：同名 SFZ 存在两份时，库里留下的是**残缺副本**（`test_duplicate_sfz_prefers_complete_sample_copy` 覆盖了扫描期去重，但这条是历史遗留条目）→ 需要一次强制 rescan / relink。

## 复跑

```bash
tsov/.venv/Scripts/python.exe -m pytest tests/unit/host/test_host_sources.py -q
curl -s -X POST http://127.0.0.1:8790/api/projects/night-passage/render -H 'Content-Type: application/json' -d '{}'
```
