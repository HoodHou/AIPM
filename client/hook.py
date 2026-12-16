"""Count tool calls on this machine: one short JSON line per call, in a local file.

Agent hosts run this after every tool call (their PostToolUse hook):

    python hook.py --host claude-code|codex|antigravity [--event <name>]    (the host's JSON on stdin)

What it promises:
- Nothing leaves the machine. The line goes to <home>/activity/<YYYYMMDD>.jsonl, where <home> is
  AIPM_HOME or ~/.aipm-hub. Files older than KEEP_DAYS days are deleted when a new day's file starts.
- A line holds the time, host, session id, working folder, tool name, whether the call failed and,
  for a tool that wrote a file, that file's path. Commands, patches, file contents, tool output
  and prompts are never written.
- It never gets in the Agent's way: whatever happens it exits 0 within BUDGET seconds, writes
  nothing to stderr, and nothing to stdout except the `{}` Antigravity expects.
"""

from datetime import datetime, timedelta
import json
import locale
import os
from pathlib import Path
import re
import sys
import threading
import time


HOSTS = ("claude-code", "codex", "antigravity")
BUDGET = 0.8  # seconds for the whole invocation
MAX_STDIN = 1024 * 1024
MAX_LINE = 1024  # bytes, newline included
MAX_PATH = 200
MAX_TOOL = 80
MAX_SESSION = 100
MAX_FOLDER = 300
KEEP_DAYS = 7
DAY_FILE = re.compile(r"(\d{8})\.jsonl")
TOOL_EVENTS = ("", "posttooluse", "posttoolusefailure")
WRITE_TOOL_HINTS = ("edit", "write", "patch", "replace", "create")
PATH_KEYS = (
    "file_path", "notebook_path", "path", "Path", "filePath", "TargetFile", "AbsolutePath", "target_file", "filename",
)
PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update) File: (.+?)\s*$", re.MULTILINE)
FAILURE_KEYS = ("is_error", "isError", "error")


def home_dir():
    return Path(os.environ.get("AIPM_HOME") or Path.home() / ".aipm-hub")


