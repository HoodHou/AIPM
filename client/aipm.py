"""Newline-delimited stdio bridge for the platform's JSON-mode Streamable HTTP MCP, and its command line."""

import base64
from datetime import datetime, timedelta, timezone
import http.client
import io
import json
import mimetypes
import os
from pathlib import Path
import socket
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


VERSION = "0.5.3"
WIRE_VERSION = "io.modelcontextprotocol/protocolVersion"
WIRE_CLIENT = "io.modelcontextprotocol/clientInfo"
NAME_PARAMS = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
MAX_REPLY = 8 * 1024 * 1024
REQUEST_TIMEOUT = 20  # seconds for the platform to answer an ordinary request
# A tool answers only once it is done, and some take long: a game-data query may run for up to 180 seconds on the
# platform. Giving up sooner fails the call while the platform keeps working, and a retry piles more work on top.
TOOL_TIMEOUT = 200
MAX_HEADER = 200
# The process report: what the local hook counted between claiming a task and delivering it.
REPORT_TIMEOUT = 5  # seconds for each of its two requests
WINDOW_STARTS = ("claimed", "resumed")
# What ends a round of work on a task: after one of these, a later claim starts a new round.
ROUND_ENDS = ("submitted", "rejected", "unclaimed", "reopened", "approved", "handed")
ACTIVITY_FILES = 8
ACTIVITY_LINES = 50000
MAX_TASK = 100
REPORT_HOSTS = 4
REPORT_SESSIONS = 50
REPORT_TOOLS = 10
REPORT_TOOL_NAME = 80
REPORT_FILES = 30
REPORT_PATH = 200
# A file the Agent names by path is read here and sent as it is: its bytes never pass through the model.
UPLOAD_TOOL = "upload_attachment"
# What the platform takes for one attachment; kept here too, so a larger file is refused without being sent.
MAX_UPLOAD = 20 * 1024 * 1024
# The tools whose skill changes may name local files, and the argument that lists the changes.
SKILL_TOOLS = {"propose_skill": "changes", "submit_task": "skill_changes"}
PICTURES = (".png", ".jpg", ".jpeg", ".webp", ".gif")
SKILL_ENTRY = "SKILL.md"
MAX_SKILL_FILE = 1024 * 1024
MAX_CHANGES = 20
MAX_MCP_BODY = 4 * 1024 * 1024  # what /mcp takes in one request
# A patch the Agent names by path is read here too, and goes out as the tool's `diff`.
DIFF_TOOLS = ("submit_task", "update_task", "hand_over_task")
MAX_DIFF = 200_000  # characters: what the platform takes for one patch
MAX_DIFF_FILE = 1024 * 1024  # bytes: a patch of that length, whatever its encoding
BYTE_ORDER_MARKS = ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16"))
# The words after the launcher's name that ask for one command instead of a stdio session.
CLI_COMMANDS = ("tools", "call")
CLI_AGENT = "cli"  # what the platform records for a call made from a terminal or a script
CLI_VALUED = ("--json", "--file", "--pick", "--as", "--save-images")
CLI_USAGE = """\
用法：
  tools                  列出平台的全部工具
  tools <工具>           看一个工具的说明和参数（加 --raw 输出完整定义）
  call <工具> [参数]     调用一个工具，结果以 JSON 输出
  call <工具> --help     同 tools <工具>

call 的参数，合起来是一个 JSON 对象，同名的以 键=值 为准：
  键=值 ...              如 task=TASK-12 limit=5；数字、布尔按工具定义转换，列表用逗号隔开
  --json '{...}'         直接给 JSON（Windows PowerShell 5.1 会去掉里面的双引号，在那里用 --file）
  --file 文件            从 UTF-8 的 JSON 文件读，写 - 表示从标准输入读
call 的选项（也可以写成 --选项=值）：
  --pick 字段,字段       只输出这些字段，层级用点号，如 status,assignee.name
  --as 名字              平台上这次调用记成 cli/名字
  --save-images 目录     返回里有图片时存到这个目录

本机文件的路径（path、diff_path）可以相对当前目录写。
PowerShell 里带逗号的值要加引号：--pick "status,title"，"tags=缺陷/BUG,客户端" 也是。"""
IMAGE_SUFFIXES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}


class Refusal(Exception):
    """Why a call that names a local file cannot go ahead, in words the Agent can act on."""


