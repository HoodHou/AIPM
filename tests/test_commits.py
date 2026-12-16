"""Dev log scans and the work item history seen by members and their Agents."""

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from queue import Queue
from threading import Barrier
from time import monotonic
from unittest.mock import patch

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import select, text

from hub import commits, planning, svn
from hub.app import create_app
from hub.db import database_engine, session
from hub.models import Event, Member, Pipeline, Revision, SvnCommit, Version, WorkItem
from hub.people import Actor, Refused, now
from tests.support import DATE, DEV, Stub, entry, temporary_database

MANAGER = Actor("lin", "林主管", "manager")
MEMBER = Actor("zhou", "周程序", "member")
OTHER = Actor("li", "李策划", "member")


class SourceTests(unittest.TestCase):
    def test_mentions_normalize_each_number_in_order_of_appearance(self):
        message = "涉及TASK12、task-003；TASK-012 与 TASK-3 一起交付\nTASK-9、TASK-000000001"
        self.assertEqual(commits.mentions(message), ["TASK-12", "TASK-3", "TASK-9", "TASK-1"])
        self.assertEqual(commits.mentions("ATASK-12 TASK-12a TASK- TASK-1234567890 7TASK8 TASK-8Z"), [])

    def test_reading_dev_log_asks_only_for_the_requested_range_or_tail(self):
        stub = Stub(self.enterContext(tempfile.TemporaryDirectory()))
        message = "\n  修正掉落  \n同时更新 TASK-2"
        stub.answer(entries=[
            entry(4461, "最后一次"), entry(4458, "较早的"), entry(4460, message, ["/dev/掉落.lua"], author="zhou"),
        ])
        source = stub.source()
        self.assertEqual(source.newest(), 4461)
        tail = source.log(limit=2)
        self.assertEqual([c.revision for c in tail], [4460, 4461])
        self.assertEqual((tail[0].message, tail[0].summary, tail[0].files), (message, "修正掉落", ("掉落.lua",)))
        self.assertEqual([c.revision for c in source.log(after=4457, upto=4461, limit=2)], [4458, 4460])
        self.assertEqual([c["args"] for c in stub.calls()], [
            ["--non-interactive", "info", "--show-item", "last-changed-revision", DEV],
            ["--non-interactive", "log", "--xml", "-v", "-l", "2", DEV],
            ["--non-interactive", "log", "--xml", "-v", "-r", "4458:4461", "-l", "2", DEV],
        ])
        stub.answer(newest="r4461")
        with self.assertRaisesRegex(svn.Unavailable, "^SVN 没有回应：日志读不出来$"):
            source.newest()


class CommitTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(temporary_database())
        self.stub = Stub(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.stub.source()
        self.config = self.enterContext(patch.object(svn, "source", return_value=self.source))
        with session() as db:
            db.add_all(Member(id=who.id, name=who.name, role=who.role) for who in (MANAGER, MEMBER, OTHER))

    def listing(self, **filters):
        with session() as db:
            return commits.listing(db, **filters)

    def test_first_scan_takes_the_tail_then_each_scan_advances_by_one_batch(self):
        rows = [entry(n, "修正") for n in range(4400 - commits.FIRST, 4401)]
        self.stub.answer(entries=rows)
        run = self.source._run

        def check_connection(*args):
            self.assertEqual(database_engine().pool.checkedout(), 0)
            return run(*args)

        with patch.object(self.source, "_run", side_effect=check_connection), patch.object(commits, "BATCH", 2):
            commits.scan()
            self.assertEqual([c["revision"] for c in self.listing(limit=200)["commits"]],
                             list(range(4400, 4400 - commits.FIRST, -1)))
            commits.scan()
            self.stub.answer(entries=rows + [entry(n, "后续改动") for n in (4402, 4404, 4405)])
            commits.scan()
            self.assertEqual(self.listing(limit=2)["commits"][0]["revision"], 4404)
            commits.scan()
            self.assertEqual(self.listing(limit=1)["commits"][0]["revision"], 4405)
        info = ["--non-interactive", "info", "--show-item", "last-changed-revision", DEV]
        log = ["--non-interactive", "log", "--xml", "-v"]
        self.assertEqual([c["args"] for c in self.stub.calls()], [
            [*log, "-l", str(commits.FIRST), DEV], info, info, [*log, "-r", "4401:4405", "-l", "2", DEV],
            info, [*log, "-r", "4405:4405", "-l", "2", DEV],
        ])

    def test_scan_attaches_each_eligible_item_once_and_keeps_the_reasons_in_order(self):
        statuses = {1: "draft", 2: "todo", 3: "live", 4: "dropped", 5: "todo", 6: "shelved",
                    7: "doing", 8: "checking", 9: "reviewing", 10: "done", 11: "doing"}
        early = now() - timedelta(days=1)
        with session() as db:
            db.add(Pipeline(id="P-1", name="制作流程"))
            db.add(Version(id="V-1", label="冬季版本", kind="release"))
            db.flush()
            for n, status in statuses.items():
                db.add(WorkItem(id=f"TASK-{n}", title=f"工作项 {n}", status=status, version_id="V-1", updated_at=early,
                                pipeline_id="P-1" if n in (5, 8) else None, pipeline_step=1 if n == 8 else None,
                                assignee=MEMBER.id))
            db.flush()
            manual = planning.add_revisions(db, MEMBER, "TASK-11", ["4460"])["updated_at"]

        ids = [9, 99, 5, 8, 3, 4, 6, 7, 10, 11, 1, 2]
        message = "文" * (commits.MESSAGE + 10) + "\n" + "、".join(f"TASK-{n}" for n in ids)
        self.stub.answer(entries=[entry(4460, message, ["/dev/a", "/dev/b"], author="zhou")])
        commits.scan()
        commits.scan()
        with session() as db:
            saved = db.get(SvnCommit, 4460)
            self.assertEqual(saved.mentions, [f"TASK-{n}" for n in ids])
            self.assertEqual(saved.note, "TASK-99 不存在；TASK-5 按管线分步，要写具体步骤的编号；TASK-3 已上线；TASK-4 已放弃")
            self.assertEqual((saved.files, saved.author, saved.message), (2, "zhou", message[:commits.MESSAGE]))
            self.assertEqual(saved.committed_at, datetime.fromisoformat(DATE))
            self.assertIsNotNone(saved.seen_at)
            attached = {f"TASK-{n}" for n in (1, 2, 6, 7, 8, 9, 10)}
            holders = dict(db.execute(select(Revision.item_id, Revision.added_by)).all())
            self.assertEqual(holders, {**dict.fromkeys(attached), "TASK-11": MEMBER.id})
            events = db.scalars(select(Event).where(Event.kind == "revisions")).all()
            self.assertEqual(len(events), len(attached) + 1)
            self.assertEqual({e.item_id for e in events if e.via == "svn"}, attached)
            for event in events:
                if event.via == "svn":
                    self.assertEqual((event.actor, event.agent, event.version_id, event.data),
                                     (None, "", "V-1", {"author": "zhou", "revisions": ["4460"]}))
            for item in db.scalars(select(WorkItem)):
                if item.id == "TASK-11":
                    self.assertEqual(item.updated_at.isoformat(), manual)
                elif item.id in attached:
                    self.assertGreater(item.updated_at, early)
                else:
                    self.assertEqual(item.updated_at, early)

    def test_only_the_platform_that_first_stored_a_commit_attaches_it(self):
        self.stub.answer(entries=[entry(4460, "TASK-2"), entry(4461, "TASK-2")])
        log = self.source.log

        def other_platform_finishes(**options):
            rows = log(**options)
            # The other platform saw the first commit before TASK-2 existed and kept that decision.
            with session() as db:
                db.add(SvnCommit(revision=4460, message="TASK-2", mentions=["TASK-2"], note="TASK-2 不存在"))
                db.add(WorkItem(id="TASK-2", title="后建的工作项"))
            return rows

        with patch.object(self.source, "log", side_effect=other_platform_finishes):
            commits.scan()
        with session() as db:
            self.assertEqual(db.scalars(select(Revision.revision)).all(), ["4461"])
            self.assertEqual(db.scalars(select(Event.data)).all(), [{"revisions": ["4461"], "author": ""}])
            self.assertEqual(db.get(SvnCommit, 4460).note, "TASK-2 不存在")

    def test_listing_uses_current_holders_and_unfiltered_totals(self):
        long_line = "修" * (commits.SUMMARY + 3)
        self.stub.answer(entries=[
            entry(4458, "\n   " + long_line + "  \n详细说明", author="zhou"),
            entry(4459, "此项先放一放", at="时间缺失"),
            entry(4460, "完成 50% 的掉落_a", author="lin", at=None),
            entry(4461, "TASK12、TASK-2", author="lin"),
        ])
        with session() as db:
            db.add_all(WorkItem(id=f"TASK-{n}", title=f"掉落 {n}", status="doing") for n in (12, 2))
            db.flush()
            planning.add_revisions(db, MANAGER, "TASK-2", ["4458"])
        commits.scan()
        with session() as db:
            commits.ignore(db, MANAGER, 4459)
        counts = {"unlinked": 1, "linked": 2, "ignored": 1}
        for filters, revisions in [
            ({}, [4460]), ({"state": "unlinked"}, [4460]), ({"state": "linked"}, [4461, 4458]),
            ({"state": "ignored"}, [4459]), ({"state": "all"}, [4461, 4460, 4459, 4458]),
            ({"state": "all", "author": "lin"}, [4461, 4460]), ({"state": "all", "author": "li"}, []),
            ({"state": "all", "query": "详细说明"}, [4458]), ({"state": "all", "query": "hou"}, [4458]),
            ({"state": "all", "query": "4460"}, [4460]), ({"state": "all", "query": "%"}, [4460]),
            ({"state": "all", "query": "_"}, [4460]), ({"state": "all", "limit": 2}, [4461, 4460]),
        ]:
            with self.subTest(filters=filters):
                view = self.listing(**filters)
                self.assertEqual(view["counts"], counts)
                self.assertEqual(view["authors"], ["lin", "zhou"])
                self.assertEqual([c["revision"] for c in view["commits"]], revisions)
        latest, unlinked, ignored, manual = self.listing(state="all")["commits"]
        self.assertEqual(latest, {
            "revision": 4461, "author": "lin", "at": datetime.fromisoformat(DATE).isoformat(), "summary": "TASK12、TASK-2",
            "files": 0, "state": "linked", "mentions": ["TASK-12", "TASK-2"], "note": "", "ignored_by": None,
            "items": [{"id": f"TASK-{n}", "title": f"掉落 {n}", "status": "doing", "status_label": "进行中"}
                      for n in (2, 12)],
        })
        self.assertIsNone(unlinked["at"])
        self.assertIsNone(ignored["at"])
        self.assertEqual(ignored["ignored_by"], {"id": MANAGER.id, "name": MANAGER.name})
        self.assertEqual(manual["summary"], long_line[:commits.SUMMARY] + "…")
        self.assertEqual(manual["mentions"], [])
        with self.assertRaises(Refused) as bad:
            self.listing(state="没有这个状态")
        self.assertEqual(bad.exception.status, 422)
        for state in ("unlinked", "linked", "ignored", "all"):
            self.assertIn(state, str(bad.exception))

    def test_members_link_their_work_and_managers_set_commits_aside_with_an_audit_trail(self):
        self.stub.answer(entries=[entry(n, "修正掉落") for n in range(4460, 4465)])
        commits.scan()
        with session() as db:
            db.add(WorkItem(id="TASK-12", title="掉落", status="doing", assignee=MEMBER.id))
            db.add(WorkItem(id="TASK-3", title="未开工", status="todo", assignee=MEMBER.id))
            db.flush()
            for action, args, code, message in [
                (commits.link, (OTHER, 4460, "TASK-12"), 403, "修订号由执行者本人或管理者登记"),
                (commits.link, (MANAGER, 4460, "TASK-3"), 409, "修订号在开工后、上线前登记"),
                (commits.link, (MEMBER, 4499, "TASK-12"), 404, "平台还没读到 r4499 这个提交"),
                (commits.ignore, (MANAGER, 4499), 404, "平台还没读到 r4499 这个提交"),
                (commits.restore, (MANAGER, 4499), 404, "平台还没读到 r4499 这个提交"),
                (commits.ignore, (MEMBER, 4460), 403, "管理者"),
                (commits.restore, (MEMBER, 4460), 403, "管理者"),
                (commits.ignore_through, (MEMBER, 4460), 403, "管理者"),
            ]:
                with self.subTest(action=action.__name__, args=args), self.assertRaises(Refused) as refused:
                    action(db, *args)
                self.assertEqual(refused.exception.status, code)
                self.assertIn(message, str(refused.exception))

            linked = commits.link(db, MEMBER, 4460, "TASK-12")
            self.assertEqual(linked["state"], "linked")
            self.assertEqual(linked["items"][0]["id"], "TASK-12")
            with self.assertRaisesRegex(Refused, "^r4460 已经挂在 TASK-12 上$") as linked_error:
                commits.ignore(db, MANAGER, 4460)
            self.assertEqual(linked_error.exception.status, 409)
            self.assertEqual(commits.restore(db, MANAGER, 4460), linked)
            ignored = commits.ignore(db, MANAGER, 4461)
            self.assertEqual(ignored["state"], "ignored")
            self.assertEqual(ignored["ignored_by"], {"id": MANAGER.id, "name": MANAGER.name})
            at = db.get(SvnCommit, 4461).ignored_at
            self.assertIsNotNone(at)
            self.assertEqual(commits.ignore(db, MANAGER, 4461), ignored)
            self.assertEqual(db.get(SvnCommit, 4461).ignored_at, at)
            restored = commits.restore(db, MANAGER, 4461)
            self.assertEqual((restored["state"], restored["ignored_by"]), ("unlinked", None))
            self.assertIsNone(db.get(SvnCommit, 4461).ignored_at)
            self.assertEqual(commits.restore(db, MANAGER, 4461), restored)
            commits.ignore(db, MANAGER, 4462)
            self.assertEqual(commits.ignore_through(db, MANAGER, 4463), {"ignored": 2})
            self.assertEqual(commits.ignore_through(db, MANAGER, 4463), {"ignored": 0})
            bulk = db.get(SvnCommit, 4463)
            self.assertEqual(bulk.ignored_by, MANAGER.id)
            self.assertIsNotNone(bulk.ignored_at)
            self.assertEqual(commits.listing(db)["counts"], {"unlinked": 1, "linked": 1, "ignored": 3})
            # A later hand registration takes precedence over the old manager decision.
            self.assertEqual(commits.link(db, MANAGER, 4461, "TASK-12")["state"], "linked")
            self.assertEqual(db.get(Revision, ("TASK-12", "4461")).added_by, MANAGER.id)
            events = db.scalars(select(Event).order_by(Event.id)).all()
            self.assertEqual([(e.actor, e.kind, e.body, e.data) for e in events], [
                (MEMBER.id, "revisions", "", {"revisions": ["4460"]}),
                (MANAGER.id, "commit.ignored", "r4461", {}),
                (MANAGER.id, "commit.restored", "r4461", {}),
                (MANAGER.id, "commit.ignored", "r4462", {}),
                (MANAGER.id, "commit.ignored", "r4463 及更早的 2 个提交", {"through": 4463, "count": 2}),
                (MANAGER.id, "revisions", "", {"revisions": ["4461"]}),
            ])

    def test_bulk_ignore_rechecks_the_link_committed_while_it_waited(self):
        self.stub.answer(entries=[entry(4460, "补登修订号")])
        commits.scan()
        waiting_pid = Queue()

        def bulk_ignore():
            with session() as db:
                waiting_pid.put(db.scalar(text("SELECT pg_backend_pid()")))
                return commits.ignore_through(db, MANAGER, 4460)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with session() as db:
                db.add(WorkItem(id="TASK-12", title="掉落", status="doing", assignee=MEMBER.id))
                commits.link(db, MEMBER, 4460, "TASK-12")
                future = pool.submit(bulk_ignore)
                pid = waiting_pid.get(timeout=10)
                # Release the link transaction only after PostgreSQL confirms the bulk operation is waiting on it.
                blocking = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
                deadline = monotonic() + 10
                while not db.scalar(blocking, {"pid": pid}):
                    self.assertFalse(future.done(), "批量忽略没有等待正在登记的提交")
                    self.assertLess(monotonic(), deadline, "没有观察到批量忽略等待登记事务")
            self.assertEqual(future.result(timeout=10), {"ignored": 0})
        with session() as db:
            saved = db.get(SvnCommit, 4460)
            self.assertIsNone(saved.ignored_by)
            self.assertIsNone(saved.ignored_at)
            self.assertEqual(db.scalars(select(Event.kind)).all(), ["revisions"])

    def test_concurrent_looks_share_a_scan_and_an_outage_preserves_the_stored_log(self):
        self.stub.answer(entries=[entry(4460, "上次提交")])
        with patch.object(commits, "time") as clock:
            clock.monotonic.return_value = 100
            commits.scan()
            success = self.listing()["svn"]
            self.assertEqual(success, {"configured": True, "connected": True, "error": "",
                                       "checked_at": success["checked_at"]})
            self.assertIsNotNone(datetime.fromisoformat(success["checked_at"]).tzinfo)
            self.stub.answer(fail=True)
            clock.monotonic.return_value = 100 + commits.FRESH - 1
            commits.refresh()
            self.assertEqual(len(self.stub.calls()), 1)
            clock.monotonic.return_value = failed = 100 + commits.FRESH + 1
            commits.refresh()
            view = self.listing()
            self.assertEqual(view["svn"], {"configured": True, "connected": False, "checked_at": None,
                                           "error": "SVN 没有回应：开发服暂时离线"})
            self.assertEqual([c["revision"] for c in view["commits"]], [4460])
            # During an outage a look answers from what is stored. Only the timer asks SVN again.
            self.stub.answer(entries=[entry(4460, "上次提交"), entry(4462, "恢复后提交")])
            clock.monotonic.return_value = recovered = failed + 10 * commits.FRESH
            commits.refresh()
            self.assertEqual(len(self.stub.calls()), 2)
            self.assertFalse(self.listing()["svn"]["connected"])
            commits.scan()
            self.assertEqual(len(self.stub.calls()), 4)
            view = self.listing()
            self.assertTrue(view["svn"]["connected"])
            self.assertEqual(view["svn"]["error"], "")
            self.assertEqual([c["revision"] for c in view["commits"]], [4462, 4460])

            self.stub.answer(entries=[entry(4460, "上次提交"), entry(4462, "恢复后提交"), entry(4463, "再一次")])
            clock.monotonic.return_value = recovered + commits.FRESH + 1
            meeting = Barrier(4, timeout=10)

            def refresh(_):
                meeting.wait()
                commits.refresh()

            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(refresh, range(4)))
            self.assertEqual(len(self.stub.calls()), 6)
            self.assertEqual([c["revision"] for c in self.listing()["commits"]], [4463, 4462, 4460])

    def test_nothing_is_read_when_svn_is_not_configured(self):
        self.config.return_value = None
        commits.scan()
        commits.refresh()
        view = self.listing(state="all")
        self.assertFalse(view["svn"]["configured"])
        self.assertFalse(view["svn"]["connected"])
        self.assertEqual(view["svn"]["error"], "")
        self.assertEqual(view["commits"], [])
        self.assertEqual(self.stub.calls(), [])


class CommitServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_member_and_agent_share_a_commit_list_and_see_the_platform_in_activity(self):
        self.enterContext(temporary_database())
        stub = Stub(self.enterContext(tempfile.TemporaryDirectory()))
        source = stub.source()
        config = self.enterContext(patch.object(svn, "source", return_value=None))
        with patch.dict(os.environ, {"AIPM_TOKEN": "commit-test-admin", "AIPM_ACTOR": "admin"}):
            app = create_app()
        async with app.router.lifespan_context(app), httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1:18765",
            headers={"Authorization": "Bearer commit-test-admin"},
        ) as http:
            async def post(path, **data):
                response = await http.post("/api/v1" + path, json=data)
                response.raise_for_status()
                return response.json()

            await post("/members", id=MEMBER.id, name=MEMBER.name, role=MEMBER.role)
            token = (await post("/members/zhou/tokens"))["token"]
            task = (await post("/items", title="掉落修正", assignee=MEMBER.id))["id"]
            http.headers["Authorization"] = "Bearer " + token
            await post(f"/items/{task}/claim")
            stub.answer(entries=[entry(4460, "修正掉落"), entry(4461, "补充 " + task, author="zhou"),
                                 entry(4462, "旧提交"), entry(4463, "旧提交")])
            # Enable SVN after startup so only the entry points under test can ask for the first log.
            config.return_value = source
            run = source._run

            def check_connection(*args):
                self.assertEqual(database_engine().pool.checkedout(), 0)
                return run(*args)

            with patch.object(source, "_run", side_effect=check_connection), patch.object(commits, "time") as clock:
                clock.monotonic.return_value = float("1e12")
                rest = await http.get("/api/v1/commits", params={"state": "all"})
                self.assertEqual(rest.status_code, 200)
                self.assertEqual([c["revision"] for c in rest.json()["commits"]], [4463, 4462, 4461, 4460])
                self.assertEqual(rest.json()["counts"], {"unlinked": 3, "linked": 1, "ignored": 0})
                denied = await http.post("/api/v1/commits/4460/ignore")
                self.assertEqual(denied.status_code, 403)
                linked = await post("/commits/4460/link", item=task)
                self.assertEqual((linked["state"], linked["items"][0]["id"]), ("linked", task))
                args = {"state": "linked", "author": "zhou", "limit": 5}
                rest = await http.get("/api/v1/commits", params={**args, "q": "补充"})
                async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=http)) as client:
                    tools = {t.name: t for t in (await client.list_tools()).tools}
                    self.assertEqual(len(tools), 50)
                    tool = tools["find_commits"]
                    self.assertTrue(tool.annotations.read_only_hint)
                    self.assertEqual(set(tool.input_schema["properties"]["state"]["enum"]),
                                     {"unlinked", "linked", "ignored", "all"})
                    self.assertIn("note", tool.description)
                    found = await client.call_tool("find_commits", {**args, "query": "补充"})
                    self.assertFalse(found.is_error, found.content)
                    self.assertEqual(found.structured_content, rest.json())
                    self.assertEqual(len(stub.calls()), 1)
                    bad = await client.call_tool("find_commits", {"state": "错误状态"})
                    self.assertTrue(bad.is_error)
                    self.assertIn("提交状态可用：unlinked、linked、ignored、all", bad.content[0].text)
                    for tool in ("get_task", "find_activity"):
                        result = await client.call_tool(tool, {"task": task})
                        self.assertFalse(result.is_error, result.content)
                        events = [e for e in result.structured_content["events"] if e["via"] == "svn"]
                        self.assertEqual(len(events), 1)
                        self.assertIsNone(events[0]["actor"])
                        self.assertEqual(events[0]["data"], {"author": "zhou", "revisions": ["4461"]})
                    # A stale MCP look also reads SVN with the database connection returned to the pool.
                    clock.monotonic.return_value += commits.FRESH + 1
                    await client.call_tool("find_commits", {})
                    self.assertEqual(len(stub.calls()), 2)
            http.headers["Authorization"] = "Bearer commit-test-admin"
            ignored = await http.post("/api/v1/commits/4462/ignore")
            self.assertEqual(ignored.json()["state"], "ignored")
            self.assertEqual((await post("/commits/4462/restore"))["state"], "unlinked")
            self.assertEqual(await post("/commits/ignore", through=4463), {"ignored": 2})
            # Explicit force=true bypasses a cached failure and recovers immediately.
            stub.answer(fail=True)
            commits.scan()
            failed = (await http.get("/api/v1/commits", params={"state": "all"})).json()
            self.assertFalse(failed["svn"]["connected"])
            stub.answer(entries=[entry(4464, "恢复后提交")])
            recovered = (await http.get("/api/v1/commits", params={"state": "all", "force": "true"})).json()
            self.assertTrue(recovered["svn"]["connected"])
            self.assertEqual(recovered["commits"][0]["revision"], 4464)
