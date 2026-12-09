"""MCP 工程会话层（批F F1-2）：列表/打开/摘要 + 防穿越。

写锁与 Web 共存守卫留 F2 接入（契约 §5）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from ..host import EditBatch, Project


def _automation_counts(automation: dict | None) -> dict[str, int]:
    """automation {param: points} → {param: point_count}。"""
    counts: dict[str, int] = {}
    for param, points in (automation or {}).items():
        try:
            count = len(points)
        except TypeError:
            continue
        if count:
            counts[str(param)] = count
    return counts


def _effects_data(effects) -> list[dict]:
    return [
        effect.to_dict() if hasattr(effect, "to_dict") else dict(effect)
        for effect in (effects or [])
    ]


def _norm_path(value) -> str:
    try:
        return os.path.normcase(str(Path(str(value)).resolve()))
    except (OSError, ValueError):
        return str(value)


def _started_vst_worker():
    """只观察已有 worker；真实 get_worker 不应因 flush 惰性启动子进程。"""
    from ..host import vst_worker

    getter = getattr(vst_worker, "get_worker", None)
    current = getattr(vst_worker, "_GLOBAL", None)
    if not callable(getter):
        return current
    if current is None and getattr(getter, "__module__", "") == vst_worker.__name__:
        return None
    try:
        return getter()
    except Exception:  # noqa: BLE001 - 待同步状态可留到下轮
        return current


class McpError(Exception):
    """MCP 工具层可读错误（→ isError 文本；不吞信息）。"""


class ProjectStore:
    """工程域 = <repo>/output 下含 score.json 的目录（口径同 Web 壳 WebState）。"""

    def __init__(self, repo_root, *, allow_write: bool = False, web_guard: str = "warn"):
        self.repo_root = Path(repo_root).resolve()
        self.output_dir = self.repo_root / "output"
        self.allow_write = bool(allow_write)
        self.web_guard = web_guard if web_guard in ("warn", "strict", "off") else "warn"
        self._projects: dict[str, Project] = {}
        self._sig: dict[str, tuple[int, int]] = {}   # 工程名 → score.json (mtime_ns, size)
        self._lock = threading.Lock()
        self._proj_locks: dict[str, threading.Lock] = {}
        self._pending_editors: dict[str, list[dict]] = {}
        self._pending_lock = threading.Lock()

    def _inproc_lock(self, name: str) -> threading.Lock:
        """同进程多线程对同一工程串行化（防止同 PID 线程互相把 .tsov-lock 当陈旧锁删掉）。"""
        with self._lock:
            lock = self._proj_locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._proj_locks[name] = lock
            return lock

    # ---- 名称 → 路径（防穿越） ----

    def project_root(self, name: str) -> Path:
        nm = str(name or "").strip()
        if not nm or nm in (".", "..") or ("/" in nm) or ("\\" in nm):
            raise McpError(f"非法工程名：{name!r}")
        root = self.output_dir / nm
        if root.resolve().parent != self.output_dir.resolve():
            raise McpError(f"工程名越界：{name!r}")
        if not (root / "score.json").is_file():
            raise McpError(f"工程不存在或缺 score.json：{nm}")
        return root

    # ---- 列表（口径同 WebState.list_projects：坏文件不炸） ----

    def list_projects(self) -> list[dict]:
        if not self.output_dir.is_dir():
            return []
        out: list[dict] = []
        for p in self.output_dir.iterdir():
            sj = p / "score.json"
            if not (p.is_dir() and sj.is_file()):
                continue
            info = {"name": p.name, "title": p.name, "tracks": 0, "notes": 0, "mtime": sj.stat().st_mtime}
            try:
                data = json.loads(sj.read_text(encoding="utf-8"))
                info["title"] = str(data.get("title") or p.name)
                tracks = data.get("tracks") or []
                info["tracks"] = len(tracks)
                info["notes"] = sum(len(t.get("notes") or []) for t in tracks)
            except Exception:  # noqa: BLE001 坏文件不炸列表（信息留缺省）
                pass
            out.append(info)
        out.sort(key=lambda x: (-x["mtime"], x["name"]))
        return out

    # ---- 打开（懒加载单例）/ 摘要 ----

    def get_project(self, name: str) -> Project:
        """取工程对象：缓存命中但 score.json 被外部改过 → 重载（P0 A5：防旧对象覆盖新内容）。"""
        nm = str(name or "").strip()
        root = self.project_root(nm)
        with self._lock:
            try:
                st = (root / "score.json").stat()
                sig = (st.st_mtime_ns, st.st_size)
            except OSError as e:
                raise McpError(f"工程不可读：{nm}（{e}）") from e
            proj = self._projects.get(nm)
            if proj is not None and self._sig.get(nm) != sig:
                proj = None   # 外部进程改过（Web/另一 MCP）→ 丢弃旧对象
            if proj is None:
                try:
                    proj = Project.open(root)
                except Exception as e:  # noqa: BLE001 载入失败 → 可读错误
                    raise McpError(f"工程打开失败：{nm}（{type(e).__name__}: {e}）") from e
                self._projects[nm] = proj
                self._sig[nm] = sig
            return proj

    def refresh_project(self, name: str) -> Project:
        """强制丢弃内存工程并重载；用于 Web live 已提交真实 score.json 后同步。"""
        nm = str(name or "").strip()
        self.project_root(nm)
        with self._lock:
            self._projects.pop(nm, None)
            self._sig.pop(nm, None)
        return self.get_project(nm)

    def project_status(self, name: str) -> dict:
        """结构化摘要：速度/调号/轨道清单/音符总数/文件夹（agent 友好）。"""
        proj = self.get_project(name)
        score = proj.score
        master = getattr(score, "master", None)
        return {
            "name": proj.name,
            "title": str(getattr(score, "title", "") or proj.name),
            "tempo": float(getattr(score, "tempo", 120.0) or 120.0),
            "time_signature": str(getattr(score, "time_signature", "4/4") or "4/4"),
            "keys": [str(k.key) for k in (getattr(score, "key_candidates", None) or [])],
            "tracks": [
                {
                    **{
                        "index": i,
                        "name": t.name,
                        "kind": str(getattr(t, "kind", "midi") or "midi"),
                        "program": t.instrument.program,
                        "notes": len(t.notes),
                        "bus": str(getattr(t, "bus", "master") or "master"),
                        "sends": {
                            str(bus): float(amount)
                            for bus, amount in (getattr(t, "sends", None) or {}).items()
                        },
                        "folder": str(getattr(t, "folder", "") or ""),
                        "automation": _automation_counts(getattr(t, "automation", None)),
                    },
                    **(
                        {
                            "parts": [
                                {
                                    "id": part.id,
                                    "start": float(part.start),
                                    "length": float(part.length),
                                    "notes": len(part.notes),
                                }
                                for part in t.parts
                            ]
                        }
                        if getattr(t, "parts", None) is not None
                        else {}
                    ),
                }
                for i, t in enumerate(score.tracks)
            ],
            "notes_total": sum(len(t.notes) for t in score.tracks),
            "folders": dict(getattr(score, "folders", None) or {}),
            "buses": [
                {
                    "name": str(bus.name),
                    "volume": float(bus.volume),
                    "pan": float(bus.pan),
                    "mute": bool(getattr(bus, "mute", False)),
                    "effects": _effects_data(getattr(bus, "effects", None)),
                    "automation": _automation_counts(getattr(bus, "automation", None)),
                }
                for bus in (getattr(score, "buses", None) or [])
            ],
            "master": (
                {
                    "volume": float(master.volume),
                    "pan": float(master.pan),
                    "effects": _effects_data(getattr(master, "effects", None)),
                    "automation": _automation_counts(getattr(master, "automation", None)),
                }
                if master is not None
                else None
            ),
            "root": str(proj.root),
        }

    # ---- 编辑器关窗 state 的延迟落盘 ----

    def register_pending_editor(self, name: str, track: int, plugin_path: str) -> None:
        """记录未在 MCP 调用内完成关窗的编辑器，供下一次工程访问 flush。"""
        nm = str(name or "").strip()
        plugin = str(Path(str(plugin_path)).resolve())
        entry = {"track": int(track), "plugin_path": plugin, "state_path": None}
        with self._pending_lock:
            pending = self._pending_editors.setdefault(nm, [])
            for old in pending:
                same_track = int(old.get("track", -1)) == entry["track"]
                same_plugin = _norm_path(old.get("plugin_path")) == _norm_path(plugin)
                if same_track and same_plugin:
                    return
            pending.append(entry)

    def flush_pending_editors(self, name: str) -> list[dict]:
        """若已有关窗 state，则经命令层写回 ``instrument.preset``。"""
        nm = str(name or "").strip()
        if not nm:
            return []
        with self._pending_lock:
            pending = [dict(item) for item in self._pending_editors.get(nm, [])]
        if not pending:
            return []
        worker = _started_vst_worker()
        if worker is None:
            return []
        editor_open = getattr(worker, "editor_open_path", None)
        saved_fn = getattr(worker, "saved_editor_state", None)
        state_map = getattr(worker, "_editor_state_paths", {}) or {}
        flushed: list[dict] = []

        for item in pending:
            plugin_path = str(item.get("plugin_path") or "")
            try:
                track = int(item.get("track"))
            except (TypeError, ValueError):
                continue
            if editor_open is not None and _norm_path(editor_open) == _norm_path(plugin_path):
                continue
            state_path = item.get("state_path")
            if not state_path and callable(saved_fn):
                try:
                    state_path = saved_fn(plugin_path)
                except Exception:  # noqa: BLE001 - 旧 worker/测试桩可退回映射表
                    state_path = None
            if not state_path:
                state_path = state_map.get(plugin_path)
                if not state_path:
                    for apath, candidate in state_map.items():
                        if _norm_path(apath) == _norm_path(plugin_path):
                            state_path = candidate
                            break
            if not state_path:
                continue
            state_file = Path(str(state_path)).resolve()
            if not state_file.is_file() or state_file.stat().st_size <= 0:
                continue

            with self.write_lock(nm):
                proj = self.get_project(nm)
                try:
                    stored_path = state_file.relative_to(proj.root.resolve()).as_posix()
                except ValueError:
                    stored_path = str(state_file)
                result = proj.apply_batch(
                    EditBatch(label="save_instrument_state").add(
                        "save_instrument_state",
                        track=track,
                        value={"kind": "state", "state_path": stored_path},
                    ),
                    commit_message=f"MCP：save_instrument_state（{nm}）",
                    source="agent",
                )
            if not result.get("ok") and int(result.get("applied") or 0) == 0:
                continue

            with self._pending_lock:
                remaining = [
                    old
                    for old in self._pending_editors.get(nm, [])
                    if not (
                        int(old.get("track", -1)) == track
                        and _norm_path(old.get("plugin_path")) == _norm_path(plugin_path)
                    )
                ]
                if remaining:
                    self._pending_editors[nm] = remaining
                else:
                    self._pending_editors.pop(nm, None)
            clear_fn = getattr(worker, "clear_saved_editor_state", None)
            if callable(clear_fn):
                try:
                    clear_fn(plugin_path)
                except Exception:  # noqa: BLE001
                    pass
            flushed.append({"track": track, "plugin_path": plugin_path, "state_path": stored_path, **result})
        return flushed

    # ---- 建工程（F2；与 Web 壳导入口径同源：source 须在仓库内、Score 校验） ----

    def create_project(
        self,
        name: str,
        source: str = "",
        title: str | None = None,
        *,
        tempo: float | None = None,
        time_signature: str | None = None,
    ) -> dict:
        nm = str(name or "").strip()
        if not nm or nm in (".", "..") or ("/" in nm) or ("\\" in nm):
            raise McpError(f"非法工程名：{name!r}")
        root = self.output_dir / nm
        if root.resolve().parent != self.output_dir.resolve():
            raise McpError(f"工程名越界：{name!r}")
        if (root / "score.json").is_file():
            raise McpError(f"工程已存在：{nm}")
        rel = str(source or "").strip()
        rel_out: str | None = None
        if not rel:
            from ..core.score import Instrument, Score, Track, parse_time_signature

            bpm = float(tempo if tempo is not None else 120.0)
            if not (20.0 <= bpm <= 400.0):
                raise McpError(f"tempo 越界：{bpm}（允许 20~400）")
            sig = str(time_signature or "4/4").strip() or "4/4"
            try:
                parse_time_signature(sig)
            except ValueError as e:
                raise McpError(f"time_signature 非法：{e}") from e
            score = Score(
                title=str(title or nm),
                tempo=bpm,
                time_signature=sig,
                tracks=[
                    Track(
                        name="melody",
                        instrument=Instrument(backend="fluidsynth", program="piano", volume=0.8),
                        notes=[],
                    )
                ],
            )
        else:
            p = Path(rel)
            src = (p if p.is_absolute() else (self.repo_root / p)).resolve()
            if src != self.repo_root and self.repo_root not in src.parents:
                raise McpError(f"source 越出仓库范围：{rel!r}")
            if not src.is_file():
                raise McpError(f"source 不存在：{rel!r}")
            try:
                from ..core.score import Score

                data = json.loads(src.read_text(encoding="utf-8"))
                score = Score.from_dict(data)
            except Exception as e:  # noqa: BLE001 载入失败 → 可读错误
                raise McpError(f"source 不是合法 Score JSON：{type(e).__name__}: {e}") from e
            if title:
                score.title = str(title)
            if tempo is not None:
                bpm = float(tempo)
                if not (20.0 <= bpm <= 400.0):
                    raise McpError(f"tempo 越界：{bpm}（允许 20~400）")
                score.tempo = bpm
            if time_signature:
                from ..core.score import parse_time_signature

                sig = str(time_signature).strip()
                try:
                    parse_time_signature(sig)
                except ValueError as e:
                    raise McpError(f"time_signature 非法：{e}") from e
                score.time_signature = sig
            try:
                rel_out = src.resolve().relative_to(self.repo_root.resolve()).as_posix()
            except ValueError:
                rel_out = str(src)
        with self._inproc_lock(nm):
            if (root / "score.json").is_file():
                raise McpError(f"工程已存在：{nm}")
            proj = Project.create(nm, score, parent=self.output_dir)
            st = (proj.root / "score.json").stat()
            with self._lock:
                self._projects[nm] = proj
                self._sig[nm] = (st.st_mtime_ns, st.st_size)
        return {
            "ok": True,
            "name": nm,
            "source": rel_out,
            "tracks": len(score.tracks),
            "notes_total": sum(len(t.notes) for t in score.tracks),
        }

    # ---- 写锁（F2；契约 §5 定稿案：<工程>/.tsov-lock） ----

    def write_lock(self, name: str):
        """写操作互斥（MCP↔MCP；活锁拒绝、陈旧回收）。用法：with store.write_lock('工程名'): ..."""
        from contextlib import contextmanager

        root = self.project_root(name)
        lf = root / ".tsov-lock"
        me = os.getpid()
        proc_lock = self._inproc_lock(name)

        @contextmanager
        def _hold():
            with proc_lock:
                payload = json.dumps({"pid": me, "ts": time.time(), "source": "mcp"},
                                     ensure_ascii=False).encode("utf-8")
                acquired = False
                for _ in range(2):
                    try:
                        fd = os.open(str(lf), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    except FileExistsError:
                        try:
                            info = json.loads(lf.read_text(encoding="utf-8"))
                        except Exception:  # noqa: BLE001 坏锁文件 → 当陈旧处理
                            info = {}
                        pid = int(info.get("pid") or 0)
                        if pid and pid != me and _pid_alive(pid):
                            raise McpError(
                                f"工程被占用：锁 pid={pid}（source={info.get('source', '?')}，"
                                f"自 {info.get('ts', '?')}）——稍后重试或待其退出"
                            )
                        try:
                            lf.unlink()   # 陈旧锁 → 清掉重抢
                        except OSError:
                            pass
                        continue
                    else:
                        try:
                            os.write(fd, payload)
                        finally:
                            os.close(fd)
                        acquired = True
                        break
                if not acquired:
                    raise McpError("工程写锁竞争：请稍后重试")
                try:
                    yield
                finally:
                    try:
                        cur = json.loads(lf.read_text(encoding="utf-8"))
                        if int(cur.get("pid") or 0) == me:
                            lf.unlink()
                    except Exception:  # noqa: BLE001 收尾失败不掩业务结果
                        pass

        return _hold()

    # ---- Web 共存守卫（F2；契约 §5：默认 warn / strict 拒绝 / off 关） ----

    def web_guard_note(self) -> str | None:
        """写前探测 Web 壳（8790）；存活 → 返回警告文本（strict 则抛错）。"""
        if self.web_guard == "off":
            return None
        if not _web_alive():
            return None
        msg = ("⚠ Web 壳（127.0.0.1:8790）正在运行：实时导出、电平分析与同步编辑器会优先复用 "
               "live sidecar；其余 MCP 写仍由命令层与写锁串行。若网页端同时编辑同一工程，"
               "建议分开操作（本提示不影响本次执行）。")
        if self.web_guard == "strict":
            raise McpError(f"Web 壳在运行（--web-guard strict 拒绝写操作）：{msg}")
        return msg


def _pid_alive(pid: int) -> bool:
    """进程存活检测（Windows 走 OpenProcess；POSIX 走 kill 0）。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        try:
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        except Exception:  # noqa: BLE001
            return False
        if h:
            ctypes.windll.kernel32.CloseHandle(h)
            return True
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _web_alive() -> bool:
    """探测 8790 /api/health（0.3s 超时；强制绕过环境代理）。"""
    import urllib.request

    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:8790/api/health", timeout=0.3) as resp:
            return 200 <= int(getattr(resp, "status", 0)) < 300
    except Exception:  # noqa: BLE001 不在跑 / 非 2xx / 超时 → 视为无
        return False
