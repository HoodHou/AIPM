"""Cold-start regression tests through the installed launcher and real stdio pipes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from hub import releases


CLIENT = Path(__file__).resolve().parents[1] / "client"
PAYLOAD = (CLIENT / "aipm.py").read_bytes()
HOOK = (CLIENT / "hook.py").read_bytes()
LATER_HOOK = HOOK + b"\n# a later hook\n"
HOSTS = ("claude-code", "codex", "antigravity")
VERSION_RE = re.compile(rb'(?m)^VERSION = "([0-9]+\.[0-9]+\.[0-9]+)"(?=\r?$)')
CLIENT_VERSION = VERSION_RE.search(PAYLOAD).group(1).decode("ascii")


def bump(version, *, minor=0, patch=0):
    major, cur_minor, cur_patch = (int(part) for part in version.split("."))
    return f"{major}.{cur_minor + minor}.{cur_patch + patch}"


class Distribution(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, body, content_type="application/json", **headers):
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.downloads.append((self.path, self.headers.get("Authorization")))
        manifest = self.server.manifest
        if not self.server.online:
            self.respond(503, b"{}")
        elif self.path == "/client/manifest.json":
            self.respond(200, json.dumps(manifest).encode())
        elif self.path == manifest["path"]:
            if self.server.redirect:
                self.respond(302, b"", Location="/untrusted")
            else:
                self.respond(200, self.server.payload, "application/octet-stream")
        elif self.path == "/client/hook.py" and self.server.hook is not None:
            if self.server.redirect:
                self.respond(302, b"", Location="/untrusted")
            else:
                self.respond(200, self.server.hook, "application/octet-stream")
        else:
            self.respond(404, b"{}")

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/mcp" or self.headers.get("Authorization") != "Bearer test-token":
            self.respond(401, b"{}")
            return
        result = {"agent": self.headers["User-Agent"]}
        if request.get("method") == "tools/list":
            result = {"tools": [{"name": "who", "description": "谁在调用。", "annotations": {"readOnlyHint": True},
                                 "inputSchema": {"type": "object", "properties": {"task": {"type": "string"}}}}]}
        elif request.get("method") == "tools/call":
            seen = {"agent": self.headers.get("AIPM-Agent"), "client": self.headers["User-Agent"],
                    "arguments": request["params"]["arguments"]}
            result = {"content": [], "structuredContent": seen, "isError": False}
        body = {"jsonrpc": "2.0", "id": request.get("id"), "result": result}
        self.respond(200, json.dumps(body).encode())


class LauncherCase(unittest.TestCase):
    """A fake platform publishing the client, and a temporary home to install into."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Distribution)
        self.server.online = True
        self.server.redirect = False
        self.server.downloads = []
        self.server.hook = None  # an older platform: no hook in the manifest, none to download
        self.hook_fields = {}
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.addCleanup(self.close_server)
        self.home = Path(self.tmp.name).resolve() / "home"
        self.installed = self.home / "launcher.py"
        self.environment = {
            **os.environ,
            "AIPM_URL": f"http://127.0.0.1:{self.server.server_port}",
            "AIPM_HOME": str(self.home),
            "AIPM_TOKEN": "test-token",
        }
        self.publish(CLIENT_VERSION)

    def close_server(self):
        self.server.shutdown()
        self.thread.join(3)
        self.server.server_close()

    def publish(self, version):
        data, count = VERSION_RE.subn(f'VERSION = "{version}"'.encode("ascii"), PAYLOAD)
        self.assertEqual(count, 1)
        digest = hashlib.sha256(data).hexdigest()
        self.server.payload = data
        self.server.manifest = {
            "version": version, "sha256": digest, "size": len(data),
            "path": f"/client/releases/{digest}/aipm.py", **self.hook_fields,
        }

    def publish_hook(self, data, served=None):
        """The platform announces `data` as its hook and serves `served` (the same bytes unless told otherwise)."""
        self.hook_fields = {"hook_sha256": hashlib.sha256(data).hexdigest(), "hook_size": len(data)}
        self.server.manifest.update(self.hook_fields)
        self.server.hook = data if served is None else served

    def command(self, name, launcher=None, *arguments):
        return subprocess.run(
            [sys.executable, str(launcher or self.installed), name, *arguments],
            env=self.environment, capture_output=True, text=True, timeout=12,
        )

    def hook_downloads(self):
        return [path for path, _ in self.server.downloads if path == "/client/hook.py"]

    def install(self):
        installed = self.command("install", CLIENT / "launcher.py")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(Path(installed.stdout.strip()), self.installed)

    @contextmanager
    def session(self):
        process = subprocess.Popen(
            [sys.executable, str(self.installed), "mcp"],
            env=self.environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            yield process
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()

    def agent(self, process):
        process.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        process.stdin.flush()
        with ThreadPoolExecutor(1) as executor:
            try:
                line = executor.submit(process.stdout.readline).result(timeout=5)
            except TimeoutError:
                process.kill()
                raise
        return json.loads(line)["result"]["agent"]


class ColdStartTest(LauncherCase):
    def test_existing_session_pins_release_and_new_process_upgrades(self):
        self.install()
        upgraded = bump(CLIENT_VERSION, patch=1)
        with self.session() as old:
            self.assertEqual(self.agent(old), f"aipm/{CLIENT_VERSION}")
            self.publish(upgraded)
            with self.session() as new:
                self.assertEqual(self.agent(new), f"aipm/{upgraded}")
            self.assertEqual(self.agent(old), f"aipm/{CLIENT_VERSION}")
        self.assertTrue(all(auth is None for _, auth in self.server.downloads))

    def test_offline_first_install_and_fallback_after_install(self):
        self.server.online = False
        first = self.command("install", CLIENT / "launcher.py")
        self.assertNotEqual(first.returncode, 0)
        self.assertFalse(self.installed.exists())
        self.server.online = True
        self.install()
        self.server.online = False
        offline = self.command("version")
        self.assertEqual(offline.stdout.strip(), CLIENT_VERSION)
        self.assertIn("using cached", offline.stderr)
        self.environment["AIPM_URL"] = self.environment["AIPM_URL"].replace("127.0.0.1", "localhost")
        self.assertNotEqual(self.command("version").returncode, 0)

    def test_invalid_payload_redirect_and_origin_fall_back(self):
        self.install()
        upgraded = bump(CLIENT_VERSION, patch=1)
        self.publish(upgraded)
        self.server.payload = b"invalid".ljust(len(self.server.payload), b" ")
        invalid = self.command("version")
        self.assertEqual(invalid.stdout.strip(), CLIENT_VERSION)
        self.assertIn("SHA-256 mismatch", invalid.stderr)
        self.publish(upgraded)
        self.server.redirect = True
        self.assertEqual(self.command("version").stdout.strip(), CLIENT_VERSION)
        self.assertNotIn("/untrusted", [path for path, _ in self.server.downloads])
        self.server.manifest["path"] = "https://elsewhere.invalid/aipm.py"
        self.assertIn("Invalid release path", self.command("version").stderr)

    def test_concurrent_starts_pin_highest_version_and_reject_republication(self):
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _: self.install(), range(4)))
        higher = bump(CLIENT_VERSION, minor=10)
        lower = bump(CLIENT_VERSION, minor=2)
        self.publish(higher)
        with ThreadPoolExecutor(4) as pool:
            values = list(pool.map(lambda _: self.command("version").stdout.strip(), range(4)))
        self.assertEqual(values, [higher] * 4)
        self.publish(lower)
        stale = self.command("version")
        self.assertEqual(stale.stdout.strip(), higher)
        self.assertIn("older release", stale.stderr)
        self.publish(higher)
        self.server.manifest["sha256"] = "0" * 64
        self.server.manifest["path"] = f"/client/releases/{'0' * 64}/aipm.py"
        self.assertIn("changed existing release", self.command("version").stderr)

    def test_install_waits_out_a_briefly_held_launcher(self):
        self.install()
        newer = Path(self.tmp.name) / "newer.py"
        newer.write_bytes((CLIENT / "launcher.py").read_bytes() + b"\n# a later launcher\n")
        # Windows refuses to replace a file while another process has it open; a racing installer
        # or a virus scanner holds the launcher like this for a moment.
        held = open(self.installed, "rb")
        self.addCleanup(held.close)
        release = threading.Timer(0.6, held.close)
        release.start()
        self.addCleanup(release.join)
        installed = self.command("install", newer)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(self.installed.read_bytes(), newer.read_bytes())
        self.assertEqual(list(self.home.glob("tmp*")), [])

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to replace an open file")
    def test_install_gives_up_on_a_launcher_that_stays_held(self):
        self.install()
        original = self.installed.read_bytes()
        newer = Path(self.tmp.name) / "newer.py"
        newer.write_bytes(original + b"\n# a later launcher\n")
        with open(self.installed, "rb"):
            refused = self.command("install", newer)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("launcher.py", refused.stderr)
        self.assertEqual(self.installed.read_bytes(), original)
        self.assertEqual(list(self.home.glob("tmp*")), [])

    def test_repair_damaged_cache_requires_verified_download(self):
        self.install()
        cached, = (self.home / "releases").rglob("*.py")
        cached.write_bytes(b"corrupted")
        self.server.online = False
        self.assertNotEqual(self.command("version").returncode, 0)
        self.server.online = True
        self.assertEqual(self.command("version").stdout.strip(), CLIENT_VERSION)
        self.assertEqual(cached.read_bytes(), self.server.payload)

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to rename a directory with an open file")
    def test_release_directory_rename_waits_out_a_held_file(self):
        # The first start renames a freshly written release into place; a scanner may still be reading it.
        patiently = runpy.run_path(str(CLIENT / "launcher.py"), run_name="launcher")["patiently"]
        staged, destination = Path(self.tmp.name, "staged"), Path(self.tmp.name, "1.2.3")
        staged.mkdir()
        (staged / "release.py").write_bytes(b"VERSION = '1.2.3'\n")
        held = open(staged / "release.py", "rb")
        self.addCleanup(held.close)
        release = threading.Timer(0.3, held.close)
        release.start()
        self.addCleanup(release.join)
        patiently(lambda: staged.rename(destination), destination.is_dir)
        self.assertEqual([path.name for path in destination.iterdir()], ["release.py"])


