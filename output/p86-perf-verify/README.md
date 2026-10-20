# P86 播放冷启动 / 编辑卡顿根治 — 证据包（2026-10-20）

洛怜报两症状：① 点「试听/播放」偶尔没反应，要等很久再点才出声；② 拖动播放标尺或点 M/S 后再点播放会卡顿。按成品歌转录工程复现并定量。

## 修前 / 修后（8790，本机）

| 场景 | 修前 | 修后 |
|---|---|---|
| Play 冷启动（e1-8-senbon：4 GM + 5 音频 / 253s） | 8.4–9.8s | **0.98s**（清理 `.tsov-live` 后首次 3.5s＝资产重建） |
| Play 冷启动（synthwave02：9 GM + 5 音频） | 6.7s | **1.29s** |
| Play 冷启动（GM 4–15 轨） | 2.5–3.1s | **0.46–0.55s** |
| 停播后立刻再播（warm） | 2.5–9s | **0.09–0.13s** |
| 播放中一次 M/S（8k 音） | 1.4–7.7s | **0.52–0.61s** |
| 起播反馈 | 无（干等） | 105ms 内按钮「启动中…」+ 状态栏「正在启动音频引擎…」 |
| live 播放中编辑触发 wav 重渲 | 触发（e1-8 冷 11.25s） | **不触发**（只发 `/batch`） |
| `.tsov-live` 体积 | 2.1GB（从不清理） | 按 manifest 保留当前代 + 清旧代 |

## 根因

1. `52c448f` 在 stop 时把 sidecar 整个关掉 → 每次 Play 重建（进程 + 音频设备 + 插件/素材）。
2. `_audio_asset_for` 每次 Play 把音频轨整段重渲并重写（253s × 5 轨 ≈ 450MB/次）。
3. JUCE `AudioDeviceManager::setCurrentAudioDeviceType()` 在设备已打开时**硬睡 1500ms**，且旧实现先开默认设备、再遍历所有设备类型扫描 → GM 工程固定 ~2.5s。
4. 前端「松手即听」在 live 播放中/起播中仍触发整曲 wav 重渲，和播放抢 CPU。

## 修法（P86）

- **A 停播保活 + 设备释放**：C++ `MixEngine::releaseDevice()` / `openDevice()`；IPC `transport("release_device"/"acquire_device")`。Stop 只关设备（插件/活图/素材常驻），Play 只重开设备（实测 0.09s）；停播后另一进程可独占打开 GP-50（设备确已释放）。空闲 600s 自动回收（`TSOV_LIVE_IDLE_SHUTDOWN` 可调）。
- **C 设备直开**：先选设备类型（此时无设备 → 不触发 1500ms 睡）再 `setAudioDeviceSetup`；只扫描所选类型；参数相同则不重开。
- **B 音频资产缓存**：按 clip JSON 哈希命名 + 源 mtime 校验；`_prune_assets` 清旧代。
- **D 编辑链瘦身**：`Project._write_score_dict(dict)`，`to_dict()` 每次编辑只做一次，落盘与 journal 快照共用。
- **E 前端**：`playHost` in-flight 锁 +「启动中…」；live 播放中/起播中跳过 `scheduleFresh`（不再后台重渲 wav）。

## 复跑

```bash
# 前提：8790 服务在跑（tsov web --host 127.0.0.1 --port 8790）
tsov/.venv/Scripts/python.exe output/p86-perf-verify/latency_probe.py
tsov/.venv/Scripts/python.exe output/p86-perf-verify/cdp_ui_verify.py   # 需 CDP Edge 9222
```

- `latency_probe.py`：Play 冷/热 + M/S 编辑延迟（M/S 用一次性工程 `p86-ms-probe`＝task2 谱副本，跑完移入 `.trash`）。
- `cdp_ui_verify.py`：真鼠标点 Play → 断言按钮 disabled/「启动中…」/状态栏提示；播放中点 M/S → 断言只发 `/batch`、无 `/render`；停播后 warm 重播延迟。

## 日志

- `latency_probe.log`（本轮）
- `cdp_ui_verify.log`（本轮；A busy-state / B click→playing / C 请求面 / D stop / E warm）
- `vst3_replay_peak.log`：VST3（sfizz×5）停→播两次，峰值 0.5565 → 0.6461（重开设备后仍出声）
- `ui-transport.png`：测试页截图

## 代码面

- `native/tsov-host/Source/MixEngine.{h,cpp}`：`openDevice()` / `releaseDevice()` / `deviceRunning()`；`close()` 拆成 releaseDevice + releaseTracks。
- `native/tsov-host/Source/Main.cpp`：IPC `transport` 增 `release_device` / `acquire_device`。
- `tsov/webapp/live_transport.py`：停播释放设备、播放前 acquire（失败回退重建）、代际防竞态、manifest 变化才重建、音频资产缓存 + 剪枝、空闲回收。
- `tsov/host/project.py`：`_write_score_dict`；`apply_batch` 复用 post dict。
- `tsov/web/static/js/playback.js`：起播锁/「启动中…」/live 播放跳过 wav 重渲。
- `tsov/web/static/js/i18n-en.js`：两条新文案 EN。

## 单测

`tests/unit/test_live_transport.py` 新增：停播保活、旧 sidecar 回退整关、Play 先 acquire、资产缓存命中/失效、旧代剪枝、空闲回收。全量 **pytest 931 passed**。
