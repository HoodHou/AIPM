"""What the pack machine is asked to merge for a version, and what would go wrong if it were merged as ticked."""

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import any_, select
from sqlalchemy.orm import Session

from hub import planning
from hub.models import Dependency, Revision, WorkItem
from hub.people import iso, names
from hub.svn import Commit, Snapshot, Source, Unavailable

READABLE = (3, 6)
SPAN = 200
SHOWN = 60
FILES_SHOWN = 5
SUMMARY = 60
HARD_TO_MERGE = frozenset({
    ".png", ".jpg", ".jpeg", ".tga", ".psd", ".gif", ".prefab", ".asset", ".mat", ".unity", ".anim", ".controller",
    ".fbx", ".bytes", ".bin", ".xlsx", ".xls", ".mp3", ".wav", ".ogg", ".ttf", ".otf", ".dll", ".so", ".zip",
})
# Keep the most actionable findings when the view runs out of room.
LEVEL = {
    "unreadable": "stop", "unknown": "stop", "depends": "stop", "fix": "stop",
    "no_revision": "warn", "shared": "warn", "waits": "warn", "earlier": "warn", "needs_package": "warn",
    "merged": "info", "fix_live": "info", "more": "info",
}


def compact(revisions: Iterable[int]) -> str:
    """`[4111, 4113, 4114, 4118]` → `"4111,4113-4114,4118"`: what the pack machine's merge script takes."""
    numbers = sorted(set(revisions))
    parts = []
    i = 0
    while i < len(numbers):
        start = end = numbers[i]
        i += 1
        while i < len(numbers) and numbers[i] == end + 1 and numbers[i] - start <= SPAN:
            end = numbers[i]
            i += 1
        parts.append(str(start) if start == end else f"{start}-{end}")
    return ",".join(parts)


@dataclass(frozen=True)
class Look:
    """What SVN said for one request."""

    configured: bool
    snapshot: Snapshot | None = None
    error: str = ""


def selected_revisions(db: Session, version_id: str) -> list[int]:
    """Every revision registered on the items ticked into this version's release list. Refuses an unknown version."""
    version = planning._version(db, version_id)
    if version.status not in planning.BEFORE_RELEASE:
        return []
    revisions = select(Revision.revision).join(WorkItem, WorkItem.id == Revision.item_id).where(
        WorkItem.version_id == version.id, WorkItem.selected_by.is_not(None),
    ).distinct()
    return sorted(int(number) for number in db.scalars(revisions))


def look(source: Source | None, wanted: Iterable[int]) -> Look:
    """Ask SVN, without holding a database connection while it answers."""
    if source is None:
        return Look(False)
    try:
        return Look(True, source.snapshot(wanted))
    except Unavailable as error:
        return Look(True, None, str(error))


def _items(db: Session, version_id: str) -> list[dict[str, Any]]:
    people = names(db)
    rows = db.execute(
        select(WorkItem.id, WorkItem.title, WorkItem.assignee, Revision.revision)
        .outerjoin(Revision, Revision.item_id == WorkItem.id)
        .where(WorkItem.version_id == version_id, WorkItem.selected_by.is_not(None))
        .order_by(*planning._by_number(WorkItem.id))
    )
    items = {}
    for item_id, title, assignee, revision in rows:
        if item_id not in items:
            items[item_id] = {
                "id": item_id, "title": title, "assignee": planning._person(people, assignee), "revisions": [],
            }
        if revision is not None:
            items[item_id]["revisions"].append(int(revision))
    for item in items.values():
        item["revisions"].sort()
    return list(items.values())


def _holders(db: Session, numbers: set[int], selected: set[str]) -> tuple[dict[int, list[str]], dict[int, list[str]]]:
    """Look up holders together, including items in other releases."""
    holders = defaultdict(list)
    outside = defaultdict(list)
    if numbers:
        rows = db.execute(
            select(Revision.revision, WorkItem.id, WorkItem.status).join(WorkItem, WorkItem.id == Revision.item_id)
            .where(Revision.revision == any_([str(n) for n in numbers])).order_by(*planning._by_number(WorkItem.id))
        )
        for number, item_id, status in rows:
            revision = int(number)
            holders[revision].append(item_id)
            if item_id not in selected and status != "live":
                outside[revision].append(item_id)
    return holders, outside


