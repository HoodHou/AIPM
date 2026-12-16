"""HTTP entry point: the web workspace, its JSON API, the client downloads and the MCP endpoint."""

import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from pydantic import BaseModel
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from hub import (
    VERSION, api, attachment_routes, attachments, commits, git_vcs, pipeline_routes, presence, public,
    settings, skills, svn, tools, vcs,
)
from hub.db import database_ready
from hub.people import Identify, Refused, gate
from hub.releases import router as release_router

WEB = Path(__file__).resolve().parent / "web"


class PlatformStatus(BaseModel):
    service: str
    version: str
    user: str
    name: str
    role: str
    database: str


class PersonalToken:
    """Every MCP request must carry a token that belongs to someone."""

    def __init__(self, app: ASGIApp, identify: Identify):
        self.app = app
        self.identify = identify

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            try:
                who = await run_in_threadpool(self.identify, Headers(scope=scope).get("authorization"))
            except SQLAlchemyError:
                await JSONResponse({"detail": "数据库暂时连不上，稍后再试"}, status_code=503)(scope, receive, send)
                return
            if who is None:
                response = JSONResponse(
                    {"detail": "需要有效的个人令牌"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
            # The bridge names the Agent on every request, so one that only connects and lists tools is seen too.
            headers = Headers(scope=scope)
            if agent := tools.header_value(headers.get("aipm-agent")):
                await run_in_threadpool(
                    presence.note, who, agent, tools.header_value(headers.get("aipm-machine")), headers.get("user-agent") or "",
                )
        await self.app(scope, receive, send)


class Fresh(StaticFiles):
    """Workspace files are revalidated on each load, so an update shows without clearing caches."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def _scan_commits(stop: threading.Event) -> None:
    while True:
        try:
            commits.scan()
        except Exception:
            logging.getLogger("hub.commits").exception("读取代码提交时出错，下次会再试")
        delay = commits.RETRY if commits.status()["error"] else commits.EVERY
        if stop.wait(delay):
            return


def _sweep_attachments(stop: threading.Event) -> None:
    while not stop.wait(attachments.SWEEP_EVERY_SECONDS):
        try:
            attachments.purge_expired()
        except Exception:
            logging.getLogger("hub.attachments").exception("清理过期附件时出错，下次会再试")


def create_app() -> FastAPI:
    token = os.environ.get("AIPM_TOKEN", "")
    user = os.environ.get("AIPM_ACTOR", "local-dev").strip()
    identify = gate(token, user)
    server = MCPServer("aipm-hub", version=VERSION, instructions=tools.instructions(), subscriptions=False)

    @server.tool(annotations=tools.READ)
    def platform_status(ctx: Context) -> PlatformStatus:
        """返回当前连接所代表的成员编号、姓名和角色（可能是管理者），以及平台版本和数据库是否就绪。"""
        who = tools.caller(identify, ctx)
        return PlatformStatus(
            service="aipm-hub", version=VERSION, user=who.id, name=who.name, role=who.role,
            database="ready" if database_ready() else "unavailable",
        )

    tools.register(server, identify)
    pipeline_routes.register(server, identify)
    attachment_routes.register(server, identify)
    mcp_app = server.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=public.transport_security(),
    )
    mcp_app.add_middleware(PersonalToken, identify=identify)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if not token.strip() or not user:
            raise RuntimeError("Set AIPM_TOKEN and a nonempty AIPM_ACTOR for local testing")
        try:
            await run_in_threadpool(skills.keep_library)
        except Exception:
            logging.getLogger("hub.skills").exception("启动时保存技能文件版本失败")
        if os.environ.get("AIPM_DATABASE_URL"):
            try:
                await run_in_threadpool(attachments.purge_expired)
            except Exception:
                logging.getLogger("hub.attachments").exception("启动时清理过期附件失败")
        async with server.session_manager.run():
            stop = threading.Event()
            workers: list[threading.Thread] = []
            if git_vcs.source() is not None or svn.source() is not None:
                scanner = threading.Thread(target=_scan_commits, args=(stop,), name="hub.commits", daemon=True)
                scanner.start()
                workers.append(scanner)
            if os.environ.get("AIPM_DATABASE_URL"):
                sweeper = threading.Thread(target=_sweep_attachments, args=(stop,), name="hub.attachments", daemon=True)
                sweeper.start()
                workers.append(sweeper)
            try:
                yield
            finally:
                stop.set()
                # A scan caught asking an unreachable SVN is left behind: the thread is a daemon and its
                # transaction has not started, so stopping the platform does not wait for the answer.
                for worker in workers:
                    await run_in_threadpool(worker.join, 5)

    app = FastAPI(title=settings.platform_name(), version=VERSION, lifespan=lifespan)

    @app.exception_handler(Refused)
    async def refused(_: Request, refusal: Refused) -> JSONResponse:
        return JSONResponse({"detail": str(refusal)}, status_code=refusal.status)

    @app.exception_handler(OperationalError)
    async def database_down(_: Request, __: OperationalError) -> JSONResponse:
        return JSONResponse({"detail": "数据库暂时连不上，稍后再试"}, status_code=503)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {
            "service": "aipm-hub",
            "name": settings.platform_name(),
            "item_prefix": settings.item_prefix(),
            "vcs": vcs.kind(),
            "version": VERSION,
            "status": "ok",
        }

    @app.get("/ready")
    def readiness() -> JSONResponse:
        ready = database_ready()
        return JSONResponse(
            {"database": "ready" if ready else "unavailable"},
            status_code=200 if ready else 503,
        )

    @app.get("/", include_in_schema=False)
    def workspace() -> FileResponse:
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    app.include_router(release_router)
    app.include_router(api.build(identify))
    app.include_router(pipeline_routes.build(identify))
    app.include_router(attachment_routes.build(identify))
    app.mount("/web", Fresh(directory=WEB), name="web")
    # Mount last so /mcp keeps its exact SDK route without a redirect.
    app.mount("/", mcp_app)
    return app


app = create_app()
