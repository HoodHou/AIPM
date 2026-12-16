"""The skill library: one folder per skill with a SKILL.md, read on demand instead of preloaded."""

import fnmatch
import hashlib
import logging
import os
import re
import tempfile
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import func, select, text as sql
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from hub.db import session
from hub.models import SkillFileVersion, SkillRead
from hub.people import Refused, iso

ENTRY = "SKILL.md"
MAX_FILE = 512 * 1024
MAX_FILES = 200
# Pictures a skill may carry: reference art, right-and-wrong pairs, diagrams. SVG is left out because it can hold script.
IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
MAX_IMAGE = 1024 * 1024
MAX_IMAGES = 30


# How widely a skill is used. A special one stays out of sight until a step, a work item's tags or a search asks for it.
SCOPES = {"core": "通用", "common": "常用", "special": "专项"}
# A draft waits for a manager to sort it; a retired one is kept for the record. Agents are only offered active ones.
STATUSES = {"draft": "待整理", "active": "启用", "retired": "退役"}
# What the platform keeps in a SKILL.md's front matter on a skill's behalf. `for` lists the work item tags it suits.
MANAGED = ("scope", "domain", "owner", "status", "for")


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    tags: tuple[str, ...]
    files: tuple[str, ...]
    version: str
    scope: str = "common"
    domain: str = ""
    owner: str = ""
    status: str = "active"
    applies: tuple[str, ...] = ()
    mirror: bool = False
    # A pack names the skills one kind of work starts from. Agents choose among packs, not among every skill.
    includes: tuple[str, ...] = ()
    # Parts of that work a pack wants filed as subitems of their own, so each has someone answering for it.
    separate: tuple[str, ...] = ()
    # Globs of changed files this skill has rules for. A delivery that touches one without reading the skill is told.
    paths: tuple[str, ...] = ()

    @property
    def pack(self) -> bool:
        return bool(self.includes)

    def view(self) -> dict[str, Any]:
        return {
            "pack": self.pack, "includes": list(self.includes), "separate": list(self.separate), "paths": list(self.paths),
            "name": self.name, "description": self.description, "tags": list(self.tags),
            "files": list(self.files), "version": self.version,
            "scope": self.scope, "scope_label": SCOPES[self.scope], "domain": self.domain, "owner": self.owner,
            "status": self.status, "status_label": STATUSES[self.status], "for": list(self.applies), "mirror": self.mirror,
        }


def _choice(value: str, known: dict[str, str], default: str) -> str:
    """A front matter value given as the key or as its Chinese label."""
    value = value.strip().lower()
    return value if value in known else next((key for key, label in known.items() if label == value), default)


def _words(value: str) -> tuple[str, ...]:
    return tuple(word for word in re.split(r"[\s,，、\[\]]+", value) if word)


def _phrases(value: str) -> tuple[str, ...]:
    """Entries that may hold spaces: split on commas only."""
    return tuple(dict.fromkeys(" ".join(part.split()) for part in re.split(r"[,，、;；\[\]]+", value) if part.strip()))


def _globs(value: str) -> tuple[str, ...]:
    return tuple(part.strip("\"'") for part in re.split(r"[\s,，]+", value) if part.strip("\"'"))


