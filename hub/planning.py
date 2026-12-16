"""Versions and work items, and the rules that move them.

The web API and the MCP tools both come through here, so a rule holds whichever entrance is used.
"""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import Text as SAText, and_, any_, case, cast, delete, exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import array as pg_array
from sqlalchemy.orm import Session, aliased

from hub import attachments, diffs, settings, skill_changes, skills, vcs
from hub.models import (
    ITEM_STATUSES, TAG_COLORS, VERSION_FLOW, VERSION_KINDS, VERSION_PAUSED, VERSION_STATUSES,
    Claim, Dependency, Event, Lesson, Pipeline, Revision, SkillRead, Tag, Version, WorkItem,
)
from hub.people import Actor, Refused, active_members, iso, members, names, now, record, resolve_member, today

ITEM_LABELS = {
    "draft": "草案", "todo": "待认领", "doing": "进行中", "checking": "待检查", "reviewing": "待审核",
    "done": "已完成", "live": "已上线", "shelved": "已搁置", "dropped": "已放弃",
}
VERSION_LABELS = {
    "planning": "规划中", "developing": "开发中", "frozen": "冻结",
    "accepting": "验收中", "released": "已发布", "reviewed": "已复盘",
    "blocked": "阻塞中", "shelved": "已搁置", "dropped": "已取消",
}
LESSON_LABELS = {"open": "待处理", "adopted": "已采纳", "dismissed": "未采纳"}
# "unversioned" holds work that ships with no release: tools, the platform itself, research.
KIND_LABELS = {"release": "版更", "hotfix": "热更", "test": "测试", "unversioned": "非版本内容"}

OPEN_SCOPE = ("planning", "developing")  # A version in one of these still takes new work items.
BEFORE_RELEASE = ("planning", "developing", "frozen", "accepting")
PAUSED_VERSIONS = VERSION_PAUSED  # ("blocked", "shelved", "dropped")
ACTIVE_VERSIONS = (*BEFORE_RELEASE, "blocked")
UNRELEASED_VERSIONS = (*BEFORE_RELEASE, *PAUSED_VERSIONS)
SETTLED = ("done", "live", "dropped")  # A prerequisite in one of these holds nobody up.
IN_HAND = ("todo", "doing", "checking", "reviewing")
REVISION_STATES = ("doing", "reviewing", "done")
# How many lessons of a step are handed to whoever does it next: the oldest adopted ones, then the newest undecided ones.
ADOPTED_HANDED_ON = 30
OPEN_HANDED_ON = 5
TEXT_FIELDS = ("kind", "goal", "inputs", "deliverables", "acceptance", "pipeline_notes")
LIST_FIELDS = ("skills", "checks")
ITEM_FLAGS = ("blocked", "returned", "start_due", "waiting", "selected", "no_revision", "has_revision", "untagged")
ITEM_SORTS = ("id", "updated", "starts_on", "status")
TAG_CATEGORY_ORDER = {"类型": 0, "模块": 1, "端侧": 2}
REVISION = re.compile(r"[rR]?(\d{1,10})")
GIT_REVISION = re.compile(r"[0-9a-fA-F]{7,64}")


def _revision_sort_key(value: str) -> tuple[int, int, str]:
    if not vcs.is_git_sha(value) and value.isdecimal():
        return (0, int(value), "")
    return (1, 0, value.lower())


