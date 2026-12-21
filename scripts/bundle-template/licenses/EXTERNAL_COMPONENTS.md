# 第三方外部组件声明（最小可播包）

本文件记录随最小可播包分发的外部二进制/数据组件及其许可与来源；Python 发行包的许可清单见包根 `THIRD_PARTY_NOTICES.md` 与 `licenses/python/`。

## FluidSynth（`vendor/fluidsynth/bin/fluidsynth.exe`, `libfluidsynth-3.dll`）

- 许可：GNU Lesser General Public License v2.1 or later（LGPL-2.1+）；动态链接（DLL）分发。
- 版权：FluidSynth 项目及其贡献者。
- 来源：https://github.com/FluidSynth/fluidsynth
- 许可全文：本目录 `LGPL-2.1.txt`。

## libsndfile（`vendor/fluidsynth/bin/sndfile.dll`）

- 许可：GNU Lesser General Public License v2.1 or later（LGPL-2.1+）。
- 版权：Copyright (C) 1999-2024 Erik de Castro Lopo and contributors.
- 来源：https://github.com/libsndfile/libsndfile
- 许可全文：本目录 `LGPL-2.1.txt`。

## SDL3（`vendor/fluidsynth/bin/SDL3.dll`）

- 许可：zlib License。
- 版权：Copyright (c) 1997-2025 Sam Lantinga <slouken@libsdl.org>
- 来源：https://github.com/libsdl-org/SDL
- zlib License 全文：

```
Copyright (c) 1997-2025 Sam Lantinga <slouken@libsdl.org>

This software is provided 'as-is', without any express or implied
warranty.  In no event will the authors be held liable for any damages
arising from the use of this software.

Permission is granted to anyone to use this software for any purpose,
including commercial applications, and to alter it and redistribute it
freely, subject to the following restrictions:

1. The origin of this software must not be misrepresented; you must not
   claim that you wrote the original software. If you use this software
   in a product, an acknowledgment in the product documentation would be
   appreciated but is not required.
2. Altered source versions must be plainly marked as such, and must not
   be misrepresented as being the original software.
3. This notice may not be removed or altered from any source
   distribution.
```

## FluidR3_GM.sf2（`vendor/soundfonts/FluidR3_GM.sf2`）

- 许可：MIT License；Copyright (c) 2000-2002, 2008 Frank Wen。
- 来源：MuseScore fluid-soundfont（OSUOSL 镜像）。
- 许可全文：本目录 `FluidR3_GM_MIT.txt`。

## FFmpeg / FFprobe（`ffmpeg/ffmpeg.exe`, `ffmpeg/ffprobe.exe`）

- 许可：GNU General Public License v3.0 (GPLv3)，Gyan.dev 8.1.2 full_build。
- 版权：FFmpeg 项目及贡献者。
- 来源/源码：https://www.gyan.dev/ffmpeg/builds/ ；https://github.com/FFmpeg/FFmpeg
- 许可全文与发行说明：`ffmpeg/LICENSE`、`ffmpeg/README.txt`（随包复制）。

## Python 运行时（`python-base/`）

- 许可：PSF License Agreement；版权 Python Software Foundation。
- 来源：https://www.python.org/
- 许可全文：`python-base/LICENSE.txt`。

## 原生宿主 `tsov-host.exe`

- 由 tsov 项目以 AGPL-3.0 发布（见包根 `LICENSE`）；内含 JUCE 框架（JUCE 社区版/相应许可，见 JUCE 官方条款：https://juce.com/legal/juce-8-licence/ ）及项目内自研 DSP/效果代码。
