"""Read-only questions to SVN: which dev commits are not in the stable branch yet, and what each one touched."""

import os
import re
import subprocess
import threading
import time
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

WINDOW = 500           # how many of the newest unmerged dev commits are read together with their files
FRESH = 120            # seconds an answer is reused: a release list left open asks the team's server this often, no more
RETRY = 30             # seconds a failure is reused, so an unreachable server does not make every request wait
TIMEOUT = 15           # seconds one fast svn command (info/log) may take
MERGEINFO_TIMEOUT = 60 # seconds `svn mergeinfo` may take over a VPN when hundreds of revisions wait to be merged
RETRY_DELAY = 0.8      # brief pause before one automatic retry on a transient network error
# SVN error codes emitted when a VPN or TCP link drops briefly; safe to retry once on read-only commands.
TRANSIENT = re.compile(r"\bE(?:170013|210002|000054|000060|000061|730054|730060|730061)\b")

# Keep these in step with client_tools/check_merge_health.py and client_tools/pack_server/server.py.
DEPENDS = re.compile(r"(?im)^\s*depends\s*[:：]\s*(r?\d+(?:\s*[,，]\s*r?\d+)*)\b")
FIXES = re.compile(r"(?im)^\s*fixes\s*[:：]\s*(r?\d+(?:\s*[,，]\s*r?\d+)*)\b")
NEEDS_PACKAGE = re.compile(r"(?<![不无没非])(?:只能跟新包|按跟新包处理|需要出新包|需出新包|必须换包|不能热更)")


@dataclass(frozen=True)
class Commit:
    revision: int
    author: str
    at: str
    summary: str
    files: tuple[str, ...]
    depends: tuple[int, ...]
    fixes: tuple[int, ...]
    needs_package: bool
    # Keep equality with existing merge snapshots, which only describe the summary and merge facts.
    message: str = field(default="", compare=False)


@dataclass(frozen=True)
class Snapshot:
    eligible: frozenset[int]
    # Of the revisions that were asked about, and those the read commits say they fix: the ones already in the
    # stable branch. Never every merged revision: that list grows with each release.
    merged: frozenset[int]
    commits: dict[int, Commit]
    at: datetime


class Unavailable(Exception):
    """SVN could not answer. The message is for people, in Chinese."""


def _references(pattern: re.Pattern[str], message: str) -> tuple[int, ...]:
    return tuple(sorted({int(n) for group in pattern.findall(message) for n in re.findall(r"\d+", group)}))


def _commit(revision: int, entry: ElementTree.Element, prefix: str) -> Commit:
    message = entry.findtext("msg", "")
    files = set()
    for path in entry.findall("paths/path"):
        if path.get("kind") != "dir" and path.text:
            name = path.text
            files.add(name.removeprefix(prefix) if name.startswith(prefix) else name.lstrip("/"))
    return Commit(
        revision=revision, author=entry.findtext("author", ""), at=entry.findtext("date", ""),
        summary=next((line.strip() for line in message.splitlines() if line.strip()), ""),
        files=tuple(sorted(files)), depends=_references(DEPENDS, message), fixes=_references(FIXES, message),
        # Exactly what the pack machine would decide, so nothing smarter than its own rule.
        needs_package=bool(NEEDS_PACKAGE.search(message)), message=message,
    )


def _runs(numbers: list[int]) -> Iterator[str]:
    """`[4310, 4317, 4318]` → `"4310"`, `"4317:4318"`: neighbours as one range for `svn log -r`."""
    start = end = numbers[0]
    for number in [*numbers[1:], None]:
        if number == end + 1:
            end = number
            continue
        yield str(start) if start == end else f"{start}:{end}"
        start = end = number


