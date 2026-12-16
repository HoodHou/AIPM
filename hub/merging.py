"""Release merge checklist for SVN and Git: what to merge for a version, and pre-merge risk findings."""

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import any_, select
from sqlalchemy.orm import Session

from hub import git_vcs, planning, svn, vcs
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
    "merged": "info", "fix_live": "info", "single_branch": "info", "more": "info",
}


def compact(revisions: Iterable[int]) -> str:
    """`[4111, 4113, 4114, 4118]` → `"4111,4113-4114,4118"`: compact contiguous SVN revision ranges."""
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
    """What the active VCS said for one merge-list request."""

    configured: bool
    snapshot: Snapshot | git_vcs.Snapshot | None = None
    error: str = ""
    kind: str = ""


def selected_revisions(db: Session, version_id: str) -> list[int] | list[str]:
    """Every revision registered on the items ticked into this version's release list. Refuses an unknown version."""
    version = planning._version(db, version_id)
    if version.status not in planning.BEFORE_RELEASE:
        return []
    revisions = list(db.scalars(
        select(Revision.revision).join(WorkItem, WorkItem.id == Revision.item_id).where(
            WorkItem.version_id == version.id, WorkItem.selected_by.is_not(None),
        ).distinct()
    ))
    if any(vcs.is_git_sha(value) for value in revisions):
        return sorted(revisions, key=planning._revision_sort_key)
    return sorted(int(number) for number in revisions)


def look(source: Source | git_vcs.Source | None, wanted: Iterable[int | str]) -> Look:
    """Ask the configured VCS (Git or SVN), without holding a database connection while it answers."""
    if source is None:
        return Look(False)
    if isinstance(source, git_vcs.Source):
        try:
            return Look(True, source.snapshot([str(w) for w in wanted]), "", "git")
        except git_vcs.Unavailable as error:
            return Look(True, None, str(error), "git")
    try:
        numeric = [int(w) for w in wanted if str(w).isdecimal()]
        return Look(True, source.snapshot(numeric))
    except Unavailable as error:
        return Look(True, None, str(error))


def _items_svn(db: Session, version_id: str) -> list[dict[str, Any]]:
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
        if revision is not None and revision.isdecimal():
            items[item_id]["revisions"].append(int(revision))
    for item in items.values():
        item["revisions"].sort()
    return list(items.values())


def _items_git(db: Session, version_id: str) -> list[dict[str, Any]]:
    people = names(db)
    rows = db.execute(
        select(WorkItem.id, WorkItem.title, WorkItem.assignee, Revision.revision)
        .outerjoin(Revision, Revision.item_id == WorkItem.id)
        .where(WorkItem.version_id == version_id, WorkItem.selected_by.is_not(None))
        .order_by(*planning._by_number(WorkItem.id))
    )
    items: dict[str, dict[str, Any]] = {}
    for item_id, title, assignee, revision in rows:
        if item_id not in items:
            items[item_id] = {
                "id": item_id, "title": title, "assignee": planning._person(people, assignee), "revisions": [],
            }
        if revision is not None:
            items[item_id]["revisions"].append(revision)
    for item in items.values():
        item["revisions"].sort(key=planning._revision_sort_key)
    return list(items.values())


def _holders_svn(db: Session, numbers: set[int], selected: set[str]) -> tuple[dict[int, list[str]], dict[int, list[str]]]:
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


