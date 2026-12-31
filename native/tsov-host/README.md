# tsov-host（实时宿主 sidecar）

S0 骨架：JUCE 8.0.9 控制台宿主，负责实时音频/插件（后续 S1 起接入设备、图、VST3、录音）。

## 构建（Windows x64）

```bash
cd "<仓库根目录>"

# 首次配置会下载 JUCE 8.0.9 到 build/_deps/juce-src
tsov/.venv/Scripts/cmake.exe -S native/tsov-host -B native/tsov-host/build \
  -G "Visual Studio 17 2022" -A x64

tsov/.venv/Scripts/cmake.exe --build native/tsov-host/build --config Release
```

在 Windows 上直接链接到正式的 `build/bin/Release`。先确认宿主已退出，避免用临时目录里的 exe 覆盖正式文件。临时副本可能继承低完整性标签，即使 SHA-256 相同，Kontakt 初始化也可能失败。用仓库虚拟环境执行以下检查。

```powershell
tsov/.venv/Scripts/python.exe -m pytest -q tests/unit/live/test_host_integrity.py
```

在装有 Kontakt 的机器上，还需用隔离工程验证空实例开关窗和已加载乐器的非零电平。仅凭 `mix=ok` 无法判断是否出声。详见 ADR-0099。

## 混合核心调度

Windows x64 单处理器组且有至少两个可用性能核时，宿主按物理核分配工作线程。重轨超过性能核容量时，自动按上一块耗时启用同核第二线程。设备回调与挂载插件导出共用调度器，离线渲染期间工作线程使用普通优先级。其它拓扑沿用原有线程池。

启动宿主前可设置以下进程环境变量。已加载的实例要等下次启动才会读取。

| 变量 | 用途 |
|---|---|
| `TSOV_RENDER_POLICY=auto` | 默认策略，允许按需使用 SMT |
| `TSOV_RENDER_POLICY=physical` | 只用每个性能核的一个渲染线程 |
| `TSOV_RENDER_POLICY=legacy` | 使用原来的最多四个辅助线程，交给系统调度 |
| `TSOV_RENDER_STATS=1` | 通过 `state.scheduler.live` 和 `bounce` 读取累计块数、超时块数、总微秒数及每个逻辑处理器的轨道任务起点数 |

`starts` 统计任务进入轨道处理阶段的位置，包括随后因静音等原因跳过的任务。它不衡量 CPU 时间。回归用例见 `tests/unit/live/test_render_schedule.py`。

## 冒烟

```bash
native/tsov-host/build/bin/Release/tsov-host.exe --selftest
native/tsov-host/build/bin/Release/tsov-host.exe --selftest --device null
native/tsov-host/build/bin/Release/tsov-host.exe --list-devices
native/tsov-host/build/bin/Release/tsov-host.exe --run --duration 2
native/tsov-host/build/bin/Release/tsov-host.exe --run --device null --duration 1 --tone 220
native/tsov-host/build/bin/Release/tsov-host.exe --scan-vst3
native/tsov-host/build/bin/Release/tsov-host.exe --plugin-test "vendor/vst3/Dexed.vst3" --sample-rate 48000 --block-size 128
native/tsov-host/build/bin/Release/tsov-host.exe --plugin-live "vendor/vst3/Dexed.vst3" --device "GP-50" --device-type "Exclusive" --duration 2
native/tsov-host/build/bin/Release/tsov-host.exe --plugin-editor "vendor/vst3/Dexed.vst3" --device "GP-50" --device-type "Exclusive" --duration 3
native/tsov-host/build/bin/Release/tsov-host.exe --mix-test "vendor/vst3/Dexed.vst3" --tracks 2 --device "GP-50" --device-type "Exclusive" --duration 2
native/tsov-host/build/bin/Release/tsov-host.exe --mix-test "vendor/vst3/Dexed.vst3" --tracks 2 --device null --duration 1
native/tsov-host/build/bin/Release/tsov-host.exe --mix-test "vendor/vst3/Dexed.vst3" --tracks 1 --record "output/host-record.wav" --device "GP-50" --device-type "Windows Audio" --duration 3
native/tsov-host/build/bin/Release/tsov-host.exe --plugin-editor "C:/Program Files/Common Files/VST3/SSDSampler5.vst3" --device "GP-50" --device-type "Exclusive" --duration 120 --note 36 --state "output/ssd5-free.state"
native/tsov-host/build/bin/Release/tsov-host.exe --plugin-live "C:/Program Files/Common Files/VST3/SSDSampler5.vst3" --device "GP-50" --device-type "Exclusive" --duration 3 --note 36 --state "output/ssd5-free.state"
native/tsov-host/build/bin/Release/tsov-host.exe --plugin-live "C:/Program Files/Common Files/VST3/Kontakt 8.vst3" --device "GP-50" --device-type "Exclusive" --duration 3 --note 60 --state "output/kontakt-factory.state"
native/tsov-host/build/bin/Release/tsov-host.exe --mix-manifest "output/mix-kontakt-ssd5-surge.json" --device "GP-50" --device-type "Exclusive" --duration 3
native/tsov-host/build/bin/Release/tsov-host.exe --version
```

