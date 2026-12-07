---
name: from-scratch-compose
description: 当要从零创作（空谱写歌/铺轨编曲/「写一段 6/8 术力口」类请求）时加载：结构段表先行、逐段写作、复制填充、风格约束与工具链速查。
---

# 空谱从零创作（分结构段写）

## 1. 先出「结构段表」，不先写音
把整曲拆成结构段再动笔：段名（前奏 / 主歌 / 导歌 / 预副歌 / 副歌 / 间奏 / 桥段 / 独奏 / 尾奏）、
每段小节数、BPM、拍号、调性、编制（轨道清单 + 音色）。先把这张表交出来——方向对了再写音。

## 2. 风格约束（写之前先列，写作时对照）
- BPM / 拍号 / 调性（例：高速术力口 = 190-210 BPM、6/8 或 4/4、小调居多）；
- 编制：轨道清单 + 每轨音色——**只用 GM 标准名**（未知名会静默回落钢琴）；
- 律动：鼓型与节奏（快歌 = 8 分底鼓 + 反拍镲；6/8 = 附点律动）；贝斯跟底鼓走；
- 频段：低音别和贝斯打架；lead 与 pad 分层（pad 让位，别糊成一团）；
- 接缝：段与段之间留 1-2 拍过渡（鼓 break / 贝斯过门），不要硬切。

## 3. 逐段写作（一次一段）
- 每段铺写顺序：和弦/低音 → 旋律 → 鼓/律动；
- 音高落音阶内；级进为主、大跳 ≤ 五度；句末落主音/属音；
- 时值写满小节（按拍号对齐格数；6/8 每小节 12 个十六分格 = 6 个八分格）；
- 长音可跨小节：`write_notes` 的 `len` 不受单小节边界限制；三连音用 `subdiv="8T"` / `"16T"`；
- 多 Part 轨（`len(parts)>1` 或首个 Part 起点非 0）必须传 `part`（id 或索引），否则会明确拒绝，绝不静默丢音；
- 一段写完 → 渲染/自查 → 再进下一段（不要一口气铺满全曲）。

## 3.5 工具速查（按这个链路干）
1、`create_track` 建编制（program 用 GM 名：piano / synth_lead / synth_bass / pad / guitar_clean / guitar_muted / drums），可同时给 `bus` / `folder`；
2、`write_notes` 写音：note = `{bar, grid, len, note|pitch_midi, velocity}`——bar 从 1 数，grid 是 16 分格序号（6/8 每小节 12 格，八分格 n = 16 分格 2n-1），**不要自己算秒数**；`grid` / `len` 可用小数，`subdiv=16/8T/16T` 切换十六分或三连音网格；
3、跨小节长音直接写，例如 6/8 的 `{bar:1, grid:12, len:2}` 会从第 1 小节末尾延入第 2 小节；`mode=replace` 只重写实际涉及的小节范围，范围外保留；
4、`duplicate_bars` 做段落复制填充（省略 track = 全轨复制；多 Part 轨传 `track` + `part`）；
5、鼓不用逐音写：`apply_pattern` 的 6/8 型是 `wotaiko_drums_base` / `wotaiko_drums_energy`；4/4 型是 `pop_4_4_base` / `pop_4_4_energy` / `rock_4_4_drive` / `edm_4_4_four_on_floor`，`crash=true` 加段头镲；
6、路由与发送：`set_track_mix(bus=..., sends={总线名: 0..1})`；`manage_routing(action="add_bus"|"set_bus_mix"|"remove_bus"|"set_folder_mix"|"set_track_folder")` 管理总线、Send 目标和文件夹归属；
7、自动化：`set_automation` 可写 track/bus/master 的 `volume`、`pan`，轨道层另支持 `bend`、`cc1`（颤音）、`cc11`（表情）、`cc64`（延音踏板）；优先用 `bar_points=[{bar,grid|beat,value}]`，少手算秒；
8、音量平衡：`analyze_levels` 测各轨 RMS → `set_track_mix` 调 volume/pan（目标=同时发声窗口相对电平接近）；
9、混响等：`apply_effect` 可挂轨道、总线或 `target="master"`（例如 `master-limiter`）；`fx(target="master")` 同样可管理 master 效果链；
10、导入人的 MIDI 动机：`import_midi` 默认 `mode="new_tracks"`；并入已有轨用 `mode="merge_into"+target_track`，多 Part/偏移轨再传 `part`；`start_bar` 对齐工程小节，`tempo_policy=adopt_if_empty|keep_project|adopt_midi` 决定速度/拍号；
11、交付：`export_audio`（mp3 需 ffmpeg；渲染含效果链，立体声）+ `export_midi`（.mid）；
12、拿不准调性：`detect_key`；要读预设/文档原文：`read_text`（仓库内文本文件）。

**`apply_effect` 的 track 目标必须显式给 track**（避免误落到 track[0]）；总线目标给 `target="bus"+ref`，母带给 `target="master"`。

## 3.6 轨名 vs 乐器名（多轨编制必读，G5 实测教训）
- **轨名（name）＝声部角色；乐器（program）＝音色**，两者独立：多声部经常共用同一音色，靠轨名区分
  （例：弦乐组 = 多轨同 strings/harp，轨名 vn1 / vn2 / va / vc / cb）。
- 轨名是**引用锚点**（书签、重命名、删除都按轨名或索引定位）→ 起短名、保持唯一（重名会造成引用歧义，改名重名会被拒）。
- 编制表里「几轨同一乐器」= 多条 `create_track`、不同 name、可同 program；**别为了区分声部去发明 GM 表外的音色名**（会静默回落钢琴）。
- 轨管理：`rename_track`（track=轨名或索引；重名拒绝、书签引用同步）/ `remove_track`（track 必填；该轨书签一并清理）。
- 多 Part 写作：先 `load_score` 看 `parts` 的 `id/start/length/notes`，再把 `part` 传给 `write_notes` / `apply_pattern` / `duplicate_bars`；`import_midi(mode="merge_into")` 同样遵守此门禁。

## 3.7 改速度的两种语义（2026-09 增）
- `set_tempo` 默认 **remap=true「跟速重排」**：改 BPM 同时把音符/书签/automation 等比缩放——音乐真的变快/变慢（DAW 习惯）；
- 只改谱面标注、音符不动：`set_tempo(..., remap=false)`；纯缩放、不动 BPM：`scale_time`（新时长 = 旧 × factor）。

## 4. 段落复制填充（省力且保证结构感）
后段与前段同构时，**复制前段再改**（换和声 / 加花 / 换配置），不要逐音重写——
流行曲的结构感就来自「重复中的变化」。

## 5. 禁项
- 不要清空已有谱（非空输入不允许清空，会被拒绝）；
- 不要发明 GM 表外的音色名；音高 0-127 / velocity 0-1 / start<end 不越界；
- 参考素材（乐句库）只做「选择 + 改写变奏」，不逐音照抄。

## 6. 自查
load_score 检查音高集合 ⊆ 音阶、各轨职责清晰 → render_wav 渲染试听 →
报告：结构段表 + 各段产物路径 + 未决问题。
