"""What the skill library page shows about each skill: how it is filed, where it came from, who uses it,
and what is wrong with it."""

import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from hub import settings, skills
from hub.models import Event, Pipeline, SkillChange, SkillFileVersion, SkillRead, WorkItem
from hub.people import iso, names

RECENT = timedelta(days=30)
UNUSED_AFTER = timedelta(days=30)
STALE_AFTER = timedelta(days=180)
SHORT_DESCRIPTION = 20
# A pack names what to read before starting. Past this many it is a reading list again, and Agents skip reading lists.
PACK_STARTS = 4
# Two descriptions sharing this much of their wording are likely the same skill written twice.
ALIKE = 0.25
# A body says how the work is done, not which work item taught it: the number tells the next reader nothing and
# goes stale. Where a rule came from belongs in the reason its proposal gives. Format examples use `settings.example_item()`.
# How many files, and how many numbers in each, a failed check names before it only counts them.
NAMED = 5
# What changes a skill, as the platform records it. Reads are left out: they are counted, not told.
WRITES = ("skill.saved", "skill.changed", "skill.filed", "skill.restored", "skill.file_removed")
TOLD = (*WRITES, "skill.proposed", "skill.dismissed")


def _references(skill: skills.Skill) -> str:
    """The Markdown a skill carries, joined, to see which pictures it mentions."""
    texts = []
    for file in skill.files:
        if file.lower().endswith(".md"):
            try:
                texts.append(skills._read_file(skill, file)[0])
            except Exception:  # noqa: BLE001 - an unreadable attachment just mentions nothing.
                continue
    return "\n".join(texts)


def _work_items(skill: skills.Skill) -> dict[str, list[str]]:
    """The work item numbers a skill's body mentions, by file, lowest first.

    The body is SKILL.md and the Markdown under references/. Scripts and pictures are not read.
    """
    prefix = settings.item_prefix()
    pattern = settings.item_mention_pattern()
    found = {}
    for file in skill.files:
        if file != skills.ENTRY and not (file.startswith("references/") and file.lower().endswith(".md")):
            continue
        try:
            text = skills._read_file(skill, file)[0]
        except Exception:  # noqa: BLE001 - a file that cannot be read mentions nothing.
            continue
        if numbers := sorted({int(number) for number in pattern.findall(text)}):
            found[file] = [f"{prefix}-{number}" for number in numbers]
    return found


def _pairs(text: str) -> set[str]:
    """Adjacent character pairs, which is as close to words as Chinese without a dictionary gets."""
    text = "".join(text.lower().split())
    return {text[at:at + 2] for at in range(len(text) - 1)}


def _alike(one: str, other: str) -> float:
    left, right = _pairs(one), _pairs(other)
    return len(left & right) / len(left | right) if left and right else 0.0


def _similar(skill: skills.Skill, others: list[skills.Skill]) -> list[str]:
    """Skills already filed whose name or description is close to this one's.

    Agents choose by description, so two that read alike get confused however different their bodies are.
    """
    close = []
    for other in others:
        if other.name == skill.name or other.status == "draft":
            continue
        same_text = skill.description and _alike(skill.description, other.description) >= ALIKE
        if same_text or SequenceMatcher(None, skill.name, other.name).ratio() >= 0.8:
            close.append(other.name)
    return close[:3]