class Source:
    def __init__(
        self, dev: str, base: str, *, command: Sequence[str] = ("svn",), user: str = "", password_file: str = "",
    ):
        self.dev, self.base = dev, base
        self.command = tuple(command)
        self.user, self.password_file = user, password_file
        self._lock = threading.Lock()
        self._expires = 0.0
        self._last: Snapshot | None = None
        self._error = ""
        self._asked: set[int] = set()

    def _run(self, *args: str, timeout: int = TIMEOUT) -> str:
        command = [*self.command, "--non-interactive", *args]
        password = None
        if self.user and self.password_file:
            try:
                password = Path(self.password_file).read_text(encoding="utf-8-sig").strip().encode("utf-8")
            except (OSError, UnicodeError) as error:
                raise Unavailable("SVN 没有回应：密码文件读不出来") from error
            command.extend(["--no-auth-cache", "--username", self.user, "--password-from-stdin"])
        for attempt in range(2):
            try:
                result = subprocess.run(
                    command, input=password, stdin=subprocess.DEVNULL if password is None else None,
                    capture_output=True, timeout=timeout,
                )
            except FileNotFoundError as error:
                raise Unavailable("SVN 没有回应：找不到 svn 程序") from error
            except subprocess.TimeoutExpired as error:
                raise Unavailable(f"SVN 没有回应：超过 {timeout} 秒") from error
            except OSError as error:
                raise Unavailable("SVN 没有回应：无法启动 svn 程序") from error
            if not result.returncode:
                return result.stdout.decode("utf-8", errors="replace")
            stderr = result.stderr.decode("utf-8", errors="replace")
            if attempt == 0 and TRANSIENT.search(stderr):
                time.sleep(RETRY_DELAY)
                continue
            lines = stderr.splitlines()
            reason = next((line.strip() for line in lines if line.strip()), "日志读不出来")
            raise Unavailable("SVN 没有回应：" + reason[:200])
        raise Unavailable("SVN 没有回应：日志读不出来")

    def _unmerged(self) -> tuple[frozenset[int], frozenset[int]]:
        """Dev commits the stable branch does not have yet, and those it has only in part."""
        answer = self._run("mergeinfo", "--show-revs", "eligible", self.dev, self.base, timeout=MERGEINFO_TIMEOUT)
        lines = [line.strip() for line in answer.splitlines()]
        # A revision merged only in part is printed as `r123*`. The pack machine's bot counts it as neither waiting
        # nor merged, and so does this.
        return (
            frozenset(int(line[1:]) for line in lines if re.fullmatch(r"r\d+", line)),
            frozenset(int(line[1:-1]) for line in lines if re.fullmatch(r"r\d+\*", line)),
        )

    def _committed(self, numbers: set[int]) -> frozenset[int]:
        """Which of these revisions are commits on the dev branch."""
        newest = self.newest()
        known = {number for number in numbers if 0 < number <= newest}
        if not known:
            return frozenset()
        # One range from the oldest of them: SVN refuses a revision from before the branch existed when it is named
        # alone, and a range that starts there is fine. Without paths or messages a whole history is a small answer.
        answer = self._run("log", "--xml", "-q", "-r", f"{min(known)}:HEAD", self.dev)
        try:
            found = {int(entry.attrib["revision"]) for entry in ElementTree.fromstring(answer).findall("logentry")}
        except (ElementTree.ParseError, ValueError, KeyError) as error:
            raise Unavailable("SVN 没有回应：日志读不出来") from error
        return frozenset(known & found)

    def _log(self, *options: str) -> list[Commit]:
        answer = self._run("log", "--xml", "-v", *options, self.dev)
        prefix = "/" + unquote(urlsplit(self.dev).path.rstrip("/").rsplit("/", 1)[-1]) + "/"
        try:
            return [
                _commit(int(entry.attrib["revision"]), entry, prefix)
                for entry in ElementTree.fromstring(answer).findall("logentry")
            ]
        except (ElementTree.ParseError, ValueError, KeyError) as error:
            raise Unavailable("SVN 没有回应：日志读不出来") from error

    def newest(self) -> int:
        """The revision of the latest commit on the dev branch."""
        answer = self._run("info", "--show-item", "last-changed-revision", self.dev).strip()
        if not answer.isdecimal():
            raise Unavailable("SVN 没有回应：日志读不出来")
        return int(answer)

    def log(self, *, after: int | None = None, upto: int | None = None, limit: int) -> list[Commit]:
        """Dev commits with their files, oldest first. With no lower bound, take the newest commits."""
        if after is not None:
            end = str(upto) if upto is not None else "HEAD"
            return self._log("-r", f"{after + 1}:{end}", "-l", str(limit))
        return self._log("-l", str(limit))[::-1]

    def _fetch(self, wanted: set[int]) -> Snapshot:
        at = datetime.now(timezone.utc)
        eligible, partial = self._unmerged()
        commits = {}
        read = set(sorted(eligible)[-WINDOW:]) | (wanted & eligible)
        if read:
            # Ask for these revisions only. A commit that is never merged stays eligible for good, so one range
            # from the oldest to the newest would grow with every day of work.
            ranges = [argument for run in _runs(sorted(read)) for argument in ("-r", run)]
            commits = {c.revision: c for c in self._log(*ranges) if c.revision in read}
        # A dev commit is in the stable branch unless SVN still offers it for merging. Listing every merged revision
        # (`svn mergeinfo --show-revs merged`) says the same and took 38 seconds for 1973 of them in December 2026,
        # longer with each release, so only the revisions somebody asks about are looked up.
        asked = (wanted | {number for commit in commits.values() for number in commit.fixes}) - eligible - partial
        merged = self._committed(asked) if asked else frozenset()
        return Snapshot(eligible, merged, commits, at)

    def snapshot(self, wanted: Iterable[int] = ()) -> Snapshot:
        wanted = set(wanted)
        with self._lock:
            if time.monotonic() < self._expires:
                if self._error:
                    raise Unavailable(self._error)
                last = self._last
                # The kept answer will do, unless it has not read one of these commits or has never heard of one:
                # a revision registered the minute it was committed is newer than the answer, and a merged one is
                # only known once it was asked about. Asking again once is enough; a mistyped number stays unknown
                # however often SVN is asked.
                unknown = wanted - last.eligible - last.merged
                if (wanted & last.eligible) <= last.commits.keys() and unknown <= self._asked:
                    return last
                self._asked |= wanted
            else:
                self._asked = wanted
            try:
                # Everything asked about since the last expiry, so one version's page does not forget another's.
                self._last = self._fetch(self._asked)
            except Unavailable as error:
                self._last = None
                self._error = str(error)
                self._expires = time.monotonic() + RETRY
                raise
            self._error = ""
            self._expires = time.monotonic() + FRESH
            return self._last


_sources: dict[tuple[str, str, str, str, str], Source] = {}
_sources_lock = threading.Lock()


def source() -> Source | None:
    """The SVN this platform was told about, or None."""
    dev, base = os.getenv("AIPM_SVN_DEV", ""), os.getenv("AIPM_SVN_BASE", "")
    if not dev or not base:
        return None
    program = os.getenv("AIPM_SVN_BIN") or "svn"
    user, password_file = os.getenv("AIPM_SVN_USER", ""), os.getenv("AIPM_SVN_PASSWORD_FILE", "")
    key = (dev, base, program, user, password_file)
    with _sources_lock:
        if key not in _sources:
            _sources[key] = Source(dev, base, command=(program,), user=user, password_file=password_file)
        return _sources[key]