class Usage(Exception):
    """What was typed on the command line cannot be run; the message says what to type instead."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def reply(message):
    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(encoded + b"\n")
    sys.stdout.buffer.flush()


def rpc_error(identifier, code, message):
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}


def header_name(value):
    if value.isascii() and value.isprintable() and value == value.strip() and not value.startswith("=?base64?"):
        return value
    return "=?base64?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


def client_label(info):
    if not isinstance(info, dict):
        return None
    name = info.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    name = name.strip()
    version = info.get("version")
    if isinstance(version, str) and version.strip():
        return f"{name}/{version.strip()}"[:MAX_HEADER]
    return name[:MAX_HEADER]


def machine_name():
    try:
        return socket.gethostname().strip()[:MAX_HEADER]
    except OSError:
        return ""


def delivered_task(message, result):
    """The task of a `submit_task` call the platform accepted, or None for anything else."""
    if message.get("method") != "tools/call" or not isinstance(result, dict) or "error" in result:
        return None
    params = message.get("params")
    outcome = result.get("result")
    if not isinstance(params, dict) or params.get("name") != "submit_task":
        return None
    if not isinstance(outcome, dict) or outcome.get("isError") is True:
        return None
    arguments = params.get("arguments")
    task = arguments.get("task") if isinstance(arguments, dict) else None
    if not isinstance(task, str) or not task.strip() or len(task.strip()) > MAX_TASK:
        return None
    return task.strip()


def named_tool(message):
    """The (name, arguments) of a tool call that expects an answer, or (None, None)."""
    params = message.get("params")
    if message.get("method") != "tools/call" or "id" not in message or not isinstance(params, dict):
        return None, None
    name, arguments = params.get("name"), params.get("arguments")
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return None, None
    return name, arguments


def names_path(entry):
    """Whether this names a local file. With `content` as well, the platform is the one to say only one may be given."""
    path = entry.get("path")
    return isinstance(path, str) and bool(path.strip()) and not entry.get("content")


def local_upload(message):
    """The arguments of an `upload_attachment` call that names a local file, or None for anything else."""
    name, arguments = named_tool(message)
    return arguments if name == UPLOAD_TOOL and names_path(arguments) else None


def local_changes(message):
    """The (tool, argument name) of a call whose skill changes name local files, or None for anything else."""
    name, arguments = named_tool(message)
    key = SKILL_TOOLS.get(name)
    entries = arguments.get(key) if key else None
    if not isinstance(entries, list) or not any(isinstance(entry, dict) and names_path(entry) for entry in entries):
        return None
    return name, key


def local_diff(message):
    """The arguments of a call whose patch is named by `diff_path`, or None for anything else."""
    name, arguments = named_tool(message)
    if name not in DIFF_TOOLS:
        return None
    path = arguments.get("diff_path")
    return arguments if isinstance(path, str) and path.strip() else None


def tool_result(identifier, payload):
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    result = {"content": [{"type": "text", "text": text}], "structuredContent": payload, "isError": False}
    return {"jsonrpc": "2.0", "id": identifier, "result": result}


def tool_failure(identifier, tool, reason):
    text = f"Error executing tool {tool}: {reason}"
    result = {"content": [{"type": "text", "text": text}], "isError": True}
    return {"jsonrpc": "2.0", "id": identifier, "result": result}


def holds_token(real):
    """Whether `real` is the token file, or sits in the folder with the bridge's own files: never uploaded.

    Compared as files rather than as text, so another spelling of the same place (letter case, a link) is caught too.
    """
    # The usual folder too: with AIPM_HOME pointing elsewhere, another connection's token may still be in it.
    kept = [activity_home(), Path.home() / ".aipm-hub"]
    if os.environ.get("AIPM_TOKEN_FILE"):
        kept.append(os.environ["AIPM_TOKEN_FILE"])
    probe = real
    while True:
        for private in kept:
            try:
                if os.path.samefile(probe, private):
                    return True
            except OSError:
                pass
        parent = os.path.dirname(probe)
        if parent == probe:
            return False
        probe = parent


def local_path(raw, argument="path"):
    """The (path as given, real path) of a local path that may leave this machine; Refusal says why not."""
    path = Path(os.path.expanduser(raw.strip()))
    if not path.is_absolute():
        raise Refusal(f"{argument} 要填绝对路径，收到的是 {raw.strip()[:REPORT_PATH]}")
    real = os.path.realpath(path)
    if holds_token(real):
        raise Refusal("这个位置放着接入程序的个人令牌，不上传")
    return path, real


def read_whole(path, real, limit, advice):
    """All of one file's bytes, at most `limit` of them."""
    try:
        size = os.path.getsize(real)
        if size > limit:
            raise Refusal(f"{path.name} 有 {size / 1024 / 1024:.1f} MB，{advice}")
        with open(real, "rb") as stream:
            data = stream.read(limit + 1)
    except OSError as error:
        raise Refusal(f"读不到本机文件 {path}：{error.strerror or error}") from None
    if not data:
        raise Refusal(f"{path.name} 是空文件")
    if len(data) > limit:  # it grew while being read
        raise Refusal(f"{path.name} 太大，{advice}")
    return data


def read_local(raw):
    """The (name, bytes) of the one file an attachment's `path` names."""
    path, real = local_path(raw)
    if os.path.isdir(real):
        raise Refusal(f"{path} 是文件夹。一次传一个文件，要传多个就逐个调用，或先打成 zip")
    limit = MAX_UPLOAD // 1024 // 1024
    return path.name, read_whole(path, real, MAX_UPLOAD, f"单个附件最大 {limit} MB。录屏可以先压缩、降分辨率或截短，再传")


def patch_text(data):
    """A patch file's bytes as text.

    PowerShell 5 writes `git diff > file` as UTF-16 with a byte order mark. Without a mark the lines are decoded
    one by one, because one patch can touch files saved as UTF-8 and files saved as GBK.
    """
    for mark, encoding in BYTE_ORDER_MARKS:
        if data.startswith(mark):
            return data.decode(encoding)
    if b"\x00" in data:
        raise UnicodeError("not text")
    lines = []
    for line in data.split(b"\n"):
        try:
            lines.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            lines.append(line.decode("gb18030", errors="replace"))
    return "\n".join(lines)


