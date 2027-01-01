# ![tsov · The Shape of Voice — A whole song can start with a hum.](docs/assets/carnival/banner.png)

**English** · [简体中文](README.zh-CN.md)

**tsov is an open-source DAW built for making music with AI agents.**

Describe what you want to hear. Your agent writes notes directly into your project. Play it back, move a few notes yourself, then ask the agent to pick up where you left off.

**[Download for Windows](https://github.com/luolianst/tsov/releases/download/v0.3.1/tsov-v0.3.1-win64.zip)** · [Watch the trailer](https://youtu.be/i8LqJ1KfKlY) · [Quick start](#quick-start) · [China mirror · older preview](https://pan.quark.cn/s/5492bdc95fb8?pwd=WYgU)

[`v0.3.1`](https://github.com/luolianst/tsov/releases/tag/v0.3.1) · `Windows x64` · `430 MiB` · [`AGPL-3.0`](LICENSE)

**[Source v0.3.6](https://github.com/luolianst/tsov/tree/v0.3.6)** adds fast freezing for PianoPhysics tracks and downloadable WAV previews. After an edit, the renderer can reuse unchanged segments. Final audio exports render fast-frozen instruments continuously to preserve sustained notes and effect tails. The Windows ZIP remains at v0.3.1 until the next planned portable build at v0.4.

Play the demo, edit notes and export MIDI without an API key. To start collaborating, [set up chat](#arrange-with-an-agent) or [connect your own agent](#bring-your-own-agent).

<!-- workspace-demo -->
![An agent adds a piano response in three phrases. The musician raises and extends the last note.](docs/assets/carnival/duet-en.gif)

*The dialogue and notes were scripted. The recording shows the agent writing notes, the musician editing them and playback in tsov.*

| ![](docs/assets/carnival/voice.svg)<br>Describe the idea | ![](docs/assets/carnival/duet.svg)<br>Shape the phrase together | ![](docs/assets/carnival/roll.svg)<br>Take over |
|:---|:---|:---|
| **“Let the piano answer the melody.”**<br>The agent reads the existing parts and writes a piano response. | **“Leave a little space, then step down.”**<br>Listen to the first phrase and decide where the next one comes in. | **“Bring it back up. I’ll take the last note.”**<br>Drag the note up, hold it a little longer and hear how the ending changes. |

<!-- trailer -->
## One hum, 61 tracks · Creation Carnival

Listen for the first few notes I hum. When the piano, strings and drums fall away, you’ll hear them again.

[![Watch Creation Carnival on YouTube](docs/assets/carnival/trailer-en.png)](https://youtu.be/i8LqJ1KfKlY)

**[Watch Creation Carnival on YouTube](https://youtu.be/i8LqJ1KfKlY)**

Try your own arrangement with the **16-track demo** from the first half of the piece. Piano carries the hummed melody. Every note is editable, and the General MIDI sounds differ from the full production.

[Listen · 66 seconds](docs/assets/carnival/Creation-Carnival.mp3) · [Download the tsov project](docs/assets/carnival/Creation-Carnival.zip) · [Download MIDI](docs/assets/carnival/Creation-Carnival.mid)

## Quick start

### Try the demo

1. Extract the entire portable ZIP into a new folder and double-click `启动tsov.bat` to open the workspace in your browser. The bundle includes General MIDI sounds.

2. Open `示例工程-Creation-Carnival.zip` in the portable folder or download the project above. Extract the `Creation-Carnival` folder into `output/` so the file is at `output/Creation-Carnival/score.json`. Refresh the project list and open the demo.

3. Solo **Theme A - Piano**, then turn solo off to hear the second piano and strings join in. Try extending the last note of the first track by a beat, listen, then undo.

### Arrange with an agent

Open **Settings → Chat / LLM**. Enter the key, endpoint and model name for an OpenAI-compatible service that supports tool calling. Select **Test connection**, then **Save**.

Open **Chat** on the right of the demo project and try this prompt.

> Leave the first track, Theme A - Piano, untouched. Add a new piano track and write a short answer to the melody within the first four bars.

Play those bars back. If the parts feel crowded, ask “Bring the new piano in two beats later.” Then drag the last note of the response up in the piano roll and listen again. You can undo the edit at any time.

## Bring your own agent

**Keep your own style.**

Already use an agent that supports MCP? Connect it to your tsov project. Drag the last note of the piano reply up, then ask your agent to “Keep the last note I changed and write three more.”

![An MCP client writes seven notes. The musician moves the last one from C♯5 to E5. The client reads back E5 and adds three notes.](docs/assets/carnival/mcp-en.gif)

*The left side shows tsov in action. The right side labels each step. A scripted MCP client reads and writes prearranged notes. The wait while reopening the project is cut for time.*

Take turns editing. Once your changes are saved, ask the agent to read the project again. Reopen the project after the agent finishes writing to see the result.

<details>
<summary>Configure MCP and enable editing</summary>

Configure this command as a local stdio server in your MCP client, with the repository root as the working directory (for the portable bundle, the extracted bundle root). It starts read-only. To enable editing and export, append `--allow-write` and restart the server. For a fresh portable bundle, run `启动tsov.bat` once (or `python-base\python.exe bootstrap.py check`) to initialize its embedded paths first.

```powershell
.\tsov\.venv\Scripts\python.exe -m tsov.cli mcp
```

Start with “List my projects and tell me which instruments are in Creation-Carnival.” Once writes are enabled, try the piano prompt above with your own agent.

Project files stay on your machine. The editor and agents share the same editing commands. When using a remote model, review the project context you share with it.

</details>

## Start with your own melody

Import MIDI into a new project or draw a melody in the piano roll. Pick an instrument and ask your agent to try an accompaniment. The portable bundle includes FluidSynth and the FluidR3_GM SoundFont.

<details>
<summary>Start with a recording of a hum</summary>

You can ask an audio-capable model such as Gemini to transcribe the melody, then import the resulting MIDI file into tsov. To keep your recording on your computer, use the source build and [configure RMVPE or GAME](docs/setup-engines.md).

</details>

## Arrangement, mixing and export

| Task | What you can do in tsov |
|---|---|
| Arrange | Import MIDI, layer parts across tracks and edit pitch, duration and velocity in the piano roll. |
| Choose sounds | Start with the bundled FluidR3_GM SoundFont or load your own VST3 instruments. |
| Mix | Route tracks to a shared bus, draw automation curves and adjust VST3 effects during playback. |
| Collaborate | Sketch a part in chat or let an external agent read the project and write notes via MCP. |
| Export | Save MIDI for further editing or render a mix or individual stems as audio. |

![Light workspace](docs/assets/carnival/light.png)

<details>
<summary>See the same project in the dark theme</summary>

![Creation Carnival piano demo in the dark workspace](docs/assets/carnival/dark.png)

</details>

<details>
<summary>Build from source (Windows x64)</summary>

Build in a short ASCII-only path. JUCE resource generation can fail in paths containing Chinese characters. If you downloaded the source ZIP, open PowerShell in the extracted folder and skip the first two commands.

On Windows x64, install Git, uv, Python 3.12, CMake 3.22 or newer, and Visual Studio 2022 with the Desktop development with C++ workload. Put ffmpeg and ffprobe on PATH. The first CMake configuration downloads JUCE.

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

Open http://127.0.0.1:8790 and import MIDI into a new project. Move a note in the piano roll, listen, undo the edit, and export MIDI.

[Sound sources and engine setup](docs/setup-engines.md)

</details>

**Windows release · v0.3.1** · Web chat and MCP can control the live workbench. [Verify the ZIP with SHA-256](https://github.com/luolianst/tsov/releases/download/v0.3.1/SHA256SUMS.txt). Voice-only arranging is still in development for v0.4.

The workbench checks consecutive chat edits against the most recently adopted score. To review changes with a connected workbench, use `workbench_control(action="audition")`. By default it returns short WAV clips around the latest edit. Use `tracks=[0]` to isolate a part or `ranges=[[2,3],[18,19]]` for separate passages in seconds. Request `full=true` only for a whole-song review. These previews leave the export range unchanged.

For handover, read `project_context` and pass its version to `update_project_context` before appending decisions. Refreshing the summary only updates the song. Saving a preference for other songs requires explicit closeout and individual confirmation.

In the web workbench, save and rescan plugin folders from Sources. Use the track controls to freeze selected tracks together. One undo reverses the successful changes in that batch. If a recording is active when you switch projects, the workbench stops it and saves the take to the original project first. The project list updates as soon as the new track is saved.

## Community and feedback

Share what you made or follow development on [X (@liansamavvv)](https://x.com/liansamavvv). You can also reach me at [luolian706@gmail.com](mailto:luolian706@gmail.com).

For bugs and feature requests, visit [GitHub Issues](https://github.com/luolianst/tsov/issues). For a bug, include your tsov version, the steps to reproduce it and what happened. Remove keys and private paths from screenshots and logs.

[Architecture](docs/architecture.md) · [Design decisions](docs/decisions)

[Contributing](CONTRIBUTING.md) · [AGPL-3.0](LICENSE)

<sub>Built on the shoulders of: [FluidSynth](https://www.fluidsynth.org/) · [pedalboard](https://github.com/spotify/pedalboard) · [librosa](https://librosa.org/) · [pretty_midi](https://github.com/craffel/pretty-midi) · [FastAPI](https://fastapi.tiangolo.com/) · [MCP](https://modelcontextprotocol.io) · [RMVPE](https://github.com/Dream-High/RMVPE) · [GAME](https://github.com/openvpi/GAME) · [demucs](https://github.com/facebookresearch/demucs) · [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator) · [ADTOF](https://github.com/xavriley/ADTOF-pytorch) · [YourMT3](https://github.com/mimbres/YourMT3)</sub>

> **With enough heart, even stone gives way.**
>
> Thank you to everyone who supported me along the way, and to the AI assistants who helped me build tsov.

<!-- [x] v0.3.5 source verified with 1,415 Python tests, two native tests and 38 browser modules. -->
<!-- [x] v0.3.6 source. Fast freeze, preview WAVs and continuous final exports tested on two isolated projects. 1,458 Python tests passed. -->
<!-- [x] Local development. Shift-drag MIDI edges to stretch notes. Fast renders explain cache misses. Export wakes deferred instruments in batches. 1,463 tests passed on local main. -->
<!-- [x] Heavy-project playback. Warmup waits for host acknowledgements. Overload alerts target the correct track and offer PianoPhysics fast freeze. 1,470 tests passed. A 60-minute device run completed with 276 xruns. -->
