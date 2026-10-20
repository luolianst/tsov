# P86d 宿主播放「测试音」—— device re-open 把谱面换成 32 声测试音（2026-10-21 00:2x）

洛怜报：**同一次点击里，`试听`（离线 wav）是对的，`宿主`（实时 sidecar）完全是另一回事**——听起来就是「测试音频」。

## 根因（已复现）

`native/tsov-host/Source/Main.cpp::addMixSpecToEngine()` 给**每一条 SF2 轨**都传 `testPattern = true`：

```cpp
engine.addSf2Track(std::move(synth), spec.name, gain, pan, spec.note - 60, true);
```

- sidecar 启动时 `addSf2Track` 就建好 **32 个「每秒一声」的测试音**（`MixEngine::buildTestPattern`）；
- 随后 `load_graph` → `setNotes()` 把 notes 换成真实谱面（**但没清 `testPattern` 标志**）；
- 第一次播放：设备在 sidecar 启动时已打开，谱面正常；
- **P86 之后 stop 会 `release_device`**；再点 Play → `acquire_device` → `openDevice()` → `audioDeviceAboutToStart` → `prepareTracks()`：

```cpp
if (track->testPattern)
    buildTestPattern(*track, sampleRate);     // ← 把真实谱面整条覆盖掉
```

于是**第二次起播开始，每条轨都在放 1 秒一次的测试音**；轨道越多越"热闹"。离线 `试听` 走的是 fluidsynth 渲染，完全不受影响——正好对上洛怜的观察（试听对、宿主错）。

## 修法

1. `addMixSpecToEngine(..., bool testPattern, ...)`：`--mix-manifest` 离线烟测仍传 `true`（烟测靠它验峰值）；**`--serve` 实时路径传 `false`**——SF2 轨和 VST3 轨两处都改（后者同样硬编码过 true）。
2. `MixEngine::setNotes()`：真实谱面到达即 `track.testPattern = false`（防任何后续设备重开再覆盖）。
3. `Track::testPattern` 改 `std::atomic<bool>`（IPC 线程写 / 音频线程读）。

## 证据

`before_fix.log`（旧二进制，null 设备，无声复现）：

```
1) load_graph 后音符数: [25, 8, 8, 24, 3]  (谱面 [25, 8, 8, 24, 3])  OK
2) stop→release→acquire→play 后音符数: [32, 32, 32, 32, 32]  (谱面 [25, 8, 8, 24, 3])  FAIL（32 = 测试音把谱面覆盖了）
```

`after_fix.log`（新二进制，同一脚本）：

```
1) load_graph 后音符数: [25, 8, 8, 24, 3]  OK
2) stop→release→acquire→play 后音符数: [25, 8, 8, 24, 3]  OK
RESULT: PASS
```

真机（GP-50，Exclusive）再验一遍：`load: [25,8,8,24,3]` → `playing: True` → `release→acquire→play` → **`[25,8,8,24,3]`**、播放正常。

`ctest -C Release`：**2/2 passed**（离线 `--mix-manifest` 烟测的测试音没被误关）。

## 复跑

```bash
tsov/.venv/Scripts/python.exe output/p86d-verify/live_reacquire_null.py
```

> 脚本用 `--device null`，**不出声**；不在洛怜扬声器上放测试音。