def checks(skill: skills.Skill, catalog: list[skills.Skill]) -> list[dict[str, Any]]:
    """What a manager should look at before a skill is offered to Agents."""
    found = [{
        "key": "description", "ok": len(skill.description) >= SHORT_DESCRIPTION,
        "text": "说明写了什么时候用" if len(skill.description) >= SHORT_DESCRIPTION else "说明太短，看不出什么时候该用",
    }, {
        "key": "domain", "ok": bool(skill.domain), "text": "已定领域" if skill.domain else "还没定领域",
    }]
    pictures = [file for file in skill.files if skills.image_type(file)]
    if pictures:
        text = _references(skill)
        loose = [file for file in pictures if file.rsplit("/", 1)[-1] not in text]
        found.append({
            "key": "pictures", "ok": not loose,
            "text": "每张图都在正文里引用了" if not loose
            else f"{len(loose)} 张图没有在正文里引用：{'、'.join(loose[:3])}{'…' if len(loose) > 3 else ''}",
        })
    if mentioned := _work_items(skill):
        example = settings.example_item()
        named = {file: kept for file, numbers in mentioned.items() if (kept := [n for n in numbers if n != example])}
        told = "、".join(
            f"{file}（{'、'.join(numbers[:NAMED])}{f' 等 {len(numbers)} 个' if len(numbers) > NAMED else ''}）"
            for file, numbers in list(named.items())[:NAMED]
        )
        found.append({
            "key": "work_items", "ok": not named,
            "text": f"正文里的工作项编号只有格式示例用的 {example}" if not named
            else f"正文带着具体工作项编号：{told}{f' 等 {len(named)} 个文件' if len(named) > NAMED else ''}。"
                 f"出处写进提议的原因，格式示例用 {example}",
        })
    if skill.pack:
        usable = {other.name for other in catalog if other.status == "active"}
        gone = [name for name in skill.includes if name not in usable]
        found.append({
            "key": "includes", "ok": not gone,
            "text": "开工必读的技能都在库里" if not gone else f"开工必读里的 {'、'.join(gone)} 不在库里或没启用",
        })
        found.append({
            "key": "pack_size", "ok": len(skill.includes) <= PACK_STARTS,
            "text": f"开工必读 {len(skill.includes)} 个" if len(skill.includes) <= PACK_STARTS
            else f"开工必读有 {len(skill.includes)} 个，超过 {PACK_STARTS} 个就没人读全：只留每次都要读的，其余写进正文按需读",
        })
        found.append({
            "key": "applies", "ok": bool(skill.applies),
            "text": "写了适用的标签" if skill.applies else "没填适用的标签：建工作项时按标签筛不到这个包",
        })
    if skill.status == "draft":
        close = _similar(skill, catalog)
        found.append({
            "key": "similar", "ok": not close,
            "text": "没有和它相近的技能" if not close else f"和 {'、'.join(close)} 的名称或说明相近，确认不是重复",
        })
    return found


def _told(db: Session, rows: list[Event]) -> list[dict[str, Any]]:
    """Library events as the page tells them: who did what to which skill, through which entrance.

    Adopting or dismissing a proposal is done by a manager, so the entry also says whose proposal it was.
    """
    from hub.planning import _person

    people = names(db)
    wanted = {row.data.get("change") for row in rows if row.data.get("change")}
    proposals = {row.id: row for row in db.scalars(select(SkillChange).where(SkillChange.id.in_(wanted)))} if wanted else {}
    linked = {row.item_id for row in rows if row.item_id}
    titles = dict(db.execute(select(WorkItem.id, WorkItem.title).where(WorkItem.id.in_(linked))).all()) if linked else {}
    told = []
    for row in rows:
        data = row.data or {}
        entry: dict[str, Any] = {
            "id": row.id, "at": iso(row.at), "kind": row.kind, "skill": row.body,
            "by": _person(people, row.actor), "via": row.via, "agent": row.agent,
            "item": {"id": row.item_id, "title": titles.get(row.item_id, "")} if row.item_id else None,
        }
        if row.kind == "skill.saved":
            entry.update(new=bool(data.get("new")), note=data.get("note", ""),
                         files=[file.get("file", "") for file in data.get("files", [])])
        elif row.kind == "skill.filed":
            entry["fields"] = data.get("fields", {})
        else:
            entry["files"] = [data["file"]] if data.get("file") else []
        if row.kind == "skill.restored":
            entry["to"] = data.get("to")
        proposal = proposals.get(data.get("change"))
        if proposal is not None:
            entry["proposal"] = {
                "id": proposal.id, "by": _person(people, proposal.author), "via": proposal.via, "agent": proposal.agent,
                "at": iso(proposal.at), "reason": proposal.reason, "note": proposal.note, "status": proposal.status,
            }
            # The first SKILL.md of a skill that was not there yet: adopted, this is how the skill came in.
            entry["new"] = proposal.file == skills.ENTRY and proposal.base_digest is None
        told.append(entry)
    return told


def history(db: Session, name: str, *, limit: int = 60) -> list[dict[str, Any]]:
    """What has happened to one skill, newest first."""
    rows = db.scalars(
        select(Event).where(Event.kind.in_(TOLD), Event.body == name).order_by(Event.id.desc()).limit(min(max(limit, 1), 200))
    ).all()
    return _told(db, list(rows))


def activity(db: Session, *, limit: int = 60) -> list[dict[str, Any]]:
    """What has happened across the library lately, newest first."""
    rows = db.scalars(select(Event).where(Event.kind.in_(TOLD)).order_by(Event.id.desc()).limit(min(max(limit, 1), 200))).all()
    return _told(db, list(rows))