def _finding(
    kind: str, text: str, items: Iterable[str] = (), revisions: Iterable[int] = (), files: Iterable[str] = (),
) -> dict[str, Any]:
    return {
        "level": LEVEL[kind], "kind": kind, "text": text, "items": list(dict.fromkeys(items)),
        "revisions": list(revisions), "files": list(files),
    }


def _platform_findings(
    db: Session, items: list[dict[str, Any]], ticked: dict[int, list[str]], readable: set[int],
    outside: dict[int, list[str]],
) -> Iterator[dict[str, Any]]:
    for revision, own in ticked.items():
        if revision not in readable:
            yield _finding("unreadable", f"r{revision} 不是 3 到 6 位，合并工具无法识别，没放进指令", own, [revision])
        if others := outside.get(revision):
            text = f"r{revision} 也登记在 {'、'.join(others)} 上，那边没勾选，合并会一起带上"
            yield _finding("shared", text, [*own, *others], [revision])
    for item in items:
        if not item["revisions"]:
            yield _finding("no_revision", f"{item['id']} 没登记修订号，合并不到它的改动", [item["id"]])

    selected = {item["id"] for item in items}
    if selected:
        prerequisites = (
            select(Dependency.item_id, Dependency.depends_on_id).join(WorkItem, WorkItem.id == Dependency.depends_on_id)
            .where(Dependency.item_id == any_(list(selected)), WorkItem.status != "live")
            .order_by(*planning._by_number(Dependency.depends_on_id))
        )
        for item_id, prerequisite in db.execute(prerequisites):
            if prerequisite not in selected:
                text = f"{item_id} 依赖 {prerequisite}，{prerequisite} 不在清单里"
                yield _finding("waits", text, [item_id, prerequisite])


def _quote(commit: Commit) -> str:
    summary = commit.summary
    if len(summary) > SUMMARY:
        summary = summary[:SUMMARY] + "…"
    detail = f"{commit.author}：{summary}" if commit.author else summary
    return f"r{commit.revision}（{detail}）" if detail else f"r{commit.revision}"


def _earlier(commit: Commit, by_file: dict[str, list[int]], holders: list[str]) -> dict[str, Any] | None:
    """Name the overlapping files once even when several later commits touch them."""
    shared = []
    later = set()
    for path in commit.files:
        revisions = by_file.get(path, [])
        if revisions and revisions[-1] > commit.revision:
            shared.append(path)
            later.update(r for r in revisions if r > commit.revision)
    if not shared:
        return None
    hard = {path for path in shared if PurePosixPath(path).suffix.lower() in HARD_TO_MERGE}
    after = sorted(later)
    named = "、".join(f"r{revision}" for revision in after[:3]) + (f" 等 {len(after)} 个提交" if len(after) > 3 else " ")
    text = f"{_quote(commit)}更早改过 {named}里的 {len(shared)} 个文件，不在清单里"
    if hard:
        text += f"，其中 {len(hard)} 个是图片、预制体这类文件，合并容易冲突"
    shared.sort(key=lambda path: (path not in hard, path))
    return _finding("earlier", text, holders, [commit.revision, *after], shared[:FILES_SHOWN])