def set_fields(text: str, changes: dict[str, str | None]) -> str:
    """Rewrite top-level front matter keys: a value replaces or adds the line, None or "" removes it."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[0].strip() == "---" and "---" in (line.strip() for line in lines[1:]):
        end = next(at for at in range(1, len(lines)) if lines[at].strip() == "---")
        head, rest = lines[1:end], lines[end + 1:]
    else:
        head, rest = [], ["", *lines]
    pending = dict(changes)
    kept = []
    for line in head:
        key, colon, _ = line.partition(":")
        if colon and key in pending:
            value = pending.pop(key)
            if value:
                kept.append(f"{key}: {value}")
        else:
            kept.append(line)
    kept.extend(f"{key}: {value}" for key, value in pending.items() if value)
    return newline.join(["---", *kept, "---", *rest])


def carry_fields(previous: str, text: str) -> str:
    """Keep what the platform manages when a SKILL.md is replaced by a copy that does not mention it."""
    old, new = _front_matter(previous.replace("\r\n", "\n")), _front_matter(text.replace("\r\n", "\n"))
    missing = {key: value for key, value in old.items() if key in MANAGED and value and key not in new}  # In their order.
    return set_fields(text, missing) if missing else text


def carry_head(previous: str, text: str) -> str:
    """Keep each front matter line of the SKILL.md being replaced that the proposed copy does not mention.

    A proposal is written from the copy its author had. The one in the client repository names the skill and says
    what it is for, and nothing else: its tags, how it is filed, the files it governs and what a pack includes are
    only in the platform's copy. A key the proposal writes is the proposal's to decide, and writing it with no value
    takes it out. A key whose value runs over the lines below it is not one line, and is not carried.
    """
    bare = text.removeprefix("\ufeff").lstrip("\r\n")  # A mark or a blank line before the opening `---` hides the head.
    new = _front_matter(bare.replace("\r\n", "\n"))
    old = previous.replace("\r\n", "\n")
    head = (old[3:].partition("\n---")[0] if _front_matter(old) else "").splitlines()
    missing = {}
    for line, below in zip(head, head[1:] + [""]):
        key, colon, value = line.partition(":")
        if (colon and key and key == key.strip() and not key.startswith("#") and value.strip()
                and not below.startswith((" ", "\t")) and key not in new):
            missing[key] = value.strip()  # As it was written, quotes and all, and in its order.
    return set_fields(bare, missing) if missing else text


def suggest(tags: Sequence[str], listed: Sequence[str]) -> list[Skill]:
    """Active skills that say they suit one of these work item tags and are not already listed on the item.

    Packs are left out: they are offered on their own, as the thing to choose.
    """
    wanted = {tag.lower() for tag in tags if tag}
    return [
        skill for skill in catalog()
        if skill.status == "active" and not skill.pack and skill.name not in listed
        and wanted & {tag.lower() for tag in skill.applies}
    ]


def packs(tags: Sequence[str] | None = None) -> list[Skill]:
    """Active packs. Given a work item's tags and craft, only those that say they suit one of them."""
    found = [skill for skill in catalog() if skill.status == "active" and skill.pack]
    if tags is None:
        return found
    wanted = {tag.lower() for tag in tags if tag}
    return [skill for skill in found if wanted & {tag.lower() for tag in skill.applies}]


def pack_view(pack: Skill, known: dict[str, Skill] | None = None) -> dict[str, Any]:
    """A pack as an Agent is shown it: what it is for and what to read first."""
    known = known if known is not None else {skill.name: skill for skill in catalog()}
    return {
        "name": pack.name, "description": pack.description, "for": list(pack.applies),
        "includes": [
            {"name": name, "description": known[name].description if name in known else "",
             "available": name in known and known[name].status == "active"}
            for name in pack.includes
        ],
        "separate": list(pack.separate),
    }


def packed(found: Sequence[Skill] | None = None) -> dict[str, list[str]]:
    """For each skill an active pack starts from, the packs that name it."""
    held: dict[str, list[str]] = {}
    for pack in found if found is not None else packs():
        for name in pack.includes:
            held.setdefault(name, []).append(pack.name)
    return held


