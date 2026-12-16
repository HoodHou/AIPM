"""Walk work through a real Codex host: find, claim, read a skill, report, deliver, then arrange work
the way a manager's Agent would — a pipeline, an item that follows it, and what is done to that item —
and leave a lesson on a step that the next claim of that step is handed.
Every tool the platform offers is called through Codex at least once.

Run with python -m scripts.smoke_codex. The platform is served on a spare loopback port against a
throwaway database, and Codex gets a temporary home, so team data and Codex registrations stay
untouched. Codex only carries the MCP connection here; no model is called.
"""

import asyncio
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

from hub.local import ROOT
from scripts.smoke_update import serve
from tests.support import temporary_database

ACTOR = "codex-smoke"
SKILL = "smoke-check"
TOOLS = {
    "platform_status", "find_tasks", "get_task", "claim_task", "update_task", "submit_task",
    "propose_breakdown", "find_skills", "load_skill", "get_version",
    "create_task", "edit_task", "comment_task", "change_task_state", "create_version", "edit_version",
    "get_overview", "find_members", "find_activity", "get_pipeline", "save_pipeline", "apply_pipeline",
    "get_pipeline_health", "get_merge_list", "find_commits",
}
LESSON = "先核对表头再改数"


def rest(origin: str, token: str, method: str, path: str, body: dict | None = None):
    """What the web workspace would do or see, as the same person."""
    request = Request(
        origin + "/api/v1" + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    with urlopen(request, timeout=10) as response:
        return json.load(response)


def expect(condition: bool, problem: str):
    if not condition:
        raise RuntimeError(problem)


@asynccontextmanager
async def codex_host(directory: Path, origin: str, token: str):
    """A Codex app-server whose only MCP registration is this platform's stdio client. Yields a tool caller."""
    executable = os.environ.get("CODEX_BIN") or shutil.which("codex")
    if not executable:
        raise RuntimeError("Install Codex CLI, or point CODEX_BIN at its executable, to run this host check.")
    home = directory / "aipm"
    # Keep the user's normal Codex registrations, sessions and AIPM settings out of this test.
    env = {key: value for key, value in os.environ.items() if not key.startswith("AIPM_")}
    env["CODEX_HOME"] = str(directory / "codex")
    install = await asyncio.to_thread(
        subprocess.run, [sys.executable, str(ROOT / "client" / "launcher.py"), "install"],
        env={**env, "AIPM_URL": origin, "AIPM_HOME": str(home)}, check=True, capture_output=True, text=True, timeout=15,
    )
    token_file = directory / "token"
    token_file.write_text(token, encoding="ascii")
    config = [
        # A fresh Codex home fetches its plugin catalogue from the internet. This check needs none of it.
        "[features]", "plugins = false",
        "[mcp_servers.aipm]", f"command = {json.dumps(sys.executable)}",
        f"args = {json.dumps([install.stdout.strip(), 'mcp'])}",
        "[mcp_servers.aipm.env]", f"AIPM_URL = {json.dumps(origin)}",
        f"AIPM_TOKEN_FILE = {json.dumps(str(token_file))}", f"AIPM_HOME = {json.dumps(str(home))}",
    ]
    Path(env["CODEX_HOME"]).mkdir()
    (Path(env["CODEX_HOME"]) / "config.toml").write_text("\n".join(config), encoding="utf-8")
    proc = await asyncio.create_subprocess_exec(
        executable, "app-server", env=env, cwd=directory,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
    )
    sent = 0

    async def rpc(method, params):
        nonlocal sent
        sent += 1
        proc.stdin.write(json.dumps({"id": sent, "method": method, "params": params}).encode() + b"\n")
        await proc.stdin.drain()
        while line := await proc.stdout.readline():
            try:
                response = json.loads(line)
            except ValueError:
                continue  # On Windows, Codex restarting an MCP process leaks taskkill's report into this stream.
            if response.get("id") == sent:
                if "error" in response:
                    raise RuntimeError(f"{method}: {response['error'].get('message')}")
                return response["result"]
        raise RuntimeError(f"Codex closed its output during {method}")

    try:
        await rpc("initialize", {"clientInfo": {"name": "aipm-smoke", "version": "1.0"}})
        proc.stdin.write(b'{"method":"initialized"}\n')
        thread = (await rpc("thread/start", {"cwd": str(directory), "ephemeral": True}))["thread"]["id"]
        servers = await rpc("mcpServerStatus/list", {"threadId": thread, "serverName": "aipm"})
        found = {tool for server in servers["data"] for tool in server.get("tools", {})}
        expect(found == TOOLS, f"Codex discovered {sorted(found)}, expected {sorted(TOOLS)}")

        async def call(tool: str, arguments: dict) -> dict:
            call.used.add(tool)
            result = await rpc("mcpServer/tool/call", {
                "threadId": thread, "server": "aipm", "tool": tool, "arguments": arguments,
            })
            if result.get("isError"):
                raise RuntimeError(f"{tool}: {result['content'][0]['text']}")
            return result.get("structuredContent") or json.loads(result["content"][0]["text"])

        call.used = set()
        yield call
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 8)
        except TimeoutError:
            proc.kill()
            await proc.wait()


