"""Skill file proposals attached to deliveries and decided on the web."""

import base64
import binascii
import difflib
import re
from collections import Counter
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from hub import pictures, skills
from hub.models import SkillChange, SkillFileVersion, WorkItem
from hub.people import Actor, Refused, iso, names, now, record

LABELS = {"open": "待处理", "adopted": "已采纳", "dismissed": "未采纳", "superseded": "已被新提议取代"}
STALE = "技能在这份提议之后改过了，请执行者按现在的内容重新起草"
MAX_SAVED = 60
MAX_PROPOSED = 20
MAX_DIFF_LINES = 400
PICTURE_RULE = "图片（png、jpg、webp、gif）用 base64 传并写 encoding=base64，其余文件传文本"
# `path` is read on the member's own machine by the aipm bridge, which fills in the content before the platform sees it.
PATH_NEEDS_BRIDGE = (
    "path 由本机接入程序 aipm 读文件，这次调用没有经过它（接入程序版本太旧，或是直连 /mcp）。"
    "经接入程序连接的：重启 Agent，接入程序会自动更新，再试一次。"
    '直连的改用命令行：curl -H "Authorization: Bearer <令牌>" -F skill=<技能名> -F reason=<一句原因> '
    '-F "files=@<文件路径>;filename=<它在技能里的相对路径>" <平台地址>/api/v1/skill-changes'
)


class SkillChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skill: str
    file: str = skills.ENTRY
    content: str = ""
    reason: str
    encoding: Literal["utf-8", "base64"] = "utf-8"  # base64 carries a picture.
    path: str = ""  # A file on the caller's machine, in place of content: the aipm bridge reads it and fills content in.


_PATTERNS = {
    "private key": r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----",
    "Bearer": r"(?i)\bAuthorization[ \t]*:[ \t]*Bearer[ \t]+[A-Za-z0-9._~+/=-]{12,}",
    "GitHub": r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})",
    "GitLab": r"\bglpat-[\w-]{16,}",
    "API key": r"\bsk-[\w-]{16,}",
    "AWS": r"\bAKIA[A-Z0-9]{16}",
    "Google": r"\bAIza[\w-]{30,}",
    "Slack": r"\bxox[bap]-[\w-]{12,}",
}
_ASSIGNMENT = re.compile(
    r"""(?ix)(?<!\w)["']?(?:password|passwd|secret|token|api_key)["']?[ \t]*[:=][ \t]*"""
    r"""(?:"([^"\r\n]*)"|'([^'\r\n]*)'|(<[^>\r\n]*>|\$\{[^}\r\n]*\}|[^\s,'"#;]+))"""
)


def find_secrets(text: str) -> list[str]:
    kinds = [kind for kind, pattern in _PATTERNS.items() if re.search(pattern, text)]
    for match in _ASSIGNMENT.finditer(text):
        value = next(part for part in match.groups() if part is not None)
        if len(value) >= 6 and value.isascii() and not re.fullmatch(r"<[^>]*>|\$\{[^}]*\}|x+|\*+|none|null|str", value, re.I):
            kinds.append("凭据赋值")
            break
    return kinds


def _current(name: str, file: str) -> tuple[str | None, str | None]:
    path = skills.file_path(name, file)
    if not path.exists():
        return None, None
    try:
        return skills._read_file(skills.get(name), file)
    except Refused as error:
        raise Refused(f"请选择平台可下发的文本文件：{error}", 422) from None


def _digest_now(name: str, file: str) -> str | None:
    """The fingerprint of what is in the library now: a text file's or a picture's. None when there is no such file."""
    if not skills.image_type(file):
        return _current(name, file)[1]
    path = skills.file_path(name, file)
    return skills.version_of(path.read_bytes()) if path.is_file() else None


def _pictures(name: str) -> set[str]:
    """The pictures a skill carries now, by lower-cased path."""
    if not (skills.library() / name / skills.ENTRY).is_file():
        return set()
    return {entry.casefold() for entry in skills.get(name).files if skills.image_type(entry)}