def read_diff(raw):
    """The text of the patch file a call's `diff_path` names."""
    path, real = local_path(raw, "diff_path")
    if os.path.isdir(real):
        raise Refusal(f"{path} 是文件夹。diff_path 填一个补丁文件，比如 git diff --output=文件 写出来的那个")
    advice = (
        f"补丁最长 {MAX_DIFF} 个字符（约 {MAX_DIFF // 1000} KB）。拆小或减少上下文行数；"
        "要整份留档就用 upload_attachment 的 path 传成附件"
    )
    data = read_whole(path, real, MAX_DIFF_FILE, advice)
    try:
        text = patch_text(data)
    except UnicodeError:
        raise Refusal(f"{path.name} 不是文本补丁。用 git diff --output=文件 或 svn diff > 文件 生成") from None
    if not text.strip():
        raise Refusal(f"{path.name} 里没有内容：没有改动，或者补丁写到了别的文件")
    length = len(text.replace("\r\n", "\n"))  # the platform counts after making the line ends LF
    if length > MAX_DIFF:
        raise Refusal(f"{path.name} 有 {length} 个字符，{advice}")
    return text


def skill_files(path, real):
    """What a skill change's `path` stands for, as (place inside the skill or None, path, real path).

    A file stands for itself and says where it goes with `file`. A folder stands for every file in it, each at its
    place under the folder, SKILL.md first: the platform takes a new skill's other files only after that one.
    """
    if not os.path.isdir(real):
        return [(None, path, real)]
    found = []
    for folder, folders, names in os.walk(real):
        folders[:] = sorted(name for name in folders if not name.startswith((".", "__")))
        for name in sorted(names):
            if name.startswith("."):
                continue
            inner = Path(folder, name)
            inner_real = os.path.realpath(inner)
            if holds_token(inner_real):
                raise Refusal(f"{inner} 指向接入程序的个人令牌，不上传")
            found.append((inner.relative_to(real).as_posix(), inner, inner_real))
            if len(found) > MAX_CHANGES:
                raise Refusal(f"{path} 里的文件超过 {MAX_CHANGES} 个，一次提不完：分几次，每次用 path 逐个写要提的文件")
    if not found:
        raise Refusal(f"{path} 里没有文件")
    return sorted(found, key=lambda entry: (entry[0] != SKILL_ENTRY, entry[0]))


def fill_changes(entries):
    """Skill changes with every local path replaced by what is in the file; returns (changes, what was read)."""
    filled, read = [], []
    advice = f"技能里的文件最大 {MAX_SKILL_FILE // 1024 // 1024} MB，大图请先压缩或缩小"
    for entry in entries:
        if not isinstance(entry, dict) or not names_path(entry):
            filled.append(entry)
            continue
        path, real = local_path(entry["path"])
        rest = {key: value for key, value in entry.items() if key not in ("path", "content", "encoding")}
        for inside, file_path, file_real in skill_files(path, real):
            change = dict(rest)
            if inside is not None:
                change["file"] = inside
            elif not isinstance(change.get("file"), str) or not change["file"].strip():
                if file_path.name != SKILL_ENTRY:
                    place = f"assets/{file_path.name}"
                    raise Refusal(f"{file_path.name}：用 path 传单个文件时要写 file，即它在技能里的相对路径，如 {place}")
                change["file"] = SKILL_ENTRY
            data = read_whole(file_path, file_real, MAX_SKILL_FILE, advice)
            if file_path.suffix.lower() in PICTURES:
                change.update(content=base64.b64encode(data).decode("ascii"), encoding="base64")
            else:
                try:
                    change.update(content=data.decode("utf-8"), encoding="utf-8")
                except UnicodeDecodeError:
                    raise Refusal(f"{file_path.name} 不是 UTF-8 文本，也不是 png、jpg、webp、gif 图片") from None
            filled.append(change)
            read.append({"skill": change.get("skill"), "file": change["file"], "bytes": len(data)})
        if len(filled) > MAX_CHANGES:
            raise Refusal(f"一次最多提 {MAX_CHANGES} 项技能改动，请分几次提")
    return filled, read


def form_text(value):
    """A name inside a multipart header, escaped the way browsers do it."""
    return value.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")


def multipart(fields, name, data):
    """One multipart/form-data body: the plain fields, then the file. Returns (content type, body)."""
    boundary = "aipm-" + os.urandom(16).hex()
    kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
    parts = []
    for key, value in fields.items():
        head = f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'
        parts.append(head.encode("ascii") + value.encode("utf-8") + b"\r\n")
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{form_text(name)}"\r\n'
        f"Content-Type: {kind}\r\n\r\n".encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode()
    )
    return f"multipart/form-data; boundary={boundary}", b"".join(parts)


def moment(value):
    """An ISO 8601 time from the platform as Unix seconds; a time without a zone is UTC."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def window_start(events):
    """When this round of work began, from the task's events (newest first), or None.

    The round is everything since the task last left someone's hands: its first claim, and any
    later session that picked the same claim up again, belong to the delivery just made.
    """
    starts = []
    delivered = False
    for event in events if isinstance(events, list) else ():
        if not isinstance(event, dict):
            continue
        kind = event.get("kind")
        if kind == "submitted" and not delivered and not starts:
            delivered = True  # the delivery this report belongs to
        elif kind in ROUND_ENDS:
            break
        elif kind in WINDOW_STARTS and isinstance(event.get("at"), str):
            starts.append(moment(event["at"]))
    return min(starts) if starts else None


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def folder_key(path):
    key = os.path.normcase(os.path.normpath(path)).replace("\\", "/")
    return key.rstrip("/")


def same_work(one, other):
    """Two working folders belong to the same work when they are equal or one holds the other."""
    return one == other or one.startswith(other + "/") or other.startswith(one + "/")


def read_activity(home, start, end):
    """The hook's records with start <= t <= end, oldest first, from the day files the window spans."""
    first = datetime.fromtimestamp(start).date()
    day = datetime.fromtimestamp(end).date()
    records = []
    lines = 0
    for _ in range(ACTIVITY_FILES):
        if day < first or lines >= ACTIVITY_LINES:
            break
        try:
            with open(Path(home) / "activity" / f"{day.strftime('%Y%m%d')}.jsonl", "rb") as stream:
                for line in stream:
                    if lines >= ACTIVITY_LINES:
                        break
                    lines += 1
                    try:
                        record = json.loads(line)
                    except (UnicodeError, ValueError):
                        continue
                    if (
                        isinstance(record, dict)
                        and type(record.get("t")) in (int, float)
                        and start <= record["t"] <= end
                        and all(isinstance(record.get(key), str) for key in "hsdn")
                        and record["h"] and record["n"]
                    ):
                        records.append(record)
        except OSError:
            pass
        day -= timedelta(days=1)
    records.sort(key=lambda record: record["t"])
    return records


