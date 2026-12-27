"""基础路由：健康检查 / 面板元数据（F5 自 tsov/web.py 拆出）。"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi import HTTPException, Request

from .. import config
from ...host.locations import list_locations, open_location
from ..state import WebState


def _require_local_directory_request(request: Request) -> None:
    """仅接受由本机浏览器或本机 agent 发出的目录请求。"""
    if any(request.headers.get(name) for name in (
        "forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip"
    )):
        raise HTTPException(403, "经代理转发的请求不能访问本机目录")
    fetch_site = request.headers.get("sec-fetch-site", "").lower()
    if fetch_site and fetch_site not in {"same-origin", "none"}:
        raise HTTPException(403, "跨站请求不能访问本机目录")
    client = request.client
    if client is None:
        raise HTTPException(403, "目录快捷命令仅允许本机访问")
    try:
        client_ip = ipaddress.ip_address(str(client.host).split("%", 1)[0])
        if client_ip.version == 6 and client_ip.ipv4_mapped is not None:
            client_ip = client_ip.ipv4_mapped
        if not client_ip.is_loopback:
            raise HTTPException(403, "目录快捷命令仅允许本机访问")
    except ValueError as exc:
        raise HTTPException(403, "目录快捷命令仅允许本机访问") from exc

    raw_host = request.headers.get("host", "")
    try:
        host_parts = urlsplit("//" + raw_host)
        host_name = (host_parts.hostname or "").rstrip(".").lower()
        host_port = host_parts.port
    except ValueError as exc:
        raise HTTPException(403, "Host 不合法，拒绝打开本机目录") from exc
    if (host_parts.username is not None or host_parts.password is not None
            or host_parts.path or host_parts.query or host_parts.fragment):
        raise HTTPException(403, "Host 不合法，拒绝打开本机目录")
    if host_name not in {"localhost", "127.0.0.1", "::1"}:
        raise HTTPException(403, "Host 不属于本机地址，拒绝打开本机目录")

    origin = request.headers.get("origin")
    if origin:
        try:
            origin_parts = urlsplit(origin)
            origin_name = (origin_parts.hostname or "").rstrip(".").lower()
            scheme = origin_parts.scheme.lower()
            origin_port = origin_parts.port or (443 if scheme == "https" else 80)
            effective_host_port = host_port or (443 if request.url.scheme == "https" else 80)
        except ValueError as exc:
            raise HTTPException(403, "Origin 不合法，拒绝打开本机目录") from exc
        if (origin_parts.username is not None or origin_parts.password is not None
                or origin_parts.path or origin_parts.query or origin_parts.fragment
                or scheme not in {"http", "https"}
                or origin_name not in {"localhost", "127.0.0.1", "::1"}
                or origin_name != host_name
                or origin_port != effective_host_port):
            raise HTTPException(403, "Origin 与本机 Host 不匹配，拒绝打开本机目录")


def register(app: FastAPI) -> None:
    def st() -> WebState:
        return app.state.tsov

    @app.get("/api/health")
    def health() -> dict:
        return {"status": "ok", "version": config.WEB_VERSION}

    @app.get("/api/meta")
    def meta() -> dict:
        """UI 批A：面板元数据（GM 音色名 / 效果类型）。v0.2 批C 前段（R1）：+ 参数注册表快照（additive）。
        v0.2 批C 后段（P26）：params 内 + effect_defaults（「重置」数据源；additive）。"""
        from ...host.effect import effect_kinds, param_defaults
        from ...host.params import snapshot
        from ...midi.export import GM_PROGRAMS

        snap = snapshot()
        snap["effect_defaults"] = param_defaults()
        return {"programs": sorted(GM_PROGRAMS), "effect_kinds": effect_kinds(), "params": snap}

    def checked_project_root(project: str):
        state = st()
        root = state.project_root(project)
        if not (root / "score.json").is_file():
            raise HTTPException(404, f"工程不存在：{project!r}")
        return root

    @app.get("/api/locations/{project}")
    def get_locations(project: str, request: Request) -> dict:
        _require_local_directory_request(request)
        root = checked_project_root(project)
        try:
            return {"project": project, "locations": list_locations(root)}
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/locations/{project}")
    async def open_location_for_project(project: str, request: Request) -> dict:
        _require_local_directory_request(request)
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, "请求体必须是 JSON 对象") from exc
        if not isinstance(body, dict) or set(body) != {"category"}:
            raise HTTPException(400, "请求体只允许 category 字段")
        category = body.get("category")
        if not isinstance(category, str) or not category.strip():
            raise HTTPException(400, "category 需为白名单目录类别")
        root = checked_project_root(project)
        try:
            location = open_location(category, root)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(501, str(exc)) from exc
        return {"ok": True, "category": category, "path": location["path"], "opened": True}
