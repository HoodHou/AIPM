"""Dev commits read from Git or SVN: each is attached to the work items its message names, or waits for a manager."""

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Select, Text, and_, any_, case, cast, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, aliased

from hub import git_vcs, planning, settings, svn, vcs
from hub.db import session
from hub.models import Event, GitCommit, Revision, SvnCommit, WorkItem
from hub.people import Actor, Refused, iso, names, now, record

FIRST = 100      # Start with commits recent enough that someone may still want to attach them.
BATCH = 500      # Catch up in bounded batches after the first scan.
EVERY = 120      # Seconds between scans of the timer.
RETRY = 20       # Seconds before the timer retries after a VCS outage, so recovery does not wait two minutes.
FRESH = 60       # Seconds a successful scan serves the looks that follow it.
MESSAGE = 2000
SUMMARY = 120


def mentions(message: str) -> list[str]:
    """Work item ids named in a commit message, in order of appearance, each once."""
    prefix = settings.item_prefix()
    pattern = settings.item_mention_pattern(optional_hyphen=True)
    return list(dict.fromkeys(f"{prefix}-{int(match[1])}" for match in pattern.finditer(message)))


def _date(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _attach_svn(db: Session, commit: svn.Commit, item_id: str) -> str:
    """Lock the same item as manual registration, so only the first attachment leaves an event."""
    item = db.get(WorkItem, item_id, with_for_update=True, populate_existing=True)
    if item is None:
        return f"{item_id} 不存在"
    if item.pipeline_id is not None and item.pipeline_step is None:
        return f"{item_id} 按管线分步，要写具体步骤的编号"
    if item.status in ("live", "dropped"):
        return f"{item_id} {planning.ITEM_LABELS[item.status]}"
    number = str(commit.revision)
    if db.get(Revision, (item.id, number)) is None:
        db.add(Revision(item_id=item.id, revision=number, added_by=None))
        item.updated_at = now()
        db.add(Event(
            actor=None, via="svn", agent="", kind="revisions", item_id=item.id, version_id=item.version_id,
            data={"revisions": [number], "author": commit.author},
        ))
    return ""


def _attach_git(db: Session, commit: git_vcs.Commit, item_id: str) -> str:
    item = db.get(WorkItem, item_id, with_for_update=True, populate_existing=True)
    if item is None:
        return f"{item_id} 不存在"
    if item.pipeline_id is not None and item.pipeline_step is None:
        return f"{item_id} 按管线分步，要写具体步骤的编号"
    if item.status in ("live", "dropped"):
        return f"{item_id} {planning.ITEM_LABELS[item.status]}"
    existing = list(db.scalars(select(Revision.revision).where(Revision.item_id == item.id)))
    already = any(
        rev == commit.sha or (len(rev) >= 7 and commit.sha.startswith(rev.lower()))
        for rev in existing
    )
    if not already:
        db.add(Revision(item_id=item.id, revision=commit.sha, added_by=None))
        item.updated_at = now()
        db.add(Event(
            actor=None, via="git", agent="", kind="revisions", item_id=item.id, version_id=item.version_id,
            data={"revisions": [commit.sha], "author": commit.author},
        ))
    return ""


def _store(db: Session, commit: svn.Commit) -> None:
    ids = mentions(commit.message)
    inserted = db.scalar(
        insert(SvnCommit).values(
            revision=commit.revision, author=commit.author, committed_at=_date(commit.at),
            message=commit.message[:MESSAGE], files=len(commit.files), mentions=ids,
        ).on_conflict_do_nothing(index_elements=[SvnCommit.revision]).returning(SvnCommit.revision)
    )
    if inserted is not None:
        notes = [_attach_svn(db, commit, item_id) for item_id in ids]
        if note := "；".join(piece for piece in notes if piece):
            db.execute(update(SvnCommit).where(SvnCommit.revision == inserted).values(note=note))


def _store_git(db: Session, commit: git_vcs.Commit) -> None:
    ids = mentions(commit.message)
    inserted = db.scalar(
        insert(GitCommit).values(
            sha=commit.sha, author=commit.author, committed_at=_date(commit.at),
            message=commit.message[:MESSAGE], files=len(commit.files), mentions=ids,
        ).on_conflict_do_nothing(index_elements=[GitCommit.sha]).returning(GitCommit.sha)
    )
    if inserted is not None:
        notes = [_attach_git(db, commit, item_id) for item_id in ids]
        if note := "；".join(piece for piece in notes if piece):
            db.execute(update(GitCommit).where(GitCommit.sha == inserted).values(note=note))


@dataclass(frozen=True)
class _Scan:
    source: svn.Source | git_vcs.Source | None = None
    finished: float = 0
    checked_at: str | None = None
    error: str = ""


_last = _Scan()
_lock = threading.Lock()


def _read_svn(source: svn.Source) -> None:
    with session() as db:
        stored = db.scalar(select(func.max(SvnCommit.revision)))

    if stored is None:
        batch = source.log(limit=FIRST)
    else:
        newest = source.newest()
        if newest <= stored:
            return
        batch = source.log(after=stored, upto=newest, limit=BATCH)

    if batch:
        with session() as db:
            for commit in batch:
                _store(db, commit)


def _read_git(source: git_vcs.Source, *, force: bool = False) -> None:
    with session() as db:
        stored = db.scalar(select(GitCommit.sha).order_by(GitCommit.seq.desc()).limit(1))

    if stored is None:
        batch = source.log(limit=FIRST, force=force)
    else:
        newest = source.newest(force=force)
        if newest == stored:
            return
        batch = source.log(after=stored, limit=BATCH, force=False)

    if batch:
        with session() as db:
            for commit in batch:
                _store_git(db, commit)


def _settled(source: svn.Source | git_vcs.Source) -> bool:
    """Whether a look can do with what the last scan left.

    An unreachable VCS takes TIMEOUT seconds to say so. After a failure only the timer asks again, so an outage
    does not hold up the pages and the Agents that look.
    """
    last = _last
    return last.source is source and (bool(last.error) or time.monotonic() - last.finished < FRESH)


def _scan(*, if_stale: bool) -> None:
    global _last
    source = vcs.active()
    if source is None:
        _last = _Scan()
        return
    if if_stale and _settled(source):
        return
    with _lock:
        # Looks that waited for the same scan share its result.
        if if_stale and _settled(source):
            return
        error = ""
        try:
            if isinstance(source, git_vcs.Source):
                _read_git(source, force=not if_stale)
            else:
                _read_svn(source)
        except (svn.Unavailable, git_vcs.Unavailable) as failure:
            error = str(failure)
        except Exception:
            logging.getLogger(__name__).exception("读取或登记代码提交时发生异常")
            error = "读取或登记代码提交失败，稍后再试"
        _last = _Scan(source, time.monotonic(), None if error else iso(now()), error)


def scan() -> None:
    """Read the dev commits that came after the last one stored, store them and attach them. Never raises."""
    _scan(if_stale=False)


def refresh() -> None:
    """Scan for a look, unless the last scan is recent or failed."""
    _scan(if_stale=True)


def status() -> dict[str, Any]:
    """Report the last scan of the currently configured VCS source, without waiting for an ongoing scan."""
    source = vcs.active()
    last = _last
    if last.source is not source:
        last = _Scan()
    return {
        "configured": source is not None, "connected": last.checked_at is not None,
        "error": last.error, "checked_at": last.checked_at,
    }


def vcs_status() -> dict[str, Any]:
    source = vcs.active()
    base = status()
    return {"kind": vcs.kind(source), **base}


# ---- SVN queries

def _linked():
    """Manual and automatic registrations have the same canonical text revision."""
    return select(Revision.revision).where(Revision.revision == cast(SvnCommit.revision, Text)).exists()


def _entries(db: Session, found: Select) -> list[dict[str, Any]]:
    # Page commits before joining items. Reading both in one statement keeps the filter and holders in agreement.
    page = aliased(SvnCommit, found.subquery())
    rows = (
        select(page, WorkItem.id, WorkItem.title, WorkItem.status)
        .outerjoin(Revision, Revision.revision == cast(page.revision, Text))
        .outerjoin(WorkItem, WorkItem.id == Revision.item_id)
        .order_by(page.revision.desc(), *planning._by_number(WorkItem.id))
        .execution_options(populate_existing=True)
    )
    people = names(db)
    entries = {}
    for row, item_id, title, item_status in db.execute(rows):
        if row.revision not in entries:
            summary = next((line.strip() for line in row.message.splitlines() if line.strip()), "")
            state = "ignored" if row.ignored_by is not None else "unlinked"
            entries[row.revision] = {
                "revision": row.revision, "author": row.author, "at": iso(row.committed_at),
                "summary": summary[:SUMMARY] + "…" if len(summary) > SUMMARY else summary,
                "files": row.files, "state": "linked" if item_id is not None else state,
                "mentions": row.mentions, "note": row.note, "items": [],
                "ignored_by": planning._person(people, row.ignored_by),
            }
        if item_id is not None:
            entries[row.revision]["items"].append({
                "id": item_id, "title": title, "status": item_status, "status_label": planning.ITEM_LABELS[item_status],
            })
    return list(entries.values())


# ---- Git queries

def _git_match(sha_col):
    return or_(
        Revision.revision == sha_col,
        and_(func.length(Revision.revision) >= 7, func.left(sha_col, func.length(Revision.revision)) == Revision.revision),
    )


def _git_linked():
    return select(Revision.revision).where(_git_match(GitCommit.sha)).exists()


def _git_entries(db: Session, found: Select) -> list[dict[str, Any]]:
    page = aliased(GitCommit, found.subquery())
    rows = (
        select(page, WorkItem.id, WorkItem.title, WorkItem.status)
        .outerjoin(Revision, _git_match(page.sha))
        .outerjoin(WorkItem, WorkItem.id == Revision.item_id)
        .order_by(page.seq.desc(), *planning._by_number(WorkItem.id))
        .execution_options(populate_existing=True)
    )
    people = names(db)
    entries: dict[str, dict[str, Any]] = {}
    for row, item_id, title, item_status in db.execute(rows):
        if row.sha not in entries:
            summary = next((line.strip() for line in row.message.splitlines() if line.strip()), "")
            state = "ignored" if row.ignored_by is not None else "unlinked"
            entries[row.sha] = {
                "revision": row.sha, "short_revision": git_vcs.short_sha(row.sha),
                "author": row.author, "at": iso(row.committed_at),
                "summary": summary[:SUMMARY] + "…" if len(summary) > SUMMARY else summary,
                "files": row.files, "state": "linked" if item_id is not None else state,
                "mentions": row.mentions, "note": row.note, "items": [],
                "ignored_by": planning._person(people, row.ignored_by),
            }
        if item_id is not None:
            entries[row.sha]["items"].append({
                "id": item_id, "title": title, "status": item_status, "status_label": planning.ITEM_LABELS[item_status],
            })
    return list(entries.values())


def _listing_git(
    db: Session, seen: dict[str, Any], vcs_info: dict[str, Any], *,
    state: str, author: str, query: str, limit: int,
) -> dict[str, Any]:
    counts = {"unlinked": 0, "linked": 0, "ignored": 0}
    category = case((_git_linked(), "linked"), (GitCommit.ignored_by.is_not(None), "ignored"), else_="unlinked")
    counts.update(db.execute(select(category.label("state"), func.count()).group_by("state")).all())
    authors = select(GitCommit.author).where(GitCommit.author != "").distinct().order_by(GitCommit.author)
    found = select(GitCommit).order_by(GitCommit.seq.desc()).limit(min(max(limit, 1), 200))
    if state != "all":
        found = found.where(category == state)
    if author:
        found = found.where(GitCommit.author == author)
    if needle := query.strip():
        matches = [column.icontains(needle, autoescape=True) for column in (GitCommit.message, GitCommit.author)]
        if re.fullmatch(r"[0-9a-fA-F]{4,64}", needle):
            matches.append(GitCommit.sha.icontains(needle.lower(), autoescape=True))
        found = found.where(or_(*matches))
    return {
        "svn": seen, "vcs": vcs_info, "counts": counts,
        "authors": db.scalars(authors).all(), "commits": _git_entries(db, found),
    }


def listing(
    db: Session, *, state: str = "unlinked", author: str = "", query: str = "", limit: int = 50,
) -> dict[str, Any]:
    counts = {"unlinked": 0, "linked": 0, "ignored": 0}
    if state not in (*counts, "all"):
        raise Refused("提交状态可用：unlinked、linked、ignored、all", 422)
    seen = status()
    vcs_info = vcs_status()
    if not seen["configured"]:
        return {"svn": seen, "vcs": vcs_info, "counts": counts, "authors": [], "commits": []}
    if vcs_info["kind"] == "git":
        return _listing_git(db, seen, vcs_info, state=state, author=author, query=query, limit=limit)
    category = case((_linked(), "linked"), (SvnCommit.ignored_by.is_not(None), "ignored"), else_="unlinked")
    counts.update(db.execute(select(category.label("state"), func.count()).group_by("state")).all())
    authors = select(SvnCommit.author).where(SvnCommit.author != "").distinct().order_by(SvnCommit.author)
    found = select(SvnCommit).order_by(SvnCommit.revision.desc()).limit(min(max(limit, 1), 200))
    if state != "all":
        found = found.where(category == state)
    if author:
        found = found.where(SvnCommit.author == author)
    if needle := query.strip():
        matches = [column.icontains(needle, autoescape=True) for column in (SvnCommit.message, SvnCommit.author)]
        if number := re.fullmatch(r"[rR]?([0-9]+)", needle):
            matches.append(cast(SvnCommit.revision, Text).contains(number[1]))
        found = found.where(or_(*matches))
    return {"svn": seen, "vcs": vcs_info, "counts": counts, "authors": db.scalars(authors).all(), "commits": _entries(db, found)}


def _is_git_revision(revision: int | str) -> bool:
    if isinstance(revision, int):
        return False
    raw = str(revision).strip()
    if vcs.is_git_sha(raw):
        return True
    return vcs.kind() == "git" and bool(re.fullmatch(r"[0-9a-fA-F]{7,64}", raw))


def _stored_svn(db: Session, revision: int | str) -> SvnCommit:
    raw = str(revision).strip().lstrip("rR")
    if not raw.isdecimal():
        raise Refused(f"平台还没读到 {revision} 这个提交", 404)
    number = int(raw)
    commit = db.get(SvnCommit, number, with_for_update=True, populate_existing=True)
    if commit is None:
        raise Refused(f"平台还没读到 r{number} 这个提交", 404)
    return commit


def _stored_git(db: Session, sha: str) -> GitCommit:
    token = sha.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{7,64}", token):
        raise Refused(f"平台还没读到 {sha} 这个提交", 404)
    exact = db.get(GitCommit, token, with_for_update=True, populate_existing=True)
    if exact is not None:
        return exact
    matches = db.scalars(
        select(GitCommit).where(func.left(GitCommit.sha, len(token)) == token)
        .order_by(GitCommit.seq.desc()).limit(2).with_for_update()
    ).all()
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise Refused(f"{token} 匹配到多个 Git 提交，请提供更长的提交哈希", 409)
    raise Refused(f"平台还没读到 {git_vcs.short_sha(token)} 这个提交", 404)


def _entry_svn(db: Session, revision: int) -> dict[str, Any]:
    return _entries(db, select(SvnCommit).where(SvnCommit.revision == revision))[0]


def _entry_git(db: Session, sha: str) -> dict[str, Any]:
    return _git_entries(db, select(GitCommit).where(GitCommit.sha == sha))[0]


def link(db: Session, who: Actor, revision: int | str, item_id: str) -> dict[str, Any]:
    if _is_git_revision(revision):
        commit = _stored_git(db, str(revision))
        planning.add_revisions(db, who, item_id, [commit.sha])
        return _entry_git(db, commit.sha)
    commit = _stored_svn(db, revision)
    planning.add_revisions(db, who, item_id, [commit.revision])
    return _entry_svn(db, commit.revision)


def ignore(db: Session, who: Actor, revision: int | str) -> dict[str, Any]:
    planning._manager(who, "忽略提交")
    if _is_git_revision(revision):
        commit = _stored_git(db, str(revision))
        holder = db.scalar(
            select(Revision.item_id).where(
                or_(
                    Revision.revision == commit.sha,
                    and_(func.length(Revision.revision) >= 7, func.left(commit.sha, func.length(Revision.revision)) == Revision.revision),
                )
            ).order_by(*planning._by_number(Revision.item_id)).limit(1)
        )
        short = git_vcs.short_sha(commit.sha)
        if holder is not None:
            raise Refused(f"{short} 已经挂在 {holder} 上", 409)
        if commit.ignored_by is None:
            commit.ignored_by, commit.ignored_at = who.id, now()
            record(db, who, "commit.ignored", body=short)
        return _entry_git(db, commit.sha)
    commit = _stored_svn(db, revision)
    holder = db.scalar(
        select(Revision.item_id).where(Revision.revision == str(commit.revision))
        .order_by(*planning._by_number(Revision.item_id)).limit(1)
    )
    if holder is not None:
        raise Refused(f"r{commit.revision} 已经挂在 {holder} 上", 409)
    if commit.ignored_by is None:
        commit.ignored_by, commit.ignored_at = who.id, now()
        record(db, who, "commit.ignored", body=f"r{commit.revision}")
    return _entry_svn(db, commit.revision)


def restore(db: Session, who: Actor, revision: int | str) -> dict[str, Any]:
    planning._manager(who, "恢复提交")
    if _is_git_revision(revision):
        commit = _stored_git(db, str(revision))
        if commit.ignored_by is not None:
            commit.ignored_by, commit.ignored_at = None, None
            record(db, who, "commit.restored", body=git_vcs.short_sha(commit.sha))
        return _entry_git(db, commit.sha)
    commit = _stored_svn(db, revision)
    if commit.ignored_by is not None:
        commit.ignored_by, commit.ignored_at = None, None
        record(db, who, "commit.restored", body=f"r{commit.revision}")
    return _entry_svn(db, commit.revision)


def ignore_through(db: Session, who: Actor, revision: int | str) -> dict[str, Any]:
    planning._manager(who, "忽略提交")
    if _is_git_revision(revision):
        target = _stored_git(db, str(revision))
        unlinked = (GitCommit.ignored_by.is_(None), ~_git_linked())
        candidates = db.scalars(
            select(GitCommit.sha).where(GitCommit.seq <= target.seq, *unlinked)
            .order_by(GitCommit.seq).with_for_update()
        ).all()
        if not candidates:
            return {"ignored": 0}
        changed = db.execute(update(GitCommit).where(
            GitCommit.sha == any_(candidates), *unlinked,
        ).values(ignored_by=who.id, ignored_at=now()))
        count = changed.rowcount
        if count:
            short = git_vcs.short_sha(target.sha)
            record(
                db, who, "commit.ignored", body=f"{short} 及更早的 {count} 个提交",
                data={"through": target.sha, "count": count},
            )
        return {"ignored": count}
    raw = str(revision).strip().lstrip("rR")
    if not raw.isdecimal():
        raise Refused(f"平台还没读到 {revision} 这个提交", 404)
    number = int(raw)
    unlinked = (SvnCommit.ignored_by.is_(None), ~_linked())
    candidates = db.scalars(
        select(SvnCommit.revision).where(SvnCommit.revision <= number, *unlinked)
        .order_by(SvnCommit.revision).with_for_update()
    ).all()
    if not candidates:
        return {"ignored": 0}
    # A link may have committed while we waited for its lock. Check its revision in a fresh statement.
    changed = db.execute(update(SvnCommit).where(
        SvnCommit.revision == any_(candidates), *unlinked,
    ).values(ignored_by=who.id, ignored_at=now()))
    count = changed.rowcount
    if count:
        record(
            db, who, "commit.ignored", body=f"r{number} 及更早的 {count} 个提交",
            data={"through": number, "count": count},
        )
    return {"ignored": count}
