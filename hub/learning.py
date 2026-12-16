"""What the record teaches: lessons left on work items and how each pipeline step has been going."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from sqlalchemy import any_, func, select
from sqlalchemy.orm import Session, load_only

from hub import pipelines, planning
from hub.skill_changes import propose
from hub.models import LESSON_STATUSES, Claim, Dependency, Event, Lesson, Pipeline, PipelineVersion, SkillRead, WorkItem
from hub.people import Actor, Refused, iso, now, record

FINISHED = ("done", "live")


def _entries(lessons: Sequence[str]) -> list[str]:
    entries = [" ".join(body.split()) for body in lessons if body.strip()]
    if any(len(body) > 500 for body in entries):
        raise Refused("经验每条最长 500 个字", 422)
    if len(entries) > 10:
        raise Refused("一次最多留 10 条经验", 422)
    if not entries:
        raise Refused("写一条经验：下次做这一步的人该知道什么", 422)
    return list(dict.fromkeys(entries))


def add(db: Session, who: Actor, item_id: str, lessons: Sequence[str]) -> dict[str, Any]:
    """Keep distinct lessons under the item lock, including when a delivery is retried."""
    item = planning._item(db, item_id, lock=True)
    entries = _entries(lessons)
    if not who.manages and item.assignee != who.id:
        claim = planning._open_claim(db, item.id)
        if claim is None or claim.member_id != who.id:
            raise Refused("经验由执行者本人或管理者来记", 403)
    if item.status == "draft":
        raise Refused(f"{planning._state(item)}，开工以后再记经验", 409)

    known = db.scalars(select(Lesson.body).where(Lesson.item_id == item.id)).all()
    new = [body for body in entries if body not in known]
    if len(known) + len(new) > 30:
        raise Refused(f"{item.id} 已经记了 30 条经验，不再增加", 409)
    if new:
        parent = db.get(WorkItem, item.parent_id) if item.parent_id else None
        flow = db.get(Pipeline, item.pipeline_id) if item.pipeline_id else None
        step = planning._step_name(item, parent, flow)
        rows = [
            Lesson(item_id=item.id, pipeline_id=item.pipeline_id, step_name=step,
                   author=who.id, via=who.via, agent=who.agent, body=body, status="open")
            for body in new
        ]
        db.add_all(rows)
        db.flush()
        for row in rows:
            record(db, who, "lesson.added", item=item.id, version=item.version_id, body=row.body, data={"lesson": row.id})
    return planning.item_detail(db, item.id)


def submit(
    db: Session, who: Actor, item_id: str, *, summary: str, changes: str = "",
    revisions: Sequence[str | int] | None = None, lessons: Sequence[str] | None = None,
    skill_changes: Sequence[dict] | None = None, diff: str = "",
) -> dict[str, Any]:
    """Record the delivery, lessons and proposals in the same transaction."""
    detail = planning.submit(db, who, item_id, summary=summary, changes=changes, revisions=revisions, diff=diff)
    if skill_changes:
        propose(db, who, detail["id"], skill_changes)
    if lessons and any(body.strip() for body in lessons):
        return add(db, who, item_id, lessons)
    return planning.item_detail(db, detail["id"]) if skill_changes else detail


def progress(
    db: Session, who: Actor, item_id: str, *, note: str = "", blocker: str | None = None,
    revisions: Sequence[str | int] | None = None, lessons: Sequence[str] | None = None,
    diff: str = "",
) -> dict[str, Any]:
    """A lesson can stand on its own without creating a progress event."""
    if lessons and not note.strip() and not diff.strip() and blocker is None and not revisions:
        return add(db, who, item_id, lessons)
    detail = planning.progress(db, who, item_id, note=note, blocker=blocker, revisions=revisions, diff=diff)
    if lessons and any(body.strip() for body in lessons):
        return add(db, who, item_id, lessons)
    return detail


def decide(db: Session, who: Actor, lesson_id: int, status: str) -> dict[str, Any]:
    """Record a manager's latest decision once, even on a repeated request."""
    planning._manager(who, "采纳经验")
    # A number the id column cannot hold is an unknown lesson, not a database error.
    known = 0 < lesson_id < 2 ** 63
    lesson = db.get(Lesson, lesson_id, with_for_update=True, populate_existing=True) if known else None
    if lesson is None:
        raise Refused("没有这条经验", 404)
    if status not in LESSON_STATUSES:
        raise Refused("状态只能是 open、adopted、dismissed", 422)
    if status != lesson.status:
        lesson.status = status
        lesson.decided_by = who.id
        lesson.decided_at = now()
        item = planning._item(db, lesson.item_id)
        kind = "lesson.reopened" if status == "open" else f"lesson.{status}"
        record(db, who, kind, item=item.id, version=item.version_id, body=lesson.body, data={"lesson": lesson.id})
    return planning._lesson_views(db, [lesson])[0]


