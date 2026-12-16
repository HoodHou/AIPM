"""Check the pack machine's merge list against a scripted, read-only SVN program."""

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy.orm import Session

from hub import merging, svn
from hub.app import create_app
from hub.db import database_engine
from hub.models import Dependency, Member, Revision, Version, WorkItem
from tests.support import BASE, DATE, DEV, Stub, entry, temporary_database


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.stub = Stub(self.enterContext(tempfile.TemporaryDirectory()))

    def test_compact_builds_ranges_the_bot_can_read(self):
        for revisions, expected in (
            ([], ""), ([4111], "4111"), ([4111, 4113, 4114, 4118], "4111,4113-4114,4118"),
            (range(4111, 4361), "4111-4311,4312-4360"), ([4113, 4111, 4112, 4111], "4111-4113"),
        ):
            with self.subTest(revisions=revisions):
                self.assertEqual(merging.compact(iter(revisions)), expected)

    def test_snapshot_reads_paths_messages_and_reuses_its_answer(self):
        # r4319 is merged only in part: SVN marks it with a star in both lists, and the pack machine's bot reads neither.
        self.stub.answer([4318, 4317, "4319*"], [4000, "4319*"], [
            entry(4317, "\n  修正掉落  \nDePeNdS：r4301， 4300\nDepends: r4301\nFixes: 4010,r4001\n不能热更",
                  ["/dev/client/a.prefab", "/shared/a.lua", "/dev/client/a.prefab"], author="zhou",
                  dirs=["/dev/client/new"]),
            entry(4318, "第二次提交", at=None),
            entry(4000, "已经上线"),
        ])
        source = self.stub.source()
        # Of the revisions asked about, r4000 is in the stable branch, and r9999 was never committed.
        snap = source.snapshot([4000, 4319, 9999])
        self.assertEqual(snap.eligible, {4317, 4318})
        self.assertEqual(snap.merged, {4000})
        self.assertEqual(set(snap.commits), {4317, 4318})
        self.assertEqual(snap.commits[4317], svn.Commit(
            4317, "zhou", DATE, "修正掉落", ("client/a.prefab", "shared/a.lua"),
            (4300, 4301), (4001, 4010), True,
        ))
        self.assertEqual(snap.commits[4318], svn.Commit(4318, "", "", "第二次提交", (), (), (), False))
        self.assertEqual(snap.at.utcoffset(), timedelta(0))
        self.assertEqual(source.snapshot([4317, 4000]), snap)
        # Every merged revision is never listed: that answer grows with each release. The oldest revision asked
        # about, here one a commit says it fixes, starts a single range of revision numbers.
        self.assertEqual([call["args"][1:] for call in self.stub.calls()], [
            ["mergeinfo", "--show-revs", "eligible", DEV, BASE],
            ["log", "--xml", "-v", "-r", "4317:4318", DEV],
            ["info", "--show-item", "last-changed-revision", DEV],
            ["log", "--xml", "-q", "-r", "4000:HEAD", DEV],
        ])
        self.assertEqual({call["stdin"] for call in self.stub.calls()}, {""})

    def test_merged_revisions_are_looked_up_when_asked_and_kept_for_every_asker(self):
        self.stub.answer([4317, 4318], [3990, 4000, 4001], [
            entry(4317, "当天交付\nFixes: r3990"), entry(4318, "当天交付"),
        ])
        source = self.stub.source()
        # A waiting commit that says what it fixes has that revision looked up without being asked.
        self.assertEqual(source.snapshot().merged, {3990})
        self.assertEqual(source.snapshot([4000, 4317]).merged, {3990, 4000})
        # Another version's list asks about other revisions, one from before the branch and one never committed.
        self.assertEqual(source.snapshot([4001, 12, 999999]).merged, {3990, 4000, 4001})
        # The first list still gets its answer, without asking again.
        self.assertEqual(source.snapshot([4000, 4317]).merged, {3990, 4000, 4001})
        asked = [call["args"] for call in self.stub.calls()]
        self.assertEqual([args[-2] for args in asked if "-q" in args], ["3990:HEAD", "3990:HEAD", "12:HEAD"])
        self.assertEqual({args[3] for args in asked if "mergeinfo" in args}, {"eligible"})

    def test_a_number_newer_than_the_branch_is_not_asked_about(self):
        self.stub.answer([4317], entries=[entry(4317, "当天交付")])
        snap = self.stub.source().snapshot([4317, 999999])
        self.assertEqual((snap.eligible, snap.merged), ({4317}, set()))
        self.assertEqual([call["args"][1] for call in self.stub.calls()], ["mergeinfo", "log", "info"])

    def test_needing_a_package_is_read_the_way_the_pack_machine_reads_it(self):
        messages = {
            "不能热更": True, "改了登录\n这次需出新包": True, "不是不能热更": True,
            "不需要出新包": False, "没必须换包": False, "可以热更": False,
        }
        numbers = range(4317, 4317 + len(messages))
        self.stub.answer(numbers, entries=[entry(n, message) for n, message in zip(numbers, messages)])
        commits = self.stub.source().snapshot().commits
        self.assertEqual([commits[n].needs_package for n in numbers], list(messages.values()))

    def test_requested_old_commit_is_read_beside_the_window(self):
        eligible = [4310, 4317, 4318]
        recent = [entry(n, "当天交付") for n in eligible[1:]]
        self.stub.answer(eligible, entries=recent)
        source = self.stub.source()
        with patch.object(svn, "WINDOW", 2):
            self.assertEqual(set(source.snapshot().commits), {4317, 4318})
            self.stub.answer(eligible, entries=[entry(4310, "早先交付"), *recent])
            snap = source.snapshot(iter([4000, 4310]))
            self.assertEqual(set(snap.commits), set(eligible))
            self.assertEqual(source.snapshot([4310]), snap)
        calls = self.stub.calls()
        self.assertEqual(len(calls), 6)
        # Only the revisions themselves are asked for, never everything between the oldest and the newest.
        self.assertEqual(
            [call["args"][4:-1] for call in calls if "-v" in call["args"]],
            [["-r", "4317:4318"], ["-r", "4310", "-r", "4317:4318"]],
        )

    def test_concurrent_readers_share_each_refresh_and_recover_after_failure_expires(self):
        self.stub.answer([4317], entries=[entry(4317, "当天交付")])
        source = self.stub.source()
        meeting = Barrier(4, timeout=10)

        def read(_):
            meeting.wait()
            return source.snapshot()

        with patch.object(svn, "time") as clock, ThreadPoolExecutor(max_workers=4) as pool:
            clock.monotonic.return_value = 100
            self.assertEqual([s.eligible for s in pool.map(read, range(4))], [{4317}] * 4)
            self.assertEqual(len(self.stub.calls()), 2)

            self.stub.answer(fail=True)
            clock.monotonic.return_value = 100 + svn.FRESH - 1
            self.assertEqual(source.snapshot().eligible, {4317})
            clock.monotonic.return_value = failed = 100 + svn.FRESH + 1
            with self.assertRaises(svn.Unavailable):
                source.snapshot()
            self.stub.answer([4318], entries=[entry(4318, "恢复后交付")])
            clock.monotonic.return_value = failed + svn.RETRY - 1
            with self.assertRaises(svn.Unavailable):
                source.snapshot()
            self.assertEqual(len(self.stub.calls()), 3)

            clock.monotonic.return_value = failed + svn.RETRY + 1
            self.assertEqual([s.eligible for s in pool.map(read, range(4))], [{4318}] * 4)
            self.assertEqual(len(self.stub.calls()), 5)

    def test_a_revision_the_kept_answer_never_heard_of_is_asked_about_once(self):
        self.stub.answer([4317], entries=[entry(4317, "当天交付")])
        source = self.stub.source()
        self.assertEqual(source.snapshot([4317]).eligible, {4317})
        # r4318 is committed and registered right away: the kept answer is older than the commit.
        self.stub.answer([4317, 4318], entries=[entry(4317, "当天交付"), entry(4318, "刚提交")])
        self.assertEqual(set(source.snapshot([4317, 4318]).commits), {4317, 4318})
        self.assertEqual(len(self.stub.calls()), 4)
        # A mistyped number stays unknown: it costs one more question, not one on every request.
        for _ in range(3):
            self.assertEqual(source.snapshot([4317, 9999]).eligible, {4317, 4318})
        self.assertEqual(len(self.stub.calls()), 7)

    def test_password_is_passed_only_on_stdin(self):
        password = self.stub.directory / "password.txt"
        password.write_text("  仅供测试的口令\n", encoding="utf-8")
        self.stub.answer(merged=[4300])
        source = self.stub.source(user="reader", password_file=str(password))
        self.assertEqual(source.snapshot().eligible, set())
        # With no commit waiting and none asked about, neither credentials nor time are spent on more questions.
        self.assertEqual(len(self.stub.calls()), 1)
        self.assertEqual(source.snapshot([4300]).merged, {4300})
        calls = self.stub.calls()
        self.assertEqual(len(calls), 4)
        for call in calls:
            args = call["args"]
            self.assertEqual(args[0], "--non-interactive")
            self.assertIn("--no-auth-cache", args)
            self.assertIn("--password-from-stdin", args)
            self.assertEqual(args[args.index("--username") + 1], "reader")
            self.assertNotIn("仅供测试的口令", " ".join(args))
            self.assertEqual(call["stdin"], "仅供测试的口令")

    def test_failure_is_cached_and_bad_xml_has_a_readable_reason(self):
        self.stub.answer(fail=True)
        source = self.stub.source()
        for _ in range(2):
            with self.assertRaisesRegex(svn.Unavailable, "^SVN 没有回应：开发服暂时离线$"):
                source.snapshot()
        self.assertEqual(len(self.stub.calls()), 1)
        self.stub.answer([4317], log="<log>")
        with self.assertRaisesRegex(svn.Unavailable, "^SVN 没有回应：日志读不出来$"):
            self.stub.source().snapshot()

    def test_transient_network_error_retries_once_and_recovers(self):
        source = self.stub.source()
        flaky = [
            type("Proc", (), {"returncode": 1, "stdout": b"", "stderr": b"svn: E170013: Unable to connect\n"})(),
            type("Proc", (), {"returncode": 0, "stdout": b"4618\n", "stderr": b""})(),
        ]
        with patch.object(svn.subprocess, "run", side_effect=flaky) as run, patch.object(svn.time, "sleep") as nap:
            self.assertEqual(source.newest(), 4618)
        self.assertEqual(run.call_count, 2)
        nap.assert_called_once_with(svn.RETRY_DELAY)

    def test_settings_choose_the_same_source_until_configuration_changes(self):
        settings = {"AIPM_SVN_DEV": DEV, "AIPM_SVN_BASE": BASE, "AIPM_SVN_BIN": str(self.stub.script)}
        with patch.dict(os.environ, settings):
            first = svn.source()
            self.assertIsInstance(first, svn.Source)
            self.assertIs(svn.source(), first)
            for key in (*settings, "AIPM_SVN_USER", "AIPM_SVN_PASSWORD_FILE"):
                with self.subTest(key=key), patch.dict(os.environ, {key: "另一个值"}):
                    self.assertIsNot(svn.source(), first)
            for key in ("AIPM_SVN_DEV", "AIPM_SVN_BASE"):
                with self.subTest(key=key), patch.dict(os.environ, {key: ""}):
                    self.assertIsNone(svn.source())