class Subitem(BaseModel):
    """One proposed subitem of a breakdown, as a person or an Agent files it."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(description="子项标题：一个可以单独交付和验收的结果")
    kind: str = Field("", description="工种，如 产品、前端、后端、设计、测试")
    goal: str = Field("", description="目标：做完后用户或下游会看到什么变化")
    inputs: str = Field("", description="输入：做这项需要的资料、配置或前置产物")
    deliverables: str = Field("", description="交付物")
    acceptance: str = Field("", description="验收标准和要留的证据")
    pipeline_notes: str = Field("", description="对制作流程的补充说明。按管线生产的用 apply_pipeline，不写在这里")
    skills: list[str] = Field(default_factory=list, description="适用的技能名")
    checks: list[str] = Field(default_factory=list, description="交付前要过的检查项")
    tags: list[str] = Field(default_factory=list, description="标签，如 缺陷/BUG、需求、客户端")
    assignee: str = Field("", description="建议执行者的成员编号或姓名。拿不准就留空")
    starts_on: date | None = Field(None, description="计划开始日期，格式为 YYYY-MM-DD")
    depends_on: list[str] = Field(default_factory=list, description="要等的已有工作项编号，如 TASK-12")
    after: list[int] = Field(default_factory=list, description="要等的本次其他子项，填它们在 items 里的序号，从 1 起")


# ---- input

def _line(value: str | None, what: str, *, limit: int = 200) -> str:
    cleaned = " ".join((value or "").split())
    if not cleaned:
        raise Refused(f"{what}不能为空", 422)
    if len(cleaned) > limit:
        raise Refused(f"{what}最长 {limit} 个字", 422)
    return cleaned


def _step_title(parent_title: str, step_name: str) -> str:
    """Join parent title and step name within 200 characters, never shortening the step name."""
    separator = " · "
    full = f"{parent_title}{separator}{step_name}"
    if len(full) <= 200:
        return full
    budget = 200 - len(separator) - len(step_name)
    prefix = parent_title[: max(budget - 1, 0)].rstrip() + "…" if budget >= 2 else parent_title[: max(budget, 0)]
    return f"{prefix}{separator}{step_name}" if prefix else step_name[:200]


def _step_name(item: WorkItem, parent: WorkItem | None, flow: Pipeline | None) -> str:
    """The pipeline step an item was generated from, by name. Its title is `parent title · step name`."""
    if item.pipeline_step is None:
        return ""
    if parent is not None:
        prefix = parent.title + " · "
        if item.title.startswith(prefix):
            return item.title[len(prefix):]
    if " · " in item.title:
        return item.title.rsplit(" · ", 1)[1]
    if flow and 1 <= item.pipeline_step <= len(flow.steps):
        return flow.steps[item.pipeline_step - 1]["name"]
    return item.title


def _prose(value: str | None, what: str = "内容", *, limit: int = 20000) -> str:
    cleaned = (value or "").strip()
    if len(cleaned) > limit:
        raise Refused(f"{what}最长 {limit} 个字", 422)
    return cleaned


def _entries(values: Iterable[str] | None, what: str = "条目") -> list[str]:
    entries: list[str] = []
    for value in values or ():
        cleaned = " ".join(str(value).split())
        if cleaned and cleaned not in entries:
            entries.append(cleaned)
    if len(entries) > 50:
        raise Refused(f"{what}最多 50 条", 422)
    return entries


def _tag_name(value: str | None) -> str:
    cleaned = " ".join((value or "").split())
    if not cleaned:
        raise Refused("标签名不能为空", 422)
    if len(cleaned) > 30:
        raise Refused("标签名最长 30 个字", 422)
    return cleaned


def _clean_tags(values: Iterable[str] | None) -> list[str]:
    tags: list[str] = []
    for value in values or ():
        cleaned = " ".join(str(value).split())
        if not cleaned:
            continue
        if len(cleaned) > 30:
            raise Refused(f"标签「{cleaned[:16]}…」最长 30 个字", 422)
        if cleaned not in tags:
            tags.append(cleaned)
    if len(tags) > 15:
        raise Refused("单个工作项最多绑定 15 个标签", 422)
    return tags


def _ensure_tags(db: Session, who: Actor, tags: Sequence[str]) -> None:
    if not tags:
        return
    existing = set(db.scalars(select(Tag.name).where(Tag.name.in_(tags))))
    for name in tags:
        if name not in existing:
            db.add(Tag(name=name, color="slate", category="自定义", created_by=who.id))
            existing.add(name)
    db.flush()


def _revision_numbers(values: Iterable[str | int] | None) -> list[str]:
    numbers: list[str] = []
    for value in values or ():
        raw = str(value).strip()
        if vcs.is_git_sha(raw):
            number = raw.lower()
        else:
            match = REVISION.fullmatch(raw)
            if match is None:
                raise Refused(
                    f"修订号写成 SVN 数字（如 4317、r4317）或 Git 提交哈希（7-64 位十六进制），收到的是「{value}」",
                    422,
                )
            number = str(int(match[1]))
        if number not in numbers:
            numbers.append(number)
    return numbers


# ---- lookup

def _fetch(db: Session, model, key: str | None, what: str, *, lock: bool = False):
    key = (key or "").strip()
    for candidate in dict.fromkeys((key, key.upper())):
        if not candidate:
            continue
        found = db.get(model, candidate, with_for_update=True if lock else None, populate_existing=lock)
        if found is not None:
            return found
    raise Refused(f"没有{what} {key or '（编号为空）'}", 404)


def _item(db: Session, item_id: str | None, *, lock: bool = False) -> WorkItem:
    return _fetch(db, WorkItem, item_id, "工作项", lock=lock)


def _lock_item_steps(db: Session, item_id: str, *, draft_only: bool = False) -> tuple[WorkItem, Sequence[WorkItem]]:
    """Lock pipeline steps in id order before their container, as individual step changes do."""
    item = _item(db, item_id)
    if item.pipeline_step is not None:
        return _item(db, item.id, lock=True), ()
    if item.pipeline_id is None:
        with db.begin_nested() as plain_lock:
            plain = db.scalar(
                select(WorkItem).where(WorkItem.id == item.id, WorkItem.pipeline_id.is_(None))
                .with_for_update().execution_options(populate_existing=True)
            )
            if plain is not None:
                return plain, ()
            # After waiting for apply, PostgreSQL can still hold the row it just filtered out.
            # Release that lock before locking the newly created steps.
            plain_lock.rollback()
    query = select(WorkItem).where(WorkItem.parent_id == item.id, WorkItem.pipeline_step.is_not(None))
    if draft_only:
        query = query.where(WorkItem.status == "draft")
    steps = db.scalars(
        query.order_by(*_by_number(WorkItem.id)).with_for_update().execution_options(populate_existing=True)
    ).all()
    return _item(db, item.id, lock=True), steps


def _version(db: Session, version_id: str | None, *, lock: bool = False) -> Version:
    return _fetch(db, Version, version_id, "版本", lock=lock)


def _open_version(db: Session, who: Actor, version_id: str) -> Version:
    version = _version(db, version_id)
    if version.status not in OPEN_SCOPE:
        if version.status in PAUSED_VERSIONS:
            hint = "要加内容，请先恢复版本到开发中" if who.manages else "请排到其他版本，或请管理者先恢复版本到开发中"
            raise Refused(f"{version.label} 当前处于「{VERSION_LABELS[version.status]}」，暂停新增范围。{hint}", 409)
        if version.status in BEFORE_RELEASE:
            hint = "要加内容，先把版本调回开发中" if who.manages else "要加内容，请管理者先把版本调回开发中，或者排到其他版本"
        else:
            hint = "新内容请排到其他版本"
        raise Refused(f"{version.label} 处于「{VERSION_LABELS[version.status]}」，范围已定。{hint}", 409)
    return version


MAX_REVIEWERS = 10


def _reviewers(db: Session, values: Iterable[str] | None, *, lenient: bool = False) -> list[str]:
    """Member ids for the people named to review, in the order given. `lenient` drops those it cannot find."""
    found: list[str] = []
    for value in values or ():
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            member = resolve_member(db, value, label="审核员")
        except Refused:
            if lenient:
                continue  # Someone a pipeline step names has left since it was written.
            raise
        if member not in found:
            found.append(member)
    if len(found) > MAX_REVIEWERS:
        raise Refused(f"审核员最多 {MAX_REVIEWERS} 位", 422)
    return found


def _may_review(db: Session, who: Actor, item: WorkItem) -> dict[str, Any]:
    """Whether this person may pass or return the delivery, and how the record should describe it.

    With reviewers named, any one of them decides. An admin may stand in for them, and that is recorded.
    Without, it is any manager's call, as before reviewers existed.
    """
    named = list(item.reviewers or ())
    if not named:
        _manager(who, "审核")
        return {}
    if who.id in named:
        return {}
    if who.admin:
        return {"proxy": True}
    people = names(db)
    listed = "、".join(people.get(member, member) for member in named)
    raise Refused(f"{item.id} 指定了审核员（{listed}），由其中一位审核；管理员可以代审", 403)


def _manager(who: Actor, what: str) -> None:
    if not who.manages:
        raise Refused(f"{what}由管理者来做", 403)


def _state(item: WorkItem) -> str:
    return f"{item.id} 当前是「{ITEM_LABELS[item.status]}」"


def _open_claim(db: Session, item_id: str) -> Claim | None:
    return db.scalar(select(Claim).where(Claim.item_id == item_id, Claim.ended_at.is_(None)))


def _end_claim(db: Session, item: WorkItem, outcome: str) -> None:
    claim = _open_claim(db, item.id)
    if claim is not None:
        claim.ended_at = now()
        claim.outcome = outcome
        db.flush()


def _follow_steps(db: Session, who: Actor, item: WorkItem, *, reopened: bool = False) -> None:
    """Update the container after a step changes or the container itself is reopened."""
    if item.pipeline_step is not None and item.parent_id is not None:
        container = _item(db, item.parent_id, lock=True)
    elif reopened:
        container = item  # reopen already holds its lock.
    else:
        return
    if container.pipeline_id is None or container.pipeline_step is not None:
        return
    if container.status in ("draft", "shelved", "dropped", "live"):
        return
    statuses = set(db.scalars(select(WorkItem.status).where(
        WorkItem.parent_id == container.id, WorkItem.pipeline_step.is_not(None), WorkItem.status != "dropped",
    )))
    if not statuses:
        return
    if statuses == {"live"}:
        status = "live"
    elif statuses <= {"done", "live"}:
        status = "done"
    elif statuses & {"doing", "checking", "reviewing", "done", "live"}:
        status = "doing"
    else:
        status = "todo"
    if status != container.status:
        previous = container.status
        container.status = status
        container.selected_by = container.selected_at = None
        container.updated_at = now()
        if status in attachments.ARCHIVED_STATUSES:
            attachments.schedule_expiry(db, [container.id], archived_at=container.updated_at)
        elif previous in attachments.ARCHIVED_STATUSES:
            attachments.clear_expiry(db, [container.id])
        record(db, who, "followed", item=container.id, version=container.version_id, data={"from": previous, "to": status})


def _by_number(column):
    """`TASK-9` sorts before `TASK-10`."""
    return func.length(column), column


# ---- views

def _person(people: dict[str, str], member_id: str | None) -> dict[str, str] | None:
    return {"id": member_id, "name": people.get(member_id, member_id)} if member_id else None


def _work_times(db: Session, ids: set[str], containers: set[str]) -> tuple[dict[str, datetime], dict[str, datetime]]:
    """A container's actual work belongs to its generated steps, even when those steps aren't listed."""
    sources = select(WorkItem.id.label("summary_id"), WorkItem.id.label("item_id")).where(
        WorkItem.id.in_(ids - containers),
    )
    if containers:
        sources = sources.union_all(select(WorkItem.parent_id, WorkItem.id).where(
            WorkItem.parent_id.in_(containers), WorkItem.pipeline_step.is_not(None),
        ))
    work = sources.subquery()
    started = (
        select(work.c.summary_id, func.min(Claim.started_at))
        .join(Claim, Claim.item_id == work.c.item_id).group_by(work.c.summary_id)
    )
    finished = (
        select(work.c.summary_id, func.max(Event.at)).join(Event, Event.item_id == work.c.item_id)
        .where(Event.kind == "approved").group_by(work.c.summary_id)
    )
    return dict(db.execute(started).all()), dict(db.execute(finished).all())


def _summaries(db: Session, items: Sequence[WorkItem]) -> list[dict[str, Any]]:
    ids = {item.id for item in items}
    if not ids:
        return []
    titles = {item.id: item.title for item in items}
    missing_parents = {item.parent_id for item in items if item.parent_id} - ids
    if missing_parents:
        titles.update(db.execute(select(WorkItem.id, WorkItem.title).where(WorkItem.id.in_(missing_parents))).all())
    containers = {item.id for item in items if item.pipeline_id is not None and item.pipeline_step is None}
    started_at, finished_at = _work_times(db, ids, containers)
    day = today()
    people = names(db)
    version_ids = {item.version_id for item in items if item.version_id}
    labels = dict(db.execute(select(Version.id, Version.label).where(Version.id.in_(version_ids))).all())
    claims = {
        claim.item_id: claim
        for claim in db.scalars(select(Claim).where(Claim.item_id.in_(ids), Claim.ended_at.is_(None)))
    }
    waiting = defaultdict(list)
    depends_on_ids = defaultdict(list)
    prerequisites = (
        select(Dependency.item_id, WorkItem.id, WorkItem.title, WorkItem.status)
        .join(WorkItem, WorkItem.id == Dependency.depends_on_id)
        .where(Dependency.item_id.in_(ids)).order_by(*_by_number(WorkItem.id))
    )
    for item_id, other, title, status in db.execute(prerequisites):
        depends_on_ids[item_id].append(other)
        if status not in SETTLED:
            waiting[item_id].append({"id": other, "title": title, "status": status})
    revisions = defaultdict(list)
    for item_id, revision in db.execute(select(Revision.item_id, Revision.revision).where(Revision.item_id.in_(ids))):
        revisions[item_id].append(revision)
    step = WorkItem.pipeline_step.is_not(None)
    child_counts = select(
        WorkItem.parent_id, func.count(), func.count().filter(step, WorkItem.status != "dropped"),
        func.count().filter(step, WorkItem.status.in_(("done", "live"))),
    ).where(WorkItem.parent_id.in_(ids)).group_by(WorkItem.parent_id)
    children = {parent: (count, total, finished) for parent, count, total, finished in db.execute(child_counts)}
    # Work sent back, at review or after it had passed, keeps its reason visible until it is delivered again.
    sent_back = or_(Event.kind == "rejected", and_(Event.kind == "reopened", Event.data["from"].astext == "done"))
    verdicts = {
        item_id: (kind, body) for item_id, kind, body in db.execute(
            select(Event.item_id, Event.kind, Event.body).distinct(Event.item_id)
            .where(Event.item_id.in_(ids), or_(Event.kind == "submitted", sent_back))
            .order_by(Event.item_id, Event.id.desc())
        )
    }
    views = []
    for item in items:
        claim = claims.get(item.id)
        kind, body = verdicts.get(item.id, ("", ""))
        count, total, finished = children.get(item.id, (0, 0, 0))
        container = item.id in containers
        views.append({
            "id": item.id, "title": item.title, "kind": item.kind, "tags": list(item.tags or ()),
            # A container is never claimed itself, so "待认领" would send people to the wrong item.
            "status": item.status,
            "status_label": "未开始" if container and item.status == "todo" else ITEM_LABELS[item.status],
            "starts_on": iso(item.starts_on),
            "start_due": item.status == "todo" and item.starts_on is not None and item.starts_on <= day,
            "started_at": iso(started_at.get(item.id)),
            "finished_at": iso(finished_at.get(item.id)) if item.status in ("done", "live") else None,
            "version": {"id": item.version_id, "label": labels.get(item.version_id, item.version_id)}
            if item.version_id else None,
            "parent_id": item.parent_id, "parent_title": titles.get(item.parent_id), "children": count,
            "pipeline_id": item.pipeline_id, "pipeline_step": item.pipeline_step, "pipeline_revision": item.pipeline_revision,
            "steps": {"total": total, "finished": finished} if container else None,
            "depends_on_ids": depends_on_ids[item.id],
            "assignee": _person(people, item.assignee),
            "reviewers": [person for member in item.reviewers or () if (person := _person(people, member))],
            "claim": {
                "member": _person(people, claim.member_id), "agent": claim.agent,
                "machine": claim.machine, "session": claim.session, "since": iso(claim.started_at),
            } if claim else None,
            "blocker": item.blocker, "waiting_on": waiting.get(item.id, []),
            "returned": body if kind in ("rejected", "reopened") else "",
            "revisions": sorted(revisions.get(item.id, []), key=_revision_sort_key),
            "selected": item.selected_by is not None, "updated_at": iso(item.updated_at),
        })
    return views


def _event_views(db: Session, events: Sequence[Event]) -> list[dict[str, Any]]:
    people = names(db)
    item_ids = {event.item_id for event in events if event.item_id}
    titles = dict(db.execute(select(WorkItem.id, WorkItem.title).where(WorkItem.id.in_(item_ids))).all())
    return [{
        "id": event.id, "at": iso(event.at), "actor": _person(people, event.actor),
        "via": event.via, "agent": event.agent, "kind": event.kind,
        "item_id": event.item_id, "item_title": titles.get(event.item_id), "version_id": event.version_id,
        "body": event.body, "data": event.data,
    } for event in events]


def _lesson_views(db: Session, lessons: Sequence[Lesson]) -> list[dict[str, Any]]:
    if not lessons:
        return []
    item_ids = list({lesson.item_id for lesson in lessons})
    titles = dict(db.execute(select(WorkItem.id, WorkItem.title).where(WorkItem.id == any_(item_ids))).all())
    people = names(db)
    return [{
        "id": lesson.id, "body": lesson.body, "status": lesson.status, "status_label": LESSON_LABELS[lesson.status],
        "item": {"id": lesson.item_id, "title": titles[lesson.item_id]},
        "pipeline_id": lesson.pipeline_id, "step": lesson.step_name,
        "by": _person(people, lesson.author), "via": lesson.via, "agent": lesson.agent, "at": iso(lesson.at),
        "decided_by": _person(people, lesson.decided_by), "decided_at": iso(lesson.decided_at),
    } for lesson in lessons]


def _item_lessons(db: Session, item: WorkItem, step_name: str) -> tuple[list[dict], list[dict]]:
    own = db.scalars(select(Lesson).where(Lesson.item_id == item.id).order_by(Lesson.at, Lesson.id)).all()
    other = []
    if item.pipeline_id and step_name:
        same_step = select(Lesson).where(
            Lesson.pipeline_id == item.pipeline_id, Lesson.step_name == step_name, Lesson.item_id != item.id,
        )
        other.extend(db.scalars(
            same_step.where(Lesson.status == "adopted").order_by(Lesson.at, Lesson.id).limit(ADOPTED_HANDED_ON)
        ))
        other.extend(db.scalars(
            same_step.where(Lesson.status == "open").order_by(Lesson.at.desc(), Lesson.id.desc()).limit(OPEN_HANDED_ON)
        ))
    views = _lesson_views(db, [*own, *other])
    return views[:len(own)], views[len(own):]


def events(
    db: Session, *, item: str | None = None, version: str | None = None, actor: str | None = None, limit: int = 50,
) -> list[dict[str, Any]]:
    """What happened, newest first."""
    query = select(Event).where(Event.kind != "process.reported").order_by(Event.id.desc()).limit(min(max(limit, 1), 200))
    if item:
        query = query.where(Event.item_id == _item(db, item).id)
    if version:
        query = query.where(Event.version_id == _version(db, version).id)
    if actor:
        query = query.where(Event.actor == actor)
    return _event_views(db, db.scalars(query).all())


def recent_handoffs(db: Session, who: Actor) -> list[dict[str, Any]]:
    kinds = ("claimed", "submitted", "approved", "rejected", "blocked", "unblocked", "reopened", "unclaimed", "handed")
    query = select(Event).join(WorkItem, WorkItem.id == Event.item_id).where(Event.kind.in_(kinds))
    if not who.manages:
        query = query.where(or_(WorkItem.assignee == who.id, Event.actor == who.id))
    rows = _event_views(db, db.scalars(query.order_by(Event.id.desc()).limit(6)).all())
    # A handover reads "A 转交给 B", so it carries who it went from and to; a sole manager's review of their own
    # delivery carries the mark that says so. Other rows need nothing more.
    def _handoff_data(row: dict[str, Any]) -> dict[str, Any]:
        if row["kind"] == "handed":
            data = row["data"] or {}
            return {"data": {"from": data.get("from"), "to": data.get("to")}}
        if (row["data"] or {}).get("self"):
            return {"data": row["data"]}
        return {}

    return [{
        **{key: row[key] for key in ("id", "at", "actor", "kind", "item_id", "item_title")},
        **_handoff_data(row),
    } for row in rows]


def _skill_gaps(
    item: WorkItem, known: dict[str, skills.Skill], read: set[str], changed: Sequence[str],
) -> list[dict[str, Any]]:
    """What this work calls for that nobody has read for it yet: its packs and what they start from,
    and skills with rules for the files it changed. Nothing is owed before the work is taken up."""
    if item.status in ("draft", "todo", "shelved", "dropped"):
        return []
    usable = lambda name: name in known and known[name].status == "active"  # noqa: E731
    gaps: list[dict[str, Any]] = []
    for listed in item.skills:
        pack = known.get(listed)
        if pack is None or not pack.pack or pack.status != "active":
            continue
        for name in (pack.name, *pack.includes):
            if usable(name) and name not in read and all(gap["skill"] != name for gap in gaps):
                gaps.append({"skill": name, "why": "pack", "pack": pack.name})
    for name, files in skills.touched(changed, list(known.values())).items():
        if name not in read and all(gap["skill"] != name for gap in gaps):
            gaps.append({"skill": name, "why": "paths", "files": files})
    return gaps


def item_detail(db: Session, item_id: str, *, history: int = 60) -> dict[str, Any]:
    item = _item(db, item_id)
    db.flush()
    people = names(db)
    view = _summaries(db, [item])[0]
    related = lambda rows: [{"id": id, "title": title, "status": status} for id, title, status in rows]  # noqa: E731
    known = {skill.name: skill for skill in skills.catalog()}
    delivery = db.scalar(
        select(Event).where(Event.item_id == item.id, Event.kind == "submitted").order_by(Event.id.desc()).limit(1)
    )
    handed = None
    if item.status in ("todo", "doing"):
        query = select(Event).where(Event.item_id == item.id, Event.kind == "handed")
        if delivery:
            query = query.where(Event.id > delivery.id)
        handed = db.scalar(query.order_by(Event.id.desc()).limit(1))
    process = db.scalar(select(Event).where(
        Event.item_id == item.id, Event.kind == "process.reported", Event.id > delivery.id, Event.actor == delivery.actor,
    ).order_by(Event.id.desc()).limit(1)) if delivery else None
    reads = db.execute(
        select(SkillRead.skill, SkillRead.file, SkillRead.digest, SkillRead.member_id, SkillRead.at)
        .where(SkillRead.item_id == item.id).order_by(SkillRead.id.desc()).limit(20)
    )
    parent = db.get(WorkItem, item.parent_id) if item.parent_id else None
    pipeline = db.get(Pipeline, item.pipeline_id) if item.pipeline_id else None
    step_name = _step_name(item, parent, pipeline)
    lessons, step_lessons = _item_lessons(db, item, step_name)
    children = db.scalars(select(WorkItem).where(WorkItem.parent_id == item.id).order_by(*_by_number(WorkItem.id))).all()
    diff_rows = db.scalars(
        select(Event).where(
            Event.item_id == item.id,
            Event.kind.in_(("diff.uploaded", "submitted", "handed", "progress")),
        ).order_by(Event.id.desc()).limit(40)
    ).all()
    attached_diffs = [
        {
            "id": row.id,
            "kind": row.kind,
            "filename": (row.data or {}).get("filename", ""),
            "note": row.body if row.kind in ("diff.uploaded", "progress") else "",
            "diff": (row.data or {})["diff"],
            "stats": (row.data or {}).get("diff_stats") or diffs.parse_diff_stats((row.data or {})["diff"]),
            "by": _person(people, row.actor),
            "agent": row.agent,
            "at": iso(row.at),
        }
        for row in diff_rows
        if (row.data or {}).get("diff")
    ][:10]
    read_for_item = set(db.scalars(select(SkillRead.skill).where(SkillRead.item_id == item.id).distinct()))
    changed = list(dict.fromkeys(
        file["path"] for entry in attached_diffs for file in entry["stats"].get("files") or () if file.get("path")
    ))
    handover_view = {
        "at": iso(handed.at), "from": _person(people, handed.data["from"]),
        "to": _person(people, handed.data["to"]), "by": _person(people, handed.actor), "note": handed.body,
        **({"diff": handed.data["diff"],
            "diff_stats": handed.data.get("diff_stats") or diffs.parse_diff_stats(handed.data["diff"])}
           if handed.data.get("diff") else {}),
    } if handed else None
    delivery_view = {
        "process": {**process.data, "reported_at": iso(process.at)} if process else None,
        "summary": delivery.body, "changes": delivery.data.get("changes", ""),
        "by": _person(people, delivery.actor), "agent": delivery.agent, "at": iso(delivery.at),
        **({"diff": delivery.data["diff"],
            "diff_stats": delivery.data.get("diff_stats") or diffs.parse_diff_stats(delivery.data["diff"])}
           if delivery.data.get("diff") else {}),
    } if delivery else None
    view.update({
        "goal": item.goal, "inputs": item.inputs, "deliverables": item.deliverables,
        "acceptance": item.acceptance, "checks": list(item.checks),
        "pipeline": {"id": pipeline.id, "name": pipeline.name, "revision": item.pipeline_revision} if pipeline else None,
        "pipeline_notes": item.pipeline_notes,
        "step_name": step_name, "lessons": lessons, "step_lessons": step_lessons,
        "skills": [
            {"name": name, "description": known[name].description if name in known else "", "available": name in known,
             **({"pack": True, "includes": list(known[name].includes), "separate": list(known[name].separate)}
                if name in known and known[name].pack else {})}
            for name in item.skills
        ],
        "skill_gaps": _skill_gaps(item, known, read_for_item, changed),
        # A pipeline step's own goal is the step's; what to change is written on the parent, so it rides along.
        "parent": {
            "id": parent.id, "title": parent.title, "status": parent.status, "goal": parent.goal, "inputs": parent.inputs,
        } if parent else None,
        "subitems": _summaries(db, children),
        "depends_on": related(db.execute(
            select(WorkItem.id, WorkItem.title, WorkItem.status)
            .join(Dependency, Dependency.depends_on_id == WorkItem.id)
            .where(Dependency.item_id == item.id).order_by(*_by_number(WorkItem.id))
        )),
        "needed_by": related(db.execute(
            select(WorkItem.id, WorkItem.title, WorkItem.status)
            .join(Dependency, Dependency.item_id == WorkItem.id)
            .where(Dependency.depends_on_id == item.id).order_by(*_by_number(WorkItem.id))
        )),
        "skill_changes": skill_changes.recent(db, item=item.id),
        "handover": handover_view,
        "delivery": delivery_view,
        "diffs": attached_diffs,
        "attachments": attachments.list_for_item(db, item.id, people=people),
        "skill_reads": [
            {"skill": skill, "file": file, "version": version, "by": _person(people, member), "at": iso(at)}
            for skill, file, version, member, at in reads
        ],
        "events": events(db, item=item.id, limit=history),
        "created_by": _person(people, item.created_by), "created_at": iso(item.created_at),
    })
    return view


def find_items(
    db: Session, who: Actor, *, mine: bool = False, assignee: str | None = None,
    status: Iterable[str] | None = None, version: str | None = None, parent: str | None = None,
    tags: Iterable[str] | None = None, tag_mode: str = "any", kind: str | None = None,
    flags: Iterable[str] | None = None, sort: str = "id",
    query: str | None = None, limit: int = 50, claimable: bool = False,
    blocked: bool = False, order: str | None = None,
) -> list[dict[str, Any]]:
    """`assignee="-"` finds unassigned items, `version="-"` unscheduled ones, and `kind="-"` empty kind."""
    if order is not None and sort == "id":
        sort = {"id": "id", "updated": "updated", "start": "starts_on", "starts_on": "starts_on", "status": "status"}.get(order, order)
    if sort not in ITEM_SORTS:
        raise Refused(f"没有排序方式 {sort}。可用：{'、'.join(ITEM_SORTS)}", 422)
    if tag_mode not in ("any", "all"):
        raise Refused("tag_mode 只能是 any 或 all", 422)
    if sort == "updated":
        order_by = (WorkItem.updated_at.desc(), *_by_number(WorkItem.id))
    elif sort == "starts_on":
        order_by = (WorkItem.starts_on.is_(None), WorkItem.starts_on.asc(), *_by_number(WorkItem.id))
    elif sort == "status":
        rank = case({name: idx for idx, name in enumerate(ITEM_STATUSES)}, value=WorkItem.status, else_=99)
        order_by = (rank, *_by_number(WorkItem.id))
    else:
        order_by = _by_number(WorkItem.id)
    found = select(WorkItem).order_by(*order_by).limit(min(max(limit, 1), 200))
    if blocked:
        flags = [*list(flags or ()), "blocked"]
    if claimable:
        found = found.where(or_(WorkItem.pipeline_id.is_(None), WorkItem.pipeline_step.is_not(None)))
    if mine:
        found = found.where(WorkItem.assignee == who.id)
    elif assignee:
        found = found.where(WorkItem.assignee.is_(None) if assignee == "-" else WorkItem.assignee == assignee)
    statuses = list(status or ())
    if unknown := [value for value in statuses if value not in ITEM_STATUSES]:
        raise Refused(f"没有状态 {'、'.join(unknown)}。可用：{'、'.join(ITEM_STATUSES)}", 422)
    if statuses:
        found = found.where(WorkItem.status.in_(statuses))
    if version:
        found = found.where(
            WorkItem.version_id.is_(None) if version == "-" else WorkItem.version_id == _version(db, version).id
        )
    if parent:
        found = found.where(WorkItem.parent_id == _item(db, parent).id)
    if kind is not None and kind.strip():
        cleaned_kind = kind.strip()
        found = found.where(WorkItem.kind == "" if cleaned_kind == "-" else WorkItem.kind == cleaned_kind)
    wanted_tags = _clean_tags(tags)
    if wanted_tags:
        if tag_mode == "all":
            found = found.where(WorkItem.tags.has_all(pg_array(wanted_tags)))
        else:
            found = found.where(WorkItem.tags.has_any(pg_array(wanted_tags)))
    wanted_flags = list(dict.fromkeys(flag.strip() for flag in (flags or ()) if flag and flag.strip()))
    if bad_flags := [value for value in wanted_flags if value not in ITEM_FLAGS]:
        raise Refused(f"没有筛选标记 {'、'.join(bad_flags)}。可用：{'、'.join(ITEM_FLAGS)}", 422)
    for flag in wanted_flags:
        if flag == "blocked":
            found = found.where(WorkItem.blocker != "")
        elif flag == "selected":
            found = found.where(WorkItem.selected_by.is_not(None))
        elif flag == "start_due":
            found = found.where(WorkItem.status == "todo", WorkItem.starts_on.is_not(None), WorkItem.starts_on <= today())
        elif flag == "untagged":
            found = found.where(func.jsonb_array_length(WorkItem.tags) == 0)
        elif flag == "no_revision":
            found = found.where(~exists(select(1).where(Revision.item_id == WorkItem.id)))
        elif flag == "has_revision":
            found = found.where(exists(select(1).where(Revision.item_id == WorkItem.id)))
        elif flag == "waiting":
            dep = aliased(WorkItem)
            found = found.where(exists(
                select(1).select_from(Dependency).join(dep, dep.id == Dependency.depends_on_id)
                .where(Dependency.item_id == WorkItem.id, dep.status.not_in(SETTLED))
            ))
        elif flag == "returned":
            sent_back = or_(Event.kind == "rejected", and_(Event.kind == "reopened", Event.data["from"].astext == "done"))
            latest_verdict = (
                select(Event.item_id, Event.kind)
                .distinct(Event.item_id)
                .where(or_(Event.kind == "submitted", sent_back))
                .order_by(Event.item_id, Event.id.desc())
                .subquery()
            )
            found = found.where(
                WorkItem.id.in_(select(latest_verdict.c.item_id).where(latest_verdict.c.kind.in_(("rejected", "reopened"))))
            )
    if query and query.strip():
        pattern = "%" + query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        found = found.where(or_(
            *(column.ilike(pattern, escape="\\") for column in (WorkItem.id, WorkItem.title, WorkItem.goal, WorkItem.kind)),
            cast(WorkItem.tags, SAText).ilike(pattern, escape="\\"),
        ))
    return _summaries(db, db.scalars(found).all())


# ---- problems raised at review

# A reviewer who finds something else wrong with the feature raises it as a work item of its own, under the
# item being reviewed, instead of sending that item back. The tag is what puts it on the problem board.
ISSUE_TAG = "审核问题"
ISSUES_SHOWN = 500


def review_issues(db: Session) -> dict[str, Any]:
    """The problem board: every item carrying the tag, newest first, with where it was found and who raised it."""
    items = db.scalars(
        select(WorkItem).where(WorkItem.tags.has_any(pg_array([ISSUE_TAG])))
        .order_by(WorkItem.created_at.desc(), WorkItem.id.desc()).limit(ISSUES_SHOWN)
    ).all()
    people = names(db)
    found_on = {item.parent_id for item in items if item.parent_id}
    sources = {
        source.id: {
            "id": source.id, "title": source.title, "status": source.status,
            "status_label": ITEM_LABELS[source.status], "assignee": _person(people, source.assignee),
        }
        for source in db.scalars(select(WorkItem).where(WorkItem.id.in_(found_on)))
    } if found_on else {}
    issues = [
        {
            **view, "source": sources.get(item.parent_id),
            "raised_by": _person(people, item.created_by), "raised_at": iso(item.created_at),
        }
        for item, view in zip(items, _summaries(db, items))
    ]
    return {"tag": ISSUE_TAG, "issues": issues}


# ---- tags

def list_tags(db: Session) -> list[dict[str, Any]]:
    """All defined tags with usage counts, ordered by category, usage, and name."""
    counts = dict(db.execute(text(
        "SELECT tag, count(*)::int FROM work_items, jsonb_array_elements_text(work_items.tags) AS tag GROUP BY tag"
    )).all())
    rows = db.scalars(select(Tag)).all()
    seen = {row.name for row in rows}
    items = [
        {"name": row.name, "color": row.color, "category": row.category, "count": counts.get(row.name, 0)}
        for row in rows
    ]
    for name, count in counts.items():
        if name not in seen:
            items.append({"name": name, "color": "slate", "category": "自定义", "count": count})
    items.sort(key=lambda entry: (
        TAG_CATEGORY_ORDER.get(entry["category"], 3 if entry["category"] and entry["category"] != "自定义" else 4),
        -entry["count"],
        entry["name"],
    ))
    return items


def create_tag(db: Session, who: Actor, *, name: str, color: str = "slate", category: str = "") -> dict[str, Any]:
    clean_name = _tag_name(name)
    if color not in TAG_COLORS:
        raise Refused(f"标签颜色只能是 {'、'.join(TAG_COLORS)}", 422)
    clean_category = _prose(category, "分组", limit=20)
    if db.get(Tag, clean_name) is not None:
        raise Refused(f"标签「{clean_name}」已存在", 409)
    tag = Tag(name=clean_name, color=color, category=clean_category, created_by=who.id)
    db.add(tag)
    db.flush()
    record(db, who, "tag.created", body=clean_name, data={"color": color, "category": clean_category})
    return {"name": tag.name, "color": tag.color, "category": tag.category, "count": 0}


def update_tag(db: Session, who: Actor, name: str, changes: dict[str, Any]) -> dict[str, Any]:
    _manager(who, "修改标签")
    clean_old = _tag_name(name)
    tag = db.get(Tag, clean_old, with_for_update=True)
    if tag is None:
        raise Refused(f"没有标签「{clean_old}」", 404)
    new_name = _tag_name(changes["name"]) if changes.get("name") is not None else tag.name
    new_color = changes.get("color") if changes.get("color") is not None else tag.color
    if new_color not in TAG_COLORS:
        raise Refused(f"标签颜色只能是 {'、'.join(TAG_COLORS)}", 422)
    new_category = _prose(changes["category"], "分组", limit=20) if changes.get("category") is not None else tag.category
    if new_name != tag.name:
        if db.get(Tag, new_name) is not None:
            raise Refused(f"标签「{new_name}」已存在", 409)
        replacement = Tag(
            name=new_name, color=new_color, category=new_category,
            created_by=tag.created_by, created_at=tag.created_at,
        )
        db.add(replacement)
        db.delete(tag)
        db.flush()
        affected = db.scalars(
            select(WorkItem).where(WorkItem.tags.has_any(pg_array([clean_old]))).with_for_update()
        ).all()
        for item in affected:
            rebuilt: list[str] = []
            for entry in item.tags or ():
                mapped = new_name if entry == clean_old else entry
                if mapped not in rebuilt:
                    rebuilt.append(mapped)
            item.tags = rebuilt
        record(db, who, "tag.edited", body=new_name, data={"from": clean_old, "to": new_name, "color": new_color, "category": new_category})
        tag = replacement
    else:
        changed = []
        if new_color != tag.color:
            tag.color = new_color
            changed.append("color")
        if new_category != tag.category:
            tag.category = new_category
            changed.append("category")
        if changed:
            record(db, who, "tag.edited", body=tag.name, data={"fields": changed, "color": tag.color, "category": tag.category})
    count = db.scalar(select(func.count()).select_from(WorkItem).where(WorkItem.tags.has_any(pg_array([tag.name])))) or 0
    return {"name": tag.name, "color": tag.color, "category": tag.category, "count": int(count)}


def delete_tag(db: Session, who: Actor, name: str) -> dict[str, Any]:
    _manager(who, "删除标签")
    clean = _tag_name(name)
    tag = db.get(Tag, clean, with_for_update=True)
    if tag is None:
        raise Refused(f"没有标签「{clean}」", 404)
    affected = db.scalars(
        select(WorkItem).where(WorkItem.tags.has_any(pg_array([clean]))).with_for_update()
    ).all()
    for item in affected:
        item.tags = [entry for entry in (item.tags or ()) if entry != clean]
    db.delete(tag)
    db.flush()
    record(db, who, "tag.deleted", body=clean, data={"removed_from": len(affected)})
    return {"deleted": clean, "removed_from": len(affected)}


def _version_views(db: Session, versions: Sequence[Version]) -> list[dict[str, Any]]:
    ids = [version.id for version in versions]
    if not ids:
        return []
    people = names(db)
    counts: dict[str, dict[str, int]] = defaultdict(dict)
    selected: dict[str, int] = defaultdict(int)
    tally = (
        select(WorkItem.version_id, WorkItem.status, func.count(), func.count(WorkItem.selected_by))
        .where(WorkItem.version_id.in_(ids)).group_by(WorkItem.version_id, WorkItem.status)
    )
    for version_id, status, count, chosen in db.execute(tally):
        counts[version_id][status] = count
        selected[version_id] += chosen
    stage = Event.data["to"].astext
    latest = (
        select(func.max(Event.id))
        .where(Event.version_id.in_(ids), Event.kind == "version.stage")
        .group_by(Event.version_id, stage)
    )
    entered = defaultdict(dict)
    entered_by = defaultdict(dict)
    transitions = select(Event.version_id, stage, Event.at, Event.actor).where(Event.id.in_(latest))
    for version_id, status, at, actor in db.execute(transitions):
        entered[version_id][status] = at
        entered_by[version_id][status] = actor
    day = today()
    views = []
    for version in versions:
        by_status = counts.get(version.id, {})
        times = {"planning": version.created_at, **entered[version.id], "released": version.released_at}
        anchor = version.previous_status if version.status in PAUSED_VERSIONS else version.status
        current_stage = VERSION_FLOW.index(anchor) if anchor in VERSION_FLOW else 0
        status_at = entered[version.id].get(version.status)
        status_actor = entered_by[version.id].get(version.status)
        if status_at is None:
            if version.status == "released":
                status_at = version.released_at
            elif version.status == "planning":
                status_at = version.created_at
                status_actor = version.created_by
        views.append({
            "id": version.id, "label": version.label, "kind": version.kind, "kind_label": KIND_LABELS[version.kind],
            "batch": version.batch, "starts_on": iso(version.starts_on),
            "start_due": version.status == "planning" and version.starts_on is not None and version.starts_on <= day,
            # In the platform machine's own time zone, so the hour reads as it was planned.
            "freezes_at": iso(version.freezes_at.astimezone()) if version.freezes_at else None,
            "planned_on": iso(version.planned_on),
            "scheduled": version.scheduled,
            "status": version.status, "status_label": VERSION_LABELS[version.status],
            "status_reason": version.status_reason,
            "previous_status": version.previous_status,
            "previous_status_label": VERSION_LABELS[version.previous_status] if version.previous_status else None,
            "status_at": iso(status_at),
            "status_by": _person(people, status_actor),
            "notes": version.notes,
            "released_at": iso(version.released_at),
            "flow": [
                {"status": status, "label": VERSION_LABELS[status],
                 "at": iso(times.get(status)) if i <= current_stage else None}
                for i, status in enumerate(VERSION_FLOW)
            ],
            "created_by": _person(people, version.created_by), "created_at": iso(version.created_at),
            "progress": {
                # Drafts and dropped items are not part of the scope yet, or any more.
                "total": sum(count for status, count in by_status.items() if status not in ("draft", "dropped")),
                "finished": by_status.get("done", 0) + by_status.get("live", 0),
                "selected": selected.get(version.id, 0), "by_status": by_status,
            },
        })
    return views


def list_versions(db: Session, *, open_only: bool = False) -> list[dict[str, Any]]:
    """Active and blocked versions come first by planned date, then shelved/dropped, then released ones."""
    query = select(Version)
    if open_only:
        query = query.where(Version.status.in_(ACTIVE_VERSIONS))
    versions = db.scalars(query).all()
    active = [version for version in versions if version.status in ACTIVE_VERSIONS]
    aside = [version for version in versions if version.status in ("shelved", "dropped")]
    shipped = [version for version in versions if version.status not in UNRELEASED_VERSIONS]
    active.sort(key=lambda version: (version.planned_on is None, version.planned_on, version.created_at))
    aside.sort(key=lambda version: version.created_at, reverse=True)
    shipped.sort(key=lambda version: version.released_at or version.created_at, reverse=True)
    return _version_views(db, [*active, *aside, *shipped])


def version_detail(db: Session, version_id: str) -> dict[str, Any]:
    version = _version(db, version_id)
    db.flush()
    items = db.scalars(
        select(WorkItem).where(WorkItem.version_id == version.id).order_by(*_by_number(WorkItem.id))
    ).all()
    summaries = _summaries(db, items)
    people = names(db)
    chosen = [summary for summary in summaries if summary["selected"]]
    shipped = db.scalar(
        select(Event).where(Event.version_id == version.id, Event.kind == "version.released")
        .order_by(Event.id.desc()).limit(1)
    )
    return {
        "version": _version_views(db, [version])[0],
        "items": summaries,
        "release": {
            "items": [summary["id"] for summary in chosen],
            "revisions": sorted({revision for summary in chosen for revision in summary["revisions"]}, key=_revision_sort_key),
            "without_revisions": [summary["id"] for summary in chosen if not summary["revisions"]],
            "unfinished": unfinished_in(db, version.id) if version.status in UNRELEASED_VERSIONS else [],
        },
        "shipped": {
            "at": iso(shipped.at), "by": _person(names(db), shipped.actor), "notes": shipped.body, **shipped.data,
        } if shipped else None,
        "events": events(db, version=version.id, limit=40),
    }


def overview(db: Session, who: Actor) -> dict[str, Any]:
    """The first screen: my work, who is working on what right now, and what waits for a decision."""
    def fetch(*conditions, order_by=()) -> list[WorkItem]:
        return list(db.scalars(
            select(WorkItem).where(*conditions).order_by(*order_by, *_by_number(WorkItem.id)).limit(200)
        ).all())

    working = list(db.scalars(
        select(WorkItem).join(Claim, Claim.item_id == WorkItem.id)
        .where(Claim.ended_at.is_(None)).order_by(Claim.started_at.desc()).limit(200)
    ).all())
    own = () if who.manages else (WorkItem.assignee == who.id,)  # A manager looks after everyone's, others their own.
    executable = or_(WorkItem.pipeline_id.is_(None), WorkItem.pipeline_step.is_not(None))
    buckets: dict[str, list[WorkItem]] = {
        "mine": fetch(WorkItem.assignee == who.id, WorkItem.status.in_(IN_HAND)),
        "working": working,
        "reviewing": fetch(WorkItem.status == "reviewing", *own),
        # Deliveries that name this person as a reviewer: theirs to look at whatever their role.
        "to_review": fetch(WorkItem.status == "reviewing", WorkItem.reviewers.contains([who.id])),
        "drafts": fetch(WorkItem.status == "draft") if who.manages else [],
        "proposed": fetch(WorkItem.status == "draft", WorkItem.created_by == who.id),
        "unassigned": fetch(WorkItem.status == "todo", WorkItem.assignee.is_(None), executable),
        # A pipeline's start date sits on the whole item, not on its steps, so the whole item is listed here.
        "start_due": fetch(
            WorkItem.status == "todo", WorkItem.starts_on <= today(), *own, order_by=(WorkItem.starts_on,),
        ),
    }
    # Summarize all unique WorkItems once across every bucket instead of repeating the same 8+ queries per bucket.
    unique: dict[str, WorkItem] = {}
    for rows in buckets.values():
        for item in rows:
            unique.setdefault(item.id, item)
    by_id = {summary["id"]: summary for summary in _summaries(db, list(unique.values()))}
    return {
        **{name: [by_id[item.id] for item in rows] for name, rows in buckets.items()},
        "versions": list_versions(db, open_only=True),
        "events": events(db, limit=30),
        "skill_changes": skill_changes.recent(db) if who.manages else [],
    }


def workload(db: Session) -> list[dict[str, Any]]:
    statuses = ("draft", "todo", "doing", "reviewing")
    counts = defaultdict(dict)
    tally = (
        select(WorkItem.assignee, WorkItem.status, func.count())
        .where(
            WorkItem.assignee.is_not(None), WorkItem.status.in_(statuses),
            # A container has no work of its own; its steps are counted for whoever holds them.
            or_(WorkItem.pipeline_id.is_(None), WorkItem.pipeline_step.is_not(None)),
        )
        .group_by(WorkItem.assignee, WorkItem.status)
    )
    for assignee, status, count in db.execute(tally):
        counts[assignee][status] = count
    return [{
        "member": {key: member[key] for key in ("id", "name", "role", "role_label")},
        "counts": {status: counts[member["id"]].get(status, 0) for status in statuses},
    } for member in members(db) if member["active"]]


# ---- versions

def _with_hour(value: Any) -> Any:
    """A bare day would quietly become its midnight, which is rarely when a team means to freeze."""
    if isinstance(value, str) and 1 < len(value.strip()) <= 10:
        raise ValueError("预期封版时间要写到几点，比如 2026-12-11T18:00")
    return value


# When a version is expected to freeze, as REST and MCP take it.
FreezeMoment = Annotated[datetime, BeforeValidator(_with_hour)]


def _freeze_moment(value: datetime | None) -> datetime | None:
    """A time written without a zone is meant on the platform machine's clock, like the days it is compared with."""
    return None if value is None else value.astimezone(timezone.utc)


