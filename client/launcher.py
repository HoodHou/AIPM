"""Install and run the platform's stdlib client and local hook, selecting a release at cold start."""

import argparse
import ast
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler


DEFAULT_URL = "http://127.0.0.1:18765"
VERSION_RE = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
DIGEST_RE = re.compile("[a-f0-9]{64}")
MAX_PAYLOAD = 1024 * 1024
KEEP_RELEASES = 3
UPDATE_ERRORS = (OSError, ValueError, SyntaxError, http.client.HTTPException)
# Seconds to wait between attempts when Windows refuses a rename (about a second and a half in all).
RENAME_PAUSES = (0.02, 0.05, 0.1, 0.2, 0.4, 0.8)
DOWNLOAD_TIMEOUT = 3
# What a start may spend on downloads: the manifest and the client. A hook refresh has to fit inside it.
UPDATE_BUDGET = 2 * DOWNLOAD_TIMEOUT
BARE_PATH = re.compile(r"[A-Za-z0-9_./:-]+")  # a path every shell reads as one word without quotes
# Commands the client itself runs: one tool call from a terminal or a script instead of a stdio session.
CLIENT_COMMANDS = ("tools", "call")
HOOK_EVENTS = {"claude-code":("PostToolUse", "PostToolUseFailure"), "codex": ("PostToolUse",)}
HOOK_FILES = {
    "claude-code": ".claude/settings.local.json (this project) or ~/.claude/settings.json (everywhere)",
    "codex": ".codex/hooks.json (this project) or ~/.codex/hooks.json (everywhere)",
    "antigravity": ".agents/hooks.json (this project) or ~/.gemini/config/hooks.json (everywhere)",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def trusted_origin(raw):
    if any(ord(ch) <= 32 or ch in "\\?#" for ch in raw):
        raise ValueError("AIPM_URL must be a bare HTTP(S) origin")
    url = urlsplit(raw)
    if not url.hostname or url.username is not None or url.path not in ("", "/"):
        raise ValueError("AIPM_URL must contain only the scheme, host and optional port")
    if url.scheme != "https" and not (
        url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ValueError("Use HTTPS or a loopback HTTP origin for client releases")
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    port = url.port
    return f"{url.scheme}://{host}" + (f":{port}" if port is not None else "")


def download(url, limit, timeout=DOWNLOAD_TIMEOUT):
    with build_opener(NoRedirect).open(url, timeout=timeout) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Release response exceeds its size limit")
    return data


def version_key(version):
    return tuple(map(int, version.split(".")))


def patiently(rename, settled=None):
    """Run a rename, waiting out the moment Windows denies it.

    Windows refuses to rename a file while another process has it open: a racing installer, or a
    virus scanner reading a file that was just written. `settled` says the outcome no longer
    depends on this rename, so its error is passed on at once.
    """
    for pause in RENAME_PAUSES:
        try:
            return rename()
        except PermissionError:
            if os.name != "nt" or (settled is not None and settled()):
                raise
            time.sleep(pause)
    return rename()


def verify(data, version, digest):
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Client SHA-256 mismatch")
    module = ast.parse(data, filename="aipm.py")
    versions = [
        node.value.value
        for node in module.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "VERSION" for t in node.targets)
        and isinstance(node.value, ast.Constant)
    ]
    if versions != [version]:
        raise ValueError("Client VERSION differs from manifest")
    compile(module, "aipm.py", "exec")


def cached_file(directory):
    files = list(directory.glob("*.py"))
    if len(files) != 1 or not DIGEST_RE.fullmatch(files[0].stem):
        raise ValueError("Invalid cached release")
    script = files[0]
    if script.stat().st_size > MAX_PAYLOAD:
        raise ValueError("Invalid cached payload size")
    verify(script.read_bytes(), directory.name, script.stem)
    return script


def latest_cached(cache):
    releases = (p for p in cache.iterdir() if p.is_dir() and VERSION_RE.fullmatch(p.name))
    for directory in sorted(releases, key=lambda p: version_key(p.name), reverse=True):
        try:
            return cached_file(directory)
        except UPDATE_ERRORS:
            print(f"aipm: ignoring damaged cached release {directory.name}", file=sys.stderr)
    return None


def read_manifest(origin):
    manifest = json.loads(download(origin + "/client/manifest.json", 4096))
    if not isinstance(manifest, dict):
        raise ValueError("Invalid release manifest")
    version = manifest.get("version")
    digest = manifest.get("sha256")
    size = manifest.get("size")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise ValueError("Invalid release version")
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise ValueError("Invalid release digest")
    if type(size) is not int or not 0 < size <= MAX_PAYLOAD:
        raise ValueError("Invalid release size")
    if manifest.get("path") != f"/client/releases/{digest}/aipm.py":
        raise ValueError("Invalid release path")
    return manifest


def update(origin, cache, current, manifest):
    version, digest, size, path = (manifest[key] for key in ("version", "sha256", "size", "path"))
    if current is not None:
        previous = current.parent.name
        if version_key(version) < version_key(previous):
            raise ValueError(f"Server advertised older release {version}")
        if version == previous:
            if current.stem != digest or current.stat().st_size != size:
                raise ValueError(f"Server changed existing release {version}")
            return current

    data = download(origin + path, size)
    if len(data) != size:
        raise ValueError("Incomplete client release")
    verify(data, version, digest)
    destination = cache / version
    with tempfile.TemporaryDirectory(dir=cache) as scratch:
        staged = Path(scratch) / "release"
        staged.mkdir()
        (staged / f"{digest}.py").write_bytes(data)
        try:
            # A nonempty version directory cannot be replaced by a racing installer.
            patiently(lambda: staged.rename(destination), destination.is_dir)
        except OSError:
            if not destination.is_dir():
                raise
            existing = list(destination.glob("*.py"))
            target = destination / f"{digest}.py"
            if existing != [target]:
                raise ValueError(f"Conflicting release {version}")
            try:
                cached_file(destination)
            except UPDATE_ERRORS:
                patiently(lambda: (staged / target.name).replace(target))
    _prune_releases(cache, keep=KEEP_RELEASES)
    return destination / f"{digest}.py"


def _prune_releases(cache, keep=KEEP_RELEASES):
    """Keep only the newest `keep` cached release versions per origin so cache never grows unboundedly."""
    releases = sorted(
        (p for p in cache.iterdir() if p.is_dir() and VERSION_RE.fullmatch(p.name)),
        key=lambda p: version_key(p.name),
        reverse=True,
    )
    for stale in releases[keep:]:
        try:
            shutil.rmtree(stale)
        except OSError:
            pass


def sync_hook(origin, home, manifest, timeout=DOWNLOAD_TIMEOUT):
    """Make <home>/hook.py exactly the file this platform publishes, or raise and leave it untouched.

    The only source is the platform, checked against the manifest's hash: a hook.py that happens
    to lie next to the launcher is never taken as the installed one.
    """
    digest = manifest.get("hook_sha256")
    size = manifest.get("hook_size")
    if digest is None and size is None:
        raise ValueError("this platform does not publish one")
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise ValueError("Invalid hook digest")
    if type(size) is not int or not 0 < size <= MAX_PAYLOAD:
        raise ValueError("Invalid hook size")
    target = home / "hook.py"
    try:
        if target.stat().st_size == size and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            return target
    except OSError:
        pass
    data = download(origin + "/client/hook.py", size, timeout)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Hook SHA-256 mismatch")
    compile(ast.parse(data, filename="hook.py"), "hook.py", "exec")
    with tempfile.TemporaryDirectory(dir=home) as scratch:
        pending = Path(scratch) / "hook.py"
        pending.write_bytes(data)
        patiently(lambda: pending.replace(target))
    return target


def refresh_hook(origin, home, manifest, deadline):
    """At a start: bring an installed hook.py up to date, silently and only inside the update budget."""
    try:
        left = deadline - time.monotonic()
        if manifest is not None and left > 0.2 and (home / "hook.py").is_file():
            sync_hook(origin, home, manifest, min(DOWNLOAD_TIMEOUT, left))
    except Exception:
        pass


def select_release(origin, home):
    """The verified client to run, and the platform's manifest (None when it could not be read)."""
    cache = home / "releases" / hashlib.sha256(origin.encode()).hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    current = latest_cached(cache)
    manifest = None
    try:
        manifest = read_manifest(origin)
        return update(origin, cache, current, manifest), manifest
    except UPDATE_ERRORS as error:
        if current is None:
            raise ValueError(f"No verified client is available ({error})") from error
        print(f"aipm: using cached {current.parent.name} ({error})", file=sys.stderr)
        return current, manifest


def install_launcher(home):
    target = home / "launcher.py"
    source = Path(__file__).resolve()
    if source != target.resolve():
        with tempfile.TemporaryDirectory(dir=home) as scratch:
            pending = Path(scratch) / "launcher.py"
            pending.write_bytes(source.read_bytes())
            patiently(lambda: pending.replace(target))
    return target


def write_aside(target, data):
    """Replace `target` in one step, so nothing ever reads half of it."""
    with tempfile.TemporaryDirectory(dir=target.parent) as scratch:
        pending = Path(scratch) / target.name
        pending.write_bytes(data)
        patiently(lambda: pending.replace(target))


def saved_origin(home):
    """The platform this launcher was installed for: what a command typed in a terminal talks to."""
    try:
        return (home / "url").read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return ""


def platform_origin(home):
    return trusted_origin(os.environ.get("AIPM_URL") or saved_origin(home) or DEFAULT_URL)


def trust_saved_ca(home):
    """Use the platform's own CA saved next to the launcher when the caller chose no certificate file."""
    if not os.environ.get("SSL_CERT_FILE") and (home / "ca.pem").is_file():
        os.environ["SSL_CERT_FILE"] = str(home / "ca.pem")


def command_lines(windows, python, home):
    """The lines of the short command. It names the folder it is in as AIPM_HOME: see install_command."""
    if windows:
        # %~dp0 is the folder the file is in, so the only path written out is Python's.
        return ("@setlocal", '@set "AIPM_HOME=%~dp0"', f'@"{python}" "%~dp0launcher.py" %*')
    return ("#!/bin/sh", f'AIPM_HOME="{home}" exec "{python}" "{home / "launcher.py"}" "$@"')


def install_command(home, origin):
    """Remember the platform and leave a short command next to the launcher; returns the command, or None.

    A terminal sets none of the variables an Agent's configuration does, so the address is kept in `url`
    (the token and the CA already sit here as `token` and `ca.pem`).
    """
    write_aside(home / "url", (origin + "\n").encode("ascii"))
    python = os.path.abspath(sys.executable) if sys.executable else ""
    launcher = str(home / "launcher.py")
    if not python or any(ch in python + launcher for ch in '"$`%\r\n'):
        return None
    # The command belongs to this folder: it says so itself, or one installed somewhere else for a test
    # platform would quietly use the default folder's address and token.
    try:
        if os.name == "nt":
            target = home / "aipm.cmd"
            # cmd reads its files in the console's code page
            write_aside(target, ("\r\n".join(command_lines(True, python, home)) + "\r\n").encode("oem"))
        else:
            target = home / "aipm"
            write_aside(target, ("\n".join(command_lines(False, python, home)) + "\n").encode("utf-8"))
            target.chmod(0o755)
    except (UnicodeError, LookupError):
        return None
    return target


def run_client(home, words):
    """Run one of the client's own commands with the verified release, in this process."""
    origin = platform_origin(home)
    script, _ = select_release(origin, home)
    os.environ["AIPM_URL"] = origin
    os.environ.setdefault("AIPM_HOME", str(home))
    sys.argv = [str(script), *words]
    runpy.run_path(str(script), run_name="__main__")
    return 0


def hook_config(home, host):
    """The host's hook settings, naming this Python and the installed hook.py by absolute path.

    Forward slashes read the same in cmd, PowerShell and Git Bash, which leave `%USERPROFILE%` or
    `$HOME` unexpanded depending on which one runs the command. The interpreter is only quoted when
    its path needs it: PowerShell takes a line that starts with a quote as text, not as a command.
    """
    python = Path(os.path.abspath(sys.executable)).as_posix() if sys.executable else ""
    script = (home / "hook.py").as_posix()
    if not python or any(ch in python + script for ch in '"$`%'):
        raise ValueError("The Python or install path has characters a shell would rewrite; choose another AIPM_HOME")
    if not BARE_PATH.fullmatch(python):
        python = f'"{python}"'
    command = f'{python} "{script}" --host {host}'
    if host == "antigravity":
        handlers = [{"matcher": "*", "hooks": [{"type": "command", "command": command, "timeout": 5}]}]
        return {"aipm-activity": {"PostToolUse": handlers}}
    limit = {"timeout": 5} if host == "codex" else {}
    return {
        "hooks": {
            event: [{"matcher": "*", "hooks": [{"type": "command", "command": f"{command} --event {event}", **limit}]}]
            for event in HOOK_EVENTS[host]
        }
    }


def own_home():
    """The folder this launcher was installed into: `install` leaves `url` beside it. None for any other copy."""
    here = Path(__file__).resolve().parent
    return here if (here / "url").is_file() else None


def main():
    home = Path(os.environ.get("AIPM_HOME") or own_home() or Path.home() / ".aipm-hub").resolve()
    trust_saved_ca(home)
    if sys.argv[1:] and sys.argv[1] in CLIENT_COMMANDS:
        return run_client(home, sys.argv[1:])
    parser = argparse.ArgumentParser(
        description=__doc__, epilog="tools and call talk to the platform from a terminal: run `tools` to list what can be called.",
    )
    parser.add_argument("command", choices=["mcp", "install", "version", "hook-config"], default="mcp", nargs="?")
    parser.add_argument("--host", choices=sorted(HOOK_FILES), help="hook-config: the Agent host to print settings for")
    typed_bare = not sys.argv[1:] and sys.stdin is not None and sys.stdin.isatty()
    if typed_bare or sys.argv[1:] in (["-h"], ["--help"]):
        # Typed by a person with nothing after it, or asking: say what can be typed, the same either way.
        # An Agent host starts a session with a pipe for stdin, and that still gets one.
        try:
            run_client(home, ["tools", "--help"])
        except SystemExit as stop:
            if stop.code not in (None, 0):
                raise
        except UPDATE_ERRORS as error:
            # Nothing installed here yet and no platform in reach: the launcher's own commands are what there is.
            print(f"aipm: {error}", file=sys.stderr)
            parser.print_help()
            return 0
        sys.stdout.flush()
        print("\nalso: install | version | hook-config --host <host> | mcp")
        return 0
    args = parser.parse_args()
    if args.command == "hook-config":
        # Only prints: the host's own configuration is never edited from here.
        if args.host is None:
            parser.error("hook-config needs --host")
        if not (home / "hook.py").is_file():
            raise ValueError(f"{home / 'hook.py'} is not installed; run `launcher.py install` first")
        print(json.dumps(hook_config(home, args.host), indent=2))
        print(f"aipm: merge this into {HOOK_FILES[args.host]}", file=sys.stderr)
        return 0
    origin = platform_origin(home)
    deadline = time.monotonic() + UPDATE_BUDGET
    script, manifest = select_release(origin, home)
    if args.command == "install":
        print(install_launcher(home))
        try:
            if manifest is None:
                raise ValueError("the platform could not be read")
            sync_hook(origin, home, manifest)
        except UPDATE_ERRORS as error:
            done = "updated" if (home / "hook.py").exists() else "installed"
            print(f"aipm: hook.py was not {done} ({error})", file=sys.stderr)
        try:
            # Says nothing when it works: what `install` prints is the launcher's path.
            if install_command(home, origin) is None:
                print("aipm: the short command was not written (a path it needs cannot be quoted in a script); "
                      f"use {Path(sys.executable).name} launcher.py tools instead", file=sys.stderr)
        except OSError as error:
            print(f"aipm: the command line was not set up ({error})", file=sys.stderr)
    elif args.command == "version":
        print(script.parent.name)
    else:
        refresh_hook(origin, home, manifest, deadline)
        # This process stays on this exact verified release until its stdio session ends.
        os.environ["AIPM_URL"] = origin
        runpy.run_path(str(script), run_name="__main__")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except UPDATE_ERRORS as exc:
        print(f"aipm: {exc}", file=sys.stderr)
        sys.exit(1)