def pick_sessions(records, here):
    """The (host, session) pairs working in the bridge's folder; failing that, the only one there is."""
    folders = {}
    for record in records:
        folders.setdefault((record["h"], record["s"]), set()).add(record["d"])
    here = folder_key(here)
    chosen = {
        session for session, used in folders.items()
        if any(folder and same_work(folder_key(folder), here) for folder in used)
    }
    if not chosen and len(folders) == 1:
        chosen = set(folders)
    return chosen


def summarize(records, sessions):
    """The counts the platform keeps with a delivery, or None when there is nothing to report."""
    records = [record for record in records if (record["h"], record["s"]) in sessions]
    if not records:
        return None
    hosts, files, tools, failed_last = [], [], {}, {}
    errors = retries = 0
    for record in records:
        failed = record.get("e") == 1
        name = record["n"][:REPORT_TOOL_NAME]
        if record["h"] not in hosts:
            hosts.append(record["h"])
        count = tools.setdefault(name, {"name": name, "calls": 0, "errors": 0})
        count["calls"] += 1
        count["errors"] += failed
        errors += failed
        # A retry: the same tool again in the same session right after it failed there.
        attempt = (record["h"], record["s"], name)
        retries += failed_last.get(attempt, False)
        failed_last[attempt] = failed
        path = record.get("f")
        if isinstance(path, str) and path and path[:REPORT_PATH] not in files:
            files.append(path[:REPORT_PATH])
    return {
        "hosts": [host[:40] for host in hosts[:REPORT_HOSTS]],
        "sessions": min(len({(record["h"], record["s"]) for record in records}), REPORT_SESSIONS),
        "tool_calls": len(records),
        "errors": errors,
        "retries": retries,
        "tools": sorted(tools.values(), key=lambda count: (-count["calls"], count["name"]))[:REPORT_TOOLS],
        "files": files[:REPORT_FILES],
        "first_at": stamp(records[0]["t"]),
        "last_at": stamp(records[-1]["t"]),
    }


