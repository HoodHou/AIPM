"""Tables behind planning: who works on what, in which version, and what happened."""

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Date, DateTime, ForeignKey, Identity, Integer, Text, UniqueConstraint, false, func,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# A viewer can read everything and change nothing: for a bot that answers questions about the work.
MEMBER_ROLES = ("admin", "manager", "member", "viewer")
VERSION_KINDS = ("release", "hotfix", "test", "unversioned")
VERSION_FLOW = ("planning", "developing", "frozen", "accepting", "released", "reviewed")
VERSION_PAUSED = ("blocked", "shelved", "dropped")
VERSION_STATUSES = (*VERSION_FLOW, *VERSION_PAUSED)
ITEM_STATUSES = ("draft", "todo", "doing", "checking", "reviewing", "done", "live", "shelved", "dropped")
LESSON_STATUSES = ("open", "adopted", "dismissed")
ATTACHMENT_KINDS = ("diff", "markdown", "text", "image", "binary")
TAG_COLORS = ("red", "amber", "blue", "violet", "teal", "green", "slate")


class Base(DeclarativeBase):
    pass


def _moment(**options) -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), **options)


def _later() -> Mapped[datetime | None]:
    return mapped_column(DateTime(timezone=True))


class Member(Base):
    __tablename__ = "members"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, server_default=true())
    appearance: Mapped[dict[str, str]] = mapped_column(JSONB, server_default="{}")
    created_at: Mapped[datetime] = _moment()


class MemberToken(Base):
    """Only the SHA-256 of a personal token is stored."""

    __tablename__ = "member_tokens"

    digest: Mapped[str] = mapped_column(Text, primary_key=True)
    member_id: Mapped[str] = mapped_column(ForeignKey("members.id"))
    label: Mapped[str] = mapped_column(Text, server_default="")
    created_at: Mapped[datetime] = _moment()
    revoked_at: Mapped[datetime | None] = _later()


class AgentConnection(Base):
    """An Agent a member has reached the platform with, from one machine. One row for each of the three together."""

    __tablename__ = "agent_connections"
    __table_args__ = (UniqueConstraint("member_id", "agent", "machine", name="agent_connections_one"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    member_id: Mapped[str] = mapped_column(ForeignKey("members.id"))
    agent: Mapped[str] = mapped_column(Text)
    version: Mapped[str] = mapped_column(Text, server_default="")
    machine: Mapped[str] = mapped_column(Text, server_default="")
    # The bridge it came through, as `aipm/0.5.3`. Empty when the Agent connects to the platform directly.
    client: Mapped[str] = mapped_column(Text, server_default="")
    first_seen: Mapped[datetime] = _moment()
    last_seen: Mapped[datetime] = _moment()


class Version(Base):
    __tablename__ = "release_versions"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    label: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    batch: Mapped[str] = mapped_column(Text, server_default="")
    starts_on: Mapped[date | None] = mapped_column(Date)
    freezes_at: Mapped[datetime | None] = _later()
    planned_on: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(Text, server_default="planning")
    status_reason: Mapped[str] = mapped_column(Text, server_default="")
    previous_status: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str] = mapped_column(Text, server_default="")
    # Whether it is listed on the schedule panels. Managers take a version off to keep the schedule to what ships.
    scheduled: Mapped[bool] = mapped_column(Boolean, server_default=true())
    released_at: Mapped[datetime | None] = _later()
    created_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    created_at: Mapped[datetime] = _moment()


class WorkItem(Base):
    __tablename__ = "work_items"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    version_id: Mapped[str | None] = mapped_column(ForeignKey("release_versions.id"))
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("work_items.id"))
    assignee: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    starts_on: Mapped[date | None] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(Text, server_default="")
    goal: Mapped[str] = mapped_column(Text, server_default="")
    inputs: Mapped[str] = mapped_column(Text, server_default="")
    deliverables: Mapped[str] = mapped_column(Text, server_default="")
    acceptance: Mapped[str] = mapped_column(Text, server_default="")
    # Free text from before pipelines existed. The column keeps its first name, `pipeline`.
    pipeline_notes: Mapped[str] = mapped_column("pipeline", Text, server_default="")
    skills: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    checks: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    tags: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    # Member ids. When any are named, the delivery is theirs to review and one of them is enough; else any manager's.
    reviewers: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    status: Mapped[str] = mapped_column(Text, server_default="todo")
    blocker: Mapped[str] = mapped_column(Text, server_default="")
    # A manager ticks finished items into the release list; only those go live with the version.
    selected_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    selected_at: Mapped[datetime | None] = _later()
    # A parent carries the pipeline it was given. A subitem made from one of its steps carries the step number too.
    pipeline_id: Mapped[str | None] = mapped_column(ForeignKey("pipelines.id"))
    pipeline_step: Mapped[int | None] = mapped_column(Integer)
    pipeline_revision: Mapped[int | None] = mapped_column(Integer)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    created_at: Mapped[datetime] = _moment()
    updated_at: Mapped[datetime] = _moment(onupdate=func.now())