def decode_stdin(data):
    """Hosts write UTF-8 JSON; anything else is read in the machine's own encoding without failing."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return data.decode(locale.getencoding(), errors="replace")
        except (LookupError, AttributeError):
            return data.decode("utf-8", errors="replace")


def _options(argv):
    """Read `--name value` and `--name=value`; anything unknown or incomplete is ignored, never an error."""
    found = {"host": "", "event": ""}
    items = list(argv)
    index = 0
    while index < len(items):
        name, equals, value = items[index].partition("=")
        index += 1
        if not name.startswith("--") or name[2:] not in found:
            continue
        if not equals:
            if index >= len(items):
                break
            value = items[index]
            index += 1
        found[name[2:]] = value
    return found


def _text(*values):
    """The first of `values` that is a non-blank string, stripped."""
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _exit_code_failed(holder):
    return isinstance(holder, dict) and type(holder.get("exit_code")) is int and holder["exit_code"] != 0


def _reports_failure(response):
    """A tool result that says it failed: an error flag, or a command's non-zero exit code.

    A result that arrives as text is only read for `metadata.exit_code`: the text may be a file
    the Agent printed, whose own `error` field says nothing about the call.
    """
    if isinstance(response, str):
        if not response.lstrip().startswith("{"):
            return False
        try:
            response = json.loads(response)
        except ValueError:
            return False
        return isinstance(response, dict) and _exit_code_failed(response.get("metadata"))
    if not isinstance(response, dict):
        return False
    if any(response.get(key) for key in FAILURE_KEYS) or response.get("success") is False:
        return True
    return _exit_code_failed(response) or _exit_code_failed(response.get("metadata"))


def _written_path(tool, arguments):
    """The path a file-writing tool was given; a patch gives the first file it adds or updates."""
    if not isinstance(arguments, dict) or not any(hint in tool.lower() for hint in WRITE_TOOL_HINTS):
        return ""
    found = _text(*(arguments.get(key) for key in PATH_KEYS))
    if found:
        return found
    patch = arguments.get("command")
    if isinstance(patch, list):
        patch = "\n".join(part for part in patch if isinstance(part, str))
    if isinstance(patch, str):
        header = PATCH_FILE.search(patch)
        if header:
            return header.group(1)
    return ""


def _path_label(raw, folder):
    """`raw` with forward slashes, relative to `folder` when it lies inside it; the tail when too long."""
    path = raw.replace("\\", "/")
    base = folder.replace("\\", "/").rstrip("/")
    if base:
        head, prefix = path[: len(base) + 1], base + "/"
        if head == prefix or (os.name == "nt" and head.lower() == prefix.lower()):
            path = path[len(base) + 1 :]
    while path.startswith("./"):
        path = path[2:]
    return path[-MAX_PATH:]


def build_record(raw, host, event="", now=None):
    """One tool call as the line to keep, or None when the payload is not a finished tool call."""
    if not isinstance(raw, dict) or host not in HOSTS:
        return None
    happened = _text(event, raw.get("hook_event_name"), raw.get("hookEventName"), raw.get("event")).lower()
    if happened not in TOOL_EVENTS:
        return None
    call = raw.get("toolCall") if isinstance(raw.get("toolCall"), dict) else {}
    tool = _text(raw.get("tool_name"), raw.get("tool"), call.get("name"))
    if not tool:
        return None
    arguments = raw.get("tool_input") if isinstance(raw.get("tool_input"), dict) else call.get("args")
    spaces = raw.get("workspacePaths")
    folder = _text(raw.get("cwd"), raw.get("workspace"), *(spaces if isinstance(spaces, list) else ()))
    if not folder:
        folder = os.getcwd()
    error = raw.get("error")
    failed = (
        happened == "posttoolusefailure"
        or bool(raw.get("is_error"))
        or bool(error.strip() if isinstance(error, str) else error)
        or _reports_failure(raw.get("tool_response"))
        or _reports_failure(raw.get("response"))
    )
    record = {
        "t": round(time.time() if now is None else now, 3),
        "h": host,
        "s": _text(
            raw.get("session_id"), raw.get("sessionId"), raw.get("conversation_id"), raw.get("conversationId")
        )[:MAX_SESSION],
        "d": folder[:MAX_FOLDER],
        "n": tool[:MAX_TOOL],
        "e": 1 if failed else 0,
    }
    if not failed:
        written = _written_path(tool, arguments)
        if written:
            record["f"] = _path_label(written, folder)
    return record


def encode_line(record):
    """The record as one line of at most MAX_LINE bytes: the path goes first, then the folder is cut."""
    record = dict(record)
    while True:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="replace") + b"\n"
        if len(line) <= MAX_LINE:
            return line
        if "f" in record:
            del record["f"]
        elif record["d"]:
            record["d"] = record["d"][: len(record["d"]) // 2]
        else:
            return None


def _open_append(path):
    """A descriptor whose writes land at the end of the file whoever else is appending.

    POSIX O_APPEND does that. The Windows C runtime only seeks to the end before each write, so
    parallel hooks would overwrite each other's lines. There the file is opened with append-only
    access instead, which Windows itself keeps atomic.
    """
    flags = os.O_APPEND | getattr(os, "O_BINARY", 0)
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            import msvcrt

            create_file = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
            create_file.argtypes = [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            ]
            create_file.restype = wintypes.HANDLE
            # FILE_APPEND_DATA, share read+write+delete, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL
            handle = create_file(str(path), 0x0004, 0x0007, None, 4, 0x0080, None)
            if handle in (None, ctypes.c_void_p(-1).value):
                raise ctypes.WinError(ctypes.get_last_error())
            return msvcrt.open_osfhandle(handle, flags)
        except OSError:
            raise
        except Exception:
            pass
    return os.open(path, flags | os.O_WRONLY | os.O_CREAT, 0o600)


def prune(folder, today):
    """Delete the day files older than KEEP_DAYS days. Nothing else in the folder is touched."""
    oldest = (today - timedelta(days=KEEP_DAYS)).strftime("%Y%m%d")
    for entry in os.scandir(folder):
        match = DAY_FILE.fullmatch(entry.name)
        if match and match.group(1) < oldest:
            try:
                os.unlink(entry.path)
            except OSError:
                pass


def append(home, record, today=None):
    """Add the record to today's file in one append-only write, so parallel hooks never tear a line."""
    line = encode_line(record)
    if line is None:
        return
    today = today or datetime.now().date()
    folder = Path(home) / "activity"
    target = folder / f"{today.strftime('%Y%m%d')}.jsonl"
    started = not target.exists()
    if started:
        folder.mkdir(parents=True, exist_ok=True)
    descriptor = _open_append(target)
    try:
        os.write(descriptor, line)
    finally:
        os.close(descriptor)
    if started:
        prune(folder, today)


def main(argv=None, stdin=None):
    """Record one hook invocation. Returns 0 whatever happened."""
    try:
        options = _options(sys.argv[1:] if argv is None else argv)
        if options["host"] not in HOSTS:
            return 0
        data = sys.stdin.buffer.read(MAX_STDIN + 1) if stdin is None else stdin
        if not data.strip() or len(data) > MAX_STDIN:
            return 0
        record = build_record(json.loads(decode_stdin(data)), options["host"], options["event"])
        if record is not None:
            append(home_dir(), record)
    except BaseException:
        # Counting never blocks or breaks the host Agent.
        pass
    return 0


def run():
    """Process entry: exit code 0 and silence by construction, even if the host never closes stdin."""
    try:
        if _options(sys.argv[1:])["host"] == "antigravity":
            os.write(1, b"{}\n")  # its PostToolUse handler reads a JSON object
    except BaseException:
        pass
    try:
        sink = os.open(os.devnull, os.O_WRONLY)
        os.dup2(sink, 1)
        os.dup2(sink, 2)
    except BaseException:
        pass
    try:
        worker = threading.Thread(target=main, daemon=True)
        worker.start()
        worker.join(BUDGET)
    except BaseException:
        pass
    finally:
        os._exit(0)


if __name__ == "__main__":
    run()