class HookDistributionTest(LauncherCase):
    """The hook travels with the client: published with a hash, installed verified, refreshed at a start."""

    def start_once(self):
        """Start the bridge, have one request answered, end the session; returns what it wrote to stderr."""
        process = subprocess.Popen(
            [sys.executable, str(self.installed), "mcp"], env=self.environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        out, err = process.communicate(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n', timeout=15)
        self.assertEqual(process.returncode, 0, err)
        self.assertEqual(json.loads(out)["result"]["agent"], f"aipm/{CLIENT_VERSION}")
        return err

    def test_install_writes_the_verified_hook(self):
        self.publish_hook(HOOK)
        installed = self.command("install", CLIENT / "launcher.py")
        self.assertEqual((installed.returncode, installed.stderr), (0, ""))
        self.assertEqual(Path(installed.stdout.strip()), self.installed)
        self.assertEqual((self.home / "hook.py").read_bytes(), HOOK)
        self.assertEqual(list(self.home.glob("tmp*")), [])
        self.assertTrue(all(auth is None for _, auth in self.server.downloads))
        # Nothing to fetch when the installed hook already is the published one.
        before = len(self.hook_downloads())
        self.install()
        self.assertEqual(len(self.hook_downloads()), before)

    def test_tampered_hook_is_refused_and_an_installed_one_stays(self):
        tampered = HOOK[:-1] + bytes([HOOK[-1] ^ 1])
        self.publish_hook(HOOK, served=tampered)
        first = self.command("install", CLIENT / "launcher.py")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stderr.splitlines(), ["aipm: hook.py was not installed (Hook SHA-256 mismatch)"])
        self.assertFalse((self.home / "hook.py").exists())
        self.assertTrue(self.installed.is_file())

        self.publish_hook(HOOK)
        self.install()
        refusals = {
            "other bytes of the right length": (LATER_HOOK, LATER_HOOK[:-1] + b"!", "Hook SHA-256 mismatch"),
            "a longer file": (LATER_HOOK, LATER_HOOK + b"import os\n", "exceeds its size limit"),
            "a shorter file": (LATER_HOOK, HOOK, "Hook SHA-256 mismatch"),
            "bytes that are not Python": (b"def broken(:\n", None, "line 1"),
            "a hash that is not one": (LATER_HOOK, None, "Invalid hook digest"),
        }
        for name, (announced, served, reason) in refusals.items():
            with self.subTest(name):
                self.publish_hook(announced, served)
                if name == "a hash that is not one":
                    self.server.manifest["hook_sha256"] = "../" + "0" * 61
                refused = self.command("install", CLIENT / "launcher.py")
                self.assertEqual(refused.returncode, 0, refused.stderr)
                (line,) = refused.stderr.splitlines()
                self.assertTrue(line.startswith("aipm: hook.py was not updated ("), line)
                self.assertIn(reason, line)
                self.assertEqual((self.home / "hook.py").read_bytes(), HOOK)
                self.assertEqual(list(self.home.glob("tmp*")), [])
        self.publish_hook(LATER_HOOK)
        self.server.redirect = True  # the client is already cached, so only the hook is downloaded
        redirected = self.command("install", CLIENT / "launcher.py")
        self.assertEqual(redirected.returncode, 0, redirected.stderr)
        self.assertEqual((self.home / "hook.py").read_bytes(), HOOK)
        self.assertNotIn("/untrusted", [path for path, _ in self.server.downloads])

    def test_platform_without_a_hook_still_installs_and_runs(self):
        installed = self.command("install", CLIENT / "launcher.py")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(installed.stderr.splitlines(), ["aipm: hook.py was not installed (this platform does not publish one)"])
        self.assertFalse((self.home / "hook.py").exists())
        with self.session() as process:
            self.assertEqual(self.agent(process), f"aipm/{CLIENT_VERSION}")
        self.assertEqual(self.hook_downloads(), [])
        refused = self.command("hook-config", None, "--host", "codex")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("is not installed", refused.stderr)
        self.assertEqual(refused.stdout, "")

    def test_start_refreshes_an_installed_hook_and_never_installs_one(self):
        self.publish_hook(HOOK)
        self.install()
        self.publish_hook(LATER_HOOK)
        self.assertEqual(self.command("version").stdout.strip(), CLIENT_VERSION)
        self.assertEqual((self.home / "hook.py").read_bytes(), HOOK)  # only a start of the bridge refreshes
        self.assertEqual(self.start_once(), b"")
        self.assertEqual((self.home / "hook.py").read_bytes(), LATER_HOOK)
        self.assertEqual(list(self.home.glob("tmp*")), [])

        (self.home / "hook.py").unlink()
        before = len(self.hook_downloads())
        with self.session() as process:
            self.assertEqual(self.agent(process), f"aipm/{CLIENT_VERSION}")
        self.assertFalse((self.home / "hook.py").exists())
        self.assertEqual(len(self.hook_downloads()), before)

    def test_start_survives_a_hook_that_cannot_be_refreshed(self):
        self.publish_hook(HOOK)
        self.install()
        troubles = {
            "tampered": lambda: self.publish_hook(LATER_HOOK, served=LATER_HOOK[:-1] + b"!"),
            "gone from the platform": lambda: (self.publish_hook(LATER_HOOK), setattr(self.server, "hook", None)),
            "no longer published": lambda: (self.hook_fields.clear(), self.publish(CLIENT_VERSION)),
        }
        for name, trouble in troubles.items():
            with self.subTest(name):
                trouble()
                self.assertEqual(self.start_once(), b"")
                self.assertEqual((self.home / "hook.py").read_bytes(), HOOK)

    def test_hook_config_prints_each_host_its_settings(self):
        self.publish_hook(HOOK)
        self.install()
        self.server.online = False  # printing needs no platform
        seen = len(self.server.downloads)
        python, script = Path(sys.executable).as_posix(), (self.home / "hook.py").as_posix()
        bare = re.fullmatch(r"[A-Za-z0-9_./:-]+", python) is not None  # the interpreter needs no quotes
        places = {
            "claude-code": (".claude/settings.local.json", "~/.claude/settings.json"),
            "codex": (".codex/hooks.json", "~/.codex/hooks.json"),
            "antigravity": (".agents/hooks.json", "~/.gemini/config/hooks.json"),
        }
        commands = {}
        for host in HOSTS:
            with self.subTest(host):
                printed = self.command("hook-config", None, "--host", host)
                self.assertEqual(printed.returncode, 0, printed.stderr)
                config = json.loads(printed.stdout)
                (line,) = printed.stderr.splitlines()
                for place in places[host]:
                    self.assertIn(place, line)
                if host == "antigravity":
                    self.assertEqual(list(config), ["aipm-activity"])
                    events = config["aipm-activity"]
                    self.assertEqual(list(events), ["PostToolUse"])
                else:
                    self.assertEqual(list(config), ["hooks"])
                    events = config["hooks"]
                    self.assertEqual(
                        list(events), ["PostToolUse", "PostToolUseFailure"] if host == "claude-code" else ["PostToolUse"]
                    )
                for event, entries in events.items():
                    (entry,) = entries
                    self.assertEqual(entry["matcher"], "*")
                    (handler,) = entry["hooks"]
                    self.assertEqual(handler["type"], "command")
                    self.assertEqual(handler.get("timeout"), None if host == "claude-code" else 5)
                    expected = f'{python if bare else chr(34) + python + chr(34)} "{script}" --host {host}'
                    if host != "antigravity":
                        expected += f" --event {event}"
                    self.assertEqual(handler["command"], expected)
                    words = shlex.split(handler["command"])
                    for word in words[:2]:
                        self.assertTrue(Path(word).is_absolute(), word)
                        self.assertNotIn("\\", word)
                        self.assertTrue(Path(word).is_file(), word)
                    commands.setdefault(host, handler["command"])  # the first event: a call that worked
        self.assertEqual(len(self.server.downloads), seen)

        missing = self.command("hook-config")
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(missing.stdout, "")
        unknown = self.command("hook-config", None, "--host", "emacs")
        self.assertNotEqual(unknown.returncode, 0)

        # Each printed command, run by this machine's shell the way a host would, records the call.
        work = Path(self.tmp.name).resolve() / "work"
        work.mkdir()
        payloads = {
            "claude-code": {"session_id": "s", "cwd": str(work), "tool_name": "Edit",
                            "tool_input": {"file_path": str(work / "a.py")}},
            "codex": {"session_id": "s", "cwd": str(work), "tool_name": "Bash", "tool_input": {"command": "dir"}},
            "antigravity": {"conversationId": "c", "cwd": str(work), "hookEventName": "PostToolUse",
                            "toolCall": {"name": "write_file", "args": {"Path": str(work / "b.py")}}},
        }
        shells = {"the default shell": None}
        if os.name == "nt":
            shells["cmd without outer quotes"] = lambda command: f"cmd.exe /c {command}"
            if bare and shutil.which("powershell"):
                shells["PowerShell"] = lambda command: ["powershell", "-NoProfile", "-Command", command]
        expected = [("claude-code", "Edit", "a.py"), ("codex", "Bash", None), ("antigravity", "write_file", "b.py")]
        for name, wrap in shells.items():
            if not bare and name != "the default shell":
                continue  # a quoted interpreter only runs where the shell strips the quotes
            with self.subTest(name):
                for host, command in commands.items():
                    done = subprocess.run(
                        command if wrap is None else wrap(command), shell=wrap is None,
                        input=json.dumps(payloads[host]).encode(), env=self.environment, capture_output=True, timeout=30,
                    )
                    self.assertEqual((done.returncode, done.stdout.strip(), done.stderr),
                                     (0, b"{}" if host == "antigravity" else b"", b""))
                (day,) = (self.home / "activity").iterdir()
                records = [json.loads(line) for line in day.read_bytes().splitlines()]
                self.assertEqual([(record["h"], record["n"], record.get("f")) for record in records], expected)
                day.unlink()

    def test_hook_config_quotes_an_interpreter_path_only_when_it_must(self):
        launcher = runpy.run_path(str(CLIENT / "launcher.py"), run_name="launcher")
        home = Path(self.tmp.name).resolve() / "家 目录"
        script = (home / "hook.py").as_posix()
        spaced = os.path.abspath("Program Files/Python 3/python.exe")
        with patch.object(sys, "executable", spaced):
            command = launcher["hook_config"](home, "antigravity")["aipm-activity"]["PostToolUse"][0]["hooks"][0]["command"]
        self.assertEqual(command, f'"{Path(spaced).as_posix()}" "{script}" --host antigravity')
        self.assertEqual(shlex.split(command)[:2], [Path(spaced).as_posix(), script])
        plain = os.path.abspath("tools/python.exe")
        if re.fullmatch(r"[A-Za-z0-9_./:-]+", Path(plain).as_posix()):
            with patch.object(sys, "executable", plain):
                command = launcher["hook_config"](home, "codex")["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
            self.assertEqual(command, f'{Path(plain).as_posix()} "{script}" --host codex --event PostToolUse')
        for rewritten in ("C:/tools/py$HOME/python.exe", "C:/tools/%TEMP%/python.exe", 'C:/to"ols/python.exe', ""):
            with self.subTest(rewritten), patch.object(sys, "executable", rewritten):
                with self.assertRaises(ValueError):
                    launcher["hook_config"](home, "codex")


class PublishedHookTest(unittest.TestCase):
    """What the platform says about the hook: its hash and size in the manifest, its bytes at /client/hook.py."""

    def test_manifest_carries_the_hook_hash(self):
        payload, manifest = releases.read_release()
        self.assertEqual(payload, PAYLOAD)
        self.assertEqual(manifest["hook_sha256"], hashlib.sha256(HOOK).hexdigest())
        self.assertEqual(manifest["hook_size"], len(HOOK))
        self.assertLessEqual(len(json.dumps(manifest)), 4096)  # the launcher reads no more of a manifest
        served = releases.client_hook()
        self.assertEqual(served.body, HOOK)
        self.assertEqual(served.headers["cache-control"], "no-store")

    def test_a_missing_or_oversized_hook_leaves_the_client_manifest_whole(self):
        with TemporaryDirectory() as directory:
            for name, content in (("missing", None), ("empty", b""), ("oversized", b"#" * (releases.MAX_PAYLOAD + 1))):
                with self.subTest(name):
                    if content is not None:
                        Path(directory, "hook.py").write_bytes(content)
                    with patch.object(releases, "CLIENT_DIR", Path(directory)), \
                            patch.dict(os.environ, {"AIPM_CLIENT_FILE": str(CLIENT / "aipm.py")}):
                        payload, manifest = releases.read_release()
                        self.assertEqual(payload, PAYLOAD)
                        self.assertEqual(sorted(manifest), ["path", "sha256", "size", "version"])
                        self.assertEqual(manifest["version"], CLIENT_VERSION)
                        with self.assertRaises(HTTPException) as refused:
                            releases.client_hook()
                        self.assertEqual(refused.exception.status_code, 503)


class CommandLineTest(LauncherCase):
    """`tools` and `call` typed in a terminal: no Agent configuration there to supply the address or the token."""

    def typed(self, *words, drop=("AIPM_URL", "AIPM_TOKEN"), command=None, stdin=None, **more):
        environment = {key: value for key, value in self.environment.items() if key not in drop}
        environment.pop("SSL_CERT_FILE", None)
        # Whatever a command falls back to when it is told no folder, it is not this machine's own one.
        nowhere = Path(self.tmp.name) / "nobody"
        nowhere.mkdir(exist_ok=True)
        environment.update({"HOME": str(nowhere), "USERPROFILE": str(nowhere)}, **more)
        return subprocess.run(
            [*(command or [sys.executable, str(self.installed)]), *words],
            env=environment, stdin=stdin, capture_output=True, timeout=12,
        )

    def test_install_remembers_the_platform_and_leaves_a_short_command(self):
        self.install()
        self.assertEqual((self.home / "url").read_text(encoding="ascii").strip(), self.environment["AIPM_URL"])
        (self.home / "token").write_text("test-token\n", encoding="utf-8")
        short = self.home / ("aipm.cmd" if os.name == "nt" else "aipm")
        self.assertTrue(short.is_file())

        # 终端里没有 Agent 配置给的那些变量：地址用安装时记下的，令牌用放在同一个目录里的。
        listed = self.typed("tools", command=[str(short)])
        self.assertEqual((listed.returncode, listed.stderr), (0, b""), listed.stderr)
        self.assertEqual(listed.stdout.decode("utf-8"), "who  只读  谁在调用\n")
        called = self.typed("call", "who", "task=TASK-饭", "--as", "nightly", "--pick", "agent,arguments.task,client")
        self.assertEqual(called.returncode, 0, called.stderr)
        self.assertEqual(json.loads(called.stdout), {
            "agent": "cli/nightly", "arguments.task": "TASK-饭", "client": f"aipm/{CLIENT_VERSION}",
        })

    def test_the_short_command_belongs_to_the_folder_it_is_in(self):
        self.install()
        (self.home / "token").write_text("test-token\n", encoding="utf-8")
        short = self.home / ("aipm.cmd" if os.name == "nt" else "aipm")
        told_nothing = ("AIPM_URL", "AIPM_TOKEN", "AIPM_HOME")
        # 没设 AIPM_HOME：用短命令自己所在的这一份，不去默认目录找地址和令牌。
        listed = self.typed("tools", command=[str(short)], drop=told_nothing)
        self.assertEqual((listed.returncode, listed.stderr), (0, b""), listed.stderr)
        self.assertEqual(listed.stdout.decode("utf-8"), "who  只读  谁在调用\n")
        # AIPM_HOME 指着别处（比如全局设成了另一个环境）：短命令仍然是它自己这一份。
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        elsewhere = self.typed("tools", command=[str(short)], drop=told_nothing, AIPM_HOME=str(other))
        self.assertEqual((elsewhere.returncode, elsewhere.stderr), (0, b""), elsewhere.stderr)
        self.assertEqual(list(other.iterdir()), [])
        # 直接用 python 调装好的入口（PowerShell 里的写法）也认它所在的目录。
        direct = self.typed("tools", drop=told_nothing)
        self.assertEqual((direct.returncode, direct.stderr), (0, b""), direct.stderr)

    def test_the_short_command_names_its_folder_on_both_systems(self):
        launcher = runpy.run_path(str(CLIENT / "launcher.py"), run_name="launcher")
        home = Path(self.tmp.name) / "预览 home"
        self.assertEqual(launcher["command_lines"](False, "/usr/bin/python3", home), (
            "#!/bin/sh", f'AIPM_HOME="{home}" exec "/usr/bin/python3" "{home / "launcher.py"}" "$@"',
        ))
        windows = launcher["command_lines"](True, r"C:\Python312\python.exe", home)
        self.assertEqual(windows, ("@setlocal", '@set "AIPM_HOME=%~dp0"', r'@"C:\Python312\python.exe" "%~dp0launcher.py" %*'))
        # Windows 上除了 Python 的路径，文件里没有写死的路径：接入目录带中文也不进这个文件。
        self.assertNotIn("预览", "".join(windows))
        # 仓库里这一份入口没有装过，不把自己所在的目录当成接入目录。
        self.assertIsNone(launcher["own_home"]())

    @unittest.skipIf(os.name == "nt", "needs a pseudo-terminal")
    def test_typed_with_nothing_after_it_says_what_can_be_typed(self):
        import pty

        self.install()  # no token in the folder yet: what to type is shown all the same
        terminal, keyboard = pty.openpty()
        try:
            shown = self.typed(command=[str(self.home / "aipm")], stdin=keyboard, drop=("AIPM_URL", "AIPM_TOKEN", "AIPM_HOME"))
        finally:
            os.close(terminal)
            os.close(keyboard)
        self.assertEqual((shown.returncode, shown.stderr), (0, b""), shown.stderr)
        self.assertTrue(shown.stdout.decode("utf-8").startswith("用法："))
        # 顺手敲 --help 或 -h 看到的是同一份，不是入口自己的参数说明。
        for flag in ("--help", "-h"):
            asked = self.typed(flag, command=[str(self.home / "aipm")], drop=("AIPM_URL", "AIPM_TOKEN", "AIPM_HOME"))
            self.assertEqual((asked.returncode, asked.stderr), (0, b""), asked.stderr)
            self.assertEqual(asked.stdout.decode("utf-8").replace("\r\n", "\n"), shown.stdout.decode("utf-8").replace("\r\n", "\n"))
        self.assertIn("also: install | version | hook-config --host <host> | mcp", shown.stdout.decode("utf-8"))
        # 入口自己的参数说明还在：问具体命令时给。
        self.assertIn("usage:", self.command("install", None, "--help").stdout)
        # 这个目录里什么都没装过、平台又连不上：给入口自己的命令，并说出原因。
        bare = Path(self.tmp.name) / "never-installed"
        bare.mkdir()
        self.server.online = False
        unreached = self.typed("--help", command=[sys.executable, str(CLIENT / "launcher.py")], drop=("AIPM_TOKEN", "AIPM_HOME"), AIPM_HOME=str(bare))
        self.assertEqual(unreached.returncode, 0, unreached.stderr)
        self.assertIn(b"usage:", unreached.stdout)
        self.assertIn(b"aipm: No verified client is available", unreached.stderr)
        # Agent 宿主不带参数启动时给的是管道：照旧是一个会话。
        process = subprocess.Popen(
            [sys.executable, str(self.installed)], env=self.environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            self.assertEqual(self.agent(process), f"aipm/{CLIENT_VERSION}")
        finally:
            process.stdin.close()
            process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()

    def test_the_exit_code_says_whether_it_ran_was_refused_or_was_mistyped(self):
        self.install()
        self.assertEqual(self.typed("call", "who", "--json", "{}", drop=("AIPM_URL",)).returncode, 0)
        mistyped = self.typed("call", "who", "nope=1", drop=("AIPM_URL",))
        self.assertEqual(mistyped.returncode, 2)
        self.assertIn("who 没有参数 nope", mistyped.stderr.decode("utf-8"))
        # 版本清单读不到时用缓存的客户端照常跑。
        self.server.online = False
        self.assertEqual(self.typed("tools", drop=("AIPM_URL",)).returncode, 0)
        # 令牌不对：平台拒绝，退出码 1，标准输出不留半截结果。
        (self.home / "token").write_text("wrong-token", encoding="utf-8")
        refused = self.typed("tools")
        self.assertEqual((refused.returncode, refused.stdout), (1, b""))
        self.assertIn("HTTP 401", refused.stderr.decode("utf-8"))

    def test_an_address_given_at_the_moment_wins_over_the_remembered_one(self):
        self.install()
        (self.home / "url").write_text("http://127.0.0.1:9\n", encoding="ascii")
        self.assertEqual(self.typed("tools", drop=()).returncode, 0)
        self.assertEqual(self.command("version").returncode, 0)
        # 记下的地址和平时一样要过检查：不是 HTTPS 也不是本机的不连。
        (self.home / "url").write_text("http://example.com\n", encoding="ascii")
        refused = self.typed("tools")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("Use HTTPS or a loopback HTTP origin", refused.stderr.decode("utf-8"))

    def test_sessions_and_the_other_commands_are_as_before(self):
        self.install()
        with self.session() as process:
            self.assertEqual(self.agent(process), f"aipm/{CLIENT_VERSION}")
        self.assertEqual(self.command("version").stdout.strip(), CLIENT_VERSION)
        unknown = self.command("nope")
        self.assertEqual(unknown.returncode, 2)
        self.assertIn("invalid choice", unknown.stderr)