class Bridge:
    def __init__(self, origin, token):
        self.origin = origin
        self.endpoint = origin + "/mcp"
        self.opener = build_opener(NoRedirect)
        self.token = token
        self.protocol = None
        self.session = None
        self.agent = None

    def identity(self):
        """Who is calling: sent with every request, and only ever to the configured origin."""
        headers = {"Authorization": "Bearer " + self.token, "User-Agent": f"aipm/{VERSION}"}
        if self.agent:
            headers["AIPM-Agent"] = header_name(self.agent)
        machine = machine_name()
        if machine:
            headers["AIPM-Machine"] = header_name(machine)
        return headers

    def report_process(self, task):
        """Send the platform what the local hook counted while this task was being worked on.

        The window runs from the first claim of this round of work to now. Returns the report that
        was sent, or None when there was nothing to send.
        """
        item = f"{self.origin}/api/v1/items/{quote(task, safe='')}"
        headers = {**self.identity(), "Accept": "application/json"}
        with self.opener.open(Request(item, headers=headers, method="GET"), timeout=REPORT_TIMEOUT) as response:
            raw = response.read(MAX_REPLY + 1)
        if len(raw) > MAX_REPLY:
            raise ValueError("Platform reply exceeds its size limit")
        detail = json.loads(raw)
        start = window_start(detail.get("events") if isinstance(detail, dict) else None)
        if start is None:
            return None
        records = read_activity(activity_home(), start, time.time())
        report = summarize(records, pick_sessions(records, os.getcwd()))
        if report is None:
            return None
        headers["Content-Type"] = "application/json"
        data = json.dumps(report, ensure_ascii=False).encode("utf-8")
        request = Request(item + "/process", data=data, headers=headers, method="POST")
        with self.opener.open(request, timeout=REPORT_TIMEOUT) as response:
            response.read(MAX_REPLY)
        return report

    def post(self, url, body, content_type):
        """POST to the platform's own API. Returns its answer; Refusal carries the reason it gave for saying no."""
        headers = {**self.identity(), "Accept": "application/json", "Content-Type": content_type}
        try:
            request = Request(url, data=body, headers=headers, method="POST")
            with self.opener.open(request, timeout=TOOL_TIMEOUT) as response:
                raw = response.read(MAX_REPLY + 1)
        except HTTPError as error:
            with error:
                reason = f"平台返回 HTTP {error.code}"
                try:
                    detail = json.loads(error.read(MAX_REPLY)).get("detail")
                    if isinstance(detail, str) and detail:
                        reason = detail
                    elif detail:
                        reason += "：" + json.dumps(detail, ensure_ascii=False)[:500]
                except (ValueError, AttributeError):
                    pass
            raise Refusal(reason) from None
        if len(raw) > MAX_REPLY:
            raise ValueError("Platform reply exceeds its size limit")
        answer = json.loads(raw)
        if not isinstance(answer, dict):
            raise ValueError("Platform did not answer with an object")
        return answer

    def upload(self, arguments):
        """Send the file an `upload_attachment` call names straight to the platform; returns the tool's answer."""
        task = arguments.get("task")
        if not isinstance(task, str) or not task.strip() or len(task.strip()) > MAX_TASK:
            raise Refusal("请填工作项编号 task，如 TASK-12")
        name, data = read_local(arguments["path"])
        given = arguments.get("filename")
        if isinstance(given, str) and given.strip():
            name = given.strip()
        fields = {"filename": name}  # exact here; the copy on the file part is escaped for its header
        for key in ("note", "kind"):
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                fields[key] = value
        content_type, body = multipart(fields, name, data)
        url = f"{self.origin}/api/v1/items/{quote(task.strip(), safe='')}/attachments"
        created = self.post(url, body, content_type)
        if "id" not in created:
            raise ValueError("Platform did not say what it stored")
        days = created.get("retention_days")
        return {
            "attachment": created,
            "next": f"附件 #{created['id']}（{created.get('filename')}）已上传，共 {len(data)} 字节，"
                    f"由本机接入程序直接读文件发送。任务未归档期间长期保留，归档后保留 {days} 天自动清理。",
        }

    def propose(self, changes, read):
        """Send `propose_skill` changes whose files were read here straight to the platform; returns the tool's answer."""
        body = json.dumps({"changes": changes}, ensure_ascii=False).encode("utf-8")
        filed = self.post(self.origin + "/api/v1/skill-changes", body, "application/json")
        return {
            "proposed": filed.get("proposed"),
            "files": read,
            "next": "提议已提交，文件由本机接入程序直接读取发送。等管理者在网页的「技能库」页采纳或不采纳。",
        }

    def forward(self, message):
        method = message.get("method")
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        meta = params.get("_meta")
        if not isinstance(meta, dict):
            meta = {}
        version = meta.get(WIRE_VERSION)
        agent = client_label(meta.get(WIRE_CLIENT))
        if agent is None and method == "initialize":
            agent = client_label(params.get("clientInfo"))
        if agent:
            self.agent = agent
        name, arguments = named_tool(message)
        try:
            if local_diff(message) is not None:
                if isinstance(arguments.get("diff"), str) and arguments["diff"].strip():
                    raise Refusal("diff 和 diff_path 只填一个：补丁已经在文件里，就只填 diff_path")
                patch = read_diff(arguments["diff_path"])
                arguments = {key: value for key, value in arguments.items() if key != "diff_path"}
                arguments["diff"] = patch
                params = {**params, "arguments": arguments}
                message = {**message, "params": params}
            if local_upload(message) is not None:
                return tool_result(message["id"], self.upload(arguments))
            changes = local_changes(message)
            if changes is not None:
                filled, read = fill_changes(arguments[changes[1]])
                if name == "propose_skill":
                    return tool_result(message["id"], self.propose(filled, read))
                # A delivery has more to say than its files, so it still goes through /mcp, files filled in.
                message = {**message, "params": {**params, "arguments": {**arguments, changes[1]: filled}}}
                if len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > MAX_MCP_BODY:
                    raise Refusal(
                        "这次交付带的技能文件合计太大，一次交付装不下。"
                        "图片先压缩；或者交付时不带它们，再用 propose_skill 的 path 单独提"
                    )
        except Refusal as refusal:
            return tool_failure(message["id"], name, str(refusal))
        headers = self.identity()
        headers["Accept"] = "application/json, text/event-stream"
        headers["Content-Type"] = "application/json"
        if version:
            # 2026 stateless requests carry the version in the stdio message.
            headers["MCP-Protocol-Version"] = version
            headers["Mcp-Method"] = method
            name = params.get(NAME_PARAMS.get(method))
            if isinstance(name, str):
                headers["Mcp-Name"] = header_name(name)
        elif self.protocol and method != "initialize":
            headers["MCP-Protocol-Version"] = self.protocol
        if self.session and method != "initialize":
            headers["MCP-Session-Id"] = self.session
        data = json.dumps(message, ensure_ascii=False).encode("utf-8")
        request = Request(self.endpoint, data=data, headers=headers, method="POST")
        try:
            response = self.opener.open(request, timeout=TOOL_TIMEOUT if method == "tools/call" else REQUEST_TIMEOUT)
        except HTTPError as error:
            with error:
                if error.headers.get_content_type() == "application/json":
                    body = error.read(MAX_REPLY + 1)
                    if len(body) <= MAX_REPLY:
                        try:
                            failure = json.loads(body)
                        except ValueError:
                            failure = None
                        if isinstance(failure, dict) and isinstance(failure.get("error"), dict):
                            return rpc_error(message.get("id"), failure["error"]["code"], failure["error"]["message"])
                        # The platform's own refusals (no token, database down) say why in `detail`.
                        if isinstance(failure, dict) and isinstance(failure.get("detail"), str) and failure["detail"]:
                            raise ValueError(f"Platform returned HTTP {error.code}: {failure['detail'][:300]}") from error
            raise ValueError(f"Platform returned HTTP {error.code}") from error

        with response:
            if response.status == 202:
                if method is not None and "id" in message:
                    raise ValueError("Platform accepted request without a response")
                return None
            if response.headers.get_content_type() != "application/json":
                raise ValueError("Platform must enable JSON responses on /mcp")
            raw = response.read(MAX_REPLY + 1)
            if len(raw) > MAX_REPLY:
                raise ValueError("Platform reply exceeds its size limit")
            result = json.loads(raw)
            if not isinstance(result, dict) or result.get("id") != message.get("id"):
                raise ValueError("Invalid platform response ID")
            if method == "initialize" and "result" in result:
                self.protocol = result["result"]["protocolVersion"]
                self.session = response.headers.get("MCP-Session-Id")
            return result