class Pipeline(Base):
    """A reusable production flow. Giving it to a work item makes one subitem per step, in order."""

    __tablename__ = "pipelines"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, server_default="")
    description: Mapped[str] = mapped_column(Text, server_default="")
    # Each step: name, kind, goal, deliverables, acceptance, skills, checks, after (numbers of earlier steps).
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default="[]")
    active: Mapped[bool] = mapped_column(Boolean, server_default=true())
    is_default: Mapped[bool] = mapped_column(Boolean, server_default=false())
    revision: Mapped[int] = mapped_column(Integer, server_default="1")
    created_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    created_at: Mapped[datetime] = _moment()
    updated_at: Mapped[datetime] = _moment(onupdate=func.now())


class PipelineVersion(Base):
    __tablename__ = "pipeline_versions"

    pipeline_id: Mapped[str] = mapped_column(ForeignKey("pipelines.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    saved_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    saved_at: Mapped[datetime] = _moment()
    note: Mapped[str] = mapped_column(Text, server_default="")


class Dependency(Base):
    """`item_id` waits for `depends_on_id`."""

    __tablename__ = "work_item_dependencies"

    item_id: Mapped[str] = mapped_column(ForeignKey("work_items.id"), primary_key=True)
    depends_on_id: Mapped[str] = mapped_column(ForeignKey("work_items.id"), primary_key=True)


class Claim(Base):
    """One person's Agent session working an item. At most one claim per item is open."""

    __tablename__ = "work_claims"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("work_items.id"))
    member_id: Mapped[str] = mapped_column(ForeignKey("members.id"))
    agent: Mapped[str] = mapped_column(Text, server_default="")
    machine: Mapped[str] = mapped_column(Text, server_default="")
    session: Mapped[str] = mapped_column(Text, server_default="")
    started_at: Mapped[datetime] = _moment()
    ended_at: Mapped[datetime | None] = _later()
    outcome: Mapped[str] = mapped_column(Text, server_default="")


class Revision(Base):
    """A VCS revision (SVN number or Git commit SHA) delivered for a work item."""

    __tablename__ = "work_item_revisions"

    item_id: Mapped[str] = mapped_column(ForeignKey("work_items.id"), primary_key=True)
    revision: Mapped[str] = mapped_column(Text, primary_key=True)
    added_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    added_at: Mapped[datetime] = _moment()


class SvnCommit(Base):
    """An SVN dev commit and the result of reading the work item numbers in its message."""

    __tablename__ = "svn_commits"

    revision: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    author: Mapped[str] = mapped_column(Text, server_default="")
    committed_at: Mapped[datetime | None] = _later()
    message: Mapped[str] = mapped_column(Text, server_default="")
    files: Mapped[int] = mapped_column(Integer, server_default="0")
    mentions: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    note: Mapped[str] = mapped_column(Text, server_default="")
    ignored_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    ignored_at: Mapped[datetime | None] = _later()
    seen_at: Mapped[datetime] = _moment()


class GitCommit(Base):
    """A Git dev commit (SHA-1 or SHA-256) and the result of reading work item numbers in its message."""

    __tablename__ = "git_commits"

    sha: Mapped[str] = mapped_column(Text, primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False)
    author: Mapped[str] = mapped_column(Text, server_default="")
    committed_at: Mapped[datetime | None] = _later()
    message: Mapped[str] = mapped_column(Text, server_default="")
    files: Mapped[int] = mapped_column(Integer, server_default="0")
    mentions: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    note: Mapped[str] = mapped_column(Text, server_default="")
    ignored_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    ignored_at: Mapped[datetime | None] = _later()
    seen_at: Mapped[datetime] = _moment()


class Event(Base):
    """Append-only record of every change: who, through which entrance, to what."""

    __tablename__ = "work_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = _moment()
    actor: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    via: Mapped[str] = mapped_column(Text)
    agent: Mapped[str] = mapped_column(Text, server_default="")
    kind: Mapped[str] = mapped_column(Text)
    item_id: Mapped[str | None] = mapped_column(ForeignKey("work_items.id"))
    version_id: Mapped[str | None] = mapped_column(ForeignKey("release_versions.id"))
    body: Mapped[str] = mapped_column(Text, server_default="")
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")


class Lesson(Base):
    """Advice from a work item, kept with the step name it had when the advice was given."""

    __tablename__ = "work_lessons"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    at: Mapped[datetime] = _moment()
    item_id: Mapped[str] = mapped_column(ForeignKey("work_items.id"))
    pipeline_id: Mapped[str | None] = mapped_column(ForeignKey("pipelines.id"))
    step_name: Mapped[str] = mapped_column(Text, server_default="")
    author: Mapped[str] = mapped_column(ForeignKey("members.id"))
    via: Mapped[str] = mapped_column(Text)
    agent: Mapped[str] = mapped_column(Text, server_default="")
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="open")
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    decided_at: Mapped[datetime | None] = _later()


