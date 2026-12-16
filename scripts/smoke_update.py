"""Run with python -m scripts.smoke_update to verify a live, two-session cold update."""

import asyncio
import json
import os
import re
import secrets
import socket
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import uvicorn
from fastapi import Request
from mcp import Client, StdioServerParameters

from hub.app import create_app
from hub.local import ROOT, prepare


@asynccontextmanager
async def serve(observed_agents: list[str]):
    app = create_app()

    @app.middleware("http")
    async def observe(request: Request, call_next):
        if request.url.path == "/mcp" and request.headers.get("mcp-method") == "tools/call":
            observed_agents.append(request.headers["user-agent"])
        return await call_next(request)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="none"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Local test server exited before startup")
                    await asyncio.sleep(0.02)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


async def call_status(session: Client, observed_agents: list[str], phase: str, version: str):
    observed_agents.clear()
    result = await session.call_tool("platform_status", {})
    status = result.structured_content
    if result.is_error or not status or status.get("database") != "ready" or status.get("user") != "cold-update-test":
        raise RuntimeError(f"{phase}: platform_status did not confirm the test identity and migrated database")
    if observed_agents != [f"aipm/{version}"]:
        raise RuntimeError(f"{phase}: expected aipm/{version}, observed {observed_agents}")
    print(json.dumps({"phase": phase, "bridge": observed_agents[0], "database": status["database"]}))


async def probe(scratch: Path):
    source = (ROOT / "client" / "aipm.py").read_text(encoding="utf-8")
    declaration = re.search(r'^VERSION = "(\d+\.\d+\.(\d+))"$', source, re.MULTILINE)
    if declaration is None:
        raise RuntimeError("Expected a three-part client VERSION declaration")
    before = declaration[1]
    after = before.rsplit(".", 1)[0] + "." + str(int(declaration[2]) + 1)
    payload = scratch / "aipm.py"
    payload.write_text(source, encoding="utf-8")
    settings = {"AIPM_TOKEN": secrets.token_urlsafe(32), "AIPM_ACTOR": "cold-update-test", "AIPM_CLIENT_FILE": str(payload)}
    with patch.dict(os.environ, settings):
        # An externally provided database must already be migrated. Otherwise use the project dev DB.
        if not os.environ.get("AIPM_DATABASE_URL"):
            await asyncio.to_thread(prepare)
        agents: list[str] = []
        async with serve(agents) as origin:
            home = scratch / "install"
            client_env = {"AIPM_URL": origin, "AIPM_HOME": str(home), "AIPM_TOKEN": settings["AIPM_TOKEN"]}
            await asyncio.to_thread(
                subprocess.run, [sys.executable, str(ROOT / "client" / "launcher.py"), "install"],
                env={**os.environ, **client_env}, check=True, stdout=subprocess.DEVNULL, timeout=15,
            )
            params = StdioServerParameters(command=sys.executable, args=[str(home / "launcher.py"), "mcp"], env=client_env)
            async with Client(params, read_timeout_seconds=15) as existing:
                await call_status(existing, agents, "before-release", before)
                staged = scratch / "next.py"
                staged.write_text(source[:declaration.start(1)] + after + source[declaration.end(1):], encoding="utf-8")
                staged.replace(payload)
                async with Client(params, read_timeout_seconds=15) as newly_started:
                    await call_status(newly_started, agents, "new-session", after)
                    await call_status(existing, agents, "original-session", before)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="aipm-update-") as directory:
        asyncio.run(probe(Path(directory)))