def _check_version_dates(starts_on: date | None, freezes_at: datetime | None, planned_on: date | None) -> None:
    """A version starts, then freezes, then ships; any of the three may be left open."""
    if starts_on is not None and planned_on is not None and starts_on > planned_on:
        raise Refused("开始日期不能晚于计划日期", 422)
    freeze_day = freezes_at.astimezone().date() if freezes_at is not None else None
    if starts_on is not None and freeze_day is not None and starts_on > freeze_day:
        raise Refused("开始日期不能晚于预期封版时间", 422)
    if freeze_day is not None and planned_on is not None and freeze_day > planned_on:
        raise Refused("预期封版时间不能晚于计划日期", 422)


def create_version(
    db: Session, who: Actor, *, label: str, kind: str, batch: str = "",
    starts_on: date | None = None, freezes_at: datetime | None = None, planned_on: date | None = None,
    notes: str = "", scheduled: bool = True,
) -> dict[str, Any]:
    _manager(who, "新建版本")
    if kind not in VERSION_KINDS:
        raise Refused("版本类型只能是 " + "、".join(f"{kind}（{KIND_LABELS[kind]}）" for kind in VERSION_KINDS), 422)
    freezes_at = _freeze_moment(freezes_at)
    _check_version_dates(starts_on, freezes_at, planned_on)
    number = db.scalar(text("SELECT nextval('release_version_number')"))
    version = Version(
        id=f"V-{number}", label=_line(label, "版本名称"), kind=kind, batch=_prose(batch, "批次", limit=200),
        starts_on=starts_on, freezes_at=freezes_at, planned_on=planned_on, status="planning",
        notes=_prose(notes, "备注"), scheduled=scheduled, created_by=who.id,
    )
    db.add(version)
    db.flush()
    record(db, who, "version.created", version=version.id, body=version.label, data={"kind": kind})
    return version_detail(db, version.id)