async def walk(scratch: Path):
    token = secrets.token_urlsafe(32)
    library = scratch / "skills"
    (library / SKILL).mkdir(parents=True)
    (library / SKILL / "SKILL.md").write_text("---\ndescription: 验收用\n---\n\n先核对，再动手。\n", encoding="utf-8")
    # No SVN branch, whatever this shell is set up to read: the walk must not depend on a server of the team's.
    settings = {"AIPM_TOKEN": token, "AIPM_ACTOR": ACTOR, "AIPM_SKILLS_DIR": str(library), "AIPM_SVN_DEV": ""}
    with patch.dict(os.environ, settings), temporary_database():
        async with serve([]) as origin:
            def web(method, path, body=None):
                return asyncio.to_thread(rest, origin, token, method, path, body)

            def step(name, **facts):
                print(json.dumps({"step": name, **facts}, ensure_ascii=False))

            version = (await web("POST", "/versions", {"label": "Codex 接入验收", "kind": "test"}))["version"]
            item = await web("POST", "/items", {
                "title": "走一遍领活到交付", "version_id": version["id"], "assignee": ACTOR,
                "goal": "确认 Codex 能通过 aipm 客户端完成一项工作", "skills": [SKILL], "checks": ["读过技能"],
            })
            task = item["id"]
            async with asyncio.timeout(180), codex_host(scratch, origin, token) as call:
                status = await call("platform_status", {})
                expect(status["user"] == ACTOR and status["database"] == "ready", f"unexpected platform_status: {status}")
                step("connected", tools=len(TOOLS), user=status["user"], platform=status["version"])

                found = await call("find_tasks", {})
                expect([entry["id"] for entry in found["tasks"]] == [task], f"find_tasks did not list {task}: {found}")
                expect(found["more"] is False, f"find_tasks says more is {found.get('more')!r} for a complete list")

                claimed = (await call("claim_task", {"task": task, "session": "smoke"}))["task"]
                claim = claimed["claim"] or {}
                expect(claimed["status"] == "doing", f"{task} was not claimed: {claimed['status']}")
                expect("codex" in claim.get("agent", "").lower(), f"the claim does not name Codex as the Agent: {claim}")
                expect(claim.get("machine") == socket.gethostname().strip(), f"the claim does not name this machine: {claim}")
                step("claimed", task=task, agent=claim["agent"], machine_recorded=True)

                skill = await call("load_skill", {"skill": SKILL, "task": task})
                expect("先核对" in skill["content"], "load_skill did not return the skill text")
                expect(skill["version"] and skill["file_version"], f"load_skill did not say which version it read: {skill.keys()}")
                # The text that was read is kept under its fingerprint and can be read again by it later.
                expect(
                    skill["current"] is True
                    and [(entry["version"], entry["current"]) for entry in skill["versions"]] == [(skill["file_version"], True)],
                    f"load_skill kept {skill['versions']}",
                )
                again = await call("load_skill", {"skill": SKILL, "version": skill["file_version"]})
                expect(again["content"] == skill["content"], "load_skill did not return the kept text of that version")
                await call("update_task", {"task": task, "note": "核对完成，开始改。"})
                delivered = (await call("submit_task", {
                    "task": task, "summary": "按技能核对并完成。", "changes": "改了 1 张表。", "revisions": ["r48301"],
                    "lessons": ["交付前先跑一遍导表"],
                }))["task"]
                expect(delivered["status"] == "reviewing", f"{task} was not delivered: {delivered['status']}")

                # Arranging work. The token here is the operator's, so this is what a manager's Agent can do.
                flow = await call("save_pipeline", {"name": "验收管线", "steps": [{"name": "制作"}, {"name": "验证"}]})
                listed = await call("get_pipeline", {})
                expect([entry["id"] for entry in listed["pipelines"]] == [flow["id"]], f"get_pipeline lists {listed}")
                later = (await call("create_version", {"label": "Codex 接入验收 2", "kind": "test"}))["version"]["id"]
                made = (await call("create_task", {
                    "title": "按管线做一项", "version": version["id"], "assignee": ACTOR,
                    "pipeline": flow["id"], "pipeline_assignees": {"1": ACTOR},
                }))["task"]
                first, second = made["subitems"]
                expect(made["steps"] == {"total": 2, "finished": 0}, f"{made['id']} did not get its steps: {made['steps']}")
                found = await call("find_tasks", {})
                expect(
                    [entry["id"] for entry in found["tasks"]] == [first["id"]],
                    f"find_tasks should offer the first step only, not the item that follows the pipeline: {found}",
                )
                await call("claim_task", {"task": first["id"], "session": "smoke"})
                moved = await call("edit_task", {"task": made["id"], "title": "按管线做一项（改名）", "version": later})
                expect(
                    moved["status"] == "doing"
                    and [sub["title"] for sub in moved["subitems"]] == ["按管线做一项（改名） · 制作", "按管线做一项（改名） · 验证"]
                    and [sub["version"]["id"] for sub in moved["subitems"]] == [later, later],
                    f"renaming and rescheduling {made['id']} did not carry to its steps: {moved['subitems']}",
                )
                await call("comment_task", {"task": made["id"], "body": "先停一下。"})
                paused = await call("change_task_state", {"task": made["id"], "state": "shelved", "reason": "验收：搁置要带上步骤"})
                expect(
                    [sub["status"] for sub in paused["subitems"]] == ["shelved", "shelved"],
                    f"shelving {made['id']} left its steps open: {paused['subitems']}",
                )
                resumed = await call("change_task_state", {"task": made["id"], "state": "todo", "reason": "验收：恢复"})
                expect(
                    resumed["status"] == "todo" and [sub["status"] for sub in resumed["subitems"]] == ["todo", "todo"],
                    f"reopening {made['id']} did not bring its steps back: {resumed['subitems']}",
                )
                plain = (await call("create_task", {"title": "先建后套", "version": version["id"]}))["task"]
                applied = await call("apply_pipeline", {"task": plain["id"], "pipeline": flow["name"]})
                expect(len(applied["items"]) == 2, f"apply_pipeline made {applied['items']}")
                # A lesson left on one item's step is handed to whoever claims the same step of the next item.
                noted = await call("update_task", {"task": first["id"], "lessons": [LESSON]})
                expect([lesson["body"] for lesson in noted["lessons"]] == [LESSON], f"update_task kept {noted['lessons']}")
                handed = await call("claim_task", {"task": applied["items"][0]["id"], "session": "smoke"})
                expect(
                    [lesson["body"] for lesson in handed["task"]["step_lessons"]] == [LESSON] and "step_lessons" in handed["next"],
                    f"the next claim of the step did not get the lesson: {handed['task']['step_lessons']} {handed['next']}",
                )
                health = await call("get_pipeline_health", {"pipeline": flow["id"]})
                making = health["steps"][0]
                expect(
                    [entry["name"] for entry in health["steps"]] == ["制作", "验证"]
                    and making["claims"] == {"agent": 2, "manual": 0} and making["lesson_counts"] == {"adopted": 0, "open": 1},
                    f"get_pipeline_health shows {health['steps']}",
                )
                step("learned", lesson=LESSON, handed_to=applied["items"][0]["id"], claims=making["claims"])
                drafts = await call("propose_breakdown", {"task": first["id"], "items": [{"title": "拆出来的一小块"}]})
                expect(len(drafts["drafts"]) == 1, f"propose_breakdown made {drafts}")
                staged = await call("edit_version", {"version": later, "stage": "developing"})
                expect(staged["version"]["status"] == "developing", f"edit_version left {staged['version']['status']}")
                expect(len((await call("get_version", {}))["versions"]) == 2, "get_version did not list both open versions")
                producing = await call("get_pipeline", {"pipeline": flow["id"]})
                expect(
                    [row["item"]["id"] for row in producing["items"]] == [made["id"], plain["id"]],
                    f"get_pipeline shows {producing['items']}",
                )
                followed = (await call("get_task", {"task": made["id"]}))["pipeline"]
                expect((followed["id"], followed["revision"]) == (flow["id"], 1), f"get_task shows the pipeline as {followed}")
                # Every version of a pipeline is kept: an edit makes a second one, and the first can be read and brought back.
                edited = await call("save_pipeline", {
                    "pipeline": flow["id"], "note": "加一步复查",
                    "steps": [{"name": "制作"}, {"name": "验证"}, {"name": "复查"}],
                })
                expect(
                    [(entry["revision"], entry["note"], entry["items"], entry["current"]) for entry in edited["versions"]]
                    == [(2, "加一步复查", 0, True), (1, "", 2, False)]
                    and edited["versions"][0]["changes"] == ["新增步骤「复查」"],
                    f"save_pipeline kept {edited['versions']}",
                )
                before = await call("get_pipeline", {"pipeline": flow["id"], "revision": 1})
                expect(
                    [entry["name"] for entry in before["steps"]] == ["制作", "验证"] and before["current_revision"] == 2,
                    f"get_pipeline shows the first version as {before}",
                )
                by_version = await call("get_pipeline_health", {"pipeline": flow["id"], "revision": 1})
                expect(
                    by_version["revision"] == 1 and by_version["revisions"] == [{"revision": 1, "items": 2, "finished": 0}]
                    and [entry["name"] for entry in by_version["steps"]] == ["制作", "验证"],
                    f"get_pipeline_health by version shows {by_version['revisions']} {by_version['steps']}",
                )
                restored = await call("save_pipeline", {"pipeline": flow["id"], "restore": 1})
                expect(
                    restored["revision"] == 3 and [entry["name"] for entry in restored["steps"]] == ["制作", "验证"]
                    and restored["versions"][0]["note"] == "恢复第 1 版",
                    f"restoring the first version gave {restored['revision']} {restored['versions'][0]}",
                )
                step("versions", pipeline=flow["id"], kept=[entry["revision"] for entry in restored["versions"]])
                # Work whose start date has come and that nobody has begun shows up as due to start.
                due = (await call("create_task", {
                    "title": "排了开始日期", "version": version["id"], "starts_on": "2020-01-01",
                }))["task"]
                overview = await call("get_overview", {})
                expect(
                    "unassigned" in overview and due["start_due"]
                    and due["id"] in [entry["id"] for entry in overview["start_due"]],
                    f"get_overview does not list {due['id']} as due to start: {overview.get('start_due')}",
                )
                expect(ACTOR in [row["member"]["id"] for row in (await call("find_members", {}))["members"]], "find_members lost the caller")
                trail = [event["kind"] for event in (await call("find_activity", {"task": made["id"]}))["events"]]
                expect(all(kind in trail for kind in ("pipeline.applied", "followed", "shelved", "reopened")), f"trail: {trail}")
                expect(SKILL in [skill["name"] for skill in (await call("find_skills", {}))["skills"]], "find_skills lost the skill")
                # What goes to the pack machine. A person approves and ticks on the web; the Agent only reads the list.
                await web("POST", f"/items/{task}/approve", {})
                await web("POST", f"/items/{task}/select", {})
                merge = await call("get_merge_list", {"version": version["id"]})
                expect(
                    merge["command"] == "合并r48301" and [entry["id"] for entry in merge["items"]] == [task]
                    and not merge["svn"]["configured"] and not merge["findings"],
                    f"get_merge_list shows {merge}",
                )
                step("listed", command=merge["command"], items=[task])
                # This platform has no SVN, so there are no dev commits to show.
                loose = await call("find_commits", {})
                expect(not loose["svn"]["configured"] and loose["commits"] == [], f"find_commits shows {loose}")
                expect(call.used == TOOLS, f"not called through Codex: {sorted(TOOLS - call.used)}")
                step("arranged", pipeline=flow["id"], item=made["id"], steps=[first["id"], second["id"]], tools_called=len(call.used))

            seen = await web("GET", f"/items/{task}")
            kinds = [event["kind"] for event in seen["events"]]
            expect(
                seen["status"] == "done" and seen["selected"] and seen["revisions"] == ["48301"],
                f"the web shows {seen['status']} {seen['revisions']}",
            )
            expect([read["skill"] for read in seen["skill_reads"]] == [SKILL], "the skill read was not recorded")
            expect(
                all(kind in kinds for kind in ("claimed", "skill.read", "progress", "submitted", "lesson.added", "selected")),
                f"trail is incomplete: {kinds}",
            )
            expect([lesson["body"] for lesson in seen["lessons"]] == ["交付前先跑一遍导表"], f"the web shows {seen['lessons']}")
            step("delivered", status=seen["status"], revisions=seen["revisions"], skill_version=seen["skill_reads"][0]["version"])


if __name__ == "__main__":
    # On Windows a helper Codex leaves behind can still hold a file in its home; a walk that passed stays passed.
    with tempfile.TemporaryDirectory(prefix="aipm-codex-", ignore_cleanup_errors=True) as directory:
        try:
            asyncio.run(walk(Path(directory)))
        except unittest.SkipTest as unavailable:
            sys.exit(f"smoke_codex: {unavailable}")