@dataclass
class _ItemHistory:
    """The evidence for one generated item, gathered before grouping steps by name."""

    item: WorkItem
    prerequisites: list[datetime | None] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    claims: list[Claim] = field(default_factory=list)
    reads: set[str] = field(default_factory=set)


def _histories(db: Session, parents: dict[str, WorkItem], revision: int | None) -> list[_ItemHistory]:
    if not parents:
        return []
    children = select(WorkItem).options(load_only(
        WorkItem.parent_id, WorkItem.pipeline_step, WorkItem.title, WorkItem.status, WorkItem.created_at, WorkItem.skills,
    )).where(
        WorkItem.parent_id == any_(list(parents)), WorkItem.pipeline_step.is_not(None), WorkItem.status != "dropped",
    ).order_by(*planning._by_number(WorkItem.id))
    if revision is not None:
        children = children.where(WorkItem.pipeline_revision == revision)
    histories = {item.id: _ItemHistory(item) for item in db.scalars(children)}
    if not histories:
        return []
    ids = list(histories)
    # A prerequisite can belong to another container or fall outside the reporting period.
    settled_at = (
        select(Event.at).where(Event.item_id == Dependency.depends_on_id, Event.kind.in_(("approved", "dropped")))
        .order_by(Event.id.desc()).limit(1).scalar_subquery()
    )
    for item_id, at in db.execute(select(Dependency.item_id, settled_at).where(Dependency.item_id == any_(ids))):
        histories[item_id].prerequisites.append(at)

    kinds = ("created", "confirmed", "claimed", "submitted", "approved", "rejected", "reopened", "blocked")
    events = select(Event).where(Event.item_id == any_(ids), Event.kind.in_(kinds)).order_by(Event.id)
    for event in db.scalars(events.options(load_only(Event.item_id, Event.at, Event.kind, Event.data))):
        histories[event.item_id].events.append(event)
    claims = select(Claim).where(Claim.item_id == any_(ids))
    for claim in db.scalars(claims.options(load_only(Claim.item_id, Claim.agent, Claim.started_at, Claim.ended_at))):
        histories[claim.item_id].claims.append(claim)
    reads = select(SkillRead.item_id, SkillRead.skill).where(SkillRead.item_id == any_(ids)).distinct()
    for item_id, skill in db.execute(reads):
        histories[item_id].reads.add(skill)
    return list(histories.values())


def _median_seconds(seconds: Iterable[float | None]) -> int | None:
    measured = [value for value in seconds if value is not None]
    return round(median(measured)) if measured else None


def _wait_seconds(history: _ItemHistory) -> float | None:
    claimed = next((event.at for event in history.events if event.kind == "claimed"), None)
    if claimed is None or None in history.prerequisites:
        return None
    opened = next((event.at for event in reversed(history.events) if event.kind == "confirmed"), None)
    if opened is None:
        opened = next((event.at for event in history.events if event.kind == "created"), history.item.created_at)
    ready = max([opened, *history.prerequisites])
    return max(0, (claimed - ready).total_seconds())


