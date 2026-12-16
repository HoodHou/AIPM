"""The member-side hook: one local line per tool call, and never in the Agent's way. No database, no app."""

from datetime import datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch


HOOK = Path(__file__).resolve().parents[1] / "client" / "hook.py"
ALLOWED = {"t", "h", "s", "d", "n", "e", "f"}
SECRETS = ("sk-live-0123456789abcdef", "rm -rf build", "hunter2", "SELECT * FROM members", "print('body')")


def load_hook():
    spec = importlib.util.spec_from_file_location("aipm_hook", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HookCase(unittest.TestCase):
    def setUp(self):
        self.hook = load_hook()
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve() / "home"
        self.work = Path(self.tmp.name).resolve() / "work"
        self.work.mkdir()
        self.environment = {**os.environ, "AIPM_HOME": str(self.home)}

    def lines(self):
        """Every activity line written so far, parsed."""
        found = []
        for path in sorted((self.home / "activity").glob("*.jsonl")) if (self.home / "activity").is_dir() else []:
            found.extend(json.loads(line) for line in path.read_bytes().splitlines())
        return found

    def record(self, payload, host, event=""):
        """What one in-process invocation wrote."""
        before = len(self.lines())
        arguments = ["--host", host] + (["--event", event] if event else [])
        with patch.dict(os.environ, {"AIPM_HOME": str(self.home)}):
            self.assertEqual(self.hook.main(arguments, json.dumps(payload, ensure_ascii=False).encode("utf-8")), 0)
        written = self.lines()[before:]
        self.assertLessEqual(len(written), 1)
        return written[0] if written else None

    def run_hook(self, arguments, stdin, timeout=20):
        started = time.monotonic()
        done = subprocess.run(
            [sys.executable, str(HOOK), *arguments], input=stdin, env=self.environment,
            capture_output=True, timeout=timeout,
        )
        return done, time.monotonic() - started

    def claude(self, tool="Bash", tool_input=None, **extra):
        return {
            "session_id": "sess-1", "transcript_path": "C:/x/transcript.jsonl", "cwd": str(self.work),
            "permission_mode": "default", "hook_event_name": "PostToolUse", "tool_name": tool,
            "tool_input": {"command": "rm -rf build"} if tool_input is None else tool_input,
            "tool_response": {"stdout": "hunter2", "stderr": "", "interrupted": False}, **extra,
        }

    def antigravity(self, name="run_command", args=None, **extra):
        return {
            "conversationId": "conv-9", "cwd": str(self.work), "workspacePaths": [str(self.work)],
            "transcriptPath": "C:/x/t.json", "modelName": "m", "lastUserInput": "hunter2",
            "hookEventName": "PostToolUse", "stepIdx": 3,
            "toolCall": {"id": "c1", "name": name, "args": {"CommandLine": "rm -rf build"} if args is None else args},
            **extra,
        }


class Records(HookCase):
    def test_claude_code_tool_call(self):
        before = time.time()
        record = self.record(self.claude(), "claude-code", "PostToolUse")
        self.assertEqual(
            {key: record[key] for key in "hsdne"},
            {"h": "claude-code", "s": "sess-1", "d": str(self.work), "n": "Bash", "e": 0},
        )
        self.assertEqual(set(record), {"t", "h", "s", "d", "n", "e"})
        self.assertIsInstance(record["t"], float)
        self.assertTrue(before - 1 <= record["t"] <= time.time() + 1)

    def test_claude_code_edits_record_the_path_relative_to_the_working_directory(self):
        cases = {
            "Write": {"file_path": str(self.work / "src" / "a.py"), "content": "print('body')"},
            "Edit": {"file_path": str(self.work / "src" / "a.py"), "old_string": "x", "new_string": "print('body')"},
            "MultiEdit": {"file_path": str(self.work / "src" / "a.py"), "edits": [{"new_string": "print('body')"}]},
            "NotebookEdit": {"notebook_path": str(self.work / "src" / "a.py"), "new_source": "print('body')"},
        }
        for tool, tool_input in cases.items():
            with self.subTest(tool):
                record = self.record(self.claude(tool, tool_input), "claude-code", "PostToolUse")
                self.assertEqual((record["n"], record["e"], record["f"]), (tool, 0, "src/a.py"))

    def test_tools_that_do_not_write_a_file_record_no_path(self):
        read = self.record(self.claude("Read", {"file_path": str(self.work / "a.py")}), "claude-code")
        self.assertNotIn("f", read)
        todo = self.record(self.claude("TodoWrite", {"todos": [{"content": "hunter2"}]}), "claude-code")
        self.assertNotIn("f", todo)

    def test_a_path_outside_the_working_directory_stays_whole_with_forward_slashes(self):
        outside = Path(self.tmp.name).resolve() / "elsewhere" / "b.txt"
        record = self.record(self.claude("Write", {"file_path": str(outside)}), "claude-code")
        self.assertEqual(record["f"], outside.as_posix())

    def test_a_long_path_is_capped(self):
        deep = self.work.joinpath(*(["folder-with-a-long-name"] * 12), "final-name.py")
        record = self.record(self.claude("Write", {"file_path": str(deep)}), "claude-code")
        self.assertEqual(len(record["f"]), 200)
        self.assertTrue(record["f"].endswith("/final-name.py"))
        self.assertNotIn("\\", record["f"])

    def test_claude_code_failures(self):
        edit = {"file_path": str(self.work / "a.py"), "old_string": "x", "new_string": "y"}
        failures = {
            "the failure event on the command line": (self.claude("Edit", edit, error="String not found"),
                                                      "PostToolUseFailure"),
            "the failure event in the payload": (self.claude("Edit", edit, hook_event_name="PostToolUseFailure"), ""),
            "an error flag in the response": (self.claude("Edit", edit, tool_response={"is_error": True}),
                                              "PostToolUse"),
            "an error text in the response": (self.claude("Edit", edit, tool_response={"error": "denied"}),
                                              "PostToolUse"),
        }
        for name, (payload, event) in failures.items():
            with self.subTest(name):
                record = self.record(payload, "claude-code", event)
                self.assertEqual((record["n"], record["e"]), ("Edit", 1))
                self.assertNotIn("f", record)

    def test_codex_tool_calls(self):
        base = {
            "session_id": "019a-codex", "transcript_path": None, "cwd": str(self.work), "model": "gpt",
            "hook_event_name": "PostToolUse", "turn_id": "t1", "permission_mode": "default", "tool_use_id": "u1",
        }
        shell = self.record({**base, "tool_name": "Bash", "tool_input": {"command": "rm -rf build"},
                             "tool_response": '{"output":"hunter2","metadata":{"exit_code":0}}'}, "codex", "PostToolUse")
        self.assertEqual(
            {key: shell[key] for key in "hsdne"},
            {"h": "codex", "s": "019a-codex", "d": str(self.work), "n": "Bash", "e": 0},
        )
        self.assertNotIn("f", shell)

        failed = self.record({**base, "tool_name": "Bash", "tool_input": {"command": "rm -rf build"},
                              "tool_response": '{"output":"boom","metadata":{"exit_code":2}}'}, "codex", "PostToolUse")
        self.assertEqual(failed["e"], 1)

        printed = self.record({**base, "tool_name": "Bash", "tool_input": {"command": "cat settings.json"},
                               "tool_response": '{"error": "a field of the printed file", "success": false}'}, "codex")
        self.assertEqual(printed["e"], 0)

        patch_text = "*** Begin Patch\n*** Update File: src/a.py\n@@\n-old\n+print('body')\n*** End Patch\n"
        patched = self.record({**base, "tool_name": "apply_patch", "tool_input": {"command": patch_text},
                               "tool_response": "Success. Updated the following files:\nM src/a.py"}, "codex")
        self.assertEqual((patched["n"], patched["e"], patched["f"]), ("apply_patch", 0, "src/a.py"))

        refused = self.record({**base, "tool_name": "mcp__aipm__submit_task", "tool_input": {"task": "TASK-1"},
                               "tool_response": {"content": [{"type": "text", "text": "no"}], "isError": True}}, "codex")
        self.assertEqual((refused["n"], refused["e"]), ("mcp__aipm__submit_task", 1))

    def test_antigravity_tool_calls(self):
        ran = self.record(self.antigravity(error=""), "antigravity")
        self.assertEqual(
            {key: ran[key] for key in "hsdne"},
            {"h": "antigravity", "s": "conv-9", "d": str(self.work), "n": "run_command", "e": 0},
        )
        self.assertNotIn("f", ran)
        failed = self.record(self.antigravity(error="exit status 1"), "antigravity")
        self.assertEqual(failed["e"], 1)
        blank = self.record(self.antigravity(error="  "), "antigravity")
        self.assertEqual(blank["e"], 0)

        for key in ("Path", "path", "file_path", "filePath", "TargetFile", "AbsolutePath"):
            with self.subTest(key):
                args = {key: str(self.work / "docs" / "说明.md"), "Content": "print('body')", "Overwrite": True}
                written = self.record(self.antigravity("write_file", args), "antigravity")
                self.assertEqual((written["n"], written["f"]), ("write_file", "docs/说明.md"))
        edited = self.record(
            self.antigravity("edit_file", {"Path": str(self.work / "a.lua"), "Target": "x", "Replacement": "hunter2"}),
            "antigravity",
        )
        self.assertEqual(edited["f"], "a.lua")

    def test_antigravity_working_directory_falls_back_to_the_workspace(self):
        payload = self.antigravity()
        del payload["cwd"]
        self.assertEqual(self.record(payload, "antigravity")["d"], str(self.work))

    def test_only_the_allowed_keys_are_written(self):
        loaded = {
            "token": "sk-live-0123456789abcdef", "prompt": "hunter2", "api_key": "sk-live-0123456789abcdef",
            "env": {"AIPM_TOKEN": "sk-live-0123456789abcdef"},
        }
        payloads = [
            ("claude-code", self.claude("Bash", {"command": "rm -rf build", "description": "hunter2"}, **loaded)),
            ("claude-code", self.claude("Write", {"file_path": str(self.work / "a.sql"),
                                                  "content": "SELECT * FROM members"}, **loaded)),
            ("codex", {"session_id": "s", "cwd": str(self.work), "tool_name": "apply_patch", **loaded, "tool_input": {
                "command": "*** Begin Patch\n*** Add File: a.py\n+print('body')\n+sk-live-0123456789abcdef\n"}}),
            ("antigravity", self.antigravity("write_file", {"Path": str(self.work / "b.py"),
                                                            "Content": "print('body')"}, **loaded)),
        ]
        for host, payload in payloads:
            self.assertIsNotNone(self.record(payload, host))
        written = self.lines()
        self.assertEqual(len(written), 4)
        for record in written:
            self.assertLessEqual(set(record), ALLOWED)
        text = b"".join(path.read_bytes() for path in (self.home / "activity").iterdir()).decode("utf-8")
        for secret in SECRETS:
            self.assertNotIn(secret, text)
        self.assertEqual([record.get("f") for record in written], [None, "a.sql", "a.py", "b.py"])

    def test_a_line_is_at_most_one_kilobyte(self):
        folder = self.work.joinpath(*(["很长的中文目录名字"] * 30))
        payload = self.claude("Write", {"file_path": str(folder / ("文件" * 150 + ".md"))})
        payload.update(cwd=str(folder), session_id="会话" * 200, tool_name="Write" + "写" * 200)
        self.record(payload, "claude-code")
        (line,) = (self.home / "activity").glob("*.jsonl").__next__().read_bytes().splitlines(keepends=True)
        self.assertLessEqual(len(line), 1024)
        record = json.loads(line)
        self.assertEqual((record["h"], record["e"]), ("claude-code", 0))
        self.assertTrue(str(folder).startswith(record["d"]))
        self.assertLessEqual(len(record["n"]), 80)

    def test_events_that_are_not_a_finished_tool_call_write_nothing(self):
        self.assertIsNone(self.record(self.claude(), "claude-code", "Stop"))
        self.assertIsNone(self.record(self.claude(hook_event_name="PreToolUse"), "claude-code"))
        self.assertIsNone(self.record({"session_id": "s", "cwd": str(self.work)}, "claude-code", "PostToolUse"))
        self.assertIsNone(self.record(self.claude(), "some-other-host"))
        self.assertFalse((self.home / "activity").exists())

    def test_the_file_is_named_after_the_local_date(self):
        earlier = datetime.now().strftime("%Y%m%d")
        self.record(self.claude(), "claude-code")
        later = datetime.now().strftime("%Y%m%d")
        (written,) = (self.home / "activity").iterdir()
        self.assertIn(written.name, {f"{earlier}.jsonl", f"{later}.jsonl"})


class Housekeeping(HookCase):
    def test_files_older_than_one_week_go_when_a_new_day_starts(self):
        activity = self.home / "activity"
        activity.mkdir(parents=True)
        today = datetime.now().date()
        name = lambda days: f"{(today - timedelta(days=days)).strftime('%Y%m%d')}.jsonl"  # noqa: E731
        for days in (1, 6, 7, 8, 40):
            (activity / name(days)).write_text("{}\n", encoding="utf-8")
        (activity / "notes.txt").write_text("keep", encoding="utf-8")
        (activity / "19990101.jsonl.bak").write_text("keep", encoding="utf-8")
        (self.home / "token").write_text("keep", encoding="utf-8")
        (self.home / "19990101.jsonl").write_text("keep", encoding="utf-8")

        self.record(self.claude(), "claude-code")

        self.assertEqual(
            sorted(path.name for path in activity.iterdir()),
            sorted([name(0), name(1), name(6), name(7), "notes.txt", "19990101.jsonl.bak"]),
        )
        self.assertEqual(sorted(path.name for path in self.home.iterdir()), ["19990101.jsonl", "activity", "token"])

    def test_an_existing_day_file_is_appended_to_without_pruning(self):
        activity = self.home / "activity"
        activity.mkdir(parents=True)
        old = activity / "20000101.jsonl"
        old.write_text("{}\n", encoding="utf-8")
        self.record(self.claude(), "claude-code")
        self.assertFalse(old.exists())
        old.write_text("{}\n", encoding="utf-8")
        self.record(self.claude(), "claude-code")
        self.assertTrue(old.exists())
        self.assertEqual(len(self.lines()), 3)


class AsTheHostRunsIt(HookCase):
    def test_each_host_gets_the_output_it_expects(self):
        payloads = {
            "claude-code": (["--host", "claude-code", "--event", "PostToolUse"], self.claude(), b""),
            "codex": (["--host", "codex", "--event", "PostToolUse"], self.claude(), b""),
            "antigravity": (["--host", "antigravity"], self.antigravity(), b"{}"),
        }
        for host, (arguments, payload, expected) in payloads.items():
            with self.subTest(host):
                done, elapsed = self.run_hook(arguments, json.dumps(payload).encode("utf-8"))
                self.assertEqual((done.returncode, done.stdout.strip(), done.stderr), (0, expected, b""))
                self.assertLess(elapsed, 5)
        self.assertEqual([record["h"] for record in self.lines()], ["claude-code", "codex", "antigravity"])

    def test_garbage_exits_zero_in_silence_and_writes_nothing(self):
        good = json.dumps(self.claude()).encode("utf-8")
        blocked = Path(self.tmp.name) / "a-file"
        blocked.write_text("x", encoding="utf-8")
        cases = {
            "bad json": (["--host", "claude-code"], b"{not json", {}),
            "empty stdin": (["--host", "claude-code"], b"", {}),
            "not an object": (["--host", "claude-code"], b"[1, 2]", {}),
            "invalid bytes": (["--host", "claude-code"], b"\xff\xfe\x00{", {}),
            "over a megabyte": (["--host", "claude-code"], json.dumps(self.claude("Write", {
                "file_path": str(self.work / "big.txt"), "content": "x" * (1024 * 1024)})).encode("utf-8"), {}),
            "unknown host": (["--host", "emacs"], good, {}),
            "no host": ([], good, {}),
            "broken arguments": (["--bogus", "-h", "--host"], good, {}),
            "home is a file": (["--host", "claude-code"], good, {"AIPM_HOME": str(blocked)}),
        }
        for name, (arguments, stdin, extra) in cases.items():
            with self.subTest(name):
                self.environment = {**os.environ, "AIPM_HOME": str(self.home), **extra}
                done, elapsed = self.run_hook(arguments, stdin)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""))
                self.assertLess(elapsed, 5)
        self.assertFalse(self.home.exists())

    def test_antigravity_gets_its_object_even_for_garbage(self):
        done, _ = self.run_hook(["--host", "antigravity"], b"{not json")
        self.assertEqual((done.returncode, done.stdout.strip(), done.stderr), (0, b"{}", b""))
        self.assertFalse(self.home.exists())

    def test_a_host_that_never_closes_stdin_does_not_hang_the_hook(self):
        started = time.monotonic()
        process = subprocess.Popen(
            [sys.executable, str(HOOK), "--host", "claude-code"], env=self.environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            self.assertEqual(process.wait(15), 0)
            self.assertLess(time.monotonic() - started, self.hook.BUDGET + 4)
            self.assertEqual((process.stdout.read(), process.stderr.read()), (b"", b""))
        finally:
            process.kill()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()

    def test_parallel_hook_processes_leave_only_whole_lines(self):
        payload = json.dumps(self.claude("Write", {"file_path": str(self.work / "a.py")})).encode("utf-8")
        running = []
        for index in range(12):
            process = subprocess.Popen(
                [sys.executable, str(HOOK), "--host", "claude-code", "--event", "PostToolUse"],
                env=self.environment, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            running.append(process)
        for process in running:
            process.stdin.write(payload)
            process.stdin.close()
        self.assertEqual([process.wait(30) for process in running], [0] * 12)
        written = self.lines()
        self.assertEqual(len(written), 12)
        self.assertEqual({record["f"] for record in written}, {"a.py"})

    def test_parallel_appends_neither_lose_nor_tear_lines(self):
        script = (
            "import importlib.util, sys\n"
            "spec = importlib.util.spec_from_file_location('aipm_hook', sys.argv[1])\n"
            "hook = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(hook)\n"
            "for index in range(int(sys.argv[4])):\n"
            "    hook.append(sys.argv[2], {'t': index, 'h': 'codex', 's': sys.argv[3], 'd': 'x' * 400, 'n': 'Bash', 'e': 0})\n"
        )
        workers, each = 6, 80
        running = [
            subprocess.Popen([sys.executable, "-c", script, str(HOOK), str(self.home), f"w{worker}", str(each)])
            for worker in range(workers)
        ]
        self.assertEqual([process.wait(60) for process in running], [0] * workers)
        raw = b"".join(path.read_bytes() for path in (self.home / "activity").iterdir())
        self.assertTrue(raw.endswith(b"\n"))
        records = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(len(records), workers * each)
        self.assertEqual(
            {(record["s"], record["t"]) for record in records},
            {(f"w{worker}", index) for worker in range(workers) for index in range(each)},
        )


if __name__ == "__main__":
    unittest.main()