def _lf(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")


def _check_edit(previous: str | None, content: str) -> None:
    if previous is not None and _lf(content) == _lf(previous):
        raise Refused("和现在的内容一样，请提交改动后的正文", 422)
    old = Counter(_lf(previous or "").split("\n"))
    added = []
    for line in _lf(content).split("\n"):
        if old[line]:
            old[line] -= 1
        else:
            added.append(line)
    secrets = find_secrets("\n".join(added))
    if secrets:
        raise Refused("请移除新增正文中的疑似密钥：" + "、".join(secrets), 422)


NAME = "[a-z0-9][a-z0-9-]{0,63}"
NAME_RULE = "技能名用小写字母、数字或连字符，以字母或数字开头，最多 64 字符"
MIRROR = "这个技能是外部仓库的镜像，请改仓库里的原文并提交，再同步过来"


def is_mirror(name: str) -> bool:
    """Mirrors of client-repo skills carry `source:` and follow the repo, so the platform never edits them."""
    try:
        entry = (skills.library() / name / skills.ENTRY).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return bool(skills._front_matter(entry).get("source"))


def _check_entry(name: str, content: str) -> None:
    """A new skill's SKILL.md must say what it is for; a `name` it gives must be its own."""
    fields = skills._front_matter(_lf(content))
    if fields.get("name", name) != name or not fields.get("description", "").strip():
        raise Refused("新技能的 SKILL.md 开头须写非空 description，写了 name 就要和技能名一致", 422)


def propose(db: Session, who: Actor, item_id: str | None, entries: Sequence[dict]) -> list[int]:
    """File proposals on a delivery, or on no work item at all when `item_id` is None.

    A picture comes as base64 and is kept that way until a manager adopts it; everything else is text.
    """
    if len(entries) > MAX_PROPOSED:
        raise Refused(f"一次最多提 {MAX_PROPOSED} 项技能改动", 422)
    item = db.get(WorkItem, item_id) if item_id else None
    if item_id and item is None:
        raise Refused("没有这个工作项", 404)
    seen = set()
    filed = []
    pictures: dict[str, set[str]] = {}
    for entry in entries:
        name, file = entry.get("skill", ""), entry.get("file", skills.ENTRY)
        if (entry.get("path") or "").strip():
            raise Refused("path 和 content 只填一个" if entry.get("content") else PATH_NEEDS_BRIDGE, 422)
        if not re.fullmatch(NAME, name):
            raise Refused(NAME_RULE, 422)
        if is_mirror(name):
            raise Refused(MIRROR, 422)
        picture = bool(skills.image_type(file))
        if (entry.get("encoding", "utf-8") == "base64") != picture:
            raise Refused(f"{file or '文件'}：{PICTURE_RULE}", 422)
        previous, base = (None, _digest_now(name, file)) if picture else _current(name, file)
        if (name, file.casefold()) in seen:
            raise Refused("同一文件在一次交付里只能提一项改动", 422)
        content = entry.get("content", "")
        if picture:
            payload = _picture(file, content)
            digest = skills.version_of(payload)
            if digest == base:
                raise Refused(f"{file} 和技能库里现在的图片一样，请提交改动后的图片", 422)
            content = base64.b64encode(payload).decode("ascii")
            carried = pictures.setdefault(name, _pictures(name))
            carried.add(file.casefold())
            if len(carried) > skills.MAX_IMAGES:
                raise Refused(f"一个技能最多带 {skills.MAX_IMAGES} 张图片，请挑最有代表性的", 422)
        elif not content.strip() or "\0" in content or len(content.encode("utf-8")) > 256 * 1024:
            raise Refused("请填写完整正文，不含 NUL，UTF-8 最多 256 KB", 422)
        reason = " ".join(entry.get("reason", "").split())
        if not reason or len(reason) > 500 or "\0" in reason:
            raise Refused("请写一句改动原因，最多 500 个字，不含 NUL", 422)
        if not (skills.library() / name).is_dir():
            if file == skills.ENTRY:
                _check_entry(name, content)
            elif (name, skills.ENTRY.casefold()) not in seen and not _entry_pending(db, who, item_id, name):
                raise Refused("新技能请先提 SKILL.md，再提附件", 422)
        if not picture:
            if file == skills.ENTRY and previous is not None:
                # Filed as adopting it will write it, so the comparison a manager reads shows nothing as taken out
                # that will stay, and a copy that only lacks those lines is no change at all.
                content = skills.carry_head(previous, content)
            _check_edit(previous, content)
            digest = skills.version_of(content.encode())
            if base is not None:
                skills._keep(db, name, file, base, previous)
        # A newer proposal replaces the same author's earlier one for this file: per work item, or among the unattached.
        same = (SkillChange.item_id == item.id) if item else (
            SkillChange.item_id.is_(None) & (SkillChange.author == who.id))
        db.execute(update(SkillChange).where(
            same, SkillChange.skill == name, SkillChange.file == file, SkillChange.status == "open",
        ).values(status="superseded"))
        row = SkillChange(item_id=item.id if item else None, skill=name, file=file, base_digest=base, content=content,
                          digest=digest, reason=reason, author=who.id, via=who.via, agent=who.agent)
        db.add(row)
        db.flush()
        record(db, who, "skill.proposed", item=item.id if item else None, version=item.version_id if item else None,
               body=name, data={"change": row.id, "file": file})
        seen.add((name, file.casefold()))
        filed.append(row.id)
    return filed


def _entry_pending(db: Session, who: Actor, item_id: str | None, name: str) -> bool:
    """Whether this person's SKILL.md for a new skill is already waiting, so its attachments may follow in a later call."""
    same = (SkillChange.item_id == item_id) if item_id else SkillChange.item_id.is_(None)
    return db.scalar(select(SkillChange.id).where(
        same, SkillChange.skill == name, SkillChange.file == skills.ENTRY,
        SkillChange.status == "open", SkillChange.author == who.id,
    ).limit(1)) is not None


def _manager(who: Actor) -> None:
    if not who.manages or who.via != "web":
        raise Refused("技能改动由管理者在网页上采纳或不采纳", 403)


def _lock(db: Session, name: str) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": "skill:" + name})


def _matches(row: SkillChange) -> bool:
    try:
        return _digest_now(row.skill, row.file) == row.base_digest
    except (Refused, OSError):
        return False


def _diff(before: str, after: str, file: str):
    lines = difflib.unified_diff(
        _lf(before).splitlines(keepends=True), _lf(after).splitlines(keepends=True), "a/" + file, "b/" + file,
    )
    for line in lines:
        yield line.removesuffix("\n")
        if not line.endswith("\n"):
            yield r"\ No newline at end of file"


def _picture_size(content: str) -> int:
    """How many bytes a kept base64 picture decodes to, without decoding it."""
    return len(content) * 3 // 4 - content[-2:].count("=")


def views(db: Session, rows: Sequence[SkillChange], *, diff: bool | None = True) -> list[dict]:
    """`diff=None` shows the comparison only for proposals with no work item, which have no other page to show it.

    A picture has no text to compare: its view says what kind it is and how big, and the page fetches the bytes.
    """
    from hub.planning import _person

    if not rows:
        return []
    people = names(db)
    titles = dict(db.execute(select(WorkItem.id, WorkItem.title).where(
        WorkItem.id.in_({row.item_id for row in rows if row.item_id})
    )).all())
    result = []
    for row in rows:
        kind = "edit" if row.base_digest else "new-skill" if row.file == skills.ENTRY else "new-file"
        view = dict(id=row.id, skill=row.skill, file=row.file, kind=kind, reason=row.reason, status=row.status,
                    status_label=LABELS[row.status],
                    item={"id": row.item_id, "title": titles[row.item_id]} if row.item_id else None,
                    by=_person(people, row.author), via=row.via, agent=row.agent, at=iso(row.at),
                    base_version=row.base_digest, version=row.digest, stale=row.status == "open" and not _matches(row),
                    decided_by=_person(people, row.decided_by), decided_at=iso(row.decided_at), note=row.note)
        picture = skills.image_type(row.file)
        if picture:
            view["image"] = {"content_type": picture, "size": _picture_size(row.content)}
        elif diff or (diff is None and not row.item_id):
            base = db.get(SkillFileVersion, (row.skill, row.file, row.base_digest)) if row.base_digest else None
            after = row.content
            if base and row.status == "open" and row.file == skills.ENTRY:
                after = skills.carry_head(base.content, after)  # One filed before `propose` did this: as `decide` writes it.
            lines = list(_diff(base.content if base else "", after, row.file))
            body = [line for line in lines if not line.startswith(("+++", "---"))]
            view.update(diff="\n".join(lines[:MAX_DIFF_LINES]), diff_truncated=len(lines) > MAX_DIFF_LINES,
                        added=sum(line.startswith("+") for line in body), removed=sum(line.startswith("-") for line in body))
        result.append(view)
    return result


def recent(db: Session, *, item: str | None = None, limit: int = 20, diff: bool | None = None) -> list[dict]:
    """A work item's proposals, or the ones still waiting. The library page asks for every comparison (`diff=True`)
    so a manager can decide a whole batch there; the workbench only needs the list."""
    condition = SkillChange.item_id == item if item else SkillChange.status == "open"
    rows = db.scalars(select(SkillChange).where(condition).order_by(SkillChange.id.desc()).limit(limit)).all()
    return views(db, rows, diff=True if item else diff)


def picture(db: Session, change_id: int) -> tuple[bytes, str, str]:
    """The picture a proposal carries, its media type and its fingerprint, for the page to show before it is adopted."""
    row = db.get(SkillChange, change_id) if 0 < change_id < 2**63 else None
    kind = skills.image_type(row.file) if row is not None else None
    if kind is None:
        raise Refused("没有这张提议的图片", 404)
    return base64.b64decode(row.content), kind, row.digest


def decide(db: Session, who: Actor, change_id: int, status: str, *, note: str = "") -> dict:
    _manager(who)
    if status not in ("adopted", "dismissed") or len(note) > 500 or "\0" in note:
        raise Refused("请选择采纳或不采纳，说明最多 500 个字，不含 NUL", 422)
    row = db.get(SkillChange, change_id) if 0 < change_id < 2**63 else None
    if row is None:
        raise Refused("没有这条技能改动", 404)
    if status == "adopted":
        _lock(db, row.skill)
    db.refresh(row, with_for_update=True)
    if row.status != "open":
        raise Refused(f"这条技能改动{LABELS[row.status]}", 409)
    item = db.get(WorkItem, row.item_id) if row.item_id else None
    data = {"change": row.id, "file": row.file}
    event = "skill.dismissed"
    picture = bool(skills.image_type(row.file))
    if status == "adopted":
        try:
            previous, current = (None, _digest_now(row.skill, row.file)) if picture else _current(row.skill, row.file)
        except (Refused, OSError):
            raise Refused(STALE, 409) from None
        if current != row.base_digest:
            raise Refused(STALE, 409)
        if row.file != skills.ENTRY and not (skills.library() / row.skill / skills.ENTRY).is_file():
            raise Refused("请先采纳这个新技能的 SKILL.md", 409)
        if picture:
            # A picture is written as it came and has no kept versions, like one a manager uploads.
            if len(_pictures(row.skill) | {row.file.casefold()}) > skills.MAX_IMAGES:
                raise Refused(f"一个技能最多带 {skills.MAX_IMAGES} 张图片，请先删掉用不上的", 409)
            payload = base64.b64decode(row.content)
            digest = row.digest
        else:
            if row.file == skills.ENTRY and previous is not None:
                # Nothing to add to one `propose` has filed this way. One filed before is recorded as it is written,
                # so its comparison does not go on showing lines as taken out that were kept.
                row.content = skills.carry_head(previous, row.content)
            content = skills.write_text(row.content, previous)
            digest = skills.version_of(content.encode())
            row.digest = digest  # What was written: line endings follow the file that was there, its head is kept.
            skills._keep(db, row.skill, row.file, digest, content)
        data.update({"from": current, "to": digest})
        event = "skill.changed"
    row.status, row.decided_by, row.decided_at, row.note = status, who.id, now(), note
    record(db, who, event, item=item.id if item else None, version=item.version_id if item else None,
           body=row.skill, data=data)
    db.flush()
    view = views(db, [row])[0]
    if status == "adopted":
        if picture:
            skills.write_bytes(row.skill, row.file, payload)
        else:
            skills.write_file(row.skill, row.file, content, exact=True)
    return view


def save(db: Session, who: Actor, name: str, files: Sequence[dict], *, note: str = "", folder: bool = False) -> dict:
    """A manager writes a skill's files straight into the library: a new skill, an edit, or an uploaded folder.

    `folder` is the last of these: a copy brought from elsewhere, written without the SKILL.md the library holds
    in view.
    """
    if not who.manages or who.via != "web":
        raise Refused("技能由管理者在网页上新建和修改", 403)
    if not re.fullmatch(NAME, name):
        raise Refused(NAME_RULE, 422)
    if not files or len(files) > MAX_SAVED:
        raise Refused(f"一次保存 1 到 {MAX_SAVED} 个文件", 422)
    note = " ".join(note.split())
    if len(note) > 500 or "\0" in note:
        raise Refused("说明最多 500 个字，不含 NUL", 422)
    _lock(db, name)
    if is_mirror(name):
        raise Refused(MIRROR, 422)
    fresh = not (skills.library() / name / skills.ENTRY).is_file()
    seen, written, unchanged = set(), [], []
    pictures = set() if fresh else {entry.casefold() for entry in skills.get(name).files if skills.image_type(entry)}
    for entry in files:
        file, content = entry.get("file", ""), entry.get("content", "")
        if file.casefold() in seen:
            raise Refused(f"{file} 出现了两次", 422)
        seen.add(file.casefold())
        encoded = entry.get("encoding", "utf-8") == "base64"
        if encoded != bool(skills.image_type(file)):
            raise Refused(f"{file or '文件'}：{PICTURE_RULE}", 422)
        if encoded:
            payload = _picture(file, content)
            path = skills.file_path(name, file)
            digest = skills.version_of(payload)
            base = skills.version_of(path.read_bytes()) if path.is_file() else None
            if base == digest:
                unchanged.append(file)
                continue
            pictures.add(file.casefold())
            written.append((file, payload, base, digest))
            continue
        if not content.strip() or "\0" in content or len(content.encode("utf-8")) > 256 * 1024:
            raise Refused(f"{file or '文件'} 须是非空的文本，不含 NUL，UTF-8 最多 256 KB", 422)
        previous, base = _current(name, file)
        if previous is not None and _lf(content) == _lf(previous):
            unchanged.append(file)
            continue
        if file == skills.ENTRY:
            if fresh:
                _check_entry(name, content)
                # A skill that just arrived waits to be sorted before Agents are offered it.
                if "status" not in skills._front_matter(_lf(content)):
                    content = skills.set_fields(content, {"status": "draft"})
            else:
                # A re-upload must not undo how the skill was filed. A folder from elsewhere, such as the copy in
                # the client repository, does not know the rest of the head either: the tags, the files a rule
                # governs, what a pack includes. An edit on the page had all of it in view, so a line taken out
                # there is meant, and only what the filing dialog manages comes back.
                content = (skills.carry_head if folder else skills.carry_fields)(previous, content)
                if _lf(content) == _lf(previous):
                    unchanged.append(file)
                    continue
        _check_edit(previous, content)
        text_ = skills.write_text(content, previous)
        digest = skills.version_of(text_.encode())
        if base is not None:
            skills._keep(db, name, file, base, previous)
        skills._keep(db, name, file, digest, text_)
        written.append((file, text_, base, digest))
    if fresh and skills.ENTRY.casefold() not in seen:
        raise Refused("新技能要带一份 SKILL.md", 422)
    if not written:
        raise Refused("和现在的内容一样，没有要保存的改动", 422)
    if len(pictures) > skills.MAX_IMAGES:
        raise Refused(f"一个技能最多带 {skills.MAX_IMAGES} 张图片，请挑最有代表性的", 422)
    record(db, who, "skill.saved", body=name, data={
        "new": fresh, "note": note, "files": [{"file": file, "from": base, "to": digest} for file, _, base, digest in written],
    })
    db.flush()
    for file, body, _, _ in written:
        if isinstance(body, bytes):
            skills.write_bytes(name, file, body)
        else:
            skills.write_file(name, file, body, exact=True)
    return {"skill": name, "new": fresh, "written": [file for file, *_ in written], "unchanged": unchanged}


def set_meta(db: Session, who: Actor, name: str, changes: dict) -> dict:
    """A manager files a skill: how widely it is used, its domain, owner, status and the work item tags it suits.

    A mirror takes these too (the sync keeps them), but its tags and description come from the client repository.
    """
    _manager(who)
    _lock(db, name)
    skill = skills.get(name)
    if skill.mirror and changes.keys() & {"tags", "description"}:
        raise Refused("镜像技能的说明和标签跟着外部仓库走，请改仓库里的原文", 422)
    fields: dict[str, str | None] = {}
    for key, value in changes.items():
        words = value if isinstance(value, list) else [value]
        if any(not isinstance(word, str) or len(word) > 400 or any(c in word for c in "\r\n\0") for word in words):
            raise Refused("每一项写成一行，最多 400 个字", 422)
        text_ = " ".join(" ".join(word.split()) for word in words).strip()
        if key == "scope" and text_ not in skills.SCOPES:
            raise Refused("档位请选：" + "、".join(skills.SCOPES.values()), 422)
        if key == "status" and text_ not in skills.STATUSES:
            raise Refused("状态请选：" + "、".join(skills.STATUSES.values()), 422)
        if key == "description" and not text_:
            raise Refused("说明不能为空：平台和 Agent 靠它判断什么时候读这个技能", 422)
        fields["for" if key == "applies" else key] = text_ or None
    previous, base = _current(name, skills.ENTRY)
    content = skills.set_fields(previous, fields)
    filed = skills._front_matter(_lf(content))
    if skills._choice(filed.get("status", ""), skills.STATUSES, "active") == "active" and skill.status == "draft":
        if not filed.get("domain") or not filed.get("scope"):
            raise Refused("启用前先定档位和领域", 422)
    if _lf(content) == _lf(previous):
        raise Refused("和现在的一样，没有要保存的改动", 422)
    digest = skills.version_of(content.encode())
    skills._keep(db, name, skills.ENTRY, base, previous)
    skills._keep(db, name, skills.ENTRY, digest, content)
    record(db, who, "skill.filed", body=name, data={"fields": {key: value or "" for key, value in fields.items()}, "from": base, "to": digest})
    db.flush()
    skills.write_file(name, skills.ENTRY, content, exact=True)
    return skills.get(name).view()


def _picture(file: str, content: str) -> bytes:
    """Decode an uploaded picture and make sure it is what its name says."""
    try:
        payload = base64.b64decode(content, validate=True)
    except (binascii.Error, ValueError):
        raise Refused(f"{file} 的 base64 内容格式无效", 422) from None
    if not payload or len(payload) > skills.MAX_IMAGE:
        raise Refused(f"{file} 须是不超过 {skills.MAX_IMAGE // 1024} KB 的图片，大图请先压缩或缩小", 422)
    if skills.sniff_image(payload) != skills.image_type(file):
        raise Refused(f"{file} 的内容和扩展名对不上，请传真正的 png、jpg、webp 或 gif", 422)
    broken = pictures.damage(payload, skills.image_type(file))
    if broken:
        raise Refused(
            f"{file} 是一张坏图：{broken}。多半是 base64 在抄写时出了错，请改用 path 让本机接入程序直接读原文件，"
            "或用命令行直接传文件", 422,
        )
    return payload


def remove(db: Session, who: Actor, name: str, file: str) -> dict:
    """A manager takes one attachment out of a skill. A text file's last content stays in the kept versions."""
    _manager(who)
    if is_mirror(name):
        raise Refused(MIRROR, 422)
    _lock(db, name)
    skill = skills.get(name)
    if file == skills.ENTRY:
        raise Refused("SKILL.md 是技能本身，不能单独删除", 422)
    path = skills.file_path(name, file)
    if file not in skill.files or not path.is_file():
        raise Refused(f"技能 {name} 没有文件 {file}", 404)
    if skills.image_type(file):
        digest = skills.version_of(path.read_bytes())
    else:
        try:
            previous, digest = skills._read_file(skill, file)
            skills._keep(db, name, file, digest, previous)
        except Refused:
            digest = None  # Not something the platform hands out, so there was nothing to keep.
    record(db, who, "skill.file_removed", body=name, data={"file": file, "from": digest})
    db.flush()
    path.unlink()
    return {"skill": name, "removed": file}


def restore(db: Session, who: Actor, name: str, file: str, version: str) -> None:
    _manager(who)
    if is_mirror(name):
        raise Refused(MIRROR, 422)
    skills.file_path(name, file)
    _lock(db, name)
    kept = db.get(SkillFileVersion, (name, file, version))
    if kept is None:
        raise Refused("没有这个技能文件版本的留底", 404)
    previous, current = _current(name, file)
    if current == version:
        raise Refused("技能文件已经是这一版", 409)
    if current is not None:
        skills._keep(db, name, file, current, previous)
    record(db, who, "skill.restored", body=name, data={"file": file, "from": current, "to": version})
    db.flush()
    skills.write_file(name, file, kept.content, exact=True)
