"""Read-only questions to Git: dev commits (local repo or cached bare mirror) and merge-readiness checks."""

import hashlib
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from hub import local, svn

WINDOW = 500        # newest unmerged dev commits read together with their files
FRESH = 120         # seconds a merge snapshot is reused
FETCH_FRESH = 60    # seconds a remote bare mirror fetch is reused
RETRY = 30          # seconds a failure is cached so an unreachable remote does not stall every request
TIMEOUT = 30        # seconds a fast local git command may take
FETCH_TIMEOUT = 120 # seconds a remote git clone/fetch may take
RETRY_DELAY = 0.8

TRANSIENT = re.compile(
    r"(?:could not resolve host|connection (?:timed out|reset|refused)|"
    r"failed to connect|remote end hung up|temporary failure|early EOF|TLS|SSL)",
    re.I,
)
SHA_RE = re.compile(r"^[0-9a-f]{7,64}$", re.I)
DEPENDS = re.compile(r"(?im)^\s*depends\s*[:：]\s*([0-9a-f]{7,64}(?:\s*[,，]\s*[0-9a-f]{7,64})*)\b")
FIXES = re.compile(r"(?im)^\s*fixes\s*[:：]\s*([0-9a-f]{7,64}(?:\s*[,，]\s*[0-9a-f]{7,64})*)\b")
LOG_FORMAT = "%x1e%H%x1f%an%x1f%aI%x1f%B%x1f"


@dataclass(frozen=True)
class Commit:
    sha: str
    author: str
    at: str
    summary: str
    files: tuple[str, ...]
    depends: tuple[str, ...]
    fixes: tuple[str, ...]
    needs_package: bool
    message: str = field(default="", compare=False)


@dataclass(frozen=True)
class Snapshot:
    eligible: frozenset[str]
    eligible_order: tuple[str, ...]
    merged: frozenset[str]
    commits: dict[str, Commit]
    resolved: dict[str, str]
    single_branch: bool
    at: datetime


class Unavailable(Exception):
    """Git could not answer. The message is for people, in Chinese."""


def short_sha(sha: str, length: int = 8) -> str:
    return sha[:length] if len(sha) > length else sha


def _references(pattern: re.Pattern[str], message: str) -> tuple[str, ...]:
    seen: list[str] = []
    for group in pattern.findall(message):
        for token in re.findall(r"[0-9a-f]{7,64}", group, re.I):
            lowered = token.lower()
            if lowered not in seen:
                seen.append(lowered)
    return tuple(seen)


def _parse_log(raw: str) -> list[Commit]:
    commits: list[Commit] = []
    for record in raw.split("\x1e"):
        if not record:
            continue
        parts = record.split("\x1f", 4)
        if len(parts) < 4:
            continue
        sha = parts[0].strip().lower()
        if not SHA_RE.fullmatch(sha):
            continue
        author = parts[1].strip()
        at = parts[2].strip()
        message = parts[3].rstrip("\r\n")
        files_block = parts[4] if len(parts) > 4 else ""
        files = tuple(sorted({line.strip() for line in files_block.splitlines() if line.strip()}))
        summary = next((line.strip() for line in message.splitlines() if line.strip()), "")
        commits.append(Commit(
            sha=sha, author=author, at=at, summary=summary, files=files,
            depends=_references(DEPENDS, message), fixes=_references(FIXES, message),
            needs_package=bool(svn.NEEDS_PACKAGE.search(message)), message=message,
        ))
    return commits


def _is_remote_url(repo: str) -> bool:
    if Path(repo).exists():
        return False
    return bool(re.match(r"^(?:https?|ssh|git|file)://", repo, re.I) or re.match(r"^[^/\s]+@[^:\s]+:", repo))