@lru_cache(maxsize=512)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Translate a POSIX path glob (supporting `**`, `*`, `?`, `[...]`) into a full-match regex (Python 3.12+)."""
    parts = [part for part in pattern.lstrip("/").split("/") if part]
    regex = ["^"]
    for idx, part in enumerate(parts):
        last = idx == len(parts) - 1
        if part == "**":
            if last:
                regex.append(".*" if idx == 0 else "(?:/.*)?")
            else:
                regex.append("(?:[^/]+/)*" if idx == 0 else "(?:/[^/]+)*")
            continue
        if idx > 0 and parts[idx - 1] != "**":
            regex.append("/")
        elif idx > 0 and parts[idx - 1] == "**" and idx > 1:
            regex.append("/")
        seg = []
        i, n = 0, len(part)
        while i < n:
            ch = part[i]
            if ch == "*":
                seg.append("[^/]*")
            elif ch == "?":
                seg.append("[^/]")
            elif ch == "[":
                j = i + 1
                if j < n and part[j] in ("!", "^"):
                    j += 1
                if j < n and part[j] == "]":
                    j += 1
                while j < n and part[j] != "]":
                    j += 1
                if j >= n:
                    seg.append(r"\[")
                else:
                    body = part[i + 1:j]
                    if body.startswith("!"):
                        body = "^" + body[1:]
                    seg.append(f"[{body}]")
                    i = j
            else:
                seg.append(re.escape(ch))
            i += 1
        regex.append("".join(seg))
    regex.append("$")
    return re.compile("".join(regex))


def _fits(path: str, glob: str) -> bool:
    """`**` crosses folders. A glob without a slash is matched against the file name, wherever the file is."""
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    path = path.lstrip("/")
    glob = glob.replace("\\", "/")
    if not path or not glob:
        return False
    if "/" not in glob:
        return fnmatch.fnmatchcase(PurePosixPath(path).name, glob)
    return _compile_glob(glob).match(path) is not None


def touched(files: Sequence[str], known: Sequence[Skill] | None = None) -> dict[str, list[str]]:
    """Active skills whose `paths` cover one of these changed files, each with the files that brought it up."""
    hit: dict[str, list[str]] = {}
    for skill in known if known is not None else catalog():
        if skill.status != "active" or not skill.paths:
            continue
        matched = [file for file in files if any(_fits(file, glob) for glob in skill.paths)]
        if matched:
            hit[skill.name] = matched[:3]
    return hit


def core(listed: Sequence[str]) -> list[Skill]:
    """Active skills every piece of work goes by, apart from those already listed on the item."""
    return [
        skill for skill in catalog()
        if skill.status == "active" and skill.scope == "core" and skill.name not in listed
    ]


def library() -> Path:
    return Path(os.environ.get("AIPM_SKILLS_DIR") or Path(__file__).resolve().parent.parent / "skills")


def version_of(payload: bytes) -> str:
    """A file's version is a short fingerprint of its content. A skill's version is that of its SKILL.md."""
    return hashlib.sha256(payload).hexdigest()[:12]


def _front_matter(text: str) -> dict[str, str]:
    """Top-level `key: value` lines between the opening and closing `---`."""
    if not text.startswith("---"):
        return {}
    head, closed, _ = text[3:].partition("\n---")
    if not closed:
        return {}
    fields = {}
    for line in head.splitlines():
        key, colon, value = line.partition(":")
        if colon and key and key == key.strip() and not key.startswith("#"):
            fields[key] = value.strip().strip("\"'")
    return fields


def _files(folder: Path) -> list[Path]:
    found = []
    for root, directories, files in folder.walk():
        directories[:] = [name for name in directories if not name.startswith(".") and not (root / name).is_junction()]
        for name in files:
            path = root / name
            if not name.startswith(".") and path.is_file() and path.resolve().is_relative_to(folder):
                found.append(path)
    return sorted(found, key=lambda path: (path != folder / ENTRY, path))[:MAX_FILES]


def _describe(folder: Path) -> Skill | None:
    try:
        folder = library().resolve() / folder.name
        entry_path = (folder / ENTRY).resolve()
        if folder.resolve() != folder or not entry_path.is_relative_to(folder):
            return None
        entry = entry_path.read_bytes()
        fields = _front_matter(entry.decode("utf-8"))
        files = _files(folder)
    except (OSError, RuntimeError, UnicodeDecodeError):
        return None
    names = [path.relative_to(folder).as_posix() for path in files]
    names.sort(key=lambda name: (name != ENTRY, name))
    return Skill(
        folder.name, fields.get("description", ""), _words(fields.get("tags", "")), tuple(names), version_of(entry),
        scope=_choice(fields.get("scope", ""), SCOPES, "common"), domain=fields.get("domain", ""),
        owner=fields.get("owner", ""), status=_choice(fields.get("status", ""), STATUSES, "active"),
        applies=_words(fields.get("for", "")), mirror=bool(fields.get("source")),
        # A pack does not start from itself.
        includes=tuple(dict.fromkeys(name for name in _words(fields.get("includes", "")) if name != folder.name)),
        separate=_phrases(fields.get("separate", "")), paths=_globs(fields.get("paths", "")),
    )


def catalog() -> list[Skill]:
    try:
        folders = sorted(path for path in library().iterdir() if path.is_dir() and not path.name.startswith("."))
    except OSError:
        return []
    return [skill for skill in map(_describe, folders) if skill is not None]


def find(query: str = "", tag: str = "") -> list[Skill]:
    """Skills whose name, description or tags contain every word of the query."""
    words = query.lower().split()
    tag = tag.strip().lower()
    found = []
    for skill in catalog():
        haystack = " ".join((skill.name, skill.description, skill.domain, *skill.tags, *skill.applies)).lower()
        if all(word in haystack for word in words) and (not tag or tag in (t.lower() for t in skill.tags)):
            found.append(skill)
    return found


def get(name: str) -> Skill:
    folder = library() / name
    known = name and name == Path(name).name and not name.startswith(".") and folder.is_dir()
    skill = _describe(folder) if known else None
    if skill is None:
        available = "、".join(skill.name for skill in catalog()) or "（技能库是空的）"
        raise Refused(f"没有技能 {name}。现有：{available}", 404)
    return skill


def read(name: str, file: str = ENTRY) -> tuple[Skill, str, str]:
    """Return the skill, the text of one of its files, and the version of that file."""
    skill = get(name)
    content, digest = _read_file(skill, file)
    return skill, content, digest


def _read_file(skill: Skill, file: str) -> tuple[str, str]:
    folder = library().resolve() / skill.name
    if file not in skill.files or not (path := (folder / file).resolve()).is_relative_to(folder):
        raise Refused(f"技能 {skill.name} 没有文件 {file}。可读：{'、'.join(skill.files)}", 404)
    with path.open("rb") as source:
        payload = source.read(MAX_FILE + 1)
    if len(payload) > MAX_FILE:
        raise Refused(f"{file} 超过 {MAX_FILE // 1024} KB，不通过平台下发", 413)
    if b"\x00" in payload:
        raise Refused(f"{file} 不是文本文件，不通过平台下发", 415)
    try:
        return payload.decode("utf-8"), version_of(payload)
    except UnicodeDecodeError:
        raise Refused(f"{file} 不是文本文件，不通过平台下发", 415) from None


def image_type(file: str) -> str | None:
    """The media type a file name promises, or None when it is not a picture the library carries."""
    return IMAGES.get(Path(file).suffix.lower())


def sniff_image(payload: bytes) -> str | None:
    """What the bytes actually are, judged by their signature."""
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return "image/webp"
    return None


def read_image(name: str, file: str) -> tuple[Skill, bytes, str, str]:
    """Return the skill, a picture's bytes, its media type and its version."""
    skill = get(name)
    folder = library().resolve() / skill.name
    kind = image_type(file)
    if kind is None or file not in skill.files or not (path := (folder / file).resolve()).is_relative_to(folder):
        pictures = "、".join(entry for entry in skill.files if image_type(entry)) or "（没有图片）"
        raise Refused(f"技能 {skill.name} 没有图片 {file}。现有：{pictures}", 404)
    with path.open("rb") as source:
        payload = source.read(MAX_IMAGE + 1)
    if len(payload) > MAX_IMAGE:
        raise Refused(f"{file} 超过 {MAX_IMAGE // 1024} KB，不通过平台下发", 413)
    if sniff_image(payload) != kind:
        raise Refused(f"{file} 的内容不是它扩展名说的那种图片，不通过平台下发", 415)
    return skill, payload, kind, version_of(payload)


