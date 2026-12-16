"""Unified diff parsing, stats, remote upload helpers, and structured .md/.txt/.diff export for work items."""

from __future__ import annotations

import re
from typing import Any

from hub.people import Refused

MAX_DIFF_CHARS = 200_000
MAX_FILENAME_CHARS = 120

_GIT_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_SVN_INDEX = re.compile(r"^Index:\s+(.+)$")
_HUNK = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@")


def normalize_diff(raw: str, *, limit: int = MAX_DIFF_CHARS) -> str:
    """Normalize line endings and strip unsafe NUL bytes while preserving exact diff indentation/tabs."""
    if not raw:
        return ""
    cleaned = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    cleaned = cleaned.strip("\n")
    if not cleaned.strip():
        return ""
    if len(cleaned) > limit:
        raise Refused(f"diff 补丁最长 {limit} 个字符（约 {limit // 1000} KB），请拆小或精简上下文行数后上传", 422)
    return cleaned


def clean_filename(name: str | None) -> str:
    if not name:
        return ""
    base = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    base = "".join(ch for ch in base if ch.isprintable() and ch not in '/\\:*?"<>|')
    return base[:MAX_FILENAME_CHARS]


def _clean_diff_path(raw: str) -> str:
    path = raw.split("\t", 1)[0].strip()
    if path in ("/dev/null", "dev/null"):
        return ""
    if path.startswith(("a/", "b/")):
        return path[2:]
    return path


def looks_like_diff(text: str) -> bool:
    """Return True when text looks like a unified diff (git diff, svn diff, or ---/+++ with @@ hunks)."""
    if not text or not text.strip():
        return False
    has_old = False
    has_new = False
    has_hunk = False
    for line in text.replace("\r\n", "\n").splitlines()[:200]:
        if _GIT_HEADER.match(line) or _SVN_INDEX.match(line):
            return True
        if line.startswith("--- "):
            has_old = True
        elif line.startswith("+++ "):
            has_new = True
        elif _HUNK.match(line):
            has_hunk = True
            if has_old or has_new:
                return True
    return has_old and has_new and has_hunk


def parse_diff_stats(text: str) -> dict[str, Any]:
    """Extract per-file summary stats from a unified diff without failing on partial patches."""
    if not text:
        return {"unified": False, "file_count": 0, "additions": 0, "deletions": 0, "files": []}

    files: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_hunk = False
    total_add = 0
    total_del = 0
    saw_unified = False

    def push_current() -> None:
        nonlocal current
        if current is not None:
            files.append(current)
            current = None

    def ensure_file(path: str, status: str = "modified") -> dict[str, Any]:
        nonlocal current
        if current is None:
            current = {"path": path or "(patch)", "status": status, "additions": 0, "deletions": 0}
        elif path and current["path"] in ("", "(patch)"):
            current["path"] = path
        return current

    lines = text.replace("\r\n", "\n").splitlines()
    for line in lines:
        if match := _GIT_HEADER.match(line):
            push_current()
            saw_unified = True
            in_hunk = False
            old_p, new_p = match.group(1), match.group(2)
            status = "renamed" if old_p != new_p else "modified"
            current = {"path": new_p, "status": status, "additions": 0, "deletions": 0}
            continue
        if match := _SVN_INDEX.match(line):
            push_current()
            saw_unified = True
            in_hunk = False
            current = {"path": match.group(1).strip(), "status": "modified", "additions": 0, "deletions": 0}
            continue
        if line.startswith("new file mode "):
            if current is not None:
                current["status"] = "added"
            continue
        if line.startswith("deleted file mode "):
            if current is not None:
                current["status"] = "deleted"
            continue
        if line.startswith("rename to "):
            if current is not None:
                current["path"] = line[len("rename to "):].strip()
                current["status"] = "renamed"
            continue
        if line.startswith("--- "):
            saw_unified = True
            in_hunk = False
            old_path = _clean_diff_path(line[4:])
            if current is None or current["additions"] or current["deletions"]:
                push_current()
                current = {"path": old_path or "(patch)", "status": "added" if not old_path else "modified",
                           "additions": 0, "deletions": 0}
            elif not old_path:
                current["status"] = "added"
            continue
        if line.startswith("+++ "):
            saw_unified = True
            new_path = _clean_diff_path(line[4:])
            entry = ensure_file(new_path)
            if not new_path:
                entry["status"] = "deleted"
            elif new_path:
                entry["path"] = new_path
            continue
        if _HUNK.match(line):
            saw_unified = True
            in_hunk = True
            ensure_file("(patch)")
            continue
        if in_hunk and current is not None:
            if line.startswith("+") and not line.startswith("+++"):
                current["additions"] += 1
                total_add += 1
            elif line.startswith("-") and not line.startswith("---"):
                current["deletions"] += 1
                total_del += 1

    push_current()
    return {
        "unified": saw_unified,
        "file_count": len(files),
        "additions": total_add,
        "deletions": total_del,
        "files": files[:100],
    }


