"""Reusable production flows whose steps become the subitems of a work item."""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from hub import planning
from hub.models import Lesson, Pipeline, PipelineVersion, WorkItem
from hub.people import Actor, Refused, active_members, iso, names, now, record, resolve_member

FINISHED = ("live", "dropped")
DIGITS = re.compile(r"[0-9]+")


class Step(BaseModel):
    """One step of a pipeline, as a person or an Agent files it."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="步骤名，如 方案、开发、联调、测试")
    kind: str = Field("", description="工种，如 产品、前端、后端、设计、测试")
    goal: str = Field("", description="这一步要做成什么")
    deliverables: str = Field("", description="产出")
    acceptance: str = Field("", description="验收标准和要留的证据")
    skills: list[str] = Field(default_factory=list, description="适用的技能名")
    checks: list[str] = Field(default_factory=list, description="交付前要过的检查项")
    reviewers: list[str] = Field(
        default_factory=list,
        description="这一步交付后由谁审核：成员编号或姓名，可以多位，任意一位通过即可。不填时任何管理者都可以审核",
    )
    after: list[int] | None = Field(
        None,
        description="要等的前面步骤的序号，从 1 起。不填表示等上一步，填 [] 表示不用等",
    )


def _pipeline(db: Session, reference: str | None, *, lock: bool = False) -> Pipeline:
    """Find a pipeline by id or exact name, preferring an active pipeline."""
    key = (reference or "").strip()
    if key:
        for candidate in dict.fromkeys((key, key.upper())):
            found = db.get(Pipeline, candidate, with_for_update=True if lock else None, populate_existing=lock)
            if found is not None:
                return found
        numbered = planning._by_number(Pipeline.id)
        by_name = select(Pipeline).where(Pipeline.name == key).order_by(Pipeline.active.desc(), *numbered).limit(1)
        # An archive restored while this lookup waits still matches its name after the lock is acquired.
        found = db.scalar(by_name.with_for_update().execution_options(populate_existing=True) if lock else by_name)
        if found is not None:
            if not found.active:
                archived = db.scalars(
                    select(Pipeline.id).where(Pipeline.name == key, ~Pipeline.active).order_by(*numbered)
                ).all()
                if len(archived) > 1:
                    raise Refused(f"有多条已归档的管线叫「{key}」，请填管线编号：{'、'.join(archived)}", 409)
            return found
    active = db.execute(
        select(Pipeline.id, Pipeline.name)
        .where(Pipeline.active)
        .order_by(Pipeline.is_default.desc(), *planning._by_number(Pipeline.id))
    ).all()
    label = key or "（未填）"
    if active:
        listing = "、".join(f"{pid}（{pname}）" for pid, pname in active)
        raise Refused(f"没有管线 {label}。现有管线：{listing}", 404)
    raise Refused(f"没有管线 {label}，目前还没有可用的管线", 404)


def _check_name(db: Session, name: str, *, exclude: str | None = None) -> None:
    query = select(Pipeline).where(Pipeline.active, Pipeline.name == name)
    if exclude is not None:
        query = query.where(Pipeline.id != exclude)
    clash = db.scalar(query)
    if clash is not None:
        raise Refused(f"已有同名管线 {clash.id}（{clash.name}），请换一个名称或先归档旧管线", 409)


def _steps(db: Session, raw_steps: Sequence[dict[str, Any] | Step]) -> list[dict[str, Any]]:
    if not 1 <= len(raw_steps) <= 30:
        raise Refused("管线需要 1 到 30 个步骤", 422)
    cleaned: list[dict[str, Any]] = []
    for number, entry in enumerate(raw_steps, 1):
        raw = entry.model_dump() if isinstance(entry, Step) else entry
        after_raw = raw.get("after")
        if after_raw is None:
            after = [] if number == 1 else [number - 1]
        else:
            if not isinstance(after_raw, Sequence) or isinstance(after_raw, (str, bytes)):
                raise Refused(f"第 {number} 步的 after 必须是前面步骤的序号列表", 422)
            for target in after_raw:
                if isinstance(target, bool) or not isinstance(target, int) or not 1 <= target < number:
                    if number == 1:
                        raise Refused("第 1 步前面没有步骤，after 只能留空或填 []", 422)
                    span = "1" if number == 2 else f"1 到 {number - 1}"
                    raise Refused(f"第 {number} 步的 after 只能填它前面步骤的序号（{span}）", 422)
            after = sorted(set(after_raw))
        cleaned.append({
            "name": planning._line(raw.get("name"), f"第 {number} 步的名称", limit=60),
            "kind": planning._prose(raw.get("kind"), f"第 {number} 步的工种", limit=40),
            "goal": planning._prose(raw.get("goal"), f"第 {number} 步的目标", limit=4000),
            "deliverables": planning._prose(raw.get("deliverables"), f"第 {number} 步的产出", limit=4000),
            "acceptance": planning._prose(raw.get("acceptance"), f"第 {number} 步的验收标准", limit=4000),
            "skills": planning._entries(raw.get("skills"), f"第 {number} 步的技能"),
            "checks": planning._entries(raw.get("checks"), f"第 {number} 步的检查项"),
            "reviewers": planning._reviewers(db, raw.get("reviewers")),
            "after": after,
        })
    return cleaned


def changes(previous: PipelineVersion | None, version: PipelineVersion) -> list[str]:
    """Compare adjacent snapshots by step name, matching repeated names in occurrence order."""
    if previous is None or previous.revision != version.revision - 1:
        return []
    lines = []
    for field, label in (("name", "名称"), ("kind", "工种"), ("description", "说明")):
        if getattr(previous, field) != getattr(version, field):
            lines.append(f"改了{label}")

    def index(steps: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
        occurrences = defaultdict(int)
        keys = []
        indexed = {}
        for step in steps:
            name = step["name"]
            occurrences[name] += 1
            key = (name, occurrences[name])
            # A dependency follows its step when other steps are inserted or reordered.
            dependencies = {keys[number - 1] for number in step.get("after") or []}
            indexed[key] = {**step, "after": dependencies}
            keys.append(key)
        return indexed

    before, after = index(previous.steps), index(version.steps)
    lines.extend(f"新增步骤「{key[0]}」" for key in after if key not in before)
    lines.extend(f"删除步骤「{key[0]}」" for key in before if key not in after)
    common = [key for key in after if key in before]
    for key in common:
        fields = []
        for field, label, default in (
            ("kind", "工种", ""), ("goal", "目标", ""), ("deliverables", "产出", ""),
            ("acceptance", "验收标准", ""), ("skills", "技能", []), ("checks", "检查项", []),
            ("reviewers", "审核员", []), ("after", "前置", set()),
        ):
            if before[key].get(field, default) != after[key].get(field, default):
                fields.append(label)
        if fields:
            lines.append(f"「{key[0]}」改了{'、'.join(fields)}")
    if common != [key for key in before if key in after]:
        lines.append("调整了步骤顺序")
    return lines


def _numbered_steps(pipeline: Pipeline | PipelineVersion) -> list[dict[str, Any]]:
    return [{"number": number, **step} for number, step in enumerate(pipeline.steps, 1)]


def _view(pipeline: Pipeline, people: dict[str, str], in_flight: int, open_lessons: int) -> dict[str, Any]:
    return {
        "id": pipeline.id,
        "name": pipeline.name,
        "kind": pipeline.kind,
        "description": pipeline.description,
        "steps": _numbered_steps(pipeline),
        "active": pipeline.active,
        "is_default": pipeline.is_default,
        "revision": pipeline.revision,
        "created_by": planning._person(people, pipeline.created_by),
        "created_at": iso(pipeline.created_at),
        "updated_at": iso(pipeline.updated_at),
        "in_flight": in_flight,
        "open_lessons": open_lessons,
    }


def _resolve_assignees(
    db: Session, flow: Pipeline, assignees: Mapping[str | int, str] | None,
) -> dict[int, str | None]:
    if not assignees:
        return {}
    roster = active_members(db)
    step_count = len(flow.steps)
    step_choices = "、".join(f"{number}（{step['name']}）" for number, step in enumerate(flow.steps, 1))
    resolved: dict[int, str | None] = {}
    for raw_step, raw_person in assignees.items():
        if isinstance(raw_step, bool):
            step_number = None
        elif isinstance(raw_step, int):
            step_number = raw_step
        elif isinstance(raw_step, str) and DIGITS.fullmatch(raw_step.strip()):
            step_number = int(raw_step.strip())
        else:
            step_number = None
        if step_number is None or not 1 <= step_number <= step_count:
            raise Refused(f"没有第 {raw_step} 步。管线 {flow.id}（{flow.name}）的步骤有：{step_choices}", 422)
        person = (raw_person or "").strip()
        resolved[step_number] = resolve_member(
            db, person, label=f"第 {step_number} 步的执行者", roster=roster,
        ) if person else None
    return resolved


def catalog(db: Session, *, archived: bool = False) -> list[dict[str, Any]]:
    """List pipelines with the default first, then in number order; active only unless `archived` is set."""
    query = select(Pipeline).order_by(Pipeline.is_default.desc(), *planning._by_number(Pipeline.id))
    if not archived:
        query = query.where(Pipeline.active)
    rows = db.scalars(query).all()
    if not rows:
        return []
    ids = [row.id for row in rows]
    counts = dict(db.execute(
        select(WorkItem.pipeline_id, func.count())
        .where(
            WorkItem.pipeline_id.in_(ids),
            WorkItem.pipeline_step.is_(None),
            WorkItem.status.not_in(FINISHED),
        )
        .group_by(WorkItem.pipeline_id)
    ).all())
    open_counts = dict(db.execute(
        select(Lesson.pipeline_id, func.count()).where(Lesson.pipeline_id.in_(ids), Lesson.status == "open")
        .group_by(Lesson.pipeline_id)
    ).all())
    people = names(db)
    return [_view(row, people, counts.get(row.id, 0), open_counts.get(row.id, 0)) for row in rows]


def _kept_version(db: Session, flow: Pipeline, revision: int) -> PipelineVersion:
    if not 1 <= revision <= flow.revision:
        raise Refused(f"管线 {flow.id} 没有第 {revision} 版", 404)
    version = db.get(PipelineVersion, (flow.id, revision))
    if version is None:
        raise Refused(f"管线 {flow.id} 第 {revision} 版的内容没有留底，它是在平台开始留底之前改掉的", 409)
    return version


def _version_info(
    version: PipelineVersion, previous: PipelineVersion | None, people: dict[str, str],
) -> dict[str, Any]:
    return {
        "revision": version.revision, "saved_at": iso(version.saved_at),
        "saved_by": planning._person(people, version.saved_by), "note": version.note,
        "changes": changes(previous, version),
    }


def detail(
    db: Session, pipeline: str, *, finished: bool = False, revision: int | None = None,
) -> dict[str, Any]:
    """管线详情包含当前工作项和保留的版本。指定版本时返回当时的内容。"""
    found = _pipeline(db, pipeline)
    db.flush()
    people = names(db)
    if revision is not None:
        version = _kept_version(db, found, revision)
        previous = db.get(PipelineVersion, (found.id, revision - 1)) if revision > 1 else None
        return {
            "id": found.id, "name": version.name, "kind": version.kind, "description": version.description,
            "steps": _numbered_steps(version), "current_revision": found.revision, "active": found.active,
            **_version_info(version, previous, people),
        }

    versions = db.scalars(
        select(PipelineVersion).where(
            PipelineVersion.pipeline_id == found.id, PipelineVersion.revision <= found.revision,
        ).order_by(PipelineVersion.revision.desc())
    ).all()
    counts = dict(db.execute(
        select(WorkItem.pipeline_revision, func.count()).where(
            WorkItem.pipeline_id == found.id, WorkItem.pipeline_step.is_(None),
        ).group_by(WorkItem.pipeline_revision)
    ).all())
    history = [
        {
            **_version_info(version, previous, people),
            "step_count": len(version.steps), "items": counts.get(version.revision, 0),
            "current": version.revision == found.revision,
        }
        for version, previous in zip(versions, [*versions[1:], None])
    ]
    parents_query = (
        select(WorkItem)
        .where(WorkItem.pipeline_id == found.id, WorkItem.pipeline_step.is_(None))
        .order_by(*planning._by_number(WorkItem.id))
    )
    if not finished:
        parents_query = parents_query.where(WorkItem.status.not_in(FINISHED))
    parents = db.scalars(parents_query).all()
    in_flight = sum(1 for item in parents if item.status not in FINISHED)
    parent_ids = [item.id for item in parents]
    children = db.scalars(
        select(WorkItem)
        .where(WorkItem.parent_id.in_(parent_ids), WorkItem.pipeline_step.is_not(None))
        .order_by(WorkItem.pipeline_step, *planning._by_number(WorkItem.id))
    ).all() if parent_ids else []
    parent_views = planning._summaries(db, parents)
    child_views = planning._summaries(db, children)
    cells_by_parent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for child, summary in zip(children, child_views):
        if child.parent_id is not None:
            cells_by_parent[child.parent_id].append({**summary, "step": child.pipeline_step})
    items = [
        {"item": summary, "cells": cells_by_parent.get(parent.id, [])}
        for parent, summary in zip(parents, parent_views)
    ]
    open_lessons = db.scalar(
        select(func.count()).select_from(Lesson).where(Lesson.pipeline_id == found.id, Lesson.status == "open")
    )
    return {**_view(found, people, in_flight, open_lessons), "items": items, "versions": history}


def _keep_version(db: Session, who: Actor, row: Pipeline, event: str, note: str) -> None:
    db.add(PipelineVersion(
        pipeline_id=row.id, revision=row.revision, name=row.name, kind=row.kind,
        description=row.description, steps=row.steps, saved_by=who.id, saved_at=row.updated_at, note=note,
    ))
    record(db, who, event, body=row.name, data={"pipeline": row.id, "revision": row.revision, "note": note})


def _clear_default(db: Session, who: Actor, *, exclude: str | None = None) -> None:
    query = select(Pipeline).where(Pipeline.is_default).with_for_update()
    if exclude is not None:
        query = query.where(Pipeline.id != exclude)
    others = db.scalars(query).all()
    for other in others:
        other.is_default = False
        other.updated_at = now()
        record(db, who, "pipeline.undefaulted", body=other.name, data={"pipeline": other.id, "revision": other.revision})
    if others:
        db.flush()


def save(
    db: Session, who: Actor, *,
    pipeline: str | None = None, name: str | None = None, kind: str | None = None,
    description: str | None = None, steps: Sequence[dict[str, Any]] | None = None,
    active: bool | None = None, is_default: bool | None = None,
    note: str | None = None, restore: int | None = None,
) -> dict[str, Any]:
    """Create a pipeline or update an existing one. Existing generated work items are untouched."""
    planning._manager(who, "维护管线")
    clean_note = planning._prose(note, "改动说明", limit=500)
    if len(clean_note.splitlines()) > 1:
        raise Refused("改动说明只能写一行", 422)
    if restore is not None:
        if pipeline is None:
            raise Refused("恢复版本时请填管线编号或名称", 422)
        if steps is not None or kind is not None or description is not None:
            raise Refused("restore 不能和 steps、kind 或 description 一起填", 422)
    if pipeline is None:
        if active is False:
            raise Refused("新建管线时不能直接归档，先建好再归档", 422)
        clean_name = planning._line(name, "管线名称", limit=60)
        clean_kind = planning._prose(kind, "工种", limit=40)
        clean_description = planning._prose(description, "管线说明")
        clean_steps = _steps(db, steps if steps is not None else ())
        _check_name(db, clean_name)
        want_default = bool(is_default)
        if want_default:
            _clear_default(db, who)
        number = db.scalar(text("SELECT nextval('pipeline_number')"))
        row = Pipeline(
            id=f"P-{number}",
            name=clean_name,
            kind=clean_kind,
            description=clean_description,
            steps=clean_steps,
            active=True,
            is_default=want_default,
            revision=1,
            created_by=who.id,
        )
        db.add(row)
        db.flush()
        _keep_version(db, who, row, "pipeline.created", clean_note)
        if want_default:
            record(db, who, "pipeline.defaulted", body=row.name, data={"pipeline": row.id, "revision": row.revision})
        return detail(db, row.id)

    row = _pipeline(db, pipeline, lock=True)
    if restore is not None:
        source = _kept_version(db, row, restore)
        new_name = row.name
        new_kind, new_description, new_steps = source.kind, source.description, source.steps
        if note is None:
            clean_note = f"恢复第 {restore} 版"
    else:
        new_name = planning._line(name, "管线名称", limit=60) if name is not None else row.name
        new_kind = planning._prose(kind, "工种", limit=40) if kind is not None else row.kind
        new_description = planning._prose(description, "管线说明") if description is not None else row.description
        new_steps = _steps(db, steps) if steps is not None else row.steps
    new_active = row.active if active is None else bool(active)
    if is_default is True and not new_active:
        raise Refused("已归档的管线不能设为默认", 422)
    new_default = False if not new_active else (row.is_default if is_default is None else bool(is_default))
    if new_active and (new_name != row.name or not row.active):
        _check_name(db, new_name, exclude=row.id)
    content_changed = (
        new_name != row.name
        or new_kind != row.kind
        or new_description != row.description
        or new_steps != row.steps
    )
    active_changed = new_active != row.active
    default_changed = new_default != row.is_default
    if restore is not None and not content_changed:
        raise Refused(f"当前内容已经和第 {restore} 版相同", 409)
    if new_default and default_changed:
        _clear_default(db, who, exclude=row.id)
    if content_changed:
        row.name = new_name
        row.kind = new_kind
        row.description = new_description
        row.steps = new_steps
        row.revision += 1
        row.updated_at = now()
        _keep_version(db, who, row, "pipeline.edited", clean_note)
    if active_changed:
        row.active = new_active
        if not new_active:
            row.is_default = False
        row.updated_at = now()
        kind_event = "pipeline.restored" if new_active else "pipeline.archived"
        record(db, who, kind_event, body=row.name, data={"pipeline": row.id, "revision": row.revision})
    if default_changed:
        row.is_default = new_default
        row.updated_at = now()
        kind_event = "pipeline.defaulted" if new_default else "pipeline.undefaulted"
        record(db, who, kind_event, body=row.name, data={"pipeline": row.id, "revision": row.revision})
    return detail(db, row.id)


def apply(
    db: Session, who: Actor, item_id: str, pipeline: str, *,
    assignees: Mapping[str | int, str] | None = None,
) -> dict[str, Any]:
    """Generate one subitem per pipeline step under a work item and chain their dependencies."""
    parent = planning._item(db, item_id, lock=True)
    if not who.manages and parent.created_by != who.id and parent.assignee != who.id:
        raise Refused(f"{parent.id} 不是你创建或负责的。套用管线由创建者、执行者或管理者来做", 403)
    if parent.status not in ("draft", "todo"):
        raise Refused(f"{planning._state(parent)}，只有草案和待认领的工作项可以套用管线", 409)
    if parent.pipeline_id:
        existing = db.get(Pipeline, parent.pipeline_id)
        label = f"{existing.id}（{existing.name}）" if existing else parent.pipeline_id
        raise Refused(f"{parent.id} 已经套用了管线 {label}，不能重复套用", 409)
    flow = _pipeline(db, pipeline)
    if not flow.active:
        raise Refused(f"管线 {flow.id}（{flow.name}）已归档，先恢复再套用", 409)
    if not flow.steps:
        raise Refused(f"管线 {flow.id}（{flow.name}）还没有步骤，先补充步骤再套用", 409)
    if parent.version_id:
        planning._open_version(db, who, parent.version_id)
    resolved = _resolve_assignees(db, flow, assignees)
    children: list[WorkItem] = []
    for number, step in enumerate(flow.steps, 1):
        assignee = resolved.get(number)
        is_draft = parent.status == "draft" or (not who.manages and assignee not in (None, who.id))
        child = planning._new_item(
            db, who,
            title=planning._step_title(parent.title, step["name"]),
            status="draft" if is_draft else "todo",
            version_id=parent.version_id,
            parent_id=parent.id,
            assignee=assignee,
            depends_on=None,
            fields={
                "kind": step.get("kind", ""),
                "goal": step.get("goal", ""),
                "deliverables": step.get("deliverables", ""),
                "acceptance": step.get("acceptance", ""),
                "skills": step.get("skills", []),
                "checks": step.get("checks", []),
                # The step names its reviewers; anyone who has left since is dropped rather than blocking the item.
                "reviewers": step.get("reviewers", []), "reviewers_lenient": True,
            },
        )
        child.pipeline_id = flow.id
        child.pipeline_step = number
        child.pipeline_revision = flow.revision
        children.append(child)
    for child, step in zip(children, flow.steps):
        after = step.get("after") or []
        if after:
            planning._depend(db, child, [children[index - 1].id for index in after])
    parent.pipeline_id = flow.id
    parent.pipeline_revision = flow.revision
    parent.updated_at = now()
    record(
        db, who, "pipeline.applied",
        item=parent.id, version=parent.version_id, body=flow.name,
        data={"pipeline": flow.id, "revision": flow.revision, "items": [child.id for child in children]},
    )
    for number, child in enumerate(children, 1):
        record(
            db, who, "drafted" if child.status == "draft" else "created",
            item=child.id, version=child.version_id, body=child.title,
            data={"parent": parent.id, "pipeline": flow.id, "step": number},
        )
    db.flush()
    return {
        "parent": parent.id,
        "pipeline": {"id": flow.id, "name": flow.name, "revision": flow.revision},
        "items": planning._summaries(db, children),
    }


def create_item(
    db: Session, who: Actor, *, pipeline: str | None = None,
    pipeline_assignees: Mapping[str | int, str] | None = None, **fields: Any,
) -> dict[str, Any]:
    """Create a work item and, when a pipeline is named, its step subitems in the same unit of work."""
    made = planning.create_item(db, who, **fields)
    if not (pipeline or "").strip():
        if pipeline_assignees:
            raise Refused("pipeline_assignees 要和 pipeline 一起填", 422)
        return made
    apply(db, who, made["id"], pipeline, assignees=pipeline_assignees)
    return planning.item_detail(db, made["id"])
