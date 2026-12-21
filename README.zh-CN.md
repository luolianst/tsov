# tsov · The Shape of Voice

[English](README.md) · **简体中文**

**你随口哼的那一句，也能长成一首歌。**

tsov 是一款本地优先的开源 AI 编曲工作台。哼一段，或导入一份 MIDI，和 Agent 一起配器、调音、混音。你可以随时接手，改一个音、换一件乐器，或撤销刚才的编配。

**v0.3 预览 · Windows x64 · 源码体验**

[从 MIDI 开始](#从-midi-开始) · [接入外部 Agent](#接入外部-agent) · [音源和转录配置](docs/setup-engines.md)

[试听约 66 秒](docs/assets/carnival/Creation-Carnival.mp3) · [下载 tsov 工程](docs/assets/carnival/Creation-Carnival.zip) · [下载通用 MIDI](docs/assets/carnival/Creation-Carnival.mid)

<!-- workspace-demo -->
![黑蓝工作台中的《造物狂欢曲》钢琴示例](docs/assets/carnival/dark-zh.png)

<details>
<summary>展开暖纸绿主题 LIGHT · LIME</summary>

![暖纸绿工作台](docs/assets/carnival/light-zh.png)

</details>

<!-- trailer -->
## 《造物狂欢曲》从一句哼唱到 61 轨

示例截取了原曲前半段，用钢琴演奏最初的哼唱旋律，保留 16 轨可编辑 MIDI。使用通用音色，听感与完整制作版有所不同。

把压缩包里的 `Creation-Carnival` 文件夹解压到仓库的 `output/` 下，刷新工程列表后打开。先独听第一轨 **Theme A - Piano**，再解除独听，听听第二架钢琴和弦乐如何接进来。试着把第一轨最后一个音延长一拍，听完再撤销。

## 和 Agent 一起编曲

| 你想做什么 | 在工作台里怎么做 |
|---|---|
| 留住随口哼的旋律 | 导入录音，检查转录结果，采纳为可编辑的 MIDI。 |
| 试一种新的配器 | 在对话里描述想法，查看 Agent 改动的声部，随时撤销。 |
| 自己收尾 | 画自动化曲线，调整 VST3 效果，导出 MIDI、混音或分轨。 |

## 从 MIDI 开始

第一次体验可以用自己的 MIDI。手动编辑不需要麦克风、转录模型或大模型密钥。要听到 MIDI，请再为轨道选择可用的音源。使用 SF2 时需要[配置 FluidSynth 和音色库](docs/setup-engines.md)。

### 关于哼唱转录

实测中，具备原生音频输入能力的多模态大模型（如 Gemini 等）对哼唱旋律的听写准确率通常高于传统本地转录模型（RMVPE / GAME）。因此，Windows 便携包默认只保留基础音源（FluidSynth + FluidR3_GM），不内置本地转录模型；如需离线本地转录，仍可按照[引擎指南](docs/setup-engines.md)自行配置 RMVPE / GAME。

### 从源码启动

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

打开 http://127.0.0.1:8790 ，新建工程并导入 MIDI。在钢琴卷帘移动一个音符，试听并撤销，再导出 MIDI。想用自己的哼唱？推荐交给带原生音频能力的多模态大模型听写后导入 MIDI；如需本机离线转录，先按[引擎指南](docs/setup-engines.md)配置 RMVPE，再导入录音，运行哼唱快车道，检查并采纳转录结果。

### 接入外部 Agent

在 MCP 客户端里把以下命令配置为本地 stdio 服务，工作目录设为仓库根目录（便携包则为解压后的包根目录）。默认只读。需要编辑或导出时，在启动参数末尾加入 `--allow-write` 并重启服务。便携包首次使用请先双击一次「启动tsov.bat」（或运行 `python-base\python.exe bootstrap.py check`）完成路径初始化。

```powershell
.\tsov\.venv\Scripts\python.exe -m tsov.cli mcp
```

可以先问「列出工程，看看这段旋律用了哪些乐器」。开启写入后试试「保留主旋律，只给前四小节加一轨低音」。内置对话另需在设置中配置模型。使用远程模型时，请留意发送给它的工程上下文。

工程保存在本机。编辑器与 Agent 使用同一套编辑命令。[架构概览](docs/architecture.md) · [设计决策](docs/decisions)

[贡献指南](CONTRIBUTING.md) · [AGPL-3.0](LICENSE)

<sub>站在这些肩膀之上：[FluidSynth](https://www.fluidsynth.org/) · [pedalboard](https://github.com/spotify/pedalboard) · [librosa](https://librosa.org/) · [pretty_midi](https://github.com/craffel/pretty-midi) · [FastAPI](https://fastapi.tiangolo.com/) · [MCP](https://modelcontextprotocol.io) · [RMVPE](https://github.com/Dream-High/RMVPE) · [GAME](https://github.com/openvpi/GAME) · [demucs](https://github.com/facebookresearch/demucs) · [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator) · [ADTOF](https://github.com/xavriley/ADTOF-pytorch) · [YourMT3](https://github.com/mimbres/YourMT3)</sub>

> **精诚所至，金石为开。**
>
> 感谢一路上支持过我的每一个人，也感谢和我一起把 tsov 做出来的 AI 们。