def extract_item_diff(detail: dict[str, Any]) -> str:
    """Return the most relevant unified diff attached to a work item."""
    for entry in detail.get("diffs") or ():
        if entry.get("diff"):
            return entry["diff"]
    delivery = detail.get("delivery") or {}
    if delivery.get("diff"):
        return delivery["diff"]
    handover = detail.get("handover") or {}
    if handover.get("diff"):
        return handover["diff"]
    changes = delivery.get("changes") or ""
    if looks_like_diff(changes):
        return changes
    return ""


def _md_escape_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ").strip()


def render_item_markdown(detail: dict[str, Any]) -> str:
    """Render a complete, clean Markdown handoff & delivery document for humans and Agents."""
    lines: list[str] = [
        f"# {detail['id']} {detail['title']}",
        "",
        "| 字段 | 内容 |",
        "|---|---|",
        f"| 编号 | `{detail['id']}` |",
        f"| 状态 | {detail.get('status_label') or detail.get('status', '')} |",
    ]
    if detail.get("kind"):
        lines.append(f"| 工种 | {_md_escape_cell(detail['kind'])} |")
    if detail.get("tags"):
        tag_text = " ".join(f"`{t}`" for t in detail["tags"])
        lines.append(f"| 标签 | {tag_text} |")
    if assignee := detail.get("assignee"):
        lines.append(f"| 执行者 | {_md_escape_cell(assignee['name'])} (`{assignee['id']}`) |")
    if version := detail.get("version"):
        lines.append(f"| 版本 | {_md_escape_cell(version['label'])} |")
    if detail.get("revisions"):
        revs = " ".join(f"`r{r}`" for r in detail["revisions"])
        lines.append(f"| SVN 修订号 | {revs} |")
    if detail.get("updated_at"):
        lines.append(f"| 更新时间 | `{detail['updated_at']}` |")
    lines.append("")

    for key, title in (
        ("goal", "目标"),
        ("inputs", "输入"),
        ("deliverables", "交付物"),
        ("acceptance", "验收标准"),
    ):
        value = (detail.get(key) or "").strip()
        if value:
            lines.extend([f"## {title}", "", value, ""])

    if checks := detail.get("checks") or []:
        lines.append("## 检查项")
        lines.append("")
        done = detail.get("status") in ("done", "live")
        mark = "x" if done else " "
        for check in checks:
            lines.append(f"- [{mark}] {check}")
        lines.append("")

    if detail.get("blocker"):
        lines.extend(["## 当前阻塞", "", f"> {detail['blocker']}", ""])

    if detail.get("returned"):
        lines.extend(["## 退回意见", "", f"> {detail['returned']}", ""])

    if handover := detail.get("handover"):
        src = (handover.get("from") or handover.get("by") or {}).get("name", "")
        dst = (handover.get("to") or {}).get("name", "")
        lines.extend([
            "## 交接说明",
            "",
            f"- 转交：`{src}` → `{dst}`",
            f"- 时间：`{handover.get('at', '')}`",
            "",
            handover.get("note", ""),
            "",
        ])
        if handover.get("diff"):
            lines.extend(["### 交接代码补丁 (`.diff`)", "", "```diff", handover["diff"], "```", ""])

    if delivery := detail.get("delivery"):
        who = (delivery.get("by") or {}).get("name", "")
        agent = delivery.get("agent") or ""
        meta = [f"- 交付人：`{who}`"]
        if agent:
            meta.append(f"- Agent：`{agent}`")
        meta.append(f"- 交付时间：`{delivery.get('at', '')}`")
        lines.extend(["## 本次交付", "", *meta, "", delivery.get("summary", ""), ""])
        if delivery.get("changes"):
            lines.append("### 改动说明")
            lines.append("")
            if looks_like_diff(delivery["changes"]):
                lines.extend(["```diff", delivery["changes"], "```", ""])
            else:
                lines.extend([delivery["changes"], ""])
        if delivery.get("diff"):
            stats = delivery.get("diff_stats") or parse_diff_stats(delivery["diff"])
            lines.append(
                f"### 交付代码补丁 (`.diff` · {stats.get('file_count', 0)} 个文件, "
                f"+{stats.get('additions', 0)} / -{stats.get('deletions', 0)})"
            )
            lines.append("")
            lines.extend(["```diff", delivery["diff"], "```", ""])

    diffs = detail.get("diffs") or []
    standalone = [entry for entry in diffs if entry.get("kind") == "diff.uploaded"]
    if standalone:
        lines.extend(["## 远端上传补丁记录", ""])
        for entry in standalone:
            stats = entry.get("stats") or {}
            header = entry.get("filename") or f"patch-{entry['id']}.diff"
            by_name = (entry.get("by") or {}).get("name", "")
            lines.append(
                f"### `{header}`（{by_name} · `{entry.get('at', '')}` · "
                f"{stats.get('file_count', 0)} 文件, +{stats.get('additions', 0)}/-{stats.get('deletions', 0)}）"
            )
            lines.append("")
            if entry.get("note"):
                lines.extend([entry["note"], ""])
            lines.extend(["```diff", entry.get("diff", ""), "```", ""])

    if item_attachments := detail.get("attachments") or []:
        lines.extend(["## 附件与远端传达", ""])
        for att in item_attachments:
            size_kb = max(0.1, (att.get("size_bytes") or 0) / 1024)
            by_name = (att.get("by") or {}).get("name", "")
            expiry = f" · 过期时间 `{att['expires_at']}`" if att.get("expires_at") else " · 任务归档后保留 7 天"
            note = f" — {att['note']}" if att.get("note") else ""
            lines.append(
                f"- `#{att['id']}` **`{att['filename']}`** (`{att['kind']}`, {size_kb:.1f} KB, "
                f"{by_name}{expiry}){note}"
            )
        lines.append("")

    if lessons := detail.get("lessons") or []:
        lines.extend(["## 经验沉淀", ""])
        for lesson in lessons:
            lines.append(f"- {lesson['body']}")
        lines.append("")

    events = detail.get("events") or []
    if events:
        lines.extend(["## 最近动态", ""])
        for event in events[:15]:
            actor = (event.get("actor") or {}).get("name") or event.get("via") or ""
            agent = f" [{event['agent']}]" if event.get("agent") else ""
            body = (event.get("body") or "").splitlines()[0][:120] if event.get("body") else ""
            suffix = f"：{body}" if body else ""
            lines.append(f"- `{event.get('at', '')}` **{actor}**{agent} `{event.get('kind', '')}`{suffix}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_item_text(detail: dict[str, Any]) -> str:
    """Render a clean plain-text (.txt) version of the item dossier."""
    md = render_item_markdown(detail)
    out: list[str] = []
    in_code = False
    for line in md.splitlines():
        if line.startswith("```"):
            in_code = not in_code
            out.append("-" * 60)
            continue
        if in_code:
            out.append(line)
            continue
        if line.startswith("# "):
            title = line[2:].strip()
            out.append(title)
            out.append("=" * min(72, max(20, len(title) * 2)))
        elif line.startswith("## "):
            out.append(f"\n[{line[3:].strip()}]")
        elif line.startswith("### "):
            out.append(f"-- {line[4:].strip()} --")
        elif line.startswith("|---"):
            continue
        elif line.startswith("| ") and line.endswith(" |"):
            cols = [c.strip().strip("`") for c in line.strip("|").split("|")]
            if cols and cols[0] != "字段":
                out.append(f"{cols[0]}: {' | '.join(cols[1:])}")
        else:
            out.append(line.replace("**", "").replace("`", ""))
    return "\n".join(out).strip() + "\n"
