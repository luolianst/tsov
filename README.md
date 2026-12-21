# tsov · The Shape of Voice

**English** · [简体中文](README.zh-CN.md)

**A whole song can start with a hum.**

tsov is an open-source, local-first music workstation. Hum a melody or import a MIDI file, then arrange and mix with an AI agent. Take over at any point to move a note, swap an instrument, or undo an edit.

**v0.3 preview · Windows x64 · 408 MiB**

[Download the Windows portable ZIP](https://github.com/luolianst/tsov/releases/download/v0.3.0-preview/tsov-v0.3.0rc1-win64-fixed.zip) · [Release notes and checksum](https://github.com/luolianst/tsov/releases/tag/v0.3.0-preview) · [Quark mirror (China)](https://pan.quark.cn/s/5492bdc95fb8?pwd=WYgU)

Extract the entire ZIP into a new folder and double-click `启动tsov.bat` to open the workspace in your browser. You can play the demo, edit notes and export MIDI without an API key. The bundle includes General MIDI sounds. Humming transcription models require separate setup.

[Start with MIDI](#start-with-midi) · [Connect an agent](#connect-an-agent) · [Build from source](#build-from-source)

[Listen · 66 seconds](docs/assets/carnival/Creation-Carnival.mp3) · [Download the tsov project](docs/assets/carnival/Creation-Carnival.zip) · [Download MIDI](docs/assets/carnival/Creation-Carnival.mid)

<!-- workspace-demo -->
![Creation Carnival piano demo in the dark workspace](docs/assets/carnival/dark.png)

<details>
<summary>View LIGHT · LIME</summary>

![Light workspace](docs/assets/carnival/light.png)

</details>

<!-- trailer -->
## One hum, 61 tracks · Creation Carnival

This excerpt from the first half of the piece puts the hummed melody on piano. All 16 MIDI tracks are editable. The demo uses General MIDI sounds, so it will sound different from the full production.

Open `示例工程-Creation-Carnival.zip` in the portable folder or download the project above. Extract the `Creation-Carnival` folder into `output/` so the file is at `output/Creation-Carnival/score.json`. Refresh the project list and open the demo.

Solo **Theme A - Piano**, then turn solo off to hear the second piano and strings join in. Try extending the last note of the first track by a beat, listen, then undo.

## Working with an agent

| You | tsov |
|---|---|
| Import a recording | Set up a transcription model, then review the result before adding it as editable MIDI. |
| Ask for a different arrangement | Inspect the agent’s changes and undo edits in the same project. |
| Fine-tune the mix | Edit automation, adjust VST3 effects and export MIDI, a mix or individual stems. |

## Start with MIDI

Import a MIDI file into a new project and assign a sound source to each track. The portable bundle includes FluidSynth and the FluidR3_GM SoundFont. If you build from source, follow the [engine setup guide](docs/setup-engines.md).

### On humming transcription

You can use an audio-capable model such as Gemini to transcribe a melody, then import the MIDI file. To keep your recording on your computer, use the source build and [configure RMVPE or GAME](docs/setup-engines.md).

### Build from source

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

### Connect an agent

Configure this command as a local stdio server in your MCP client, with the repository root as the working directory (for the portable bundle, the extracted bundle root). It starts read-only. To enable editing and export, append `--allow-write` and restart the server. For a fresh portable bundle, run `启动tsov.bat` once (or `python-base\python.exe bootstrap.py check`) to initialize its embedded paths first.

```powershell
.\tsov\.venv\Scripts\python.exe -m tsov.cli mcp
```

Try “List my projects and tell me which instruments play this melody.” With writes enabled, try “Keep the melody and add a bass track for just the first four bars.” For built-in chat, configure a model in Settings. If you use a remote model, review the project context you share with it.

Project files stay on your machine. The editor and agents share the same editing commands. [Architecture](docs/architecture.md) · [Design decisions](docs/decisions)

[Contributing](CONTRIBUTING.md) · [AGPL-3.0](LICENSE)

<sub>Built on the shoulders of: [FluidSynth](https://www.fluidsynth.org/) · [pedalboard](https://github.com/spotify/pedalboard) · [librosa](https://librosa.org/) · [pretty_midi](https://github.com/craffel/pretty-midi) · [FastAPI](https://fastapi.tiangolo.com/) · [MCP](https://modelcontextprotocol.io) · [RMVPE](https://github.com/Dream-High/RMVPE) · [GAME](https://github.com/openvpi/GAME) · [demucs](https://github.com/facebookresearch/demucs) · [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator) · [ADTOF](https://github.com/xavriley/ADTOF-pytorch) · [YourMT3](https://github.com/mimbres/YourMT3)</sub>

> **With enough heart, even stone gives way.**
>
> Thank you to everyone who supported me along the way, and to the AI assistants who helped me build tsov.