def finding(level, kind, text, items, revisions, files=()):
    return {"level": level, "kind": kind, "text": text, "items": items, "revisions": revisions, "files": list(files)}


class MergeListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(temporary_database())

    def setUp(self):
        # Roll back each fixture so the same revisions can have different holders in the next test.
        self.db = self.enterContext(Session(database_engine()))
        self.db.add(Member(id="zhou", name="周程序", role="manager"))
        self.db.add_all([
            Version(id="V-2", label="261210热更", kind="hotfix", batch="第一批", status="developing"),
            Version(id="V-3", label="下次热更", kind="hotfix"),
        ])
        self.db.flush()

    def item(self, key, *revisions, title="交付", version="V-2", ticked=False, status="done", assignee=None):
        self.db.add(WorkItem(id=key, title=title, version_id=version, status=status, assignee=assignee,
                             selected_by="zhou" if ticked else None))
        self.db.flush()
        self.db.add_all(Revision(item_id=key, revision=str(n)) for n in revisions)

    def local_items(self):
        self.item("TASK-22", ticked=True, title="还没登记")
        self.item("TASK-3", 4320, 12, 1000000, 4318, 4317, ticked=True, assignee="zhou", title="掉落表")
        self.item("TASK-4")
        self.item("TASK-12", 4317, version="V-3")
        self.item("TASK-9", 4317)
        self.item("TASK-18", 4317, status="live", version="V-3")
        for prerequisite in ("TASK-4", "TASK-18", "TASK-22"):
            self.db.add(Dependency(item_id="TASK-3", depends_on_id=prerequisite))
        self.db.flush()

    def test_without_svn_lists_selected_items_and_platform_findings(self):
        self.local_items()
        revisions = [12, 4317, 4318, 4320, 1000000]
        self.assertEqual(merging.selected_revisions(self.db, "V-2"), revisions)
        self.assertEqual(merging.look(None, revisions), merging.Look(False))
        self.assertEqual(merging.merge_list(self.db, "V-2", merging.Look(False)), {
            "version": {"id": "V-2", "label": "261210热更", "batch": "第一批", "kind": "hotfix", "status": "developing"},
            "items": [
                {"id": "TASK-3", "title": "掉落表", "assignee": {"id": "zhou", "name": "周程序"}, "revisions": revisions},
                {"id": "TASK-22", "title": "还没登记", "assignee": None, "revisions": []},
            ],
            "revisions": revisions, "to_merge": [4317, 4318, 4320], "spec": "4317-4318,4320",
            "command": "合并r4317-4318,r4320",
            "svn": {"configured": False, "connected": False, "error": "", "checked_at": None},
            "findings": [
                finding("stop", "unreadable", f"r{n} 不是 3 到 6 位，合并工具无法识别，没放进指令", ["TASK-3"], [n])
                for n in (12, 1000000)
            ] + [
                finding("warn", "no_revision", "TASK-22 没登记修订号，合并不到它的改动", ["TASK-22"], []),
                finding("warn", "shared", "r4317 也登记在 TASK-9、TASK-12 上，那边没勾选，合并会一起带上",
                        ["TASK-3", "TASK-9", "TASK-12"], [4317]),
                finding("warn", "waits", "TASK-3 依赖 TASK-4，TASK-4 不在清单里", ["TASK-3", "TASK-4"], []),
            ],
        })

    def test_a_released_version_has_nothing_left_to_merge(self):
        self.item("TASK-3", 4317, ticked=True, status="live")
        stub = Stub(self.enterContext(tempfile.TemporaryDirectory()))
        # An unmerged fix to an already merged revision produces a finding even with no selected items.
        stub.answer([4318], [4317], [entry(4318, "补上掉落\nFixes: r4317")])
        seen = merging.look(stub.source(), [])
        for status in ("released", "reviewed"):
            with self.subTest(status=status):
                self.db.get(Version, "V-2").status = status
                self.assertEqual(merging.selected_revisions(self.db, "V-2"), [])
                self.assertEqual(merging.merge_list(self.db, "V-2", seen), {
                    "version": {"id": "V-2", "label": "261210热更", "batch": "第一批", "kind": "hotfix", "status": status},
                    "items": [], "revisions": [], "to_merge": [], "command": "", "spec": "", "findings": [],
                    "svn": {"configured": True, "connected": True, "error": "", "checked_at": seen.snapshot.at.isoformat()},
                })

    def test_svn_findings_name_all_affected_revisions_items_and_files(self):
        self.item("TASK-3", 4317, 9999, 4300, ticked=True)
        self.item("TASK-7", 4319, 4321, ticked=True)
        self.item("TASK-9", 4320, 4310, version="V-3")
        self.item("TASK-8", 4310, 4317, 4320, 9999, status="live", version="V-3")
        self.item("TASK-11", 4266, version="V-3")
        paths = ["/dev/" + p for p in ("a.lua", "z.PNG", "a.prefab", "d.cs", "b.lua", "c.lua")]
        stub = Stub(self.enterContext(tempfile.TemporaryDirectory()))
        stub.answer([4266, 4310, 4317, 4319, 4320, 4321], [4300, 4100], [
            entry(4266, "调整配置表", [*paths, "/dev/无关"], author="林产品"),
            entry(4310, "导入"),
            entry(4317, "调整掉落，需出新包\nDepends: r4310, r4319, r4300", paths[:4]),
            entry(4319, "修正配置", paths[4:] + [paths[1]]),
            entry(4320, "修正掉落\nFixes：r4317，r4100", author="周程序"),
        ])
        seen = merging.look(stub.source(), merging.selected_revisions(self.db, "V-2"))
        view = merging.merge_list(self.db, "V-2", seen)
        self.assertEqual(view["svn"], {"configured": True, "connected": True, "error": "",
                                      "checked_at": seen.snapshot.at.isoformat()})
        self.assertEqual(view["revisions"], [4300, 4317, 4319, 4321, 9999])
        self.assertEqual(view["to_merge"], [4317, 4319, 4321])
        self.assertEqual((view["command"], view["spec"]), ("合并r4317,r4319,r4321", "4317,4319,4321"))
        self.assertEqual(view["findings"], [
            finding("stop", "unknown", "r9999 不在开发服上，没放进指令", ["TASK-3"], [9999]),
            finding("stop", "depends", "r4317 写了依赖 r4310，r4310 还没合到稳定服，也不在清单里",
                    ["TASK-3", "TASK-8", "TASK-9"], [4317, 4310]),
            finding("stop", "fix", "r4320（周程序：修正掉落）修的是清单里的 r4317，要一起合并",
                    ["TASK-8", "TASK-9", "TASK-3"], [4320, 4317]),
            finding("warn", "earlier", "r4266（林产品：调整配置表）更早改过 r4317、r4319 里的 6 个文件，不在清单里，其中 2 个是图片、预制体这类文件，合并容易冲突",
                    ["TASK-11"], [4266, 4317, 4319], ["a.prefab", "z.PNG", "a.lua", "b.lua", "c.lua"]),
            finding("warn", "needs_package", "r4317 的提交说明写了只能跟新包", ["TASK-3"], [4317]),
            finding("info", "merged", "r4300 已经在稳定服，不用再合", [], [4300]),
            finding("info", "fix_live", "r4320（周程序：修正掉落）修的是已在稳定服的 r4100，还没合",
                    ["TASK-8", "TASK-9"], [4320, 4100]),
        ])

    def test_quotes_without_an_author_and_notice_for_many_merged_commits(self):
        already_merged = list(range(4000, 4012))
        self.item("TASK-3", 4317, *already_merged, ticked=True)
        stub = Stub(self.enterContext(tempfile.TemporaryDirectory()))
        first_sixty = "复核掉落表" * 12
        stub.answer([4299, 4317, 4318], already_merged, [
            entry(4299, "", ["/dev/a.lua"]),
            entry(4317, "调整掉落", ["/dev/a.lua"]),
            entry(4318, first_sixty + "后续说明\nFixes: r4317"),
        ])
        seen = merging.look(stub.source(), merging.selected_revisions(self.db, "V-2"))
        view = merging.merge_list(self.db, "V-2", seen)
        self.assertEqual(view["to_merge"], [4317])
        first_ten = "、".join(f"r{n}" for n in range(4000, 4010))
        self.assertEqual(view["findings"], [
            finding("stop", "fix", f"r4318（{first_sixty}…）修的是清单里的 r4317，要一起合并", ["TASK-3"], [4318, 4317]),
            finding("warn", "earlier", "r4299更早改过 r4317 里的 1 个文件，不在清单里", [], [4299, 4317], ["a.lua"]),
            finding("info", "merged", f"{first_ten} 等 12 个 已经在稳定服，不用再合", [], already_merged),
        ])

    def test_an_earlier_commit_names_at_most_three_of_the_commits_it_precedes(self):
        later = [4317, 4318, 4319, 4320]
        self.item("TASK-3", *later, ticked=True)
        stub = Stub(self.enterContext(tempfile.TemporaryDirectory()))
        stub.answer([4299, *later], entries=[entry(n, "改掉落表", ["/dev/a.lua"]) for n in (4299, *later)])
        seen = merging.look(stub.source(), merging.selected_revisions(self.db, "V-2"))
        self.assertEqual(merging.merge_list(self.db, "V-2", seen)["findings"], [
            finding("warn", "earlier", "r4299（改掉落表）更早改过 r4317、r4318、r4319 等 4 个提交里的 1 个文件，不在清单里",
                    [], [4299, *later], ["a.lua"]),
        ])

    def test_failed_svn_keeps_the_command_and_platform_findings(self):
        self.local_items()
        stub = Stub(self.enterContext(tempfile.TemporaryDirectory()))
        stub.answer(fail=True)
        seen = merging.look(stub.source(), merging.selected_revisions(self.db, "V-2"))
        failed = merging.merge_list(self.db, "V-2", seen)
        offline = merging.merge_list(self.db, "V-2", merging.Look(False))
        self.assertEqual(failed, {**offline, "svn": {
            "configured": True, "connected": False, "error": "SVN 没有回应：开发服暂时离线", "checked_at": None,
        }})

    def test_more_counts_only_undisplayed_findings(self):
        self.item("TASK-3", *range(1, 63), ticked=True)
        view = merging.merge_list(self.db, "V-2", merging.Look(False))
        self.assertEqual((view["command"], view["spec"], view["to_merge"]), ("", "", []))
        self.assertEqual([row["revisions"] for row in view["findings"][:-1]], [[n] for n in range(1, 61)])
        self.assertEqual(view["findings"][-1], finding("info", "more", "还有 2 条没列出", [], []))


class MergeListServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_member_reads_the_same_list_via_rest_and_mcp(self):
        self.enterContext(temporary_database())
        stub = Stub(self.enterContext(tempfile.TemporaryDirectory()))
        stub.answer([4317, 4318], [4320], [entry(n, "本次交付") for n in (4317, 4318)])
        source = stub.source()
        fetched = []
        snapshot = source.snapshot

        def check_connection(wanted):
            fetched.append(list(wanted))
            self.assertEqual(database_engine().pool.checkedout(), 0)
            return snapshot(fetched[-1])

        self.enterContext(patch.object(source, "snapshot", side_effect=check_connection))
        self.enterContext(patch.object(svn, "source", return_value=source))
        # Count only the questions asked by the release list.
        self.enterContext(patch("hub.commits.scan"))
        with patch.dict(os.environ, {"AIPM_TOKEN": "merge-test-admin", "AIPM_ACTOR": "admin"}):
            app = create_app()
        async with app.router.lifespan_context(app), httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1:18765",
            headers={"Authorization": "Bearer merge-test-admin"},
        ) as http:
            async def post(path, data):
                response = await http.post("/api/v1" + path, json=data)
                response.raise_for_status()
                return response.json()

            await post("/members", {"id": "zhou", "name": "周程序", "role": "member"})
            token = (await post("/members/zhou/tokens", {}))["token"]
            version = (await post("/versions", {"label": "261210热更", "kind": "hotfix"}))["version"]["id"]
            task = (await post("/items", {"title": "掉落表", "version_id": version}))["id"]
            for action, body in (("claim", {}), ("submit", {"summary": "已交付", "revisions": ["4320", "4318", "4317"]}),
                                 ("approve", {}), ("select", {})):
                await post(f"/items/{task}/{action}", body)

            http.headers["Authorization"] = "Bearer " + token
            rest = await http.get(f"/api/v1/versions/{version}/merge-list")
            self.assertEqual(rest.status_code, 200)
            self.assertEqual(rest.json()["command"], "合并r4317-4318")
            unknown = await http.get("/api/v1/versions/V-999999/merge-list")
            self.assertEqual(unknown.status_code, 404)
            self.assertEqual(unknown.json(), (await http.get("/api/v1/versions/V-999999")).json())
            async with Client(streamable_http_client("http://127.0.0.1:18765/mcp", http_client=http)) as client:
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                self.assertEqual(len(tools), 50)
                self.assertTrue(tools["get_merge_list"].annotations.read_only_hint)
                result = await client.call_tool("get_merge_list", {"version": version})
                self.assertFalse(result.is_error, result.content)
                self.assertEqual(result.structured_content, rest.json())
                missing = await client.call_tool("get_merge_list", {"version": "V-999999"})
                self.assertTrue(missing.is_error)
                self.assertIn(unknown.json()["detail"], missing.content[0].text)
            self.assertEqual(fetched, [[4317, 4318, 4320]] * 2)
            self.assertEqual(len(stub.calls()), 4)