class SkillRead(Base):
    """Which version of a skill was read, by whom, for which work item."""

    __tablename__ = "skill_reads"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = _moment()
    member_id: Mapped[str] = mapped_column(ForeignKey("members.id"))
    skill: Mapped[str] = mapped_column(Text)
    file: Mapped[str] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(Text)
    item_id: Mapped[str | None] = mapped_column(ForeignKey("work_items.id"))


class SkillChange(Base):
    __tablename__ = "skill_changes"
    __table_args__ = (CheckConstraint("status IN ('open', 'adopted', 'dismissed', 'superseded')"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    at: Mapped[datetime] = _moment()
    item_id: Mapped[str | None] = mapped_column(ForeignKey("work_items.id"), index=True)  # None: filed on no work item.
    skill: Mapped[str] = mapped_column(Text)
    file: Mapped[str] = mapped_column(Text)
    base_digest: Mapped[str | None] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    author: Mapped[str] = mapped_column(ForeignKey("members.id"))
    via: Mapped[str] = mapped_column(Text)
    agent: Mapped[str] = mapped_column(Text, server_default="")
    status: Mapped[str] = mapped_column(Text, server_default="open", index=True)
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    decided_at: Mapped[datetime | None] = _later()
    note: Mapped[str] = mapped_column(Text, server_default="")


class SkillFileVersion(Base):
    __tablename__ = "skill_file_versions"

    skill: Mapped[str] = mapped_column(Text, primary_key=True)
    file: Mapped[str] = mapped_column(Text, primary_key=True)
    digest: Mapped[str] = mapped_column(Text, primary_key=True)
    content: Mapped[str] = mapped_column(Text)
    first_seen: Mapped[datetime] = _moment()


class Attachment(Base):
    """Remote file/diff/markdown attachments on a work item; kept until 7 days after task archival."""

    __tablename__ = "work_attachments"
    __table_args__ = (CheckConstraint("kind IN ('diff', 'markdown', 'text', 'image', 'binary')"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("work_items.id"), index=True)
    filename: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(Text, server_default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(Text)
    storage_path: Mapped[str] = mapped_column(Text)
    note: Mapped[str] = mapped_column(Text, server_default="")
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    uploaded_by: Mapped[str] = mapped_column(ForeignKey("members.id"))
    via: Mapped[str] = mapped_column(Text)
    agent: Mapped[str] = mapped_column(Text, server_default="")
    created_at: Mapped[datetime] = _moment()
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class Tag(Base):
    """Named, colored label that can be bound to work items and used for filtering."""

    __tablename__ = "work_tags"
    __table_args__ = (CheckConstraint("color IN ('red', 'amber', 'blue', 'violet', 'teal', 'green', 'slate')", name="valid_tag_color"),)

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    color: Mapped[str] = mapped_column(Text, server_default="slate")
    category: Mapped[str] = mapped_column(Text, server_default="")
    created_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    created_at: Mapped[datetime] = _moment()
