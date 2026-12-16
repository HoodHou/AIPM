"""Configurable platform identity and work-item ID prefix."""

import os
import re

DEFAULT_PLATFORM_NAME = "AIPM 研发平台"
DEFAULT_ITEM_PREFIX = "TASK"
_PREFIX_RE = re.compile(r"^[A-Z][A-Z0-9]{0,15}$")


def platform_name() -> str:
    """Display name of this platform instance (`AIPM_PLATFORM_NAME`)."""
    raw = os.environ.get("AIPM_PLATFORM_NAME", "").strip()
    return raw or DEFAULT_PLATFORM_NAME


def item_prefix() -> str:
    """Uppercase work-item ID prefix without trailing hyphen (`AIPM_ITEM_PREFIX`, default `TASK`)."""
    raw = os.environ.get("AIPM_ITEM_PREFIX", "").strip().rstrip("-").upper()
    if not raw:
        return DEFAULT_ITEM_PREFIX
    if not _PREFIX_RE.fullmatch(raw):
        raise ValueError(
            f"AIPM_ITEM_PREFIX 需以字母开头且仅包含 1-16 位 ASCII 字母或数字，收到：{raw!r}"
        )
    return raw


def example_item(number: int = 12) -> str:
    """Return a formatted example work-item ID such as `TASK-12`."""
    return f"{item_prefix()}-{number}"


def item_mention_pattern(*, optional_hyphen: bool = False) -> re.Pattern[str]:
    """Compile a regex matching work-item references for the active prefix."""
    prefix = re.escape(item_prefix())
    hyphen = "-?" if optional_hyphen else "-"
    return re.compile(rf"(?<![A-Za-z0-9]){prefix}{hyphen}(\d{{1,9}})(?![A-Za-z0-9])", re.I if optional_hyphen else 0)
