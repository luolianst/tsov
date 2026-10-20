# P86c 刷新后自动打开「最近修改」的工程 → 空格放出别的工程的音乐（2026-10-20 深夜）

洛怜第二次报：「在 cdp 当前停着的页面，一点空格就是那段测试音频」。

## 现场取证

`http://127.0.0.1:8790/?t=s4` 这一页：

| 项 | 值 |
|---|---|
| 工程下拉 / `__tsovState().project` / 谱标题 | `sea-aria-demo` / `sea-aria-demo` / `Sea Aria — Verse (6/8, Dm)` |
| 页面加载方式 | `navigation.type = reload`，`timeOrigin = 23:51:58` |
| 服务端日志（重启后） | 只有 `POST /api/projects/sea-aria-demo/play` |
| sidecar 进程 | 唯一一个，`--mix-manifest .../sea-aria-demo-51581929.json` |
| manifest 内容 | 5 轨 GM（french_horn/cello/contrabass/organ/timpani），vol/pan 与 `score.json` **逐项一致** |

结论：服务端没有串工程，**页面本身就是 `sea-aria-demo`**——而 `sea-aria-demo` 是 Sea Aria 的**试听草图**（README 原文：「试听草图」），所以听起来就是「那段测试音频」。

## 根因

`loadProjects()` 在页面加载时按 **mtime 倒序取 [0]**（「最近修改的工程」）自动打开：

```js
await openProject(store.projects[0].name);
```

而 agent/草图会话的编辑会把测试工程/草图的 mtime 顶到最前（这次是 23:50 改过的 `sea-aria-demo`，之前几轮是 `night-passage-texture` / `e4s3-demo`）。
洛怜按我给的「刷一下页面」→ 23:51:58 reload → 自动打开 `sea-aria-demo` → 空格就放它。

**换工程不停播（P86b）是另一个真 bug，但不是这条症状的成因。**

## 修法

`loadProjects()` 优先恢复 **上次打开的工程**（`localStorage['tsov.lastProject']`），不在列表里才回退到 mtime [0]；`openProject()` 成功即写回该键。

## 实测（CDP，新标签页，ignoreCache reload）

```
最近修改工程 = sea-aria-demo（/api/projects[0]）
1) 记住 night-passage      → 刷新后打开: night-passage   OK   ← 不再被 mtime 抢走
2) 记住 no-such-project    → 回退:       sea-aria-demo   OK
3) openProject 后 localStorage.tsov.lastProject = sea-aria-demo  OK
```

## 复跑

```bash
tsov/.venv/Scripts/python.exe output/p86c-verify/remember_project_cdp.py
```

## 代码面

`tsov/web/static/js/main.js`：`loadProjects()`（恢复上次工程）、`openProject()`（写回记忆）。