_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", re.I)


def file_path(name: str, file: str) -> Path:
    """Validate every component before resolving or creating anything in the library."""
    parts = file.split("/")
    if len(file) > 200 or len(parts) > 4 or "/" in name:
        raise Refused("文件须用相对路径，最多 4 层、200 个字符", 422)
    path = library().resolve()
    for part in (name, *parts):
        if (not part or part.startswith(".") or part.endswith((".", " ")) or _DEVICE.fullmatch(part)
                or any(c in '\\:<>"|?*' or unicodedata.category(c) == "Cc" for c in part)):
            raise Refused("请使用安全的相对路径，避开隐藏文件、保留名和特殊字符", 422)
        if path.exists() and not path.is_dir():
            raise Refused("文件的上级路径必须是目录", 422)
        path = path / part
        if path.is_symlink() or path.is_junction():
            raise Refused("技能路径不能经过符号链接或目录联接", 422)
    return path


def write_text(content: str, previous: str | None) -> str:
    """Choose the on-disk representation before recording its fingerprint."""
    content = content.removeprefix("\ufeff")
    if previous is None:
        return content.replace("\r\n", "\n").replace("\r", "\n")
    if "\r\n" in previous and "\r" not in content:
        return content.replace("\n", "\r\n")
    return content


def write_file(skill: str, file: str, content: str, *, exact: bool = False) -> str:
    path = file_path(skill, file)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not exact:
        previous = path.read_bytes().decode("utf-8") if path.exists() else None
        content = write_text(content, previous)
    return write_bytes(skill, file, content.encode("utf-8"))


