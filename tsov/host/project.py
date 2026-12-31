"""工程（M-V1，ADR-0015；M-V7 D2 双账本）：Score 真相 + 快照窗口 undo/redo + git 收藏版本 + 工程摘要。

- 工程根 `output/<name>/`：`score.json` 是真相；git 只管**收藏**（Score JSON + MIDI 入库，WAV 不入库）
- 弱留存 = 快照窗口（`host/journal.py`：用户手势 20 步 / agent 对话 5 轮；游标 undo/redo，零 commit）
- 强留存 = `favorite()`：**commit + tag 二连**（有改动才 commit）——ADR-0019 修订 ADR-0015「每轮一 commit」
- summary() = 工程摘要（LLM 上下文节流，docs/04 §四；供 agent 工具与 Web UI 共用）
"""

from __future__ import annotations

import copy
import functools
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from ..core.atomic import write_text_atomic
from ..core.names import midi_to_note_name
from ..core.validate import validate_score
from ..core.key import detect_key  # 2026-09-22 F1：下沉 core（命令层编辑后调性同步）
from ..core.score import Score, ensure_parts, needs_parts_migration
from .command import EditBatch
from .editor_state import editor_session
from .diff import diff_notes
from .journal import ActionJournal

SUMMARY_NOTE_CAP = 80  # 摘要里每轨最多列出的音符数

# ---- M-V8 E2：音频入库（import_audio）----
AUDIO_SAMPLERATE = 44100              # 入库统一采样率（对齐引擎 SR）
AUDIO_MAX_BYTES = 200 * 1024 * 1024   # 单文件上限（200MB）
AUDIO_EXTS = {".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".aiff", ".aif"}
_AUDIO_SLUG_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._-]+")

# ---- M-V8 E5：MIDI 导入（import_midi）----
MIDI_MAX_BYTES = 8 * 1024 * 1024    # 单文件上限（8MB——MIDI 体量够用）
MIDI_EXTS = {".mid", ".midi"}


def _audio_slug(name: str) -> str:
    """文件名清洗（保留中英文/数字/._-；截断 60 字符）。"""
    s = _AUDIO_SLUG_RE.sub("-", str(name or "")).strip("-._ ")
    return s[:60] or "audio"


def _locked(method):
    """Project 写路径互斥（P0 A2）：save / apply / undo / redo / rollback / jump 串行。"""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


