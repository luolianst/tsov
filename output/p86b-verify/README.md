# P86b 换工程串音 / Space 播放语义 — 证据包（2026-10-20 深夜）

洛怜报：「播放点空格/宿主播放按钮会播放一段非当前工程的音乐」＋要求「空格默认动作＝播放当前工程，再按一下回到本次播放的起始点」。

## 复现（修前）

用 CDP 真鼠标/键盘跑到：

```
== 1) 播 A（night-passage-texture）
  playing= host sidecars= [('25192', 'night-passage-texture-f509b8a7.json')]
== 2) 直接切到 B（e4s3-demo），不停播
  after switch: store.project= e4s3-demo  playing= host  playhead= 2.74
  sidecars= [('25192', 'night-passage-texture-f509b8a7.json')]     ← A 的 sidecar 还在放
== 3) 按空格
  playing= None（只停了幽灵播放，没有起播 B；一次按键看不出动作）
```

**根因**：`openProject` 换工程时**从不停止上一工程的播放**——
- live：A 的 sidecar 继续出声，界面已经是 B；`connectEvents` 切走 SSE 后 A 的 `playback_stop` 也收不到，`store.playing` 卡在 `'host'`；
- 试听（wav）：`<audio>` 元素继续播 A 的 render.wav，界面切到 B；
- 附带：`store.playhead` / 循环区间属于上一工程，B 会从 A 停下的位置起播（实测 B 从 1.55s 开始）。
- 页面刷新/关窗同理：sidecar 不知道页面没了，继续响。

## 修法

1. `openProject(name)`：换工程时先 `playback.stopAll()`（live + wav 都停），并把播放轴归零、清循环区间；不再把上一工程的播放态/位置带过去。
2. `stopAll()`：不再只在 `store.playing==='host'` 时发停止——**总是**发 `/play/stop`（服务端没在播也回 ok），防「前端状态过期但 sidecar 还在响」。
3. `pagehide`：关窗/刷新时用 `sendBeacon` 发一次停止（服务端释放设备）。
4. **Space 语义（洛怜定）**：`playback.togglePlay()`——
   - 没在播 → 播放**当前工程**；
   - 在播 → 停止并**回到本次播放的起始点**（不是 0、不是停下处；loop 开启时为区间头）；
   - 即使焦点在按钮上，Space 也只做播放/停止（`preventDefault`，不再触发按钮原生激活）。

## 修后实测（CDP 真事件）

`switch_button_wav.log`：
- 播 A → 切 B：`playing=None`、`playhead=0`（A 的 sidecar 保活但已释放设备，无声）
- 点宿主：`playing=host`、`project=e4s3-demo`、sidecar=`e4s3-demo-*.json` ✔
- 试听 A 的 wav → 切 B：`audio.paused=True`、`playing=None` ✔

`space_toggle.log`（标尺定位 19.100s）：
- Space 起播：0.49s、sidecar 为当前工程 ✔
- 播放 1.2s 后 Space：`playhead=19.100`（期望 19.100，差 **0ms**）✔
- 焦点在宿主按钮上再按 Space：同样停止并回 19.100 ✔

`space_wav.log`：
- 试听 19.100s 起播 → Space：`playing=None`、`playhead=19.1`、`audio.currentTime=19.1`（暂停在起始点）✔

## 复跑

```bash
tsov/.venv/Scripts/python.exe output/p86b-verify/switch_button_wav_cdp.py   # 换工程/试听串音
tsov/.venv/Scripts/python.exe output/p86b-verify/space_toggle_cdp.py        # Space 播放/回起始点
tsov/.venv/Scripts/python.exe output/p86b-verify/space_wav_cdp.py           # Space（试听通路）
```

> 注意：这些脚本会真出声（sidecar 走 GP-50）——跑之前先跟洛怜打招呼，或把系统输出切走。

## 单测

`tests/unit/test_live_transport.py::test_project_switch_shuts_down_warm_client`（换工程必须关旧 sidecar，防再漏）。

## 代码面

- `tsov/web/static/js/main.js`：`openProject` 先停播 + 归零播放轴/清循环；Space 走 `togglePlay`（按钮焦点不再让位）。
- `tsov/web/static/js/playback.js`：`lastPlayStart`、`togglePlay()`、`stopAll` 总发停止、`pagehide` 停播。
