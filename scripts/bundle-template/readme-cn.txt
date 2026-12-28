tsov 一键开箱包 v{VERSION}（最小可播包）—— 使用说明
============================================

【手动更新】
  请先保存并关闭工作台及 MCP 服务。双击「更新tsov.bat」查询兼容的 Windows 增量更新。
  没有兼容更新时保留现有版本。源码标签与便携版更新分开发行。
  更新遇到本地文件被修改会停止。自检失败会尝试回滚，请保留异常提示中列出的备份。

【这是什么】
  tsov（the shape of voice）——「哼一段旋律 → 拿到一首能继续编辑的歌」的开源音乐工作台。
  这个包是 Windows 最小可播验证包：Python 运行环境、原生音频宿主、GM 音色（FluidSynth +
  FluidR3_GM 音色库）、ffmpeg 全部打包在内，你的电脑不需要安装任何东西。
  本包不包含哼唱转录（RMVPE / GAME）、成品歌拆解模型与 VST3 插件（体积与模型分发许可原因）；
  实测中，带原生音频输入能力的多模态大模型（如 Gemini 等）对哼唱旋律的听写准确率通常高于传统
  本地转录模型，推荐直接把哼唱音频交给这类模型听写后导入 MIDI；如需离线本地转录，可使用源码
  预览版并按 docs/setup-engines.md 配置 RMVPE / GAME。

【怎么启动】
  1. 把整个文件夹解压到任意位置（建议选个短一点、全英文的路径，比如 D:\tsov）。
  2. 双击「启动tsov.bat」。
  3. 等 10～30 秒，浏览器会自动打开工作台。
  4. 关闭那个黑色窗口 = 退出 tsov。
  移动或改名了文件夹：照常双击启动即可，启动器每次会自愈内部路径。

【启动诊断】
  启动器会在包根目录追加「启动日志.txt」，记录时间、版本、操作、耗时、超时和结果；凭据字段会脱敏。
  自愈清单：python-base 提供可搬家的 Python；bootstrap 每次启动修复 venv 路径和 uv trampoline；
  ffmpeg 与 ffprobe 成对随包；打包时检查启动器 CRLF 与 zip 内字节；没有 git 时版本功能停用，其余功能可用。
  遇到端口监听失败，日志会写明端口。若提示 Windows 10013，可在 PowerShell 运行：
    Get-NetTCPConnection -State Bound -LocalPort 8790 | Select-Object LocalAddress,LocalPort,OwningProcess
  用返回的 OwningProcess 查进程并退出占用程序，或运行「启动tsov.bat --port 8791」更换端口。
  使用 sfizz VST3 时，SFZ 文件和采样所在路径需使用 ASCII 字符；含中文路径时请将 SFZ 与采样移到纯英文目录后重挂。
  可运行 启动tsov.bat check "D:\Samples\Piano.sfz" 检查指定文件及其直接采样引用。此项不加载插件。
  「启动日志.txt」会持续追加；确认自检后再打包时，打包器会清掉自检产生的日志和源码缓存。

【试试公开示例】
  本包根目录自带「示例工程-Creation-Carnival.zip」（16 轨钢琴示例工程）。
  把它解压到本包 output\ 下（得到 output\Creation-Carnival\score.json），刷新工程列表后打开。
  先独听第一轨 Theme A - Piano，再解除独听；试着改一个音再撤销；导出 MIDI / WAV 试听。

【第一次使用：填一个 AI Key（对话/分析功能需要）】
  启动后点右上角 ⚙ →「对话 / LLM」：
    · Key：粘贴你的 API Key（形如 sk-...，默认接 DeepSeek，官网 platform.deepseek.com 可申请）
    · 地址 / 模型：默认就是 DeepSeek 官方，不用改（也支持任意 OpenAI 兼容接口）
    · 点「测试连接」验证 → 点「保存」即可用（Key 只存在你自己电脑的这个文件夹里，不上传）
  不填也能玩：导入 MIDI、写谱、编配、混音、播放、导出全部可用。

【接入外部 Agent（MCP，可选）】
  在支持 MCP 的客户端里添加本地 stdio 服务（工作目录设为解压后的包根目录）：
    命令：<包根目录>\tsov\.venv\Scripts\python.exe
    参数：-m tsov.cli mcp          （需要编辑/导出时在末尾加 --allow-write）
  默认只读；首次使用本包前请先双击一次「启动tsov.bat」或运行
  `python-base\python.exe bootstrap.py check`，让包内路径初始化完成。

【快速上手】
  ☰ 文件 → 新建工程 → 导入 MIDI（或解压示例工程到 output\ 后刷新）
  → 编辑音符 / 改音 / 撤销 → 播放试听 → 导出 MIDI / WAV。
  需要哼唱转录、成品歌拆解或 VST3 插件时，请改用源码预览版并配置对应引擎。

【常见问题】
  · 双击没反应 / 窗口一闪而过：多半是没完整解压——请先右键压缩包「全部解压」，再双击。
  · 出现蓝色 SmartScreen 提示：点「更多信息」→「仍要运行」（本包未做数字签名，属正常）。
  · 杀毒软件拦截：个别杀软对「自带 Python 的压缩包」敏感，加入信任即可。
  · 提示端口被占用：会自动换端口；若浏览器没跟上，以黑窗口里打印的「服务地址」为准。
  · 播放没声音：检查系统默认输出设备；本包会用 Windows 默认输出设备（共享模式）。
  · 想换电脑/拷给别人：整个文件夹拷走即可（首次启动会自检+自愈）。
  · 恢复出厂：删掉整个文件夹重解压一次（你的作品在 output\ 子文件夹里，可先拷出）。

【目录速览】
  启动tsov.bat        双击这个
  bootstrap.py        启动引导/搬家修复/自检（可运行 `python-base\python.exe bootstrap.py check` 排查）
  python-base\        自带的 Python 运行时
  tsov\               程序本体（源码 + tsov\.venv 最小运行环境）
  vendor\             音源：FluidSynth 音源 + FluidR3_GM 音色库
  ffmpeg\             音频处理（ffmpeg.exe + ffprobe.exe）
  示例工程-Creation-Carnival.zip  公开示例工程（解压到 output\ 后刷新工程列表）
  docs\               文档（功能表 / 术语表 / 示例素材等）
  licenses\           第三方组件许可与声明（含 THIRD_PARTY_NOTICES.md）

【许可与声明】
  tsov 本体：AGPL-3.0（LICENSE）。
  第三方组件：FluidSynth / sndfile（LGPL-2.1+）、SDL3（zlib）、FluidR3_GM 音色库（MIT，
  Copyright (c) 2000-2002, 2008 Frank Wen）、FFmpeg / FFprobe（GPLv3，Gyan.dev full_build）、
  Python（PSF License）及 Python 依赖包（各自许可）。详见 THIRD_PARTY_NOTICES.md 与 licenses\。
  本项目不提供任何 AI API Key，Key 由使用者自备。

  项目主页：https://github.com/luolianst/tsov