def _holders_git(
    db: Session, shas: set[str], selected: set[str],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Look up Git commit holders by exact SHA or 7+ char prefix match."""
    holders: dict[str, list[str]] = defaultdict(list)
    outside: dict[str, list[str]] = defaultdict(list)
    if not shas:
        return holders, outside
    rows = db.execute(
        select(Revision.revision, WorkItem.id, WorkItem.status).join(WorkItem, WorkItem.id == Revision.item_id)
        .order_by(*planning._by_number(WorkItem.id))
    ).all()
    for stored, item_id, status in rows:
        rev = stored.lower()
        for target in shas:
            if rev == target or (len(rev) >= 7 and target.startswith(rev)) or (len(target) >= 7 and rev.startswith(target)):
                if item_id not in holders[target]:
                    holders[target].append(item_id)
                if item_id not in selected and status != "live" and item_id not in outside[target]:
                    outside[target].append(item_id)
    return holders, outside


def _finding(
    kind: str, text: str, items: Iterable[str] = (), revisions: Iterable[int | str] = (), files: Iterable[str] = (),
) -> dict[str, Any]:
    return {
        "level": LEVEL[kind], "kind": kind, "text": text, "items": list(dict.fromkeys(items)),
        "revisions": list(revisions), "files": list(files),
    }


# ---- SVN merge-list engine (unchanged contract)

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
        first = revisions[0] if revisions else 0
        rev_key = (0, first, "") if isinstance(first, int) else (1, 0, str(first))
        return order[finding["kind"]], rev_key, len(item), item

    findings.sort(key=key)
    extra = len(findings) - SHOWN
    if extra > 0:
        return [*findings[:SHOWN], _finding("more", f"还有 {extra} 条没列出")]
    return findings


def _pending(db: Session, version_id: str, snapshot: Snapshot | None) -> dict[str, Any]:
    items = _items_svn(db, version_id)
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
    holders, outside = _holders_svn(db, relevant, {item["id"] for item in items})
    findings = list(_platform_findings(db, items, ticked, readable, outside))
    if snapshot is not None:
        findings.extend(_svn_findings(snapshot, ticked, readable, to_merge, holders))

    spec = compact(to_merge)
    return {
        "items": items, "revisions": sorted(ticked), "to_merge": to_merge,
        "command": "合并r" + ",r".join(spec.split(",")) if spec else "", "spec": spec,
        "findings": _shown(findings),
    }


# ---- Git merge-list engine

def _quote_git(commit: git_vcs.Commit) -> str:
    summary = commit.summary
    if len(summary) > SUMMARY:
        summary = summary[:SUMMARY] + "…"
    detail = f"{commit.author}：{summary}" if commit.author else summary
    short = git_vcs.short_sha(commit.sha)
    return f"{short}（{detail}）" if detail else short


def _earlier_git(
    commit: git_vcs.Commit, rank: dict[str, int], by_file: dict[str, list[str]], holders: list[str],
) -> dict[str, Any] | None:
    my_rank = rank.get(commit.sha)
    if my_rank is None:
        return None
    shared = []
    later = set()
    for path in commit.files:
        shas = by_file.get(path, [])
        if shas and rank.get(shas[-1], -1) > my_rank:
            shared.append(path)
            later.update(sha for sha in shas if rank.get(sha, -1) > my_rank)
    if not shared:
        return None
    hard = {path for path in shared if PurePosixPath(path).suffix.lower() in HARD_TO_MERGE}
    after = sorted(later, key=lambda sha: rank.get(sha, 0))
    named = "、".join(git_vcs.short_sha(sha) for sha in after[:3]) + (f" 等 {len(after)} 个提交" if len(after) > 3 else " ")
    text = f"{_quote_git(commit)}更早改过 {named}里的 {len(shared)} 个文件，不在清单里"
    if hard:
        text += f"，其中 {len(hard)} 个是图片、预制体这类文件，合并容易冲突"
    shared.sort(key=lambda path: (path not in hard, path))
    return _finding("earlier", text, holders, [commit.sha, *after], shared[:FILES_SHOWN])


def _git_findings(
    snapshot: git_vcs.Snapshot,
    ticked: dict[str, list[str]],
    readable: set[str],
    to_merge: list[str],
    holders: dict[str, list[str]],
) -> Iterator[dict[str, Any]]:
    if snapshot.single_branch:
        yield _finding("single_branch", "当前只配置了开发分支（未配置稳定分支 AIPM_GIT_BASE），仅校验提交存在性与依赖，不生成 cherry-pick 合并指令")

    for sha in sorted(readable - snapshot.eligible - snapshot.merged):
        yield _finding("unknown", f"{git_vcs.short_sha(sha)} 不在开发分支上，没放进指令", ticked[sha], [sha])

    merged = sorted(snapshot.merged.intersection(ticked))
    if merged:
        listed = "、".join(git_vcs.short_sha(sha) for sha in merged[:10])
        if len(merged) > 10:
            listed += f" 等 {len(merged)} 个"
        yield _finding("merged", f"{listed} 已经在稳定分支，不用再合", revisions=merged)

    if snapshot.single_branch:
        return

    rank = {sha: idx for idx, sha in enumerate(snapshot.eligible_order)}
    included = set(to_merge)
    by_file: dict[str, list[str]] = defaultdict(list)
    for sha in to_merge:
        commit = snapshot.commits.get(sha)
        if commit is None:
            continue
        for path in commit.files:
            by_file[path].append(sha)
        for required in commit.depends:
            if required in snapshot.eligible and required not in included:
                text = (
                    f"{git_vcs.short_sha(sha)} 写了依赖 {git_vcs.short_sha(required)}，"
                    f"{git_vcs.short_sha(required)} 还没合到稳定分支，也不在清单里"
                )
                involved = [*holders.get(sha, []), *holders.get(required, [])]
                yield _finding("depends", text, involved, [sha, required])
        if commit.needs_package:
            yield _finding("needs_package", f"{git_vcs.short_sha(sha)} 的提交说明写了只能跟新包", ticked[sha], [sha])

    for sha in snapshot.eligible_order:
        if sha in included:
            continue
        commit = snapshot.commits.get(sha)
        if commit is None:
            continue
        own = holders.get(sha, [])
        for fixed in commit.fixes:
            if fixed in included:
                text = f"{_quote_git(commit)}修的是清单里的 {git_vcs.short_sha(fixed)}，要一起合并"
                yield _finding("fix", text, [*own, *holders.get(fixed, [])], [sha, fixed])
            elif fixed in snapshot.merged:
                text = f"{_quote_git(commit)}修的是已在稳定分支的 {git_vcs.short_sha(fixed)}，还没合"
                yield _finding("fix_live", text, own, [sha, fixed])
        if earlier := _earlier_git(commit, rank, by_file, own):
            yield earlier


def _git_pending(db: Session, version_id: str, snapshot: git_vcs.Snapshot | None) -> dict[str, Any]:
    items = _items_git(db, version_id)
    ticked: dict[str, list[str]] = defaultdict(list)
    for item in items:
        resolved_revs: list[str] = []
        for raw in item["revisions"]:
            lowered = raw.lower()
            canonical = snapshot.resolved.get(lowered, lowered) if snapshot is not None else lowered
            if canonical not in resolved_revs:
                resolved_revs.append(canonical)
            if item["id"] not in ticked[canonical]:
                ticked[canonical].append(item["id"])
        item["revisions"] = resolved_revs

    readable = {sha for sha in ticked if git_vcs.SHA_RE.fullmatch(sha)}
    if snapshot is not None:
        order_index = {sha: idx for idx, sha in enumerate(snapshot.eligible_order)}
        to_merge = sorted(readable & snapshot.eligible, key=lambda sha: order_index.get(sha, 0))
    else:
        to_merge = sorted(readable)

    relevant = set(ticked)
    if snapshot is not None:
        relevant.update(snapshot.commits)
        for sha in to_merge:
            if commit := snapshot.commits.get(sha):
                relevant.update(commit.depends)
    holders, outside = _holders_git(db, relevant, {item["id"] for item in items})

    findings: list[dict[str, Any]] = []
    for sha, own in ticked.items():
        if sha not in readable:
            findings.append(_finding("unreadable", f"{sha} 不是合法的 Git 提交哈希，没放进指令", own, [sha]))
        if others := outside.get(sha):
            text = f"{git_vcs.short_sha(sha)} 也登记在 {'、'.join(others)} 上，那边没勾选，合并会一起带上"
            findings.append(_finding("shared", text, [*own, *others], [sha]))
    for item in items:
        if not item["revisions"]:
            findings.append(_finding("no_revision", f"{item['id']} 没登记提交哈希，合并不到它的改动", [item["id"]]))

    selected = {item["id"] for item in items}
    if selected:
        prerequisites = (
            select(Dependency.item_id, Dependency.depends_on_id).join(WorkItem, WorkItem.id == Dependency.depends_on_id)
            .where(Dependency.item_id == any_(list(selected)), WorkItem.status != "live")
            .order_by(*planning._by_number(Dependency.depends_on_id))
        )
        for item_id, prerequisite in db.execute(prerequisites):
            if prerequisite not in selected:
                findings.append(_finding("waits", f"{item_id} 依赖 {prerequisite}，{prerequisite} 不在清单里", [item_id, prerequisite]))

    if snapshot is not None:
        findings.extend(_git_findings(snapshot, ticked, readable, to_merge, holders))

    short_list = [git_vcs.short_sha(sha) for sha in to_merge]
    spec = " ".join(short_list)
    command = f"git cherry-pick {spec}" if spec and not (snapshot and snapshot.single_branch) else ""
    return {
        "items": items, "revisions": sorted(ticked), "to_merge": to_merge,
        "command": command, "spec": spec,
        "findings": _shown(findings),
    }


def _use_git(db: Session, version_id: str, seen: Look) -> bool:
    if seen.kind == "git" or isinstance(seen.snapshot, git_vcs.Snapshot):
        return True
    if seen.configured:
        return False
    # Even when no VCS is configured, switch to Git formatting if selected items carry Git commit SHAs.
    rows = db.scalars(
        select(Revision.revision).join(WorkItem, WorkItem.id == Revision.item_id).where(
            WorkItem.version_id == version_id, WorkItem.selected_by.is_not(None),
        )
    ).all()
    return any(vcs.is_git_sha(value) for value in rows)


def merge_list(db: Session, version_id: str, seen: Look) -> dict[str, Any]:
    version = planning._version(db, version_id)
    snapshot = seen.snapshot
    is_git = _use_git(db, version.id, seen)
    if version.status in planning.BEFORE_RELEASE:
        pending = (
            _git_pending(db, version.id, snapshot if isinstance(snapshot, git_vcs.Snapshot) else None)
            if is_git else
            _pending(db, version.id, snapshot if isinstance(snapshot, Snapshot) else None)
        )
    else:
        pending = {"items": [], "revisions": [], "to_merge": [], "command": "", "spec": "", "findings": []}

    status_info = {
        "configured": seen.configured, "connected": snapshot is not None, "error": seen.error,
        "checked_at": iso(snapshot.at) if snapshot else None,
    }
    result = {
        "version": {
            "id": version.id, "label": version.label, "batch": version.batch,
            "kind": version.kind, "status": version.status,
        },
        "svn": status_info,
        **pending,
    }
    if is_git:
        result["vcs"] = {
            "kind": "git", **status_info,
            "single_branch": bool(snapshot.single_branch) if isinstance(snapshot, git_vcs.Snapshot) else False,
        }
    return result