def update_version(db: Session, who: Actor, version_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    _manager(who, "修改版本")
    version = _version(db, version_id, lock=True)
    if "freezes_at" in changes:
        changes = {**changes, "freezes_at": _freeze_moment(changes["freezes_at"])}
    _check_version_dates(
        changes.get("starts_on", version.starts_on), changes.get("freezes_at", version.freezes_at),
        changes.get("planned_on", version.planned_on),
    )
    edited = []
    if changes.get("label") is not None and (label := _line(changes["label"], "版本名称")) != version.label:
        version.label = label
        edited.append("label")
    if changes.get("kind") is not None and changes["kind"] != version.kind:
        if changes["kind"] not in VERSION_KINDS:
            raise Refused("版本类型只能是 " + "、".join(f"{kind}（{KIND_LABELS[kind]}）" for kind in VERSION_KINDS), 422)
        version.kind = changes["kind"]
        edited.append("kind")
    if changes.get("batch") is not None and (batch := _prose(changes["batch"], "批次", limit=200)) != version.batch:
        version.batch = batch
        edited.append("batch")
    if changes.get("notes") is not None and (notes := _prose(changes["notes"], "备注")) != version.notes:
        version.notes = notes
        edited.append("notes")
    if changes.get("scheduled") is not None and changes["scheduled"] != version.scheduled:
        version.scheduled = changes["scheduled"]
        edited.append("scheduled")
    if "starts_on" in changes and changes["starts_on"] != version.starts_on:
        version.starts_on = changes["starts_on"]
        edited.append("starts_on")
    if "freezes_at" in changes and changes["freezes_at"] != version.freezes_at:
        version.freezes_at = changes["freezes_at"]
        edited.append("freezes_at")
    if "planned_on" in changes and changes["planned_on"] != version.planned_on:
        version.planned_on = changes["planned_on"]
        edited.append("planned_on")
    if edited:
        record(db, who, "version.edited", version=version.id, data={"fields": edited})
    reason_provided = "reason" in changes and changes["reason"] is not None
    reason = _prose(changes.get("reason"), "状态原因", limit=4000) if reason_provided else ""
    target = changes.get("status")
    if target is not None and target != version.status:
        if target not in VERSION_STATUSES:
            raise Refused(f"版本阶段只能是 {'、'.join(VERSION_STATUSES)}", 422)
        if target == "released":
            raise Refused("发布要走「标记已发布」，平台会同时记下发布清单", 409)
        before_release = version.status in BEFORE_RELEASE and target in BEFORE_RELEASE
        pausing = version.status in UNRELEASED_VERSIONS and target in PAUSED_VERSIONS
        resuming = version.status in PAUSED_VERSIONS and target in BEFORE_RELEASE
        reviewing = (version.status, target) == ("released", "reviewed")
        if not (before_release or pausing or resuming or reviewing):
            raise Refused(
                f"{version.label} 不能从「{VERSION_LABELS[version.status]}」改到「{VERSION_LABELS[target]}」", 409,
            )
        if pausing and not reason:
            raise Refused(f"将版本设为「{VERSION_LABELS[target]}」必须填写原因", 422)
        old_status = version.status
        data: dict[str, Any] = {"from": old_status, "to": target}
        if pausing:
            if old_status in BEFORE_RELEASE:
                version.previous_status = old_status
            version.status_reason = reason
            if version.previous_status:
                data["previous_status"] = version.previous_status
        elif resuming:
            version.status_reason = ""
            version.previous_status = None
            data["resumed"] = True
        else:
            version.status_reason = ""
            version.previous_status = None
        record(db, who, "version.stage", version=version.id, body=reason, data=data)
        version.status = target
    elif reason_provided:
        if version.status not in PAUSED_VERSIONS:
            raise Refused(
                f"{version.label} 当前处于「{VERSION_LABELS[version.status]}」，只有阻塞、搁置或取消状态需要填写状态原因", 409,
            )
        if not reason:
            raise Refused(f"{version.label} 处于「{VERSION_LABELS[version.status]}」，原因不能为空", 422)
        if reason != version.status_reason:
            version.status_reason = reason
            record(db, who, "version.edited", version=version.id, body=reason, data={"fields": ["status_reason"]})
    return version_detail(db, version.id)


def unfinished_in(db: Session, version_id: str) -> list[str]:
    """Work planned into a version that is still in someone's hands, which holds its release back.

    A pipeline item ships as its steps, so its steps in this version count and the item itself does
    not: a step moved to a later version on purpose holds back only that version. Drafts are not in
    scope yet; shelved and dropped items are set aside.
    """
    not_container = or_(WorkItem.pipeline_id.is_(None), WorkItem.pipeline_step.is_not(None))
    return list(db.scalars(
        select(WorkItem.id)
        .where(WorkItem.version_id == version_id, WorkItem.status.in_(IN_HAND), not_container)
        .order_by(*_by_number(WorkItem.id))
    ))


def release_version(db: Session, who: Actor, version_id: str, *, notes: str = "") -> dict[str, Any]:
    """Record that the version shipped: the ticked items go live and the list is kept as it was."""
    _manager(who, "标记发布")
    version = _version(db, version_id, lock=True)
    if version.status in PAUSED_VERSIONS:
        raise Refused(f"{version.label} 当前处于「{VERSION_LABELS[version.status]}」，请先恢复推进后再标记发布", 409)
    if version.status not in BEFORE_RELEASE:
        raise Refused(f"{version.label} 已经发布过了", 409)
    if unfinished := unfinished_in(db, version.id):
        shown = "、".join(unfinished[:10]) + ("等" if len(unfinished) > 10 else "")
        raise Refused(
            f"{version.label} 还有 {len(unfinished)} 项没完成：{shown}。做完，或改排到别的版本、搁置后再标记发布", 409,
        )
    chosen = db.scalars(
        select(WorkItem).where(WorkItem.version_id == version.id, WorkItem.selected_by.is_not(None))
        .order_by(*_by_number(WorkItem.id)).with_for_update()
    ).all()
    if not chosen:
        raise Refused("发布清单是空的。先在已完成的工作项里勾选这次要上线的", 409)
    if unfinished := [item.id for item in chosen if item.status != "done"]:
        raise Refused(f"{'、'.join(unfinished)} 还没完成，不能随版本上线", 409)
    listed = {summary["id"]: summary for summary in _summaries(db, chosen)}
    version.status = "released"
    version.released_at = now()
    for item in chosen:
        item.status = "live"
        record(db, who, "live", item=item.id, version=version.id)
    attachments.schedule_expiry(db, [item.id for item in chosen], archived_at=version.released_at)
    # Follow the final state of this release, including other steps shipped in the same batch.
    for item in chosen:
        _follow_steps(db, who, item)
    record(db, who, "version.released", version=version.id, body=_prose(notes, "发布说明"), data={
        "items": [{"id": item.id, "title": item.title, "revisions": listed[item.id]["revisions"]} for item in chosen],
        "revisions": sorted({revision for summary in listed.values() for revision in summary["revisions"]}, key=_revision_sort_key),
    })
    return version_detail(db, version.id)


# ---- work items

def _depend(db: Session, item: WorkItem, references: Iterable[str] | None) -> list[str]:
    """Replace what `item` waits for, refusing a loop of items waiting for each other."""
    wanted: list[str] = []
    for reference in references or ():
        other = _item(db, reference)
        if other.id == item.id:
            raise Refused(f"{item.id} 不能等自己", 422)
        if other.id not in wanted:
            wanted.append(other.id)
    waits = defaultdict(set)
    for waiting, awaited in db.execute(select(Dependency.item_id, Dependency.depends_on_id)):
        if waiting != item.id:
            waits[waiting].add(awaited)
    for start in wanted:
        seen, pending = set(), [start]
        while pending:
            node = pending.pop()
            if node == item.id:
                raise Refused(f"{start} 已经在等 {item.id}，两边不能互相等", 422)
            if node not in seen:
                seen.add(node)
                pending.extend(waits[node])
    db.execute(delete(Dependency).where(Dependency.item_id == item.id))
    db.add_all(Dependency(item_id=item.id, depends_on_id=other) for other in wanted)
    db.flush()
    return wanted


def _new_item(
    db: Session, who: Actor, *, title: str, status: str, version_id: str | None, parent_id: str | None,
    assignee: str | None, depends_on: Iterable[str] | None, fields: dict[str, Any], starts_on: date | None = None,
) -> WorkItem:
    number = db.scalar(text("SELECT nextval('work_item_number')"))
    tags = _clean_tags(fields.get("tags"))
    _ensure_tags(db, who, tags)
    item = WorkItem(
        id=f"{settings.item_prefix()}-{number}", title=_line(title, "标题"), status=status, version_id=version_id, parent_id=parent_id,
        assignee=assignee, starts_on=starts_on, blocker="", created_by=who.id,
        skills=_entries(fields.get("skills"), "技能"), checks=_entries(fields.get("checks"), "检查项"),
        tags=tags, reviewers=_reviewers(db, fields.get("reviewers"), lenient=bool(fields.get("reviewers_lenient"))),
        **{name: _prose(fields.get(name)) for name in TEXT_FIELDS},
    )
    db.add(item)
    db.flush()
    _depend(db, item, depends_on)
    return item


def create_item(
    db: Session, who: Actor, *, title: str, version_id: str | None = None, parent_id: str | None = None,
    assignee: str | None = None, starts_on: date | None = None, depends_on: Iterable[str] | None = None,
    draft: bool = False, **fields: Any,
) -> dict[str, Any]:
    parent = _item(db, parent_id) if parent_id else None
    version_id = version_id or (parent.version_id if parent else None)
    if version_id:
        version_id = _open_version(db, who, version_id).id
    assignee = resolve_member(db, assignee) if assignee else None
    if not who.manages and assignee not in (None, who.id):
        draft = True
    if fields.get("reviewers") and not who.manages:
        raise Refused("审核员由管理者指定，请先建好工作项再留言说明", 403)
    item = _new_item(
        db, who, title=title, status="draft" if draft else "todo", version_id=version_id,
        parent_id=parent.id if parent else None, assignee=assignee, starts_on=starts_on,
        depends_on=depends_on, fields=fields,
    )
    record(
        db, who, "drafted" if draft else "created", item=item.id, version=item.version_id, body=item.title,
        data={"parent": parent.id} if parent else None,
    )
    return item_detail(db, item.id)


def update_item(db: Session, who: Actor, item_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    if "title" in changes or "version_id" in changes:
        item, steps = _lock_item_steps(db, item_id)
    else:
        item, steps = _item(db, item_id, lock=True), ()
    if not who.manages:
        scheduling_own_work = (
            changes.keys() == {"starts_on"} and item.assignee == who.id and item.status in ("todo", "doing")
        )
        if item.created_by != who.id and not scheduling_own_work:
            raise Refused(f"{item.id} 不是你创建的，请留言让管理者修改", 403)
        if item.status not in ("draft", "todo", "doing"):
            reason = "已交付" if item.status in ("reviewing", "done", "live") else ITEM_LABELS[item.status]
            raise Refused(f"{item.id} {reason}，请留言让管理者修改", 403)
        if item.status != "draft" and item.assignee not in (None, who.id):
            assignee = names(db).get(item.assignee, item.assignee)
            raise Refused(f"{item.id} 已派给 {assignee}，请留言让管理者修改", 403)
    if item.status == "live":
        raise Refused(f"{item.id} 已上线，内容不再改动。有后续就新建工作项", 409)
    old_prefix = item.title + " · "
    edited: dict[str, Any] = {}
    if "starts_on" in changes and changes["starts_on"] != item.starts_on:
        edited["starts_on"] = [iso(item.starts_on), iso(changes["starts_on"])]
        item.starts_on = changes["starts_on"]
    if "title" in changes and (title := _line(changes["title"], "标题")) != item.title:
        item.title = title
        edited["title"] = True
    for name in TEXT_FIELDS:
        if name in changes and (value := _prose(changes[name])) != getattr(item, name):
            setattr(item, name, value)
            edited[name] = True
    for name in LIST_FIELDS:
        if name in changes and (entries := _entries(changes[name])) != list(getattr(item, name)):
            setattr(item, name, entries)
            edited[name] = True
    if "tags" in changes:
        cleaned_tags = _clean_tags(changes["tags"])
        if cleaned_tags != list(item.tags or ()):
            _ensure_tags(db, who, cleaned_tags)
            edited["tags"] = [list(item.tags or ()), cleaned_tags]
            item.tags = cleaned_tags
    if "version_id" in changes:
        target = _version(db, changes["version_id"]).id if changes["version_id"] else None
        if target != item.version_id:  # Saving an item unchanged in a frozen version adds nothing to its scope.
            if target:
                _open_version(db, who, target)
            edited["version_id"] = [item.version_id, target]
            item.version_id = target
            item.selected_by = item.selected_at = None
    if "parent_id" in changes:
        if item.pipeline_step is not None and (changes["parent_id"] or "").strip().upper() != item.parent_id:
            raise Refused(f"{item.id} 是 {item.parent_id} 的管线步骤，不能换上级", 409)
        parent = _item(db, changes["parent_id"]) if changes["parent_id"] else None
        ancestor = parent
        while ancestor is not None:
            if ancestor.id == item.id:
                raise Refused(f"{parent.id} 在 {item.id} 下面，不能反过来当它的上级", 422)
            ancestor = db.get(WorkItem, ancestor.parent_id) if ancestor.parent_id else None
        if (parent.id if parent else None) != item.parent_id:
            edited["parent_id"] = [item.parent_id, parent.id if parent else None]
            item.parent_id = parent.id if parent else None
    if "assignee" in changes:
        target = resolve_member(db, changes["assignee"]) if changes["assignee"] else None
        if not who.manages and item.status != "draft" and target not in (None, who.id):
            raise Refused("改派给其他人由管理者来做，请留言说明", 403)
        if target != item.assignee:
            if item.status == "doing" and (item.pipeline_id is None or item.pipeline_step is not None):
                _end_claim(db, item, "reassigned")
                item.status = "todo"
                _follow_steps(db, who, item)
            edited["assignee"] = [item.assignee, target]
            item.assignee = target
    if "reviewers" in changes:
        wanted_reviewers = _reviewers(db, changes["reviewers"])
        if wanted_reviewers != list(item.reviewers or ()):
            if not who.manages:
                raise Refused("审核员由管理者指定，请留言说明", 403)
            edited["reviewers"] = [list(item.reviewers or ()), wanted_reviewers]
            item.reviewers = wanted_reviewers
    if "depends_on" in changes:
        before = set(db.scalars(select(Dependency.depends_on_id).where(Dependency.item_id == item.id)))
        if set(wanted := _depend(db, item, changes["depends_on"])) != before:
            edited["depends_on"] = wanted
    if edited:
        item.updated_at = now()
        record(db, who, "edited", item=item.id, version=item.version_id, data={"fields": edited})
        for step in steps:
            if "version_id" in edited and step.status != "live" and step.version_id == edited["version_id"][0]:
                step.version_id = item.version_id
                step.selected_by = step.selected_at = None
                record(
                    db, who, "edited", item=step.id, version=step.version_id,
                    data={"fields": {"version_id": edited["version_id"]}, "with": item.id},
                )
            if "title" in edited and step.title.startswith(old_prefix):
                title = _step_title(item.title, step.title[len(old_prefix):])
                if title != step.title:
                    step.title = title
                    record(
                        db, who, "edited", item=step.id, version=step.version_id,
                        data={"fields": {"title": True}, "with": item.id},
                    )
    return item_detail(db, item.id)


def confirm(db: Session, who: Actor, item_id: str) -> dict[str, Any]:
    """A manager accepts a draft, which makes it claimable."""
    _manager(who, "确认草案")
    item, steps = _lock_item_steps(db, item_id, draft_only=True)
    if item.status != "draft":
        raise Refused(f"{_state(item)}，只有草案需要确认", 409)
    for draft in [item, *steps]:
        draft.status = "todo"
        record(db, who, "confirmed", item=draft.id, version=draft.version_id)
        _follow_steps(db, who, draft)
    return item_detail(db, item.id)


def _suited_pack(db: Session, item: WorkItem) -> skills.Skill | None:
    """The one pack that says it suits this item's tags or craft, when nobody listed a skill for the item.

    Two packs that suit are a choice, and stay one. A pipeline's steps carry their own skills.
    An item is given a pack this way once: taken off again, it stays off.
    """
    if item.skills or item.pipeline_id is not None:
        return None
    suited = skills.packs([*(item.tags or ()), item.kind])
    if len(suited) != 1:
        return None
    earlier = db.scalars(select(Event.data).where(Event.item_id == item.id, Event.kind == "claimed"))
    return None if any((data or {}).get("pack") for data in earlier) else suited[0]


def claim(
    db: Session, who: Actor, item_id: str, *, agent: str = "", machine: str = "", session: str = "",
) -> dict[str, Any]:
    item = _item(db, item_id, lock=True)
    if item.pipeline_id is not None and item.pipeline_step is None:
        raise Refused(f"{item.id} 按管线分步进行，不用认领它本身。认领它下面派给你的步骤", 409)
    # The Agent the entrance saw wins; the caller's own word only fills the gap.
    session_facts = tuple(" ".join(value.split())[:200] for value in (who.agent or agent, machine, session))
    held = _open_claim(db, item.id)
    people = names(db)
    if item.status == "doing" and held is not None:
        if held.member_id != who.id:
            raise Refused(
                f"{item.id} 正由 {people.get(held.member_id, held.member_id)} 处理"
                f"（{held.agent or '手工'}，{held.started_at.astimezone():%m-%d %H:%M} 认领）", 409,
            )
        if session_facts != (held.agent, held.machine, held.session):
            # The same person carries on from another session; the trail keeps both.
            _end_claim(db, item, "handed-over")
            db.add(Claim(item_id=item.id, member_id=who.id, agent=session_facts[0], machine=session_facts[1], session=session_facts[2]))
            record(db, who, "resumed", item=item.id, version=item.version_id, data=dict(zip(("agent", "machine", "session"), session_facts)))
            db.flush()
        return item_detail(db, item.id)
    if item.status != "todo":
        raise Refused(f"{_state(item)}，只有待认领的工作项可以认领", 409)
    if item.assignee and item.assignee != who.id:
        raise Refused(f"{item.id} 派给了 {people.get(item.assignee, item.assignee)}。要换人，请管理者改派", 403)
    waiting = db.execute(
        select(WorkItem.id, WorkItem.status).join(Dependency, Dependency.depends_on_id == WorkItem.id)
        .where(Dependency.item_id == item.id, WorkItem.status.not_in(SETTLED)).order_by(*_by_number(WorkItem.id))
    ).all()
    if waiting:
        listing = "、".join(f"{other}（{ITEM_LABELS[status]}）" for other, status in waiting)
        raise Refused(f"{item.id} 要等 {listing} 完成后才能开始", 409)
    item.assignee = who.id
    item.status = "doing"
    item.blocker = ""
    facts = dict(zip(("agent", "machine", "session"), session_facts))
    # An Agent reads what the item names. Work taken up by hand on the page is not handed a reading list.
    pack = _suited_pack(db, item) if who.via == "mcp" else None
    if pack is not None:
        item.skills = [pack.name]
        facts["pack"] = pack.name
    db.add(Claim(item_id=item.id, member_id=who.id, agent=session_facts[0], machine=session_facts[1], session=session_facts[2]))
    record(db, who, "claimed", item=item.id, version=item.version_id, data=facts)
    _follow_steps(db, who, item)
    db.flush()
    view = item_detail(db, item.id)
    if pack is not None:
        view["auto_pack"] = pack.name
    return view


def _add_revisions(db: Session, who: Actor, item: WorkItem, values: Iterable[str | int] | None) -> list[str]:
    wanted = _revision_numbers(values)
    known = set(db.scalars(select(Revision.revision).where(Revision.item_id == item.id))) if wanted else set()
    added = [number for number in wanted if number not in known]
    db.add_all(Revision(item_id=item.id, revision=number, added_by=who.id) for number in added)
    return added


def progress(
    db: Session, who: Actor, item_id: str, *,
    note: str = "", blocker: str | None = None, revisions: Iterable[str | int] | None = None,
    diff: str = "",
) -> dict[str, Any]:
    """Report how the claimed work is going, say what blocks it, attach SVN revisions, or record a .diff checkpoint."""
    item = _item(db, item_id, lock=True)
    note = _prose(note, "进度说明", limit=4000)
    clean_diff = diffs.normalize_diff(diff)
    if item.pipeline_id is not None and item.pipeline_step is None:
        raise Refused(f"{item.id} 按管线分步进行，进度和修订号都报到具体步骤上", 409)
    held = _open_claim(db, item.id)
    if item.status == "doing" and held is not None and held.member_id == who.id:
        added = _add_revisions(db, who, item, revisions)
        kind = "progress"
        if blocker is not None and (blocker := _prose(blocker, "阻塞原因", limit=2000)) != item.blocker:
            kind = "blocked" if blocker else "unblocked"
            item.blocker = blocker
        if kind == "progress" and not added and not note and not clean_diff:
            if not revisions:
                raise Refused("写一句进度，或者说明阻塞、补登修订号", 422)
            # SVN may have linked these numbers before the executor reported them: nothing is new, so no event.
            return item_detail(db, item.id)
        payload: dict[str, Any] = {"blocker": item.blocker, "revisions": added}
        if clean_diff:
            payload["diff"] = clean_diff
            payload["diff_stats"] = diffs.parse_diff_stats(clean_diff)
        record(db, who, kind, item=item.id, version=item.version_id, body=note, data=payload)
        _note_mentions(db, who, item, note, where="progress")
    elif revisions and blocker is None and not clean_diff:
        return _register_revisions(db, who, item, revisions, note=note)
    elif held is not None and held.member_id != who.id:
        raise Refused(f"{item.id} 正由 {names(db).get(held.member_id, held.member_id)} 处理，不是你的认领", 403)
    elif item.status == "todo":
        raise Refused(f"{_state(item)}。先认领，才能上报进度", 409)
    elif item.status in ("reviewing", "done"):
        raise Refused(f"{_state(item)}。已经交付，不能上报进度或修改阻塞。仍可单独传 revisions 补登修订号", 409)
    else:
        raise Refused(f"{_state(item)}，不能上报进度", 409)
    item.updated_at = now()
    return item_detail(db, item.id)


def _register_revisions(
    db: Session, who: Actor, item: WorkItem, revisions: Iterable[str | int], *, note: str = "",
) -> dict[str, Any]:
    """Register revisions under the item lock, including when the caller does not hold a claim."""
    if item.assignee != who.id and not who.manages:
        raise Refused("修订号由执行者本人或管理者登记", 403)
    if item.pipeline_id is not None and item.pipeline_step is None:
        # The merge list is built from ticked steps, so a revision on the whole item would never reach it.
        raise Refused(f"{item.id} 按管线分步进行，修订号登记到具体步骤上", 409)
    if item.status not in REVISION_STATES:
        raise Refused(f"{_state(item)}，修订号在开工后、上线前登记", 409)
    if added := _add_revisions(db, who, item, revisions):
        item.updated_at = now()
        record(db, who, "revisions", item=item.id, version=item.version_id, body=note, data={"revisions": added})
    elif note:
        # The numbers were already here (SVN may have linked them first). What was said about them is kept as a comment.
        record(db, who, "comment", item=item.id, version=item.version_id, body=note)
    return item_detail(db, item.id)


def add_revisions(db: Session, who: Actor, item_id: str, revisions: Iterable[str | int]) -> dict[str, Any]:
    """The executor commits to SVN and attaches the revisions, before or after the Agent delivers."""
    return _register_revisions(db, who, _item(db, item_id, lock=True), revisions)


def remove_revision(db: Session, who: Actor, item_id: str, revision: str) -> dict[str, Any]:
    item = _item(db, item_id, lock=True)
    if item.assignee != who.id and not who.manages:
        raise Refused("修订号由执行者本人或管理者登记", 403)
    if item.status == "live":
        raise Refused(f"{item.id} 已上线，发布记录不再改动", 409)
    number = _revision_numbers([revision])[0]
    row = db.get(Revision, (item.id, number))
    if row is None:
        raise Refused(f"{item.id} 没有登记 {vcs.format_revision(number)}", 404)
    db.delete(row)
    db.flush()
    item.updated_at = now()
    record(db, who, "revisions", item=item.id, version=item.version_id, data={"removed": [number]})
    return item_detail(db, item.id)


def release_claim(db: Session, who: Actor, item_id: str, *, reason: str = "") -> dict[str, Any]:
    """Give the work back unfinished, so it can be claimed again."""
    item = _item(db, item_id, lock=True)
    held = _open_claim(db, item.id)
    if item.status != "doing" or held is None:
        raise Refused(f"{_state(item)}，没有进行中的认领", 409)
    if held.member_id != who.id and not who.manages:
        raise Refused("只有认领人或管理者可以释放认领", 403)
    _end_claim(db, item, "released")
    item.status = "todo"
    record(db, who, "unclaimed", item=item.id, version=item.version_id, body=_prose(reason, "原因", limit=2000))
    _follow_steps(db, who, item)
    return item_detail(db, item.id)


def hand_over(db: Session, who: Actor, item_id: str, *, to: str, note: str, diff: str = "") -> dict[str, Any]:
    item = _item(db, item_id, lock=True)
    if item.pipeline_id is not None and item.pipeline_step is None:
        raise Refused(f"{item.id} 按管线分步进行，请转交它下面的具体步骤", 409)
    if item.status not in ("todo", "doing"):
        raise Refused(f"{_state(item)}，只有待认领或进行中的工作项可以转交", 409)
    previous = item.assignee
    if item.status == "doing":
        held = _open_claim(db, item.id)
        if not who.manages and (held is None or held.member_id != who.id):
            raise Refused("进行中的工作项只有当前认领人或管理者可以转交", 403)
        if held:
            previous = held.member_id
    elif not who.manages and previous != who.id:
        raise Refused("待认领的工作项只有被指派的人或管理者可以转交", 403)
    note = _prose(note, "交接说明", limit=4000)
    if not note:
        raise Refused("转交要写交接说明：做到哪了、还剩什么", 422)
    clean_diff = diffs.normalize_diff(diff)
    target = resolve_member(db, to)
    if target == previous:
        raise Refused("不能转给当前执行者本人，请选另一位成员", 409)
    if item.status == "doing":
        _end_claim(db, item, "handed")
    item.status = "todo"
    item.assignee = target
    item.updated_at = now()
    payload: dict[str, Any] = {"from": previous, "to": target}
    if clean_diff:
        payload["diff"] = clean_diff
        payload["diff_stats"] = diffs.parse_diff_stats(clean_diff)
    record(db, who, "handed", item=item.id, version=item.version_id, body=note, data=payload)
    _follow_steps(db, who, item)
    return item_detail(db, item.id)


def _clean_string(value):
    if isinstance(value, str):
        return "".join(c for c in value if unicodedata.category(c) != "Cc")
    return value


CleanString = Annotated[str, BeforeValidator(_clean_string)]


class ToolCount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[CleanString, Field(max_length=80)]
    calls: int = Field(ge=0)
    errors: int = Field(ge=0)


class ProcessIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hosts: list[Annotated[CleanString, Field(max_length=40)]] = Field(max_length=4)
    sessions: int = Field(ge=0, le=50)
    tool_calls: int = Field(ge=0, le=100000)
    errors: int = Field(ge=0, le=100000)
    retries: int = Field(ge=0, le=100000)
    tools: list[ToolCount] = Field(max_length=10)
    files: list[Annotated[CleanString, Field(max_length=200)]] = Field(max_length=30)
    first_at: datetime | None = None
    last_at: datetime | None = None

    @model_validator(mode="after")
    def check_errors(self):
        if self.errors > self.tool_calls:
            raise ValueError("错误次数不能多于工具调用次数")
        return self


def report_process(db: Session, who: Actor, item_id: str, data: ProcessIn | dict) -> dict:
    item = _item(db, item_id, lock=True)
    if item.status != "reviewing":
        raise Refused("只有待审核的工作项可以补充过程报告", 409)
    delivery = db.scalar(select(Event).where(
        Event.item_id == item.id, Event.kind == "submitted",
    ).order_by(Event.id.desc()).limit(1))
    if delivery is None:
        raise Refused("没有可补充过程报告的交付记录", 409)
    if delivery.actor != who.id:
        raise Refused("过程报告只能由本次交付的执行者补充", 403)
    try:
        report = ProcessIn.model_validate(data)
    except ValidationError:
        raise Refused("请核对过程报告的字段、计数和长度限制", 422) from None
    record(db, replace(who, via="client"), "process.reported", item=item.id, version=item.version_id,
           data=report.model_dump(mode="json"))
    return {"ok": True}


def submit(
    db: Session, who: Actor, item_id: str, *,
    summary: str, changes: str = "", revisions: Iterable[str | int] | None = None, diff: str = "",
) -> dict[str, Any]:
    """Deliver the claimed work. It then waits for a person to review it."""
    item = _item(db, item_id, lock=True)
    held = _open_claim(db, item.id)
    if item.status != "doing" or held is None:
        raise Refused(f"{_state(item)}。先认领，才能交付", 409)
    if held.member_id != who.id:
        raise Refused(f"{item.id} 正由 {names(db).get(held.member_id, held.member_id)} 处理，不是你的认领", 403)
    summary = _prose(summary, "交付结论", limit=8000)
    if not summary:
        raise Refused("交付结论不能为空：写清做了什么、怎么验证的", 422)
    clean_diff = diffs.normalize_diff(diff)
    added = _add_revisions(db, who, item, revisions)
    _end_claim(db, item, "submitted")
    item.status = "reviewing"
    item.blocker = ""
    payload: dict[str, Any] = {
        "changes": _prose(changes, "改动说明", limit=20000), "revisions": added,
    }
    if clean_diff:
        payload["diff"] = clean_diff
        payload["diff_stats"] = diffs.parse_diff_stats(clean_diff)
    record(db, who, "submitted", item=item.id, version=item.version_id, body=summary, data=payload)
    _follow_steps(db, who, item)
    return item_detail(db, item.id)


def attach_diff(
    db: Session, who: Actor, item_id: str, *, diff: str, note: str = "", filename: str = "",
) -> dict[str, Any]:
    """Upload a unified .diff patch onto a work item (via web, CLI curl, or remote Agent)."""
    item = _item(db, item_id, lock=True)
    if item.pipeline_id is not None and item.pipeline_step is None:
        raise Refused(f"{item.id} 按管线分步进行，请把 .diff 补丁上传到具体步骤上", 409)
    if item.status in ("live", "dropped"):
        raise Refused(f"{_state(item)}，不再接受新的补丁上传", 409)
    held = _open_claim(db, item.id)
    is_holder = held is not None and held.member_id == who.id
    if not who.manages and item.assignee != who.id and not is_holder:
        raise Refused("补丁由执行者本人、当前认领人或管理者上传", 403)
    clean_diff = diffs.normalize_diff(diff)
    if not clean_diff:
        raise Refused("diff 补丁内容不能为空", 422)
    clean_note = _prose(note, "补丁说明", limit=2000)
    clean_name = diffs.clean_filename(filename)
    stats = diffs.parse_diff_stats(clean_diff)
    payload: dict[str, Any] = {"diff": clean_diff, "diff_stats": stats}
    if clean_name:
        payload["filename"] = clean_name
    item.updated_at = now()
    record(db, who, "diff.uploaded", item=item.id, version=item.version_id, body=clean_note, data=payload)
    return item_detail(db, item.id)


def _own_delivery(db: Session, who: Actor, item: WorkItem) -> dict[str, Any]:
    """Managers may manually review their own delivery; mark the review event as self-review."""
    delivered_by = db.scalar(
        select(Event.actor).where(Event.item_id == item.id, Event.kind == "submitted").order_by(Event.id.desc()).limit(1)
    )
    if delivered_by != who.id:
        return {}
    return {"self": True}


def approve(db: Session, who: Actor, item_id: str, *, note: str = "") -> dict[str, Any]:
    item = _item(db, item_id, lock=True)
    standing = _may_review(db, who, item)
    if item.status != "reviewing":
        raise Refused(f"{_state(item)}，只有待审核的可以通过", 409)
    own = {**_own_delivery(db, who, item), **standing}
    item.status = "done"
    attachments.schedule_expiry(db, [item.id])
    record(db, who, "approved", item=item.id, version=item.version_id, body=_prose(note, "审核意见", limit=4000), data=own)
    _follow_steps(db, who, item)
    return item_detail(db, item.id)


def reject(db: Session, who: Actor, item_id: str, *, reason: str) -> dict[str, Any]:
    """Send delivered work back to its executor with the reason."""
    item = _item(db, item_id, lock=True)
    standing = _may_review(db, who, item)
    if item.status != "reviewing":
        raise Refused(f"{_state(item)}，只有待审核的可以退回", 409)
    own = {**_own_delivery(db, who, item), **standing}
    if not (reason := _prose(reason, "退回原因", limit=4000)):
        raise Refused("退回要写原因，执行者和 Agent 靠它返工", 422)
    item.status = "todo"
    record(db, who, "rejected", item=item.id, version=item.version_id, body=reason, data=own)
    _follow_steps(db, who, item)
    return item_detail(db, item.id)


def select_for_release(db: Session, who: Actor, item_id: str, chosen: bool) -> dict[str, Any]:
    """Tick a finished item into its version's release list, or take it out."""
    _manager(who, "勾选发布内容")
    item = _item(db, item_id, lock=True)
    if chosen and item.pipeline_id is not None and item.pipeline_step is None:
        raise Refused(f"{item.id} 按管线分步交付，勾选它下面已完成的步骤", 409)
    if item.status == "live":
        raise Refused(f"{item.id} 已随版本上线，发布记录不再改动", 409)
    if chosen:
        if item.status != "done":
            raise Refused(f"{_state(item)}，只有已完成的可以勾进发布清单", 409)
        if not item.version_id:
            raise Refused(f"{item.id} 还没排进版本", 409)
        version = _version(db, item.version_id)
        if version.status in PAUSED_VERSIONS:
            raise Refused(f"{version.label} 当前处于「{VERSION_LABELS[version.status]}」，请先恢复推进后再勾选发布清单", 409)
        if version.status not in BEFORE_RELEASE:
            raise Refused(f"{version.label} 已经发布。没赶上的工作项改排到下一个版本再勾选", 409)
        item.selected_by, item.selected_at = who.id, now()
    elif item.selected_by is None:
        return item_detail(db, item.id)
    else:
        item.selected_by = item.selected_at = None
    record(db, who, "selected" if chosen else "unselected", item=item.id, version=item.version_id)
    return item_detail(db, item.id)


def _set_aside(db: Session, who: Actor, item_id: str, status: str, reason: str) -> dict[str, Any]:
    _manager(who, "搁置或放弃工作项")
    item, steps = _lock_item_steps(db, item_id)
    if item.status in ("live", status):
        raise Refused(f"{_state(item)}，不用再处理", 409)
    if not (reason := _prose(reason, "原因", limit=4000)):
        raise Refused("搁置或放弃要写原因", 422)
    pending = [step for step in steps if step.status in ("draft", *IN_HAND)]
    for target in [item, *pending]:
        _end_claim(db, target, status)
        target.status = status
        target.selected_by = target.selected_at = None
        record(
            db, who, status, item=target.id, version=target.version_id, body=reason,
            data={"with": item.id} if target is not item else None,
        )
    if status == "dropped":
        attachments.schedule_expiry(db, [target.id for target in [item, *pending]])
    _follow_steps(db, who, item)
    return item_detail(db, item.id)


def shelve(db: Session, who: Actor, item_id: str, *, reason: str) -> dict[str, Any]:
    return _set_aside(db, who, item_id, "shelved", reason)


def drop(db: Session, who: Actor, item_id: str, *, reason: str) -> dict[str, Any]:
    return _set_aside(db, who, item_id, "dropped", reason)


def reopen(db: Session, who: Actor, item_id: str, *, reason: str = "") -> dict[str, Any]:
    """Bring a shelved, dropped or finished item back to be claimed."""
    _manager(who, "重新打开工作项")
    item, steps = _lock_item_steps(db, item_id)
    if item.status not in ("shelved", "dropped", "done"):
        raise Refused(f"{_state(item)}，只有已搁置、已放弃或已完成的可以重新打开", 409)
    previous = item.status
    if previous == "done" and item.pipeline_id is not None and item.pipeline_step is None:
        raise Refused(f"{item.id} 的状态跟着它的步骤走。重新打开它下面要返工的步骤", 409)
    if item.pipeline_step is not None and item.parent_id is not None:
        container = _item(db, item.parent_id, lock=True)
        if (
            container.pipeline_id is not None and container.pipeline_step is None
            and container.status in ("shelved", "dropped")
        ):
            raise Refused(f"{container.id} {ITEM_LABELS[container.status]}，先重新打开它", 409)
    reason = _prose(reason, "原因", limit=4000)
    if previous == "done" and not reason:
        raise Refused("已通过的工作项重新打开要写原因，执行者和 Agent 靠它返工", 422)
    item.status = "todo"
    item.selected_by = item.selected_at = None
    record(db, who, "reopened", item=item.id, version=item.version_id, body=reason, data={"from": previous})
    paused = {step.id: step for step in steps if step.status == previous}
    reopened_ids = [item.id]
    if paused:
        latest = (
            select(func.max(Event.id)).where(Event.item_id.in_(paused), Event.kind == previous)
            .group_by(Event.item_id)
        )
        together = select(Event.item_id).where(Event.id.in_(latest), Event.data["with"].astext == item.id)
        for step_id in db.scalars(together):
            step = paused[step_id]
            step.status = "todo"
            reopened_ids.append(step.id)
            record(db, who, "reopened", item=step.id, version=step.version_id, data={"from": previous, "with": item.id})
    attachments.clear_expiry(db, reopened_ids)
    _follow_steps(db, who, item, reopened=True)
    return item_detail(db, item.id)


def comment(db: Session, who: Actor, item_id: str, *, body: str) -> dict[str, Any]:
    item = _item(db, item_id)
    if not (body := _prose(body, "留言", limit=4000)):
        raise Refused("留言不能为空", 422)
    record(db, who, "comment", item=item.id, version=item.version_id, body=body)
    _note_mentions(db, who, item, body, where="comment")
    return item_detail(db, item.id)


MENTION_QUIET = timedelta(hours=24)  # A long task reports often: one line a day per pair is enough.
MENTION_EXCERPT = 300


def _note_mentions(db: Session, who: Actor, item: WorkItem, text: str, *, where: str) -> None:
    """Leave a line on each other work item the text names, so its people see it without being told."""
    from hub import commits  # commits imports this module.

    for other_id in commits.mentions(text):
        other = db.get(WorkItem, other_id)
        # Parent and child already show each other.
        if other is None or other.id == item.id or other.id == item.parent_id or other.parent_id == item.id:
            continue
        recent = db.scalar(select(Event.id).where(
            Event.kind == "mentioned", Event.item_id == other.id, Event.data["from"].astext == item.id,
            Event.at > now() - MENTION_QUIET,
        ).limit(1))
        if recent is None:
            at = text.find(other_id)
            excerpt = text[max(0, at - 80):][:MENTION_EXCERPT].strip() if at >= 0 else text[:MENTION_EXCERPT]
            record(db, who, "mentioned", item=other.id, version=other.version_id, body=excerpt,
                   data={"from": item.id, "where": where})


def propose_breakdown(
    db: Session, who: Actor, parent_id: str, *, items: Sequence[dict[str, Any]], note: str = "",
) -> dict[str, Any]:
    """File subitem drafts under a work item. Nothing is claimable until a manager confirms it."""
    parent = _item(db, parent_id, lock=True)
    if not who.manages and parent.assignee != who.id:
        raise Refused(f"{parent.id} 不是派给你的。拆解由它的执行者或管理者提出", 403)
    if parent.status in ("live", "dropped"):
        raise Refused(f"{_state(parent)}，不再拆解", 409)
    if not 1 <= len(items) <= 30:
        raise Refused("一次拆解提交 1 到 30 个子项", 422)
    if parent.version_id:
        _open_version(db, who, parent.version_id)
    roster = active_members(db)
    drafts = []
    for position, proposal in enumerate(items, 1):
        suggested = (proposal.get("assignee") or "").strip()
        assignee = resolve_member(db, suggested, label=f"第 {position} 项的建议执行者", roster=roster) if suggested else None
        drafts.append(_new_item(
            db, who, title=proposal.get("title", ""), status="draft", version_id=parent.version_id,
            parent_id=parent.id, assignee=assignee,
            starts_on=proposal.get("starts_on"), depends_on=proposal.get("depends_on"), fields=proposal,
        ))
    for position, (draft, proposal) in enumerate(zip(drafts, items), 1):
        after = list(proposal.get("after") or ())
        if any(not 1 <= index <= len(items) or index == position for index in after):
            raise Refused(f"第 {position} 项的 after 要填本次其他子项的序号（1 到 {len(items)}）", 422)
        if after:
            existing = db.scalars(select(Dependency.depends_on_id).where(Dependency.item_id == draft.id)).all()
            _depend(db, draft, [*existing, *(drafts[index - 1].id for index in after)])
    record(db, who, "breakdown", item=parent.id, version=parent.version_id, body=_prose(note, "说明", limit=4000), data={
        "drafts": [draft.id for draft in drafts],
    })
    for draft in drafts:
        record(db, who, "drafted", item=draft.id, version=draft.version_id, body=draft.title, data={"parent": parent.id})
    db.flush()
    return {"parent": parent.id, "drafts": _summaries(db, drafts)}


# ---- skills

def load_skill(
    db: Session, who: Actor | None, name: str, *, file: str = skills.ENTRY,
    item_id: str | None = None, version: str | None = None,
) -> dict[str, Any]:
    """Hand out a file. Only an Agent reading the current text counts as using the skill.

    `current` says whether the text returned is what is on disk now, however it was asked for.
    """
    if version is not None and item_id is not None:
        raise Refused("查看历史版本时不能同时填写工作项 task", 422)
    item = _item(db, item_id) if item_id else None
    picture = skills.image_type(file)
    if picture:
        # A picture has no kept versions; its bytes travel separately (the raw route, or an image block over MCP).
        if version is not None:
            raise Refused("图片只保留当前这一版，没有历史版本", 422)
        skill, payload, _, file_version = skills.read_image(name, file)
        content, current_digest = "", file_version
    else:
        skill, content, file_version, current_digest = skills.read_version(db, name, file, version)
    # A viewer leaves no trace: its reads are not anyone's use of the skill, and it cannot write anyway.
    if who is not None and version is None and who.role != "viewer":
        db.add(SkillRead(member_id=who.id, skill=name, file=file, digest=file_version, item_id=item.id if item else None))
        record(db, who, "skill.read", item=item.id if item else None, version=item.version_id if item else None,
               body=name, data={"file": file, "version": file_version})
    metadata = {"skill": name} if who is not None else {
        "name": name, "description": skill.description if skill else "", "tags": list(skill.tags) if skill else [],
    }
    return {
        **metadata, "version": skill.version if skill else None, "files": list(skill.files) if skill else [],
        "file": file, "file_version": file_version, "content": content, "current": file_version == current_digest,
        "versions": [] if picture else skills.file_versions(db, name, file, current_digest),
        **({"image": {"content_type": picture, "size": len(payload)}} if picture else {}),
    }


def skill_items(db: Session) -> dict[str, list[dict[str, str]]]:
    """Explicit assignments, including items whose executor has not read the skill yet."""
    linked = defaultdict(list)
    assigned = select(WorkItem.id, WorkItem.title, WorkItem.skills).where(
        WorkItem.skills != []
    ).order_by(WorkItem.updated_at.desc(), WorkItem.id)
    for item_id, title, names_ in db.execute(assigned):
        for name in names_:
            linked[name].append({"id": item_id, "title": title})
    return linked


def skill_reads(db: Session, *, limit: int = 30) -> list[dict[str, Any]]:
    people = names(db)
    rows = db.execute(
        select(SkillRead.skill, SkillRead.file, SkillRead.digest, SkillRead.member_id, SkillRead.item_id, SkillRead.at)
        .order_by(SkillRead.id.desc()).limit(min(max(limit, 1), 200))
    )
    return [
        {"skill": skill, "file": file, "version": version, "by": _person(people, member), "item_id": item, "at": iso(at)}
        for skill, file, version, member, item, at in rows
    ]