def _svn_findings(
    snapshot: Snapshot, ticked: dict[int, list[str]], readable: set[int], to_merge: list[int],
    holders: dict[int, list[str]],
) -> Iterator[dict[str, Any]]:
    for revision in readable - snapshot.eligible - snapshot.merged:
        yield _finding("unknown", f"r{revision} 不在开发服上，没放进指令", ticked[revision], [revision])
    merged = sorted(snapshot.merged.intersection(ticked))
    if merged:
        listed = "、".join(f"r{revision}" for revision in merged[:10])
        if len(merged) > 10:
            listed += f" 等 {len(merged)} 个"
        yield _finding("merged", f"{listed} 已经在稳定服，不用再合", revisions=merged)

    included = set(to_merge)
    by_file = defaultdict(list)
    for revision in to_merge:
        commit = snapshot.commits.get(revision)
        if commit is None:
            continue
        for path in commit.files:
            by_file[path].append(revision)
        for required in commit.depends:
            if required in snapshot.eligible and required not in included:
                text = f"r{revision} 写了依赖 r{required}，r{required} 还没合到稳定服，也不在清单里"
                involved = [*holders.get(revision, []), *holders.get(required, [])]
                yield _finding("depends", text, involved, [revision, required])
        if commit.needs_package:
            yield _finding("needs_package", f"r{revision} 的提交说明写了只能跟新包", ticked[revision], [revision])

    for revision, commit in snapshot.commits.items():
        if revision in included or revision not in snapshot.eligible:
            continue
        own = holders.get(revision, [])
        for fixed in commit.fixes:
            if fixed in included:
                text = f"{_quote(commit)}修的是清单里的 r{fixed}，要一起合并"
                yield _finding("fix", text, [*own, *holders.get(fixed, [])], [revision, fixed])
            elif fixed in snapshot.merged:
                text = f"{_quote(commit)}修的是已在稳定服的 r{fixed}，还没合"
                yield _finding("fix_live", text, own, [revision, fixed])
        if earlier := _earlier(commit, by_file, own):
            yield earlier


def _shown(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    order = {kind: index for index, kind in enumerate(LEVEL)}

    def key(finding):
        revisions = finding["revisions"]
        item = next(iter(finding["items"]), "")
        return order[finding["kind"]], revisions[0] if revisions else 0, len(item), item

    findings.sort(key=key)
    extra = len(findings) - SHOWN
    if extra > 0:
        return [*findings[:SHOWN], _finding("more", f"还有 {extra} 条没列出")]
    return findings


def _pending(db: Session, version_id: str, snapshot: Snapshot | None) -> dict[str, Any]:
    items = _items(db, version_id)
    ticked = defaultdict(list)
    for item in items:
        for revision in item["revisions"]:
            ticked[revision].append(item["id"])
    readable = {r for r in ticked if READABLE[0] <= len(str(r)) <= READABLE[1]}
    to_merge = sorted(readable & snapshot.eligible if snapshot is not None else readable)

    # Dependencies may name revisions older than the log window that still have registered holders.
    relevant = set(ticked)
    if snapshot is not None:
        relevant.update(snapshot.commits)
        for revision in to_merge:
            if commit := snapshot.commits.get(revision):
                relevant.update(commit.depends)
    holders, outside = _holders(db, relevant, {item["id"] for item in items})
    findings = list(_platform_findings(db, items, ticked, readable, outside))
    if snapshot is not None:
        findings.extend(_svn_findings(snapshot, ticked, readable, to_merge, holders))

    spec = compact(to_merge)
    return {
        "items": items, "revisions": sorted(ticked), "to_merge": to_merge,
        "command": "合并r" + ",r".join(spec.split(",")) if spec else "", "spec": spec,
        "findings": _shown(findings),
    }


def merge_list(db: Session, version_id: str, seen: Look) -> dict[str, Any]:
    version = planning._version(db, version_id)
    snapshot = seen.snapshot
    if version.status in planning.BEFORE_RELEASE:
        pending = _pending(db, version.id, snapshot)
    else:
        pending = {"items": [], "revisions": [], "to_merge": [], "command": "", "spec": "", "findings": []}
    return {
        "version": {
            "id": version.id, "label": version.label, "batch": version.batch,
            "kind": version.kind, "status": version.status,
        },
        "svn": {
            "configured": seen.configured, "connected": snapshot is not None, "error": seen.error,
            "checked_at": iso(snapshot.at) if snapshot else None,
        },
        **pending,
    }