class Source:
    """Read-only Git repository source supporting local paths and cached bare mirrors."""

    kind = "git"

    def __init__(
        self,
        repo: str,
        dev: str = "main",
        base: str = "",
        *,
        command: Sequence[str] = ("git",),
        user: str = "",
        token_file: str = "",
        ssh_key: str = "",
        mirror_dir: str | Path | None = None,
    ):
        self.repo = repo.strip()
        self.dev = (dev or "main").strip()
        self.base = base.strip()
        self.command = tuple(command)
        self.user = user.strip()
        self.token_file = token_file.strip()
        self.ssh_key = ssh_key.strip()
        self._mirror_root = Path(mirror_dir) if mirror_dir else (local.LOCAL / "git-mirror")
        self._lock = threading.Lock()
        self._fetch_lock = threading.Lock()
        self._fetched_at = 0.0
        self._expires = 0.0
        self._last: Snapshot | None = None
        self._error = ""
        self._asked: set[str] = set()

    @property
    def is_remote(self) -> bool:
        return _is_remote_url(self.repo)

    def _git_dir(self) -> Path:
        if not self.is_remote:
            path = Path(self.repo)
            if not path.is_dir():
                raise Unavailable(f"Git 没有回应：找不到仓库目录 {self.repo}")
            return path
        digest = hashlib.sha256(self.repo.encode("utf-8")).hexdigest()[:16]
        return self._mirror_root / f"{digest}.git"

    def _askpass_script(self, scratch: Path) -> Path:
        """Create a temporary GIT_ASKPASS helper that reads token_file from disk without putting secrets in argv/env."""
        token_path = Path(self.token_file)
        if not token_path.is_file():
            raise Unavailable("Git 没有回应：令牌文件读不出来")
        try:
            token_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as error:
            raise Unavailable("Git 没有回应：令牌文件读不出来") from error

        helper_py = scratch / "askpass.py"
        helper_py.write_text(
            "import pathlib, sys\n"
            "prompt = (sys.argv[1] if len(sys.argv) > 1 else '').lower()\n"
            f"user = {self.user or 'x-access-token'!r}\n"
            f"token_file = pathlib.Path({str(token_path)!r})\n"
            "if 'username' in prompt:\n"
            "    print(user)\n"
            "else:\n"
            "    print(token_file.read_text(encoding='utf-8-sig').strip())\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            wrapper = scratch / "askpass.cmd"
            wrapper.write_text(f'@"{sys.executable}" "{helper_py}" %*\r\n', encoding="utf-8")
        else:
            wrapper = scratch / "askpass.sh"
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{helper_py}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o700)
        return wrapper

    def _run(
        self,
        *args: str,
        cwd: Path | None = None,
        timeout: int = TIMEOUT,
        stdin_text: str | None = None,
        network: bool = False,
        allow_fail: bool = False,
    ) -> tuple[int, str, str]:
        command = [*self.command, "-c", "core.quotepath=false"]
        if cwd is not None:
            command.extend(["-C", str(cwd)])
        command.extend(args)

        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
        if self.ssh_key:
            key_path = Path(self.ssh_key)
            if not key_path.is_file():
                raise Unavailable("Git 没有回应：SSH 密钥文件读不出来")
            posix_key = key_path.as_posix().replace('"', '\\"')
            env["GIT_SSH_COMMAND"] = f'ssh -i "{posix_key}" -o IdentitiesOnly=yes -o BatchMode=yes'

        attempts = 2 if network else 1
        with tempfile.TemporaryDirectory(prefix="aipm-git-") as scratch:
            if network and self.token_file:
                env["GIT_ASKPASS"] = str(self._askpass_script(Path(scratch)))
            for attempt in range(attempts):
                try:
                    result = subprocess.run(
                        command,
                        input=stdin_text.encode("utf-8") if stdin_text is not None else None,
                        stdin=subprocess.DEVNULL if stdin_text is None else None,
                        capture_output=True,
                        timeout=timeout,
                        env=env,
                    )
                except FileNotFoundError as error:
                    raise Unavailable("Git 没有回应：找不到 git 程序") from error
                except subprocess.TimeoutExpired as error:
                    raise Unavailable(f"Git 没有回应：超过 {timeout} 秒") from error
                except OSError as error:
                    raise Unavailable("Git 没有回应：无法启动 git 程序") from error
                stdout = result.stdout.decode("utf-8", errors="replace")
                stderr = result.stderr.decode("utf-8", errors="replace")
                if result.returncode == 0 or allow_fail:
                    return result.returncode, stdout, stderr
                if attempt == 0 and network and TRANSIENT.search(stderr):
                    time.sleep(RETRY_DELAY)
                    continue
                reason = next((line.strip() for line in stderr.splitlines() if line.strip()), "命令执行失败")
                raise Unavailable("Git 没有回应：" + reason[:200])
        raise Unavailable("Git 没有回应：命令执行失败")

    def _sync(self, *, force: bool = False) -> Path:
        repo_dir = self._git_dir()
        if not self.is_remote:
            return repo_dir
        with self._fetch_lock:
            now_mono = time.monotonic()
            if not force and repo_dir.is_dir() and (now_mono - self._fetched_at) < FETCH_FRESH:
                return repo_dir
            self._mirror_root.mkdir(parents=True, exist_ok=True)
            if not repo_dir.is_dir():
                tmp_target = self._mirror_root / f".pending-{repo_dir.name}-{os.getpid()}"
                if tmp_target.exists():
                    import shutil
                    shutil.rmtree(tmp_target, ignore_errors=True)
                try:
                    self._run("clone", "--bare", self.repo, str(tmp_target), timeout=FETCH_TIMEOUT, network=True)
                    tmp_target.replace(repo_dir)
                except Exception:
                    import shutil
                    shutil.rmtree(tmp_target, ignore_errors=True)
                    raise
            else:
                self._run(
                    "fetch", "--prune", "origin", "+refs/heads/*:refs/heads/*",
                    cwd=repo_dir, timeout=FETCH_TIMEOUT, network=True,
                )
            self._fetched_at = time.monotonic()
            return repo_dir

    def _resolve_branch(self, repo_dir: Path, branch: str, label: str) -> str:
        for candidate in (branch, f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
            code, out, _ = self._run(
                "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}",
                cwd=repo_dir, allow_fail=True,
            )
            if code == 0 and out.strip():
                return candidate
        raise Unavailable(f"Git 没有回应：找不到{label}分支 {branch}")

    def _resolve_commit(self, repo_dir: Path, ref: str) -> str | None:
        token = ref.strip().lower()
        if not SHA_RE.fullmatch(token):
            return None
        code, out, _ = self._run(
            "rev-parse", "--verify", "--quiet", f"{token}^{{commit}}",
            cwd=repo_dir, allow_fail=True,
        )
        if code == 0 and (full := out.strip().lower()) and SHA_RE.fullmatch(full):
            return full
        return None

    def _is_ancestor(self, repo_dir: Path, ancestor: str, descendant: str) -> bool:
        code, _, _ = self._run(
            "merge-base", "--is-ancestor", ancestor, descendant,
            cwd=repo_dir, allow_fail=True,
        )
        return code == 0

    def _is_cherry_merged(self, repo_dir: Path, base_ref: str, sha: str) -> bool:
        """True if `sha` is already an ancestor of `base_ref` or its patch-id was cherry-picked onto `base_ref`."""
        if self._is_ancestor(repo_dir, sha, base_ref):
            return True
        code, out, _ = self._run(
            "cherry", base_ref, sha, f"{sha}^",
            cwd=repo_dir, allow_fail=True,
        )
        if code == 0:
            for line in out.splitlines():
                parts = line.strip().split()
                if len(parts) == 2 and parts[0] == "-" and parts[1].lower() == sha:
                    return True
        return False

    def _read_commits(self, repo_dir: Path, shas: Sequence[str]) -> dict[str, Commit]:
        if not shas:
            return {}
        _, out, _ = self._run(
            "log", "--no-walk=unsorted", "--stdin", f"--format={LOG_FORMAT}", "--name-only", "--no-renames",
            cwd=repo_dir, stdin_text="\n".join(shas) + "\n",
        )
        return {commit.sha: commit for commit in _parse_log(out)}

    def newest(self, *, force: bool = False) -> str:
        """Full SHA of the latest commit on the dev branch."""
        repo_dir = self._sync(force=force)
        dev_ref = self._resolve_branch(repo_dir, self.dev, "开发")
        _, out, _ = self._run("rev-parse", "--verify", f"{dev_ref}^{{commit}}", cwd=repo_dir)
        sha = out.strip().lower()
        if not SHA_RE.fullmatch(sha):
            raise Unavailable("Git 没有回应：读取最新提交失败")
        return sha

    def log(self, *, after: str | None = None, limit: int = 100, force: bool = False) -> list[Commit]:
        """Dev branch commits with changed files, oldest first."""
        repo_dir = self._sync(force=force)
        dev_ref = self._resolve_branch(repo_dir, self.dev, "开发")
        if after and self._is_ancestor(repo_dir, after, dev_ref):
            # Take up to `limit` commits after `after` on dev_ref, oldest first.
            _, out, _ = self._run(
                "log", f"--format={LOG_FORMAT}", "--name-only", "--no-renames",
                "--reverse", "-n", str(limit), f"{after}..{dev_ref}",
                cwd=repo_dir,
            )
            return _parse_log(out)
        # First scan or after a force-push/rebase: read the newest `limit` commits on dev, oldest first.
        _, out, _ = self._run(
            "log", f"--format={LOG_FORMAT}", "--name-only", "--no-renames",
            "-n", str(limit), dev_ref,
            cwd=repo_dir,
        )
        return list(reversed(_parse_log(out)))

    def _fetch(self, wanted: set[str], *, force: bool = False) -> Snapshot:
        at = datetime.now(timezone.utc)
        repo_dir = self._sync(force=force)
        dev_ref = self._resolve_branch(repo_dir, self.dev, "开发")

        resolved: dict[str, str] = {}
        for ref in wanted:
            if full := self._resolve_commit(repo_dir, ref):
                resolved[ref] = full

        if not self.base:
            # Single-branch mode: verify requested commits are on dev_ref.
            on_dev = [sha for sha in dict.fromkeys(resolved.values()) if self._is_ancestor(repo_dir, sha, dev_ref)]
            order: tuple[str, ...] = ()
            if on_dev:
                _, rev_out, _ = self._run(
                    "rev-list", "--reverse", "--topo-order", "--no-walk=unsorted", "--stdin",
                    cwd=repo_dir, stdin_text="\n".join(on_dev) + "\n",
                )
                order = tuple(line.strip().lower() for line in rev_out.splitlines() if SHA_RE.fullmatch(line.strip()))
            commits = self._read_commits(repo_dir, list(order))
            return Snapshot(
                eligible=frozenset(order), eligible_order=order, merged=frozenset(),
                commits=commits, resolved=resolved, single_branch=True, at=at,
            )

        base_ref = self._resolve_branch(repo_dir, self.base, "稳定")
        _, out, _ = self._run(
            "rev-list", "--reverse", "--cherry-pick", "--right-only", "--no-merges", f"{base_ref}...{dev_ref}",
            cwd=repo_dir,
        )
        eligible_order = tuple(line.strip().lower() for line in out.splitlines() if SHA_RE.fullmatch(line.strip()))
        eligible = frozenset(eligible_order)

        wanted_full = set(resolved.values())
        read_list = list(dict.fromkeys([*eligible_order[-WINDOW:], *(sha for sha in eligible_order if sha in wanted_full)]))
        raw_commits = self._read_commits(repo_dir, read_list)

        # Resolve short SHAs inside Depends:/Fixes: trailers to canonical full SHAs when possible.
        commits: dict[str, Commit] = {}
        trailer_refs: set[str] = set()
        for sha, commit in raw_commits.items():
            dep_resolved = []
            for dep in commit.depends:
                full = resolved.get(dep) or self._resolve_commit(repo_dir, dep)
                if full:
                    resolved[dep] = full
                    dep_resolved.append(full)
                else:
                    dep_resolved.append(dep)
            fix_resolved = []
            for fix in commit.fixes:
                full = resolved.get(fix) or self._resolve_commit(repo_dir, fix)
                if full:
                    resolved[fix] = full
                    fix_resolved.append(full)
                    trailer_refs.add(full)
                else:
                    fix_resolved.append(fix)
            commits[sha] = Commit(
                sha=commit.sha, author=commit.author, at=commit.at, summary=commit.summary,
                files=commit.files, depends=tuple(dict.fromkeys(dep_resolved)),
                fixes=tuple(dict.fromkeys(fix_resolved)), needs_package=commit.needs_package,
                message=commit.message,
            )

        candidates_for_merged = (wanted_full | trailer_refs) - eligible
        merged = frozenset(sha for sha in candidates_for_merged if self._is_cherry_merged(repo_dir, base_ref, sha))
        return Snapshot(
            eligible=eligible, eligible_order=eligible_order, merged=merged,
            commits=commits, resolved=resolved, single_branch=False, at=at,
        )

    def snapshot(self, wanted: Iterable[str] = (), *, force: bool = False) -> Snapshot:
        wanted_set = {str(ref).strip().lower() for ref in wanted if str(ref).strip()}
        with self._lock:
            if not force and time.monotonic() < self._expires:
                if self._error:
                    raise Unavailable(self._error)
                last = self._last
                assert last is not None
                unseen = wanted_set - self._asked
                if not unseen:
                    return last
                self._asked |= wanted_set
            else:
                self._asked = set(wanted_set)
            try:
                self._last = self._fetch(self._asked, force=force)
            except Unavailable as error:
                self._last = None
                self._error = str(error)
                self._expires = time.monotonic() + RETRY
                raise
            self._error = ""
            self._expires = time.monotonic() + FRESH
            return self._last


_sources: dict[tuple[str, str, str, str, str, str, str, str], Source] = {}
_sources_lock = threading.Lock()


def source() -> Source | None:
    """The read-only Git repository this platform is configured to observe, or None."""
    repo = os.getenv("AIPM_GIT_REPO", "").strip()
    if not repo:
        return None
    dev = os.getenv("AIPM_GIT_DEV", "").strip() or "main"
    base = os.getenv("AIPM_GIT_BASE", "").strip()
    program = os.getenv("AIPM_GIT_BIN", "").strip() or "git"
    user = os.getenv("AIPM_GIT_USER", "").strip()
    token_file = os.getenv("AIPM_GIT_TOKEN_FILE", "").strip()
    ssh_key = os.getenv("AIPM_GIT_SSH_KEY", "").strip()
    mirror_dir = os.getenv("AIPM_GIT_MIRROR_DIR", "").strip()
    key = (repo, dev, base, program, user, token_file, ssh_key, mirror_dir)
    with _sources_lock:
        if key not in _sources:
            _sources[key] = Source(
                repo, dev, base, command=(program,), user=user, token_file=token_file,
                ssh_key=ssh_key, mirror_dir=mirror_dir or None,
            )
        return _sources[key]