def _origin(entry: dict[str, Any]) -> dict[str, Any]:
    """How a skill came in, from the event that created it."""
    proposal = entry.get("proposal")
    if proposal:
        return {"how": "proposal", "at": entry["at"], "by": proposal["by"], "via": proposal["via"], "agent": proposal["agent"],
                "adopted_by": entry["by"], "item": entry["item"], "reason": proposal["reason"]}
    return {"how": "upload", "at": entry["at"], "by": entry["by"], "via": entry["via"], "agent": entry["agent"],
            "files": len(entry.get("files", [])), "note": entry.get("note", "")}


def _marks(db: Session) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """For each skill, how it came in and what last changed it.

    A skill with no record of coming in was put in the library folder directly (with the repository, or by a script).
    """
    first = db.scalars(select(Event).where(Event.kind.in_(("skill.saved", "skill.changed"))).where(
        Event.data["new"].as_boolean().is_(True) | (Event.data["from"].as_string().is_(None) & (Event.data["file"].as_string() == skills.ENTRY))
    ).order_by(Event.id)).all()
    latest = db.scalars(select(Event).where(Event.id.in_(
        select(func.max(Event.id)).where(Event.kind.in_(WRITES)).group_by(Event.body)
    ))).all()
    origins: dict[str, dict[str, Any]] = {}
    for entry in _told(db, list(first)):
        if entry.get("new") and entry["kind"] in ("skill.saved", "skill.changed"):
            origins[entry["skill"]] = _origin(entry)  # A skill removed and brought back keeps its latest arrival.
    changed = {}
    for entry in _told(db, list(latest)):
        author = entry["proposal"] if entry.get("proposal") else entry
        changed[entry["skill"]] = {"kind": entry["kind"], "at": entry["at"], "by": entry["by"],
                                   "author": author["by"], "agent": author["agent"], "via": author["via"]}
    return origins, changed


def overview(db: Session, linked: dict[str, list[dict[str, str]]]) -> list[dict[str, Any]]:
    catalog = skills.catalog()
    origins, changed = _marks(db)
    moment = datetime.now(UTC)
    read = {
        name: (total, recent, last) for name, total, recent, last in db.execute(
            select(SkillRead.skill, func.count(), func.count().filter(SkillRead.at >= moment - RECENT), func.max(SkillRead.at))
            .group_by(SkillRead.skill)
        )
    }
    known = dict(db.execute(
        select(SkillFileVersion.skill, func.min(SkillFileVersion.first_seen))
        .where(SkillFileVersion.file == skills.ENTRY).group_by(SkillFileVersion.skill)
    ).all())
    steps = defaultdict(list)
    for flow in db.scalars(select(Pipeline).where(Pipeline.active).order_by(Pipeline.id)):
        for number, step in enumerate(flow.steps, 1):
            for name in step.get("skills") or []:
                steps[name].append({"pipeline": flow.id, "name": flow.name, "step": number, "step_name": step.get("name", "")})
    folder = skills.library()
    held = skills.packed([skill for skill in catalog if skill.status == "active" and skill.pack])
    result = []
    for skill in catalog:
        total, recent, last = read.get(skill.name, (0, 0, None))
        try:
            updated = datetime.fromtimestamp((folder / skill.name / skills.ENTRY).stat().st_mtime, UTC)
        except OSError:
            updated = None
        found = checks(skill, catalog)
        since = known.get(skill.name)
        cleanup = []
        if skill.status == "active":
            if not total and since and moment - since > UNUSED_AFTER:
                cleanup.append(f"入库 {(moment - since).days} 天，从没被读过")
            elif not recent and updated and moment - updated > STALE_AFTER:
                cleanup.append("半年没更新，近 30 天也没人读")
            cleanup.extend(
                check["text"] for check in found
                if not check["ok"] and check["key"] in ("description", "pictures", "work_items", "includes", "pack_size", "applies")
            )
        result.append({
            **skill.view(), "items": linked.get(skill.name, []),
            "pictures": sum(1 for file in skill.files if skills.image_type(file)),
            "reads": total, "reads_recent": recent, "last_read": iso(last), "updated_at": iso(updated),
            "known_since": iso(since), "steps": steps.get(skill.name, []), "checks": found, "cleanup": cleanup,
            "in_packs": held.get(skill.name, []),
            "origin": origins.get(skill.name) or {"how": "disk", "at": iso(since)}, "last_change": changed.get(skill.name),
        })
    return result