def write_bytes(skill: str, file: str, payload: bytes) -> str:
    path = file_path(skill, file)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".", delete=False)
    temporary = Path(pending.name)
    try:
        with pending:
            pending.write(payload)
        for attempt in range(4):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.025 * (attempt + 1))
    finally:
        temporary.unlink(missing_ok=True)
    return version_of(payload)


def _keep(db: Session, name: str, file: str, digest: str, content: str) -> None:
    """Keep this version unless it is kept already. A viewer's transaction is read-only, and PostgreSQL refuses
    even an insert that would change nothing there: the viewer reads what is on disk, the next writer keeps it."""
    if db.get(SkillFileVersion, (name, file, digest)) is not None:
        return
    if db.scalar(sql("SHOW transaction_read_only")) == "on":
        return
    db.execute(insert(SkillFileVersion).values(
        skill=name, file=file, digest=digest, content=content,
    ).on_conflict_do_nothing())


def keep_library() -> None:
    """Keep the current text of each file the platform can hand out."""
    for skill in catalog():
        with session() as db:
            for file in skill.files:
                try:
                    content, digest = _read_file(skill, file)
                except Refused:
                    continue  # Too large or not text: the platform does not hand it out, so there is nothing to keep.
                except (OSError, RuntimeError) as error:
                    logging.getLogger(__name__).warning("未能保存技能文件 %s/%s：%s", skill.name, file, error)
                    continue
                _keep(db, skill.name, file, digest, content)


def read_version(
    db: Session, name: str, file: str, version: str | None,
) -> tuple[Skill | None, str, str, str | None]:
    """Return current skill metadata, requested text and digest, and the digest currently on disk."""
    if version is None:
        skill, content, digest = read(name, file)
        _keep(db, name, file, digest, content)
        return skill, content, digest, digest

    kept = db.get(SkillFileVersion, (name, file, version))
    if kept is None:
        raise Refused(f"技能文件 {name}/{file} 没有 {version} 这一版的留底", 404)
    skill = None
    current_digest = None
    try:
        skill = get(name)
        _, current_digest = _read_file(skill, file)
    except (Refused, OSError, RuntimeError):
        pass  # A removed or unreadable file still has a readable history.
    return skill, kept.content, kept.digest, current_digest


def file_versions(db: Session, name: str, file: str, current_digest: str | None) -> list[dict[str, Any]]:
    counts = select(SkillRead.digest, func.count().label("reads")).where(
        SkillRead.skill == name, SkillRead.file == file,
    ).group_by(SkillRead.digest).subquery()
    rows = db.execute(
        select(SkillFileVersion.digest, SkillFileVersion.first_seen, func.coalesce(counts.c.reads, 0))
        .outerjoin(counts, counts.c.digest == SkillFileVersion.digest)
        .where(SkillFileVersion.skill == name, SkillFileVersion.file == file)
        .order_by(SkillFileVersion.first_seen.desc(), SkillFileVersion.digest).limit(20)
    )
    return [
        {"version": digest, "first_seen": iso(first_seen), "current": digest == current_digest, "reads": reads}
        for digest, first_seen, reads in rows
    ]
