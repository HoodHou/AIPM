"""Unified read-only VCS selector: Git (AIPM_GIT_REPO) or SVN (AIPM_SVN_DEV + AIPM_SVN_BASE)."""

import os
import re

from hub import git_vcs, svn

SVN_NUM_RE = re.compile(r"^[0-9]{1,10}$")
GIT_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$", re.I)


def active() -> git_vcs.Source | svn.Source | None:
    """Return the active read-only VCS source, or None when neither Git nor SVN is configured.

    Optional `AIPM_VCS` (`git` or `svn`) chooses explicitly when both are configured; otherwise
    Git takes precedence when `AIPM_GIT_REPO` is set, falling back to SVN.
    """
    preferred = os.getenv("AIPM_VCS", "").strip().lower()
    if preferred == "svn":
        return svn.source()
    if preferred == "git":
        return git_vcs.source()
    return git_vcs.source() or svn.source()


def kind(source: git_vcs.Source | svn.Source | None = None) -> str:
    target = source if source is not None else active()
    if isinstance(target, git_vcs.Source):
        return "git"
    if isinstance(target, svn.Source):
        return "svn"
    return ""


def is_git_sha(value: str) -> bool:
    raw = str(value).strip()
    if not GIT_SHA_RE.fullmatch(raw):
        return False
    if len(raw) in (40, 64):
        return True
    if any(ch in "abcdefABCDEF" for ch in raw):
        return True
    return raw.startswith("0")


def format_revision(value: str | int, *, short: bool = True) -> str:
    raw = str(value).strip()
    if is_git_sha(raw):
        lower = raw.lower()
        return lower[:8] if short and len(lower) > 8 else lower
    return f"r{raw}"