class Project:
    """一个音乐工程：Score + 历史 + git。"""

    def __init__(self, score: Score, root: Path, name: str = "untitled"):
        self.score = score
        self.root = Path(root)
        self.name = name
        self._journal: ActionJournal | None = None   # 快照窗口（懒建，M-V7 D2）
        self._live_client = None                     # S2.2：可选 sidecar IPC 客户端
        self._live_bridge = None                     # S2.5：增量活图桥（E1 ops）
        self._live_sync_callback = None              # W2：LiveTransport 参数/旁路热更新回调
        self._lock = threading.RLock()               # P0 A2：写路径互斥
        self._rev = 0                                # 活图同步目标修订号（实质改谱后单调递增）
        self._disk_mtime = 0                         # 磁盘 score.json 的 mtime（供 Web 缓存失效判定）
        ensure_parts(self.score)                       # S3.1：统一默认 Part（幂等）
        self.root.mkdir(parents=True, exist_ok=True)
        self._ensure_git()
        if not (self.root / "score.json").exists():
            self.save()
        if not self.log(1):
            # 基线提交：任何时刻都能 rollback 回初始状态
            self.commit(f"init: {name}")

    # ------------------------------------------------------------------
    # 载入/落盘
    # ------------------------------------------------------------------

    @classmethod
    def create(cls, name: str, score: Score, parent: str | Path = "output") -> "Project":
        """新建工程：output/<name>/（git init + 初始 score.json 落盘）。"""
        return cls(score=score, root=Path(parent) / name, name=name)

    @classmethod
    def open(cls, root: str | Path) -> "Project":
        """打开已有工程目录（读 score.json；旧平铺 tracks 自动迁 Part + .bak）。"""
        root = Path(root)
        path = root / "score.json"
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
        migrated = needs_parts_migration(data)
        if migrated:
            write_text_atomic(root / "score.json.bak", text)
        score = Score.from_dict(data)
        project = cls(score=score, root=root, name=root.name)
        if migrated:
            project.save()
        try:
            project._disk_mtime = path.stat().st_mtime_ns
        except OSError:
            project._disk_mtime = 0
        return project

    def attach_live(
        self,
        client,
        *,
        sync_callback=None,
        selected_tracks=None,
    ) -> "Project":
        """绑定 sidecar IPC 客户端；之后每次 apply_batch/apply_score/undo/redo 同步活图。"""
        self._live_client = client
        self._live_sync_callback = sync_callback
        # LiveTransport loads the initial graph before attaching; seed the bridge
        # baseline so subsequent edits go through E1 patch instead of a full snapshot.
        from .live import LiveBridge
        self._live_bridge = LiveBridge(
            client,
            self.score if int(getattr(client, "revision", 0)) > 0 else None,
            selected_tracks=selected_tracks,
        )
        return self

    def _sync_live(self) -> dict | None:
        """把当前 Score 增量推成 sidecar 活图；失败不阻断落盘（返回错误供调用方观察）。"""
        if self._live_client is None:
            return None
        # LiveTransport 的 callback 现在同时负责结构/图/editor state 的排队与
        # project_rev 对齐。queued 时本调用必须立即返回，不能再走一轮同步 IPC。
        if self._live_sync_callback is not None:
            try:
                result = self._live_sync_callback(self)
                return result if result is not None else {"ok": True, "mode": "live"}
            except Exception as exc:  # noqa: BLE001 sidecar 不在线不能阻断编辑落盘
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        from .live import LiveBridge

        try:
            if self._live_bridge is None or self._live_bridge.client is not self._live_client:
                self._live_bridge = LiveBridge(
                    self._live_client,
                    self.score if int(getattr(self._live_client, "revision", 0)) > 0 else None,
                )
            result = self._live_bridge.sync(self.score)
            return result
        except Exception as exc:  # noqa: BLE001 sidecar 不在线不能阻断编辑落盘
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _write_score_dict(self, data: dict) -> Path:
        """把已序列化好的谱面 dict 落盘（内容未变不写；tmp→os.replace 原子替换）。"""
        path = self.root / "score.json"
        text = json.dumps(data, ensure_ascii=False, indent=2)
        if getattr(self, "_saved_text", None) == text and path.is_file():
            return path
        write_text_atomic(path, text)
        self._saved_text = text
        try:
            self._disk_mtime = path.stat().st_mtime_ns
        except OSError:
            self._disk_mtime = 0
        return path

    @_locked
    def save(self) -> Path:
        """落盘 score.json：P0 A1/A2——内容未变不写（保持 mtime 稳定）；写入 tmp→os.replace 原子替换。"""
        return self._write_score_dict(self.score.to_dict())

    # ------------------------------------------------------------------
    # 音频素材（M-V8 E2）
    # ------------------------------------------------------------------

    def import_audio(self, src, *, name: str | None = None) -> dict:
        """音频入库：转码 44.1kHz stereo FLAC 存工程 ``audio/``（内容哈希去重）。

        - 源：ffmpeg 可读的音频文件（扩展名白名单 + 大小上限 ``AUDIO_MAX_BYTES``）
        - 输出：``audio/<slug>-<sha256[:8]>.flac``——同内容重复入库 → 去重（deduped=True）
        - 返回：{file（工程内相对路径，供 track.audio.file）, path, seconds, samplerate,
          channels, deduped, title, src}
        """
        import hashlib
        import shutil
        import subprocess as sp

        src = Path(src)
        if not src.is_file():
            raise ValueError(f"音频源文件不存在：{src}")
        ext = src.suffix.lower()
        if ext not in AUDIO_EXTS:
            raise ValueError(f"不支持的音频扩展名：{ext!r}（支持 {', '.join(sorted(AUDIO_EXTS))}）")
        size = src.stat().st_size
        if size <= 0:
            raise ValueError(f"音频文件为空：{src}")
        if size > AUDIO_MAX_BYTES:
            raise ValueError(f"音频文件过大：{size / 1e6:.1f}MB（上限 {AUDIO_MAX_BYTES / 1e6:.0f}MB）")
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ValueError("未找到 ffmpeg（PATH）——音频入库需要 ffmpeg 转码")

        out_dir = self.root / "audio"
        out_dir.mkdir(parents=True, exist_ok=True)
        slug = _audio_slug(name or src.stem)
        tmp = out_dir / f".tmp-{slug}.flac"
        cmd = [ffmpeg, "-y", "-v", "error", "-i", str(src),
               "-ar", str(AUDIO_SAMPLERATE), "-ac", "2", "-c:a", "flac", str(tmp)]
        proc = sp.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0 or not tmp.is_file():
            tmp.unlink(missing_ok=True)
            raise ValueError(f"ffmpeg 转码失败（rc={proc.returncode}）：{(proc.stderr or '').strip()[:300]}")

        digest = hashlib.sha256(tmp.read_bytes()).hexdigest()[:8]
        target = out_dir / f"{slug}-{digest}.flac"
        if target.is_file():
            tmp.unlink(missing_ok=True)
            deduped = True
        else:
            tmp.replace(target)
            deduped = False

        import soundfile as sf

        info = sf.info(str(target))
        rel = target.relative_to(self.root).as_posix()
        return {
            "file": rel,
            "path": str(target),
            "seconds": round(float(info.frames) / float(info.samplerate), 4),
            "samplerate": int(info.samplerate),
            "channels": int(info.channels),
            "deduped": deduped,
            "title": name or src.stem,
            "src": str(src),
        }

    def import_midi(self, src, *, name: str | None = None) -> dict:
        """MIDI 导入（E5）：读 .mid/.midi → 追加全轨（跳过空轨）；空工程采纳文件元数据。

        - 源：pretty_midi 可读的 MIDI 文件（扩展名白名单 + 大小上限 MIDI_MAX_BYTES）
        - 追加：每个非空 instrument 一轨（GM 名反查/未收录 piano/is_drum → drums）
        - 空工程（全部轨无音符）：tempo/拍号/调号取文件首值；否则保持工程现值
        - 落定：经 apply_score（整谱替换入口，进快照窗口、可撤销）
        - 返回：{ok, applied, added, skipped, tracks, notes, tempo, time_signature, adopted, src}
        """
        from importlib import import_module

        src = Path(src)
        if not src.is_file():
            raise ValueError(f"MIDI 源文件不存在：{src}")
        ext = src.suffix.lower()
        if ext not in MIDI_EXTS:
            raise ValueError(f"不支持的 MIDI 扩展名：{ext!r}（支持 {', '.join(sorted(MIDI_EXTS))}）")
        size = src.stat().st_size
        if size <= 0:
            raise ValueError(f"MIDI 文件为空：{src}")
        if size > MIDI_MAX_BYTES:
            raise ValueError(f"MIDI 文件过大：{size / 1e6:.1f}MB（上限 {MIDI_MAX_BYTES / 1e6:.0f}MB）")

        # 关键字模块名（tsov/midi/import.py）无法常规 import —— 走 importlib
        midi_to_score = import_module("tsov.midi.import").midi_to_score
        parsed = midi_to_score(src, title=name or src.stem)
        kept = [t for t in parsed.tracks if t.notes]
        if not kept:
            raise ValueError("MIDI 不含任何音符（全部轨为空）")

        new_score = copy.deepcopy(self.score)
        adopted = not any(t.notes for t in new_score.tracks)
        if adopted:
            new_score.tempo = parsed.tempo
            new_score.time_signature = parsed.time_signature
            if parsed.key_candidates:
                new_score.key_candidates = parsed.key_candidates
        for i, t in enumerate(kept, start=len(new_score.tracks) + 1):
            if not t.name.strip() or t.name.strip().lower().startswith("track "):
                t.name = f"track {i}"
            new_score.tracks.append(t)
        note_total = sum(len(t.notes) for t in kept)
        r = self.apply_score(new_score, f"导入 MIDI：{src.name}（+{len(kept)} 轨 / {note_total} 音）")
        if not r.get("ok"):
            raise ValueError("导入无效：" + "；".join(r.get("errors") or ["新谱与现值一致"]))
        return {
            "ok": True, "applied": int(r.get("applied") or 0),
            "added": len(kept), "skipped": len(parsed.tracks) - len(kept),
            "tracks": [t.name for t in kept], "notes": note_total,
            "tempo": new_score.tempo, "time_signature": new_score.time_signature,
            "adopted": adopted, "src": str(src),
        }

    # ------------------------------------------------------------------
    # 编辑事务 + 历史
    # ------------------------------------------------------------------

    def _bump_rev(self) -> int:
        rev = int(getattr(self, "_rev", 0) or 0) + 1
        self._rev = rev
        return rev

    def apply_batch(self, batch: EditBatch, commit_message: str | None = None, *,
                    source: str = "user", record: bool = True, expected_version: str | None = None) -> dict:
        """应用一批编辑命令（事务）→ 结果 dict（diff/错误/窗口 seq）。

        - 全部命令被拒绝时：返回 {ok: False, applied: 0, errors}，工程不变
        - 部分应用：合法命令生效并落盘，errors 列出被拒命令
        - M-V7 D2（ADR-0019）：**不再 commit**；改为记快照窗口条目
          （source=user/agent；record=False 供窗口自身操作静默）
        """
        with self._lock:
            if expected_version is not None and expected_version != f"{self._disk_mtime}:{self._rev}":
                return {"ok": False, "applied": 0, "changed": False,
                        "errors": ["工程已有更新，请重新选择片段"]}
            with editor_session(self.root) as session:
                try:
                    new_score, result = batch.apply(self.score)
                except Exception:
                    for asset in session.created_audio:
                        asset.unlink(missing_ok=True)
                    raise
                if result.applied == 0:
                    for asset in session.created_audio:
                        asset.unlink(missing_ok=True)
            if result.applied == 0:
                return {
                    "ok": False,
                    "applied": 0,
                    "errors": result.errors,
                    "diff": {"added": [], "removed": [], "changed": [], "summary": "无改动", "total": 0},
                    "commit": None,
                    "seq": None,
                    "changed": False,
                }

            pre_dict = self.score.to_dict()
            post_dict = new_score.to_dict()
            # C4（P62b-6）：实质变更门——命令已执行（applied>0）但谱面 dict 无变化（副作用型 op，
            # 如 open_instrument_editor）→ 不落盘 / 不记快照（与 agent 工具路径副作用对齐；web 路由同门槛：
            # changed=False 不广播）。响应额外带 changed 标志。
            if post_dict == pre_dict:
                return {
                    "ok": result.ok,
                    "applied": result.applied,
                    "errors": result.errors,
                    "diff": {"added": [], "removed": [], "changed": [], "summary": "无实质变更", "total": 0},
                    "commit": None,
                    "seq": None,
                    "changed": False,
                }
            old_notes = self.score.tracks[0].notes if self.score.tracks else []
            new_notes = new_score.tracks[0].notes if new_score.tracks else []
            note_diff = diff_notes(old_notes, new_notes)

            self.score = new_score
            # M-V2.4（审计修复）：命令层编辑后重算调性标签——原 bug：/batch transpose 后 key_candidates 陈旧
            self.score.key_candidates = detect_key(self.score.tracks[0].notes if self.score.tracks else [])
            # Reuse the post-command serialization. Key detection is the only
            # model change after the no-op gate, so update just that field.
            post_dict["key_candidates"] = [candidate.to_dict() for candidate in self.score.key_candidates]
            self._write_score_dict(post_dict)

            message = commit_message or batch.label or "编辑"
            seq = None
            if record:
                entry = self.journal.append(
                    source=source, label=message,
                    pre=self.journal.snapshot(pre_dict),
                    post=self.journal.snapshot(post_dict),
                    summary=note_diff.summary(),
                )
                seq = entry["seq"]
            rev = self._bump_rev()

            payload = {
                "ok": result.ok,
                "applied": result.applied,
                "errors": result.errors,
                "diff": note_diff.to_dict(),
                "commit": None,
                "seq": seq,
                "changed": True,
                "project_rev": rev,
            }
        live = self._sync_live()
        if live is not None:
            payload["live"] = live
        return payload

    @property
    def journal(self) -> ActionJournal:
        """快照窗口（懒建；随工程根持久化，服务重启不丢）。"""
        if self._journal is None:
            self._journal = ActionJournal(self.root)
        return self._journal

    @property
    def can_undo(self) -> bool:
        return self.journal.can_undo()

    @property
    def can_redo(self) -> bool:
        return self.journal.can_redo()

    def apply_score(self, new_score: Score, commit_message: str = "整谱替换", *,
                    source: str = "user", record: bool = True,
                    expected_score: dict | None = None, action: dict | None = None) -> dict:
        """整谱落定（agent 高层语义编辑结果的采用入口，与 apply_batch 同协议）。

        - 与 apply_batch 的区别：不经命令动词，直接用新 Score 替换（edit_score/style 等
          高层工具的输出是完整新谱，拆回命令动词既冗余又易错——ADR-0015 决策 4 预留此路径）
        - M-V7 D2（ADR-0019）：**不再 commit**；改记快照窗口条目
        - 无实际改动时：返回 {ok: False, applied: 0, ...}，工程不变、不产生空条目
        """
        with self._lock:
            if expected_score is not None and self.score.to_dict() != expected_score:
                return {"ok": False, "applied": 0, "errors": ["合并期间工程已改变，请重试"],
                        "changed": False, "seq": None, "commit": None}
            old_notes = self.score.tracks[0].notes if self.score.tracks else []
            ensure_parts(new_score)  # S3.1：入站整谱也统一到 Part 形态，避免结构差异被当成编辑
            new_notes = new_score.tracks[0].notes if new_score.tracks else []
            note_diff = diff_notes(old_notes, new_notes)
            # P0 A3：入站校验（apply_score 是 agent/导入/采用的整谱入口，必须过同一闸门）
            errs = validate_score(new_score)
            if errs:
                return {
                    "ok": False,
                    "applied": 0,
                    "errors": errs,
                    "diff": note_diff.to_dict(),
                    "commit": None,
                    "seq": None,
                    "changed": False,
                }
            if note_diff.total == 0 and self.score.to_dict() == new_score.to_dict():
                return {
                    "ok": False,
                    "applied": 0,
                    "errors": ["新旧谱一致，无改动"],
                    "diff": note_diff.to_dict(),
                    "commit": None,
                    "seq": None,
                }

            pre_dict = self.score.to_dict()
            # 深拷贝隔离外部引用（调用方可能继续使用 new_score）
            self.score = copy.deepcopy(new_score)
            self.save()
            seq = None
            if record and action is not None:
                # 工具卡只记录实际落地的宿主前后态，冲突草稿不进入撤销窗口。
                j = self.journal
                seq = j.append(source=source, label=commit_message, pre=j.snapshot(pre_dict),
                               post=j.snapshot(self.score.to_dict()), **action)["seq"]
            elif record:
                seq = self._journal_append_apply(pre_dict, commit_message, source, note_diff.summary())
            rev = self._bump_rev()
            payload = {
                "ok": True,
                "applied": 1,
                "errors": [],
                "diff": note_diff.to_dict(),
                "commit": None,
                "seq": seq,
                "changed": True,
                "project_rev": rev,
            }
        live = self._sync_live()
        if live is not None:
            payload["live"] = live
        return payload

    def _journal_append_apply(self, pre_dict: dict, label: str, source: str, summary: str = "") -> int | None:
        """记窗口条目；**去重**：若窗口末条 post 已是该状态（agent 工具链已记录），只返回其 seq。

        典型场景：agent 会话里 edit_score 工具已记 `S0→S_final`；采用（apply_score）同行
        会再记 `S0→S_final` —— 重复条目会让"撤销一步"落在中间态（实测）。去重后一步到位。
        """
        j = self.journal
        post_hash = j.snapshot(self.score.to_dict())
        if j.cursor == len(j.entries) and j.entries:
            last = j.entries[-1]
            if last.get("post") == post_hash:
                return int(last.get("seq", 0)) or None
        return j.append(source=source, label=label,
                        pre=j.snapshot(pre_dict), post=post_hash,
                        summary=summary).get("seq")

    def undo(self) -> bool:
        """窗口游标后退一步（零 commit）；恢复失败/无路可退返回 False。"""
        with self._lock:
            snap = self.journal.undo()
            if snap is None:
                return False
            try:
                self.score = Score.from_dict(snap)
            except Exception:  # noqa: BLE001 快照损坏 → 游标回位
                self.journal.redo()
                return False
            self.save()
            self._bump_rev()
        self._sync_live()
        return True

    def redo(self) -> bool:
        """窗口游标前进一步（零 commit）；无路可进/前方已失效返回 False。"""
        with self._lock:
            snap = self.journal.redo()
            if snap is None:
                return False
            try:
                self.score = Score.from_dict(snap)
            except Exception:  # noqa: BLE001 快照损坏 → 游标回位
                self.journal.undo()
                return False
            self.save()
            self._bump_rev()
        self._sync_live()
        return True

    # ------------------------------------------------------------------
    # git 版本
    # ------------------------------------------------------------------

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                ["git", *args],
                cwd=str(self.root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError:
            # git 未安装（一键包零安装目标机常态；2026-10-09 打包器审计——与 ffprobe 同族病：
            # 运行时调用的外部件包里没配对）。合成失败结果（rc=127）：20+ 调用点按既有
            # returncode/空输出分支自然降级，版本树/回滚/收藏静默停用；
            # 工程创建/编辑/转录/渲染不受影响。也兜「有 .git 仓库但无 git 二进制」第二形态。
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=127, stdout="",
                stderr="git 未安装（版本/收藏功能自动停用）")

    def _has_git(self) -> bool:
        """本目录是否有**有效**的 git 仓库（`.git/HEAD` 存在为准）。

        2026-09-21 实测坑：删工程目录失败会残留**空 `.git/` 目录**——`(root/'.git').exists()`
        会被穿透：既跳过 init，又让 git 命令向上找到父仓库（log 显示仓库根历史、commit 指错仓库）。
        空目录时 git 自己也会忽略并向上找，所以判定必须比「目录存在」更严。
        """
        return (self.root / ".git" / "HEAD").exists()

    def _ensure_git(self) -> None:
        if not self._has_git():
            self._git("init", "-q")   # 对已存在的空 .git 目录：git init 会补全结构（重初始化）
        gitignore = self.root / ".gitignore"
        lines = [
            "# 音频产物与运行时状态不入库（工程版本只存 Score JSON + MIDI）",
            "*.wav", "*.mp3", "*.flac", "*.m4a",
            ".agent-actions/", ".tsov-state.json", "agent-edited-score.json",
            "chain/",   # M-V8 E3：处理链产物目录（音频/中间 json 不入库）
            ".peaks-cache/",   # P61 热修3（S2）：波形峰值 npz 缓存（不入库）
            ".preview-cache/",   # 批2 B2：上次全曲预览快照缓存（不入库）
        ]
        if not gitignore.exists():
            gitignore.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return
        # E3：存量工程补齐缺失条目（幂等——只追不改）
        try:
            text = gitignore.read_text(encoding="utf-8")
        except OSError:
            return
        existing = set(text.splitlines())
        missing = [ln for ln in lines if ln not in existing]
        if missing:
            with gitignore.open("a", encoding="utf-8") as f:
                f.write(("" if text.endswith("\n") or not text else "\n") + "\n".join(missing) + "\n")

    def commit(self, message: str) -> str | None:
        """git add -A + commit；返回短 hash（失败返回 None）。"""
        if not self._has_git():
            return None
        self._git("add", "-A")
        proc = self._git("commit", "-m", message)
        if proc.returncode == 0:
            short = self._git("rev-parse", "--short", "HEAD")
            return short.stdout.strip() or None
        # 无改动可提交（commit 返回非零）不算失败
        return None

    def log(self, n: int = 20) -> list[str]:
        if not self._has_git():
            return []
        proc = self._git("log", "--oneline", f"-{int(n)}")
        return [ln for ln in proc.stdout.strip().splitlines() if ln]

    def score_at(self, rev: str = "HEAD") -> Score | None:
        """读取任意 git 版本的 Score（git show <rev>:score.json），不改变工作区/HEAD。

        用于 A/B 对比试听（议题 ④）：版本树左槽只读参考，禁止旧版分叉编辑。
        版本不存在/损坏 → 返回 None。
        """
        if not self._has_git():
            return None
        proc = self._git("show", f"{rev}:score.json")
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        try:
            return Score.from_dict(json.loads(proc.stdout))
        except Exception:  # noqa: BLE001 版本内容损坏
            return None

    @_locked
    def rollback(self, rev: str = "HEAD~1") -> bool:
        """回滚到指定版本（只动 score.json；M-V7 D2：记快照窗口条目，零 commit）。"""
        if not self._has_git() or not self.log():
            return False
        pre_dict = self.score.to_dict()
        proc = self._git("checkout", rev, "--", "score.json")
        if proc.returncode != 0:
            return False
        try:
            self.score = Score.from_dict(json.loads((self.root / "score.json").read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001 检出损坏 → 还原
            self._git("checkout", "HEAD", "--", "score.json")
            return False
        self.journal.append(
            source="user", label=f"回滚到 {rev}",
            pre=self.journal.snapshot(pre_dict),
            post=self.journal.snapshot(self.score.to_dict()),
            summary=f"回滚 {rev}",
        )
        self._bump_rev()
        return True

    @_locked
    def jump_window(self, cursor: int) -> bool:
        """快照点跳转（M-V7 D3 回滚下拉「最近窗口」段）：恢复到窗口内任意位置，零 commit。"""
        r = self.journal.jump_to_cursor(int(cursor))
        if not r or not r.get("snapshot"):
            return False
        try:
            self.score = Score.from_dict(r["snapshot"])
        except Exception:  # noqa: BLE001 快照损坏
            return False
        self.save()
        self._bump_rev()
        return True

    def delete_favorite(self, tag: str) -> bool:
        """删除收藏 tag（只删标签，不动提交；M-V7 D3）。"""
        if not self._has_git() or not str(tag).startswith("fav/"):
            return False
        proc = self._git("tag", "-d", str(tag))
        return proc.returncode == 0

    def rename_favorite(self, tag: str, name: str) -> dict:
        """收藏改名（v0.2 批D P15）：保留 fav/<时间戳> 前缀、替换/追加尾标。

        - 清洗同 favorite()（中英文/数字/-/_，≤32）；清洗后为空 → 拒绝（零改动）。
        - 新 tag 冲突预检（已存在 → 拒绝，零改动）。
        - **原子序**：先建新 tag（指向**旧 tag 的 commit**，绝不打 HEAD）→ 成功后才删旧 tag；
          删除失败 → 回滚新 tag，保持原状。
        """
        if not self._has_git():
            return {"ok": False, "error": "工程无 git 仓库"}
        old = str(tag or "").strip()
        if not old.startswith("fav/"):
            return {"ok": False, "error": f"不是收藏标签：{old!r}（须 fav/ 前缀）"}
        if (self._git("tag", "--list", old).stdout or "").strip() != old:
            return {"ok": False, "error": f"收藏不存在：{old!r}"}
        label = "".join(ch for ch in str(name or "") if (ch.isalnum() or ch in "-_"))[:32]
        if not label:
            return {"ok": False, "error": "新名称为空或含非法字符（允许中英文/数字/-/_，≤32）"}
        parts = old[len("fav/"):].split("-", 2)
        if len(parts) < 2 or len(parts[0]) != 8 or len(parts[1]) != 6:
            return {"ok": False, "error": f"收藏标签形态异常，无法解析时间戳：{old!r}"}
        new_tag = f"fav/{parts[0]}-{parts[1]}-{label}"
        if new_tag == old:
            return {"ok": True, "tag": new_tag, "renamed": False, "note": "标签未变化"}
        if (self._git("tag", "--list", new_tag).stdout or "").strip():
            return {"ok": False, "error": f"新名称已被占用：{new_tag!r}（零改动）"}
        commit = (self._git("rev-list", "-n1", old).stdout or "").strip()
        if not commit:
            return {"ok": False, "error": f"无法解析收藏指向的 commit：{old!r}"}
        proc = self._git("tag", new_tag, commit)   # 指向旧 tag 的 commit（≠ HEAD）
        if proc.returncode != 0:
            return {"ok": False, "error": (proc.stderr or "git tag 失败").strip()}
        dproc = self._git("tag", "-d", old)
        if dproc.returncode != 0:                  # 删旧失败 → 回滚新 tag（保持原状）
            self._git("tag", "-d", new_tag)
            return {"ok": False, "error": (dproc.stderr or "git tag -d 失败（已回滚）").strip()}
        return {"ok": True, "tag": new_tag, "old": old, "commit": commit[:10]}

    # ------------------------------------------------------------------
    # 工程摘要（LLM 上下文节流）
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 收藏（修正轮2：强留存 = git tag；Q44 版本留存机制落地后可演进）
    # ------------------------------------------------------------------

    def favorite(self, name: str | None = None, *, auto: bool = False, timed: bool = False) -> dict:
        """收藏当前版本 = **commit（有改动才提交）+ tag 二连**（ADR-0019 强留存）。

        tag 形式：`fav/<时间戳>[-auto | -time | -标签]`。
        """
        if not self._has_git():
            return {"ok": False, "error": "工程无 git 仓库"}
        label = "".join(ch for ch in str(name or "") if (ch.isalnum() or ch in "-_"))[:32]
        if auto:
            suffix, message = "-auto", f"自动收藏：{label or '迭代收藏'}"
        elif timed:
            suffix, message = "-time", f"定时收藏：{label or '定时'}"
        else:
            suffix = ("-" + label) if label else ""
            message = f"收藏：{label or '手动'}"
        base_tag = "fav/" + time.strftime("%Y%m%d-%H%M%S") + suffix
        tag, n = base_tag, 2
        while (self._git("tag", "--list", tag).stdout or "").strip():   # 同秒连收 → 加序号防撞
            tag = f"{base_tag}-{n}"
            n += 1
        committed = self.commit(message) if self.is_dirty() else None   # 有改动才 commit，防空收
        proc = self._git("tag", tag)
        if proc.returncode != 0:
            return {"ok": False, "error": (proc.stderr or "git tag 失败").strip()}
        return {"ok": True, "tag": tag, "committed": committed}

    def is_dirty(self) -> bool:
        """工作区是否有未提交改动（收藏/自动收藏"防空收"判据）。"""
        if not self._has_git():
            return False
        proc = self._git("status", "--porcelain")
        return bool(proc.stdout.strip())

    def head_hash(self) -> str | None:
        """HEAD 短 hash（计数器对齐"上次 git 点"用）。"""
        if not self._has_git():
            return None
        proc = self._git("rev-parse", "--short", "HEAD")
        if proc.returncode != 0:
            return None
        return proc.stdout.strip() or None

    def favorites(self) -> list[dict]:
        """收藏列表（fav/* tag + 指向 commit 的缩略信息；新→旧）。"""
        if not self._has_git():
            return []
        proc = self._git("tag", "--list", "fav/*")
        tags = [t.strip() for t in (proc.stdout or "").splitlines() if t.strip()]
        out: list[dict] = []
        for t in sorted(tags, reverse=True):
            info = self._git("log", "-1", "--format=%h %s", t)
            out.append({"tag": t, "info": (info.stdout or "").strip()})
        return out

    def summary(self, cap: int = SUMMARY_NOTE_CAP) -> str:
        score = self.score
        lines = [
            f"project={self.name} title={score.title or '(无标题)'} tempo={score.tempo} "
            f"keys={[k.key for k in score.key_candidates]} tracks={len(score.tracks)}"
        ]
        for ti, track in enumerate(score.tracks):
            lines.append(f"track[{ti}] name={track.name!r} program={track.instrument.program!r} "
                         f"volume={track.instrument.volume} notes={len(track.notes)}")
            for i, n in enumerate(track.notes):
                if i >= cap:
                    lines.append(f"  …共 {len(track.notes)} 音，其余省略")
                    break
                lines.append(
                    f"  [{i}] {midi_to_note_name(n.pitch_midi)}({int(n.pitch_midi)}) "
                    f"start={n.start:.3f} end={n.end:.3f} vel={n.velocity:.2f}"
                )
        return "\n".join(lines)