def _work_seconds(history: _ItemHistory) -> float | None:
    periods = [(claim.ended_at - claim.started_at).total_seconds() for claim in history.claims if claim.ended_at]
    return sum(periods) if periods else None


def _review_seconds(history: _ItemHistory) -> float | None:
    # Looking backwards pairs every delivery with the first subsequent verdict.
    verdict = None
    periods = []
    for event in reversed(history.events):
        if event.kind in ("approved", "rejected"):
            verdict = event.at
        elif event.kind == "submitted" and verdict is not None:
            periods.append((verdict - event.at).total_seconds())
    return sum(periods) if periods else None


def _lead_seconds(parents: Iterable[WorkItem], histories: list[_ItemHistory]) -> int | None:
    approvals = defaultdict(list)
    for row in histories:
        approvals[row.item.parent_id].extend(event.at for event in row.events if event.kind == "approved")
    return _median_seconds(
        (max(approvals[parent.id]) - parent.created_at).total_seconds()
        for parent in parents if parent.status in FINISHED and approvals[parent.id]
    )


@dataclass
class _StepLessons:
    """The lessons of one step: the ones to show, and how many there are of each kind that counts."""

    shown: list[dict] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=lambda: {"adopted": 0, "open": 0})


def _health_lessons(
    db: Session, pipeline_id: str, *, dismissed: bool, brief: bool, revision: int | None,
) -> dict[str, _StepLessons]:
    """Lessons by step name: adopted oldest first, then undecided newest first, then dismissed if asked for.

    A brief report lists what the next person doing the step is handed, so an Agent's answer stays small
    however many undecided lessons pile up. The counts always cover all of them.
    """
    query = select(Lesson).where(Lesson.pipeline_id == pipeline_id)
    if revision is not None:
        query = query.join(WorkItem, Lesson.item_id == WorkItem.id).where(WorkItem.pipeline_revision == revision)
    if not dismissed:
        query = query.where(Lesson.status != "dismissed")
    by_status: dict[str, dict[str, list[Lesson]]] = defaultdict(lambda: defaultdict(list))
    for lesson in db.scalars(query.order_by(Lesson.at, Lesson.id)):
        by_status[lesson.step_name][lesson.status].append(lesson)
    by_step: dict[str, _StepLessons] = defaultdict(_StepLessons)
    chosen = []
    for step, found in by_status.items():
        adopted, undecided = found["adopted"], found["open"][::-1]
        by_step[step].counts = {"adopted": len(adopted), "open": len(undecided)}
        if brief:
            adopted, undecided = adopted[:planning.ADOPTED_HANDED_ON], undecided[:planning.OPEN_HANDED_ON]
        chosen += [*adopted, *undecided, *found["dismissed"][::-1]]
    for view in planning._lesson_views(db, chosen):
        by_step[view["step"]].shown.append(view)
    return by_step


def _step_report(
    name: str, number: int | None, records: list[_ItemHistory], listed: list[str], lessons: _StepLessons,
) -> dict[str, Any]:
    finished = [row for row in records if row.item.status in FINISHED]
    events = [event for row in records for event in row.events]
    blockers = sorted(
        (event for event in events if event.kind == "blocked"), key=lambda event: (event.at, event.id), reverse=True,
    )
    returned = sum(
        event.kind == "rejected" or (event.kind == "reopened" and event.data.get("from") == "done")
        for event in events
    )
    claims = [claim for row in records for claim in row.claims]
    agents = Counter(claim.agent.partition("/")[0] for claim in claims if claim.agent)
    reads = Counter(skill for row in records for skill in row.reads)
    listed_set = set(listed)
    extra = sorted(reads.keys() - listed_set, key=lambda skill: (-reads[skill], skill))
    return {
        "name": name, "number": number,
        "finished": len(finished), "in_flight": sum(row.item.status in planning.IN_HAND for row in records),
        # In flight also counts steps still waiting for earlier ones; these are the ones somebody has started.
        "active": sum(row.item.status in ("doing", "reviewing") for row in records),
        "wait_seconds": _median_seconds(_wait_seconds(row) for row in finished),
        "work_seconds": _median_seconds(_work_seconds(row) for row in finished),
        "review_seconds": _median_seconds(_review_seconds(row) for row in finished),
        "returned": returned, "blocked": len(blockers),
        "blockers": [
            {"item": event.item_id, "text": event.data.get("blocker", ""), "at": iso(event.at)}
            for event in blockers[:3]
        ],
        "claims": {"agent": agents.total(), "manual": len(claims) - agents.total()},
        "agents": [
            {"name": agent, "claims": count}
            for agent, count in sorted(agents.items(), key=lambda entry: (-entry[1], entry[0]))
        ],
        "skills": [{"name": skill, "listed": skill in listed_set, "reads": reads[skill]} for skill in [*listed, *extra]],
        "lessons": lessons.shown, "lesson_counts": lessons.counts,
    }