期望：`juce=8.0.9`、`plugin_formats=1`（VST3）、`selftest=ok`；`--plugin-test` 输出 `plugin_test=ok`；`--plugin-live` / `--plugin-editor` 输出 `run=ok` / `editor=ok`，`xruns=0`（本机 GP-50 实际格式为 44.1k / 132 帧，见下）；`--mix-test --tracks 2` 输出 `mix=ok`、两轨 peak 非零。

## 多轨与监听

- `MixEngine` 已支持 N 轨 VST3 + SF2、每轨 gain/pan/mute、采样级 MIDI 事件、master 总线；`--mix-test` 用同一插件起多实例验证。SF2 走仓库自带 `vendor/fluidsynth/bin/libfluidsynth-3.dll` 与 `vendor/soundfonts/FluidR3_GM.sf2`（Windows x64）。
- `--mix-manifest <tracks.json>`：VST3 轨用 `plugin` / `state`；SF2 轨用 `{"type":"sf2","soundfont":"...","bank":128,"program":0}`（打击乐 bank 128）；每轨还可给 `gain` / `pan` / `note`。实测 Kontakt + SSD5 两轨、再加 Surge XT 三轨均 **0 xrun**；SF2 单轨 3s **0 xrun**；4 轨混合（Surge/Vital/sfizz/SF2）8s **0 xrun**（设备打开时先做一块静音预热，避免首块插件初始化过冲）。
- `--watchdog`（Python）：`python native/tsov-host/watchdog.py --manifest ... --duration 5`；子进程异常退出会按同一 manifest 重启并恢复各轨 state。测试注入 `--crash-first 2` 验证（首次崩溃、第二次 0 xrun）。
- `--serve`（IPC）：`tsov-host --mix-manifest <tracks.json> --serve --port 8765`；Python 客户端 `tsov/.venv/Scripts/python.exe -m tsov.host.host_client --manifest ... --duration 3`。已实现 hello/load_graph/patch/transport/state/shutdown；transport 支持 `loop`（样本区间，音频回调内按采样边界回卷）；state 带 `outputLatencySamples` / `loopStart` / `loopEnd`；设备打开时先渲染一块静音预热，避免首块插件初始化 xrun；`host_client.restart()` 可在崩溃后重启并恢复 state。
- 活图推送：`Project.attach_live(host_client)` 后，`apply_batch`/`apply_score`/undo/redo 自动把 Score 推成 graph（`tsov/host/live.py`）；sidecar 离线只记 `result["live"]` 错误，不阻断落盘。
- 监听/录音输入请用 **Windows Audio（共享）**：GP-50 在 Exclusive 下「输入+输出」同时开会周期性 xrun（实测 10s 24 次）；共享模式 10s 仅 1 次。纯播放仍用 Exclusive。
- 输入峰值见 `input_peak`；无输入信号时为 0 属正常。

## 设备格式

请求格式（`--sample-rate/--block-size`）会按设备支持列表取最近值；本机 Valeton GP-50 经 Windows Audio 仅支持 **44100 Hz**，最小可用缓冲 132 帧（≈3ms）——48k/128 需 ASIO 驱动或换设备。

## 约定

- 构建目录 `build/` 不入库（`.gitignore` 的 `build/`）。
- IPC 契约 v0：`docs/ipc-v0.md`（S1 实现服务端）。
- 许可与工具链决策：`docs/decisions/0026-实时宿主JUCE与工具链.md`。
- 本目录是 C++ 侧；Python 控制面在 `tsov/host/host_client.py`（S2 起）。
