"""请求模型（F5：自 tsov/web.py 拆出；字段与默认值逐字保留）。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class SettingsIn(BaseModel):
    """留存设置补丁（M-V7 D2）：不动字段可省略；`timed_favorite` 为 {"enabled", "interval_min"}。"""

    auto_favorite_iters: int | None = None
    timed_favorite: dict | None = None


class WindowJumpIn(BaseModel):
    """快照点跳转（M-V7 D3）：恢复到窗口内第 cursor 个位置。"""

    cursor: int


class ProjectCreate(BaseModel):
    name: str
    score: dict | None = None


class ImportIn(BaseModel):
    source: str              # output/ 内相对路径（.json 文件，或含 score.json 的目录）
    name: str | None = None  # 工程名（缺省 = 从文件名推导）


class BatchIn(BaseModel):
    expected_version: str | None = None
    label: str = ""
    commands: list[dict]
    commit_message: str | None = None


class RollbackIn(BaseModel):
    rev: str = "HEAD~1"


class PlayIn(BaseModel):
    """宿主播放参数（M-V8 E1）：播放轴定位 + 循环区间。"""

    start: float | None = None          # 起始秒（播放轴定位）
    loop: list[float] | None = None     # [a, b] 秒——区间循环（阻塞直到 /play/stop）
    metronome: bool | None = None


class MetronomeIn(BaseModel):
    enabled: bool


class SeekIn(BaseModel):
    """S2.3：live sidecar 播放轴定位（秒）。"""

    position: float = 0.0


class LiveBlockSizeIn(BaseModel):
    """Live sidecar audio block size (samples)."""

    block_size: int


class LiveDeviceModeIn(BaseModel):
    """Live sidecar audio output mode ('shared' or 'exclusive')."""

    mode: str


class LiveBounceIn(BaseModel):
    """Offline bounce through a live host that already has plugins mounted."""

    out_wav: str = ""
    stems_dir: str | None = None
    start: float = 0.0
    duration: float | None = None
    bit_depth: int = 16
    tracks: list[int] | None = None


class LiveOpenEditorIn(BaseModel):
    """Open a live instrument/effect editor and optionally watch until close."""

    track: int = 0
    fx: int | None = None
    wait_close: bool = True
    sync_wait: bool = False
    timeout: float = 150.0


class ReloadStateIn(BaseModel):
    """S2.7 G1：插件编辑器关窗 state → sidecar 重载。"""

    plugin: str
    state_path: str


class SyncEditorStateIn(BaseModel):
    """W2：live/worker 编辑器 state 回写（live 快路径不重启 sidecar）。"""

    target: str = "instrument"       # instrument/track | effect/track_effect | master/master_effect
    track: int = 0
    index: int = 0
    fx_index: int | None = None
    state_path: str


class SourceScanIn(BaseModel):
    """S4.1：扫描音源库；roots 缺省 = sources.json / 内置默认。"""

    roots: list[str] | None = None
    force: bool = False


class SourceRelinkIn(BaseModel):
    """S4.1：把缺失音源绑到新路径（身份校验在库层）。"""

    source_id: str
    path: str


class SourceFavoriteIn(BaseModel):
    on: bool = True


class ExportIn(BaseModel):
    """导出矩阵选项（修正轮2：UI 导出弹窗 → host export_matrix）。

    E6 段2：bit_depth 16/24/32f（默认 16）；range=[起, 止] 秒 → 音频产物选段导出（MIDI 维持全曲）。
    """
    mix: bool = True
    stems: bool = True
    buses: bool = False
    midi: bool = True
    midi_stems: bool = False
    bit_depth: int | str = 16
    range: list[float] | None = None
    # P62a（10-14）：导出前静音体检命中时强制导出（跳过 409 拦截）
    allow_silent: bool = False


class ChatIn(BaseModel):
    project: str
    message: str
    playhead: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    base_rev: str = "HEAD"   # 议题 ④：当前编辑目标版本（注入 agent prompt，A 路不允许旧版分叉）
    # M-V3（交互闭环）：人工标注确定性先行（最高优先级、不走 LLM）+ 选区上下文（「这里/这段」指代）
    annotations: list[dict] | None = None
    selection: dict | None = None
    workbench: dict | None = None
    # 批B B1-4：用户手动操作摘要（自上次对话以来；回流进 agent 上下文）
    user_actions: list[str] | None = None
    # v0.2 批D（P6）：对象引用（拖入对话栏的寻址载荷；发送时后端现场解析，additive）
    refs: list[dict] | None = None


class ChatResetIn(BaseModel):
    project: str


class FavRenameIn(BaseModel):
    """收藏改名（v0.2 批D P15）：tag = 旧收藏标签；name = 新尾标（清洗同 favorite()）。"""

    tag: str
    name: str


class FavNameIn(BaseModel):
    """收藏命名（v0.2 批D P15）：可空 = 原行为。"""

    name: str | None = None


class TitleIn(BaseModel):
    title: str


class SessionLoadIn(BaseModel):
    project: str
    name: str


class SessionRenameIn(BaseModel):
    """批I：会话改名（name = 会话文件名或 id；title 新标题）。"""

    name: str
    title: str


class SessionDeleteIn(BaseModel):
    """批I：会话软删（name = 会话文件名或 id）。"""

    name: str


class LlmSettingsIn(BaseModel):
    """LLM 接入设置补丁（E2）：api_key 非空 = 设置；clear_key = 清除设置档里的 key；
    endpoint/model 传空串 = 清除该项覆盖（回默认），不传 = 不改。"""

    api_key: str | None = None
    endpoint: str | None = None
    model: str | None = None
    clear_key: bool = False


class LlmTestIn(BaseModel):
    """LLM 连通性自检入参（E2）：缺省项走解析链当前值（不落盘、不改配置）。"""

    api_key: str | None = None
    endpoint: str | None = None
    model: str | None = None


class TrackTemplateSaveIn(BaseModel):
    """S4.2：保存当前工程轨布局为全局模板（不存音符）。"""

    name: str
    title: str = ""
    overwrite: bool = False


class TrackTemplateApplyIn(BaseModel):
    """S4.2：应用全局轨模板（追加到工程末尾）。"""

    name: str


class FastRenderIn(BaseModel):
    action: Literal["freeze", "preview"]
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{8,64}$")
    expected_version: str
    track: int | None = Field(default=None, ge=0)
    force: bool = False
    workers: int = Field(default=2, ge=1, le=6)
    bit_depth: int | str = 24
    range: tuple[float, float] | None = None


class FreezeIn(BaseModel):
    """P83：冻结指定轨；force=true 允许重冻（stale 修复）。"""

    track: int
    force: bool = False


class UnfreezeIn(BaseModel):
    """P83：解冻指定轨。"""

    track: int