def health(
    db: Session, pipeline: str, *, days: int = 90, dismissed: bool = False, brief: bool = False,
    revision: int | None = None,
) -> dict[str, Any]:
    """Summarize the steps of a pipeline for containers created during the requested period."""
    flow = pipelines._pipeline(db, pipeline)
    if not 0 <= days <= 3650:
        raise Refused("days 填 0 到 3650，0 表示不限", 422)
    period = [WorkItem.pipeline_id == flow.id, WorkItem.pipeline_step.is_(None)]
    if days:
        period.append(WorkItem.created_at >= now() - timedelta(days=days))
    grouped = (
        select(WorkItem.pipeline_revision, func.count(), func.count().filter(WorkItem.status.in_(FINISHED)))
        .where(*period).group_by(WorkItem.pipeline_revision).order_by(WorkItem.pipeline_revision.desc().nulls_last())
    )
    revisions = [
        {"revision": number, "items": count, "finished": finished} for number, count, finished in db.execute(grouped)
    ]
    containers = select(WorkItem).options(load_only(WorkItem.title, WorkItem.status, WorkItem.created_at)).where(*period)
    listed_steps = flow.steps
    if revision is not None:
        containers = containers.where(WorkItem.pipeline_revision == revision)
        kept = db.get(PipelineVersion, (flow.id, revision))
        listed_steps = kept.steps if kept is not None else []
    parents = {item.id: item for item in db.scalars(containers)}
    histories = _histories(db, parents, revision)
    by_step = defaultdict(list)
    for row in histories:
        number = row.item.pipeline_step
        if revision is not None and 1 <= number <= len(listed_steps):
            name = listed_steps[number - 1]["name"]
        else:
            name = planning._step_name(row.item, parents[row.item.parent_id], flow if revision is None else None)
        by_step[name].append(row)
    lessons = _health_lessons(db, flow.id, dismissed=dismissed, brief=brief, revision=revision)
    steps = []
    for number, step in enumerate(listed_steps, 1):
        name = step["name"]
        steps.append(_step_report(name, number, by_step[name], step.get("skills", []), lessons[name]))
    retired = by_step.keys() - {step["name"] for step in listed_steps}
    for name in sorted(retired, key=lambda key: (min(row.item.pipeline_step for row in by_step[key]), key)):
        rows = by_step[name]
        listed = list(dict.fromkeys(skill for row in rows for skill in row.item.skills))
        steps.append(_step_report(name, None, rows, listed, lessons[name]))
    return {
        "pipeline": {"id": flow.id, "name": flow.name, "revision": flow.revision, "active": flow.active},
        "days": days, "revision": revision, "revisions": revisions, "items": {
            "finished": sum(item.status in FINISHED for item in parents.values()),
            "in_flight": sum(item.status in planning.IN_HAND for item in parents.values()),
        },
        "lead_seconds": _lead_seconds(parents.values(), histories),
        "lessons": lessons[""].shown, "lesson_counts": lessons[""].counts, "steps": steps,
    }
