# ![tsov · The Shape of Voice — 随口哼的旋律，也能长成一首歌](docs/assets/carnival/banner-zh.png)

[English](README.md) · **简体中文**

**tsov 是一款为人与 AI Agent 协作而设计的开源音乐工作站。**

说说你想怎么编，Agent 就能把音符写进工程。听一遍，用鼠标改几个音，再让它接着写。

**[下载 Windows 便携版](https://github.com/luolianst/tsov/releases/download/v0.3.1/tsov-v0.3.1-win64.zip)** · [观看宣传片](https://www.bilibili.com/video/BV1wFUZzuEoK/) · [快速开始](#快速开始) · [国内镜像 · 旧预览版](https://pan.quark.cn/s/5492bdc95fb8?pwd=WYgU)

[`v0.3.1`](https://github.com/luolianst/tsov/releases/tag/v0.3.1)　`Windows x64`　`430 MiB`　[`AGPL-3.0`](LICENSE)

**[v0.3.6 源码](https://github.com/luolianst/tsov/tree/v0.3.6)** 新增 PianoPhysics 快速冻结和 WAV 试听导出。局部改谱后可复用未受影响的片段。正式导出时，快速冻结轨会从头连续渲染，保留延音和效果尾音。Windows 便携包仍为 v0.3.1，计划在 v0.4 更新。

试听示例、编辑音符和导出 MIDI 无需 API 密钥。想一起编曲？[配置内置对话](#和-agent-一起编曲) 或 [接入外部 Agent](#接入外部-agent)。

<!-- workspace-demo -->
![Agent 分三次写入钢琴答句，创作者用鼠标升高并拉长尾音](docs/assets/carnival/duet-zh.gif)

*对话和音符已预先编排。写入、手动改音和回放均在 tsov 中实录。*

| ![](docs/assets/carnival/voice.svg)<br>说出你的想法 | ![](docs/assets/carnival/duet.svg)<br>一起完成编曲 | ![](docs/assets/carnival/roll.svg)<br>随时接手 |
|:---|:---|:---|
| **「让钢琴接住这段旋律。」**<br>Agent 读取原有声部，写下一句钢琴回应。 | **「空两拍，再往下走。」**<br>听过第一句，再决定下一句从哪里进。 | **「再绕回来，最后一个音我来改。」**<br>把尾音拖高一点，再拉长，听听这个结尾。 |

<!-- trailer -->
## 《造物狂欢曲》从一句哼唱到 61 轨

记住开头哼的那几个音。等钢琴、弦乐和鼓声都退去，你会在结尾再听见它们。

[![在 B 站观看《造物狂欢曲》](docs/assets/carnival/trailer-zh.png)](https://www.bilibili.com/video/BV1wFUZzuEoK/)

**[在 B 站观看《造物狂欢曲》](https://www.bilibili.com/video/BV1wFUZzuEoK/)**

想自己改一版？下载前半段的 **16 轨示例**。钢琴代替了哼唱，所有音符都能编辑。示例使用通用 MIDI 音色，听感与成片有所不同。

[试听约 66 秒](docs/assets/carnival/Creation-Carnival.mp3) · [下载 tsov 工程](docs/assets/carnival/Creation-Carnival.zip) · [下载通用 MIDI](docs/assets/carnival/Creation-Carnival.mid)

## 快速开始

### 先听听看

1、将便携包完整解压到新文件夹，双击 `启动tsov.bat`，浏览器会自动打开工作台。便携包自带基础音色。

2、打开便携包里的 `示例工程-Creation-Carnival.zip`（源码用户可用上方的工程下载链接），将里面的 `Creation-Carnival` 文件夹解压到 `output/` 下。确认文件路径为 `output/Creation-Carnival/score.json`，刷新工程列表，打开示例。

3、先独听第一轨 **Theme A - Piano**，再解除独听，听听第二架钢琴和弦乐如何接进来。试着把第一轨最后一个音延长一拍，听完再撤销。

### 和 Agent 一起编曲

打开 **设置 → 对话 / LLM**，选用支持工具调用的模型，填写 OpenAI 兼容接口的地址、Key 和模型名。点击 **测试连接**，成功后再点 **保存**。

回到示例工程，在右侧「对话」里试试这句话。

> 保留第一轨 Theme A - Piano 不动。新建一轨钢琴，在前四小节里给主旋律写一句简短的回应。

播放这四小节。如果答句和主旋律挤在一起，就接着说「让新加的钢琴晚两拍进来」。最后，在钢琴卷帘里把答句的尾音拖高一点，再听一遍。随时可以撤销。

## 接入外部 Agent

**带上你熟悉的 Agent，保留自己的风格。**

如果你已经在用支持 MCP 的 Agent，可以让它直接读写 tsov 工程。试着把钢琴答句的尾音拖高，再告诉它「保留我改的最后一个音，接着往下写三个音」。

![MCP 写入七个音，鼠标将尾音从 C♯5 移到 E5，客户端读回 E5 后续写三个音](docs/assets/carnival/mcp-zh.gif)

*左侧为 tsov 实录，右侧为步骤标注。脚本客户端通过 MCP 读写预先编排的音符，省略了重新打开工程的等待时间。*

建议轮流编辑。手动修改保存后，让 Agent 重新读取工程。它写完后，重新打开工程查看结果。

<details>
<summary>配置 MCP 连接与写入权限</summary>

在 MCP 客户端里把以下命令配置为本地 stdio 服务，工作目录设为仓库根目录（便携包则为解压后的包根目录）。默认只读。需要编辑或导出时，在启动参数末尾加入 `--allow-write` 并重启服务。便携包首次使用请先双击一次「启动tsov.bat」（或运行 `python-base\python.exe bootstrap.py check`）完成路径初始化。

```powershell
.\tsov\.venv\Scripts\python.exe -m tsov.cli mcp
```

先试试「列出工程，看看 Creation-Carnival 用了哪些乐器」。开启写入后，可以把上面的钢琴答句交给自己的 Agent 来写。

工程保存在本机。编辑器与 Agent 使用同一套编辑命令。使用远程模型时，请留意发送给它的工程上下文。

</details>

## 用自己的旋律创作

新建工程，导入 MIDI 或直接在钢琴卷帘里画出旋律。选好音色，就可以请 Agent 试写伴奏。便携包已包含 FluidSynth 和 FluidR3_GM 音色库。

<details>
<summary>从一段哼唱开始</summary>

可以请支持音频输入的多模态模型（如 Gemini）听写旋律，拿到 MIDI 文件后再导入 tsov。想让录音留在本机，可用源码版按[引擎指南](docs/setup-engines.md)配置 RMVPE 或 GAME。

</details>

## 编曲、混音与导出

| 工作环节 | 在 tsov 里可以做什么 |
|---|---|
| 编曲 | 导入 MIDI，在多轨工程中编排声部，用钢琴卷帘调整音高、时值和力度。 |
| 音源 | 用随包的 FluidR3_GM 音色库试听，或载入自己安装的 VST3 乐器。 |
| 混音 | 将多个声部送到同一条总线，绘制自动化曲线，边听边调 VST3 效果。 |
| Agent 协作 | 在内置对话中试写声部，或通过 MCP 让外部 Agent 读取工程、写入音符。 |
| 导出 | 导出 MIDI 继续编曲，或把混音、分轨导出为音频。 |

![暖纸绿工作台](docs/assets/carnival/light-zh.png)

<details>
<summary>查看黑蓝主题下的同一工程</summary>

![黑蓝工作台中的《造物狂欢曲》钢琴示例](docs/assets/carnival/dark-zh.png)

</details>

<details>
<summary>从源码启动（Windows x64）</summary>

请在较短的纯英文路径下构建，中文路径可能导致 JUCE 资源生成失败。下载源码 ZIP 的用户请在解压目录中打开 PowerShell，跳过前两行。

在 Windows x64 上准备 Git、uv、Python 3.12、CMake 3.22 或更高版本、Visual Studio 2022 的 C++ 桌面开发工具，以及可从命令行运行的 ffmpeg 和 ffprobe。首次配置 CMake 需要联网获取 JUCE。

```powershell
git clone https://github.com/luolianst/tsov
cd tsov
uv venv tsov/.venv --python 3.12
uv pip install --python tsov/.venv/Scripts/python.exe -e . "numpy<2" "scipy<1.18"
cmake -S native/tsov-host -B native/tsov-host/build -G "Visual Studio 17 2022" -A x64
cmake --build native/tsov-host/build --config Release
.\native\tsov-host\build\bin\Release\tsov-host.exe --selftest --device null
.\tsov\.venv\Scripts\tsov.exe web --host 127.0.0.1 --port 8790
```

打开 http://127.0.0.1:8790 ，新建工程并导入 MIDI。在钢琴卷帘移动一个音符，试听并撤销，再导出 MIDI。

[音源与引擎配置](docs/setup-engines.md)

</details>

**v0.3.1 Windows 便携版** · 内置对话和 MCP 可控制实时工作台。[下载 SHA-256 校验文件](https://github.com/luolianst/tsov/releases/download/v0.3.1/SHA256SUMS.txt)。纯语音编曲仍在 v0.4 开发中。

同轮连续修改会按最近一次已采用的谱面核对。连接工作台后，用 `workbench_control(action="audition")` 回听最近改动附近的 WAV 片段。用 `tracks=[0]` 独听第一轨，或用 `ranges=[[2,3],[18,19]]` 指定两个时间段（秒）。传入 `full=true` 可听全曲。回听不会改变导出范围。

换会话时，先用 `project_context` 读取工程记录，再将版本传给 `update_project_context` 追加决定。刷新摘要只更新本曲，跨曲偏好需在收尾时逐项确认。

可在音源页保存并重扫插件目录，也可批量冻结选中轨道，一次撤销整批成功项。录音时切换工程会先停录，把录音保存到原工程。新增轨道后，工程列表会自动更新。

## 社区与反馈

想交流编曲或分享作品？欢迎加入 **tsov 交流反馈群**（QQ 群 **958371742**），也可以写信给 [azsama@qq.com](mailto:azsama@qq.com)。

遇到问题或想提建议，欢迎到 [GitHub Issues](https://github.com/luolianst/tsov/issues)。报告故障时，请附上 tsov 版本、复现步骤和实际结果。分享截图或日志前，请遮住密钥和私人路径。

[架构概览](docs/architecture.md) · [设计决策](docs/decisions)

[贡献指南](CONTRIBUTING.md) · [AGPL-3.0](LICENSE)

<sub>站在这些肩膀之上：[FluidSynth](https://www.fluidsynth.org/) · [pedalboard](https://github.com/spotify/pedalboard) · [librosa](https://librosa.org/) · [pretty_midi](https://github.com/craffel/pretty-midi) · [FastAPI](https://fastapi.tiangolo.com/) · [MCP](https://modelcontextprotocol.io) · [RMVPE](https://github.com/Dream-High/RMVPE) · [GAME](https://github.com/openvpi/GAME) · [demucs](https://github.com/facebookresearch/demucs) · [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator) · [ADTOF](https://github.com/xavriley/ADTOF-pytorch) · [YourMT3](https://github.com/mimbres/YourMT3)</sub>

> **精诚所至，金石为开。**
>
> 感谢一路上支持过我的每一个人，也感谢和我一起把 tsov 做出来的 AI 们。