def activity_home():
    """Where the hook keeps its files: the same rule as client/hook.py."""
    return Path(os.environ.get("AIPM_HOME") or Path.home() / ".aipm-hub")


# ---- The command line: one tool call from a terminal, a script or a hook, over the same bridge.

def emit(stream, value):
    """Write text, or anything else as JSON, to a text stream or as UTF-8 to a byte stream."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    text = text.rstrip("\n") + "\n"
    stream.write(text if isinstance(stream, io.TextIOBase) else text.encode("utf-8"))
    stream.flush()


def rpc(bridge, method, params):
    """One request to the platform outside a session: its result, or Refusal with the reason it gave."""
    answer = bridge.forward({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if not isinstance(answer, dict):
        raise ValueError("Platform did not answer")
    if "error" in answer:
        error = answer["error"]
        raise Refusal(str(error.get("message") if isinstance(error, dict) else error))
    result = answer.get("result")
    return result if isinstance(result, dict) else {}


def tool_list(bridge):
    tools = rpc(bridge, "tools/list", {}).get("tools")
    if not isinstance(tools, list):
        raise ValueError("Platform did not list its tools")
    return [tool for tool in tools if isinstance(tool, dict) and isinstance(tool.get("name"), str)]


def find_tool(tools, name):
    for tool in tools:
        if tool["name"] == name:
            return tool
    near = [tool["name"] for tool in tools if name in tool["name"] or tool["name"] in name]
    raise Usage(f"没有叫 {name} 的工具。" + (f"相近的有：{'、'.join(near[:8])}" if near else "用 tools 看有哪些"))


def read_only(tool):
    notes = tool.get("annotations")
    return isinstance(notes, dict) and notes.get("readOnlyHint") is True


def gist(text, limit=64):
    """The first sentence of a description, on one line."""
    line = " ".join(str(text or "").split())
    line = line.split("。", 1)[0]
    return line if len(line) <= limit else line[:limit - 1] + "…"


def kinds(schema):
    """The JSON types a parameter takes, without null, each once."""
    if not isinstance(schema, dict):
        return []
    options = schema.get("anyOf") if isinstance(schema.get("anyOf"), list) else [schema]
    found = [option.get("type") for option in options if isinstance(option, dict)]
    return list(dict.fromkeys(kind for kind in found if isinstance(kind, str) and kind != "null"))


JSON_KINDS = {bool: ("boolean",), int: ("integer", "number"), float: ("number",), str: ("string",), list: ("array",), dict: ("object",)}


def typed(schema, raw):
    """A value typed as `key=value`, as the type the tool takes: plain text stays the text it is.

    What reads as JSON counts as JSON only when the tool takes that type: for a list of revisions
    `revisions=48213` is the one revision "48213", not a number the platform would refuse.
    """
    wanted = kinds(schema)
    if wanted and all(kind == "string" for kind in wanted):
        return raw
    try:
        value = json.loads(raw)
    except ValueError:
        pass
    else:
        if not wanted or value is None or any(kind in wanted for kind in JSON_KINDS.get(type(value), ())):
            return value
    if "array" in wanted:
        return [part.strip() for part in raw.split(",") if part.strip()]
    return raw


def json_object(text, source):
    try:
        value = json.loads(text)
    except ValueError as error:
        raise Usage(f"{source} 不是合法的 JSON：{error}") from None
    if not isinstance(value, dict):
        raise Usage(f"{source} 要是一个 JSON 对象，如 {{\"task\": \"TASK-12\"}}")
    return value


def cli_words(words, stdin):
    """(arguments given as JSON, key=value pairs, options) from what follows `call <tool>`. Asks the platform nothing."""
    given, pairs, options = {}, [], {}
    index = 0
    while index < len(words):
        word = words[index]
        flag, joined, value = word.partition("=")
        if flag in CLI_VALUED:
            if joined:  # --pick=status,title
                index += 1
            elif index + 1 < len(words) and not words[index + 1].startswith("--"):
                value, index = words[index + 1], index + 2
            else:  # nothing follows, or the next option does: it is not this one's value
                raise Usage(f"{flag} 后面要跟一个值")
            if flag == "--json":
                try:
                    given.update(json_object(value, "--json 的内容"))
                except Usage as problem:
                    if '"' in value:
                        raise
                    # Windows PowerShell 5.1 hands '{"task": "TASK-12"}' to a program as {task: TASK-12}.
                    raise Usage(f"{problem}。里面一个双引号都没有：Windows PowerShell 5.1 会把它们去掉，在那里改用 --file") from None
            elif flag == "--file":
                try:
                    data = stdin.read() if value == "-" else Path(os.path.expanduser(value)).read_bytes()
                    text = data.decode("utf-8-sig") if isinstance(data, bytes) else data
                except (OSError, UnicodeError) as error:
                    raise Usage(f"读不了 {value}：{error}。要 UTF-8 的 JSON 文件") from None
                given.update(json_object(text, "标准输入" if value == "-" else value))
            else:
                options[flag[2:]] = value
        elif "=" in word and not word.startswith("-"):
            pairs.append(word.split("=", 1))
            index += 1
        else:
            # PowerShell hands `--pick status,title` over as three words unless the value is quoted.
            hint = "" if word.startswith("-") else "。PowerShell 里带逗号的值要加引号，如 --pick \"status,title\""
            raise Usage(f"看不懂 {word}。参数写成 键=值，或者用 --json、--file{hint}")
    return given, pairs, options


def dig(value, parts):
    if not parts:
        return value
    if isinstance(value, list):
        return [dig(entry, parts) for entry in value]
    return dig(value.get(parts[0]), parts[1:]) if isinstance(value, dict) else None


def has(value, parts):
    """Whether the answer has this field. One that is null has it, and so has one under a null."""
    if not parts or value is None:
        return True
    if isinstance(value, list):  # an empty list lacks nothing: no tasks matched is not a mistyped field
        return not value or any(has(entry, parts) for entry in value)
    return isinstance(value, dict) and parts[0] in value and has(value[parts[0]], parts[1:])


def from_here(message):
    """A tool call with the local files it names made absolute.

    A session has to give absolute paths, because the bridge does not run where the Agent works.
    A command typed in a terminal runs right there, so its paths may be relative to it.
    """
    def absolute(raw):
        path = Path(os.path.expanduser(raw.strip()))
        return raw if path.is_absolute() else str(Path.cwd() / path)

    params = message["params"]
    arguments = dict(params["arguments"])
    if local_upload(message) is not None:
        arguments["path"] = absolute(arguments["path"])
    if local_diff(message) is not None:
        arguments["diff_path"] = absolute(arguments["diff_path"])
    changes = local_changes(message)
    if changes is not None:
        arguments[changes[1]] = [
            {**entry, "path": absolute(entry["path"])} if isinstance(entry, dict) and names_path(entry) else entry
            for entry in arguments[changes[1]]
        ]
    return {**message, "params": {**params, "arguments": arguments}}


def save_images(images, folder, tool):
    """Write the pictures a tool returned into `folder`; returns the files written."""
    target = Path(os.path.expanduser(folder))
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for number, image in enumerate(images, 1):
        suffix = IMAGE_SUFFIXES.get(image.get("mimeType"), ".bin")
        path = target / f"{tool}-{number}{suffix}"
        path.write_bytes(base64.b64decode(image.get("data") or ""))
        written.append(str(path))
    return written


def cli_tools(words, bridge, out):
    raw = "--raw" in words
    names = [word for word in words if word != "--raw"]
    if len(names) > 1 or any(name.startswith("-") for name in names):
        raise Usage("tools 后面最多跟一个工具名")
    tools = tool_list(bridge)
    if not names:
        width = max((len(tool["name"]) for tool in tools), default=0)
        emit(out, tools if raw else "\n".join(
            f"{tool['name'].ljust(width)}  {'只读' if read_only(tool) else '写入'}  {gist(tool.get('description'))}"
            for tool in sorted(tools, key=lambda tool: tool["name"])
        ))
        return 0
    tool = find_tool(tools, names[0])
    if raw:
        emit(out, tool)
        return 0
    schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    lines = [f"{tool['name']}（{'只读' if read_only(tool) else '写入'}）", "", str(tool.get("description") or "").strip(), ""]
    lines.append("参数：" if properties else "没有参数。")
    for key, about in properties.items():
        about = about if isinstance(about, dict) else {}
        need = "必填" if key in required else "可选"
        lines.append(f"  {key}  {'|'.join(kinds(about)) or 'any'}  {need}  {' '.join(str(about.get('description') or '').split())}")
    emit(out, "\n".join(lines))
    return 0


def cli_call(words, bridge, out, err, stdin):
    if not words or words[0].startswith("-") or "=" in words[0]:
        raise Usage("call 后面先写工具名")
    name, found = words[0], {}

    def properties():
        if "tool" not in found:
            found["tool"] = find_tool(tool_list(bridge), name)
        schema = found["tool"].get("inputSchema")
        known = schema.get("properties") if isinstance(schema, dict) else None
        return known if isinstance(known, dict) else {}

    given, pairs, options = cli_words(words[1:], stdin)
    # Whatever is wrong with the command is found before the platform is asked for anything: a call that
    # ends as "mistyped" must not have written, or a script that tries again writes twice.
    label = options.get("as", "").strip()
    if "as" in options and not label:
        raise Usage("--as 后面写一个名字")
    picks = [path.strip() for path in options.get("pick", "").split(",") if path.strip()]
    if "pick" in options and not picks:
        raise Usage("--pick 后面写字段名，如 --pick status,title")
    folder = Path(os.path.expanduser(options["save-images"])) if "save-images" in options else None
    if folder is not None and folder.exists() and not folder.is_dir():
        raise Usage(f"--save-images 要填目录，{folder} 是一个文件")
    if label:  # before the first request, so that looking up the parameters is recorded under the same name
        bridge.agent = f"{CLI_AGENT}/{label}"[:MAX_HEADER]
    arguments = dict(given)
    if pairs:
        known = properties()
        for key, raw in pairs:
            if key not in known:
                raise Usage(f"{name} 没有参数 {key}。它的参数有：{'、'.join(known) or '（无）'}")
            arguments[key] = typed(known[key], raw)
    message = from_here({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    result = rpc(bridge, "tools/call", message["params"])
    content = result.get("content") if isinstance(result.get("content"), list) else []
    content = [part for part in content if isinstance(part, dict)]
    text = "\n".join(part["text"] for part in content if part.get("type") == "text" and isinstance(part.get("text"), str))
    if result.get("isError") is True:
        raise Refusal(text or "平台拒绝了这次调用")
    # The platform has done what was asked: from here on nothing ends as if it had not.
    payload = result.get("structuredContent")
    if payload is None:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = text
    if picks and isinstance(payload, str):
        emit(err, "这个工具返回的不是 JSON，--pick 没有生效")
    elif picks:
        if isinstance(payload, dict) and not any(has(payload, path.split(".")) for path in picks):
            emit(err, f"这些字段都没有取到。结果最外层有：{'、'.join(payload) or '（空）'}")
        chosen = {path: dig(payload, path.split(".")) for path in picks}
        payload = chosen[picks[0]] if len(picks) == 1 else chosen
    emit(out, payload)
    images = [part for part in content if part.get("type") == "image"]
    if images and folder is not None:
        try:
            emit(err, "图片已存到：" + "、".join(save_images(images, folder, name)))
        except OSError as error:
            emit(err, f"调用已经成功，但图片没有存下来（{error.strerror or error}）。要图片就用只读的工具再取一次，不要重跑写入")
    elif images:
        emit(err, f"返回里有 {len(images)} 张图片，加 --save-images 目录 可以存下来")
    try:  # as a session does after a delivery; the delivery stands whatever becomes of the count
        task = delivered_task(message, {"result": result})
        if task:
            bridge.report_process(task)
    except Exception as error:
        emit(err, f"过程计数没有发出（{error}）")
    return 0


def usage_asked(command, words):
    """(whether help was asked for, the tool it was asked about or None) in what follows `tools` or `call`.

    After `call` the tool is the first word and nothing else: further on, a bare word is the value of an option.
    """
    if not any(word in ("-h", "--help") for word in words):
        return False, None
    named = [word for word in (words[:1] if command == "call" else words) if not word.startswith("-") and "=" not in word]
    return True, named[0] if named else None


def cli(argv, bridge, out=None, err=None, stdin=None):
    """Run one command in place of a stdio session; returns the exit code: 0 done, 1 refused or unreachable, 2 mistyped."""
    out = out or (sys.stdout if sys.stdout.isatty() else sys.stdout.buffer)
    err = err or (sys.stderr if sys.stderr.isatty() else sys.stderr.buffer)
    bridge.agent = CLI_AGENT
    try:
        asked, tool = usage_asked(argv[0], argv[1:])
        if asked and tool:  # `call get_task --help`: what that tool takes
            return cli_tools([tool], bridge, out)
        if asked:
            emit(out, CLI_USAGE)
            return 0
        if argv[0] == "tools":
            return cli_tools(argv[1:], bridge, out)
        return cli_call(argv[1:], bridge, out, err, stdin or sys.stdin.buffer)
    except Usage as problem:
        emit(err, f"{problem}\n\n{CLI_USAGE}")
        return 2
    except Refusal as refusal:
        emit(err, str(refusal))
        return 1
    except (OSError, ValueError, http.client.HTTPException) as error:
        emit(err, f"调用没有成功（{bridge.origin}）：{error}")
        return 1


def main():
    if sys.argv[1:] and sys.argv[1] in CLI_COMMANDS and usage_asked(sys.argv[1], sys.argv[2:]) == (True, None):
        # How to use it takes neither the platform nor a token: it is what is typed before either is set up.
        emit(sys.stdout if sys.stdout.isatty() else sys.stdout.buffer, CLI_USAGE)
        return 0
    token = os.environ.get("AIPM_TOKEN", "").strip()
    token_file = os.environ.get("AIPM_TOKEN_FILE")
    if not token and not token_file and (activity_home() / "token").is_file():
        token_file = str(activity_home() / "token")  # where the install steps put it: a terminal sets no variables
    if not token and token_file:
        token = Path(token_file).read_text(encoding="utf-8-sig").strip()
    if not token or not token.isascii() or not token.isprintable():
        raise ValueError("Provide a printable ASCII token in AIPM_TOKEN or AIPM_TOKEN_FILE")
    origin = os.environ.get("AIPM_URL", "").strip()
    if not origin:
        raise ValueError("Set AIPM_URL to the platform's address")
    bridge = Bridge(origin, token)
    if sys.argv[1:] and sys.argv[1] in CLI_COMMANDS:
        return cli(sys.argv[1:], bridge)
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
        except (UnicodeError, ValueError):
            reply(rpc_error(None, -32700, "Invalid JSON"))
            continue
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            reply(rpc_error(None, -32600, "Invalid JSON-RPC message"))
            continue
        try:
            result = bridge.forward(message)
        except (OSError, ValueError, http.client.HTTPException, TypeError, KeyError, AttributeError) as error:
            if "id" not in message:
                print(f"aipm: {error}", file=sys.stderr)
                continue
            result = rpc_error(message["id"], -32000, f"Platform transport error: {error}")
        if result is not None and "id" in message:
            reply(result)
            # The host already has its reply: nothing below can change or hold it back.
            try:
                task = delivered_task(message, result)
                if task:
                    bridge.report_process(task)
            except Exception as error:
                print(f"aipm: process report not sent ({error})", file=sys.stderr)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        print(f"aipm: {exc}", file=sys.stderr)
        sys.exit(1)
