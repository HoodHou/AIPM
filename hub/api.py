"""JSON API behind the web workspace. Each request acts as the person whose token it carries."""

import base64
from dataclasses import replace
from datetime import date
import json
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from hub import (
    attachments, commits, diffs, learning, merging, people, pipelines, planning, releases, skill_changes, skill_library,
    skills, svn, uploads, vcs,
)
from hub.models import SkillChange
from hub.skill_changes import SkillChangeIn
from hub.people import Actor, Identify, Refused, acting
from hub.planning import ProcessIn, Subitem
from hub.tools import sent_by_bridge

VersionKind = Literal["release", "hotfix", "test", "unversioned"]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MemberIn(Body):
    id: str
    name: str = ""
    role: str = "member"


class MemberChange(Body):
    name: str | None = None
    role: str | None = None
    active: bool | None = None


class TokenIn(Body):
    label: str = ""


class AppearanceChange(Body):
    theme: Literal["system", "light", "dark"] = "system"
    density: Literal["normal", "compact"] = "normal"
    sidebar: Literal["auto", "labels", "icons"] = "auto"
    motion: Literal["subtle", "off"] = "subtle"
    accent: Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$", max_length=7)] = "#303030"
    tint: Literal["neutral", "soft", "strong"] = "soft"


class VersionIn(Body):
    label: str
    kind: VersionKind
    batch: str = ""
    starts_on: date | None = None
    freezes_at: planning.FreezeMoment | None = None
    planned_on: date | None = None
    notes: str = ""
    scheduled: bool = True


class VersionChange(Body):
    label: str | None = None
    kind: VersionKind | None = None
    batch: str | None = None
    starts_on: date | None = None
    freezes_at: planning.FreezeMoment | None = None
    planned_on: date | None = None
    notes: str | None = None
    scheduled: bool | None = None
    status: str | None = None
    reason: str | None = None


class ItemIn(Body):
    title: str
    version_id: str | None = None
    parent_id: str | None = None
    assignee: str | None = None
    starts_on: date | None = None
    kind: str = ""
    goal: str = ""
    inputs: str = ""
    deliverables: str = ""
    acceptance: str = ""
    pipeline_notes: str = ""
    skills: list[str] = []
    checks: list[str] = []
    tags: list[str] = []
    reviewers: list[str] = []
    depends_on: list[str] = []
    draft: bool = False
    pipeline: str | None = None  # The pipeline whose steps become this item's subitems.
    pipeline_assignees: dict[str, str] = {}  # Step number to the member who does that step.


class ItemChange(Body):
    title: str | None = None
    version_id: str | None = None
    parent_id: str | None = None
    assignee: str | None = None
    starts_on: date | None = None
    kind: str | None = None
    goal: str | None = None
    inputs: str | None = None
    deliverables: str | None = None
    acceptance: str | None = None
    pipeline_notes: str | None = None
    skills: list[str] | None = None
    checks: list[str] | None = None
    tags: list[str] | None = None
    reviewers: list[str] | None = None
    depends_on: list[str] | None = None


class ClaimIn(Body):
    agent: str = ""
    machine: str = ""
    session: str = ""


class HandoverIn(Body):
    to: str
    note: str
    diff: str = ""


class LessonsIn(Body):
    lessons: list[str]


class LessonDecision(Body):
    status: str


class ProgressIn(Body):
    note: str = ""
    blocker: str | None = None
    revisions: list[str] = []
    lessons: list[str] = []
    diff: str = ""


class SubmitIn(Body):
    summary: str
    changes: str = ""
    revisions: list[str] = []
    lessons: list[str] = []
    skill_changes: list[SkillChangeIn] | None = None
    diff: str = ""


class DiffIn(Body):
    diff: str
    note: str = ""
    filename: str = ""


class SkillRestore(Body):
    file: str = skills.ENTRY
    version: str


class SkillFileIn(Body):
    file: str = skills.ENTRY
    content: str
    encoding: Literal["utf-8", "base64"] = "utf-8"  # base64 carries a picture.


class SkillProposal(Body):
    changes: list[SkillChangeIn] = Field(min_length=1, max_length=skill_changes.MAX_PROPOSED)


class SkillSave(Body):
    files: list[SkillFileIn]
    note: str = ""


class SkillMeta(Body):
    """How a skill is filed. A field left out stays as it is; an empty string clears it."""

    scope: str | None = None
    domain: str | None = None
    owner: str | None = None
    status: str | None = None
    applies: list[str] | None = None
    tags: list[str] | None = None
    description: str | None = None


class RevisionsIn(Body):
    revisions: list[str]


class CommitLink(Body):
    item: str


class IgnoreThrough(Body):
    through: int | str


class Note(Body):
    note: str = ""


class PipelineRestore(Body):
    revision: int
    note: str | None = None


class Reason(Body):
    reason: str = ""


class Comment(Body):
    body: str


class BreakdownIn(Body):
    items: list[Subitem]
    note: str = ""


class TagIn(Body):
    name: str
    color: str = "slate"
    category: str = ""


class TagChange(Body):
    name: str | None = None
    color: str | None = None
    category: str | None = None


def build(identify: Identify) -> APIRouter:
    def signed_in(request: Request) -> Actor:
        who = identify(request.headers.get("authorization"))
        if who is None:
            raise HTTPException(401, "需要有效的个人令牌", headers={"WWW-Authenticate": "Bearer"})
        return who

    Who = Annotated[Actor, Depends(signed_in)]
    router = APIRouter(prefix="/api/v1")

    @router.get("/me")
    def me(who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return people.me(db, who)

    @router.get("/overview")
    def overview(who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return {**planning.overview(db, who), "handoffs": planning.recent_handoffs(db, who)}

    @router.patch("/me/appearance")
    def set_appearance(body: AppearanceChange, who: Who) -> dict[str, str]:
        with acting(who) as db:
            return people.set_appearance(db, who, body.model_dump(exclude_unset=True))

    @router.get("/events")
    def events(
        who: Who, item: str | None = None, version: str | None = None, actor: str | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        with acting(who) as db:
            return planning.events(db, item=item, version=version, actor=actor, limit=limit)

    # ---- people

    @router.get("/workload")
    def workload(who: Who) -> list[dict[str, Any]]:
        with acting(who) as db:
            return planning.workload(db)

    @router.get("/members")
    def members(who: Who) -> list[dict[str, Any]]:
        with acting(who) as db:
            try:
                latest = str(releases.read_release()[1]["version"])
            except HTTPException:
                latest = ""  # The client file is not there to read: nothing to compare against.
            return people.members(db, latest)

    @router.post("/members", status_code=201)
    def add_member(body: MemberIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return people.add_member(db, who, **body.model_dump())

    @router.patch("/members/{member_id}")
    def change_member(member_id: str, body: MemberChange, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return people.change_member(db, who, member_id, body.model_dump(exclude_unset=True))

    @router.get("/members/{member_id}/tokens")
    def tokens(member_id: str, who: Who) -> list[dict[str, Any]]:
        with acting(who) as db:
            return people.tokens(db, who, member_id)

    @router.post("/members/{member_id}/tokens", status_code=201)
    def issue_token(member_id: str, body: TokenIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return people.issue_token(db, who, member_id, label=body.label)

    @router.delete("/members/{member_id}/tokens/{digest}")
    def revoke_token(member_id: str, digest: str, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return people.revoke_token(db, who, member_id, digest)

    # ---- versions

    @router.get("/versions")
    def versions(who: Who) -> list[dict[str, Any]]:
        with acting(who) as db:
            return planning.list_versions(db)

    @router.post("/versions", status_code=201)
    def create_version(body: VersionIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.create_version(db, who, **body.model_dump())

    @router.get("/versions/{version_id}")
    def version(version_id: str, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.version_detail(db, version_id)

    @router.get("/versions/{version_id}/merge-list")
    def merge_list(version_id: str, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            wanted = merging.selected_revisions(db, version_id)
        seen = merging.look(vcs.active(), wanted)
        with acting(who) as db:
            return merging.merge_list(db, version_id, seen)

    @router.patch("/versions/{version_id}")
    def update_version(version_id: str, body: VersionChange, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.update_version(db, who, version_id, body.model_dump(exclude_unset=True))

    @router.post("/versions/{version_id}/release")
    def release_version(version_id: str, body: Note, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.release_version(db, who, version_id, notes=body.note)

    # ---- dev commits

    @router.get("/commits")
    def find_commits(
        who: Who, state: str = "unlinked", author: str = "", q: str = "", limit: int = 50, force: bool = False,
    ) -> dict[str, Any]:
        if force:
            commits.scan()
        else:
            commits.refresh()
        with acting(who) as db:
            return commits.listing(db, state=state, author=author, query=q, limit=limit)

    @router.post("/commits/{revision}/link")
    def link_commit(revision: str, body: CommitLink, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return commits.link(db, who, revision, body.item)

    @router.post("/commits/{revision}/ignore")
    def ignore_commit(revision: str, who: Who, body: Body | None = None) -> dict[str, Any]:
        with acting(who) as db:
            return commits.ignore(db, who, revision)

    @router.post("/commits/{revision}/restore")
    def restore_commit(revision: str, who: Who, body: Body | None = None) -> dict[str, Any]:
        with acting(who) as db:
            return commits.restore(db, who, revision)

    @router.post("/commits/ignore")
    def ignore_through(body: IgnoreThrough, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return commits.ignore_through(db, who, body.through)

    # ---- pipeline versions

    @router.get("/pipelines/{pipeline_id}/versions/{revision}")
    def pipeline_version(pipeline_id: str, revision: int, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return pipelines.detail(db, pipeline_id, revision=revision)

    @router.post("/pipelines/{pipeline_id}/restore")
    def restore_pipeline(pipeline_id: str, body: PipelineRestore, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return pipelines.save(db, who, pipeline=pipeline_id, restore=body.revision, note=body.note)

    # ---- tags

    @router.get("/tags")
    def tags(who: Who) -> list[dict[str, Any]]:
        with acting(who) as db:
            return planning.list_tags(db)

    @router.post("/tags", status_code=201)
    def create_tag(body: TagIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.create_tag(db, who, **body.model_dump())

    @router.patch("/tags/{tag_name:path}")
    def update_tag(tag_name: str, body: TagChange, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.update_tag(db, who, tag_name, body.model_dump(exclude_unset=True))

    @router.delete("/tags/{tag_name:path}")
    def delete_tag(tag_name: str, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.delete_tag(db, who, tag_name)

    # ---- work items

    @router.get("/items")
    def items(
        who: Who, mine: bool = False, assignee: str | None = None,
        status: Annotated[list[str] | None, Query()] = None, version: str | None = None,
        parent: str | None = None,
        tag: Annotated[list[str] | None, Query()] = None,
        tag_mode: Literal["any", "all"] = "any",
        kind: str | None = None,
        flag: Annotated[list[str] | None, Query()] = None,
        sort: Literal["id", "updated", "starts_on", "status"] = "id",
        blocked: bool = False,
        order: Literal["id", "updated", "start"] | None = None,
        q: str | None = None, limit: int = 200,
    ) -> list[dict[str, Any]]:
        with acting(who) as db:
            return planning.find_items(
                db, who, mine=mine, assignee=assignee, status=status,
                version=version, parent=parent, tags=tag, tag_mode=tag_mode,
                kind=kind, flags=flag, sort=sort, blocked=blocked, order=order,
                query=q, limit=limit,
            )

    @router.get("/issues")
    def issues(who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.review_issues(db)

    @router.post("/items", status_code=201)
    def create_item(body: ItemIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return pipelines.create_item(db, who, **body.model_dump())

    @router.get("/items/{item_id}")
    def item(item_id: str, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.item_detail(db, item_id)

    @router.patch("/items/{item_id}")
    def update_item(item_id: str, body: ItemChange, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.update_item(db, who, item_id, body.model_dump(exclude_unset=True))

    @router.post("/items/{item_id}/confirm")
    def confirm(item_id: str, who: Who, body: Body | None = None) -> dict[str, Any]:
        with acting(who) as db:
            return planning.confirm(db, who, item_id)

    @router.post("/items/{item_id}/claim")
    def claim(item_id: str, body: ClaimIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.claim(db, who, item_id, **body.model_dump())

    @router.post("/items/{item_id}/progress")
    def progress(item_id: str, body: ProgressIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return learning.progress(db, who, item_id, **body.model_dump())

    @router.post("/items/{item_id}/unclaim")
    def unclaim(item_id: str, body: Reason, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.release_claim(db, who, item_id, reason=body.reason)

    @router.post("/items/{item_id}/hand-over")
    def hand_over(item_id: str, body: HandoverIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.hand_over(db, who, item_id, **body.model_dump())

    @router.post("/items/{item_id}/submit")
    def submit(item_id: str, body: SubmitIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return learning.submit(db, who, item_id, **body.model_dump())

    @router.post("/items/{item_id}/diff", status_code=201)
    async def upload_diff(
        item_id: str, request: Request, who: Who, note: str = "", filename: str = "",
    ) -> dict[str, Any]:
        upload = await uploads.read(
            request, limit=diffs.MAX_DIFF_CHARS * 4 + 65536, message="上传体积超过限制，请精简 .diff 后重试",
            file_fields=("file", "diff", "patch"),
        )
        return await run_in_threadpool(_store_diff, item_id, who, upload, note, filename)

    def _store_diff(item_id: str, who: Actor, upload: uploads.Upload, note: str, filename: str) -> dict[str, Any]:
        diff_text = ""
        note_text = note
        file_name = filename
        if upload.media == "application/json":
            try:
                parsed = DiffIn.model_validate(json.loads(upload.body.decode("utf-8")))
            except Exception as error:
                raise HTTPException(422, f"JSON 格式不正确：{error}") from None
            diff_text, note_text, file_name = parsed.diff, parsed.note or note, parsed.filename or filename
        elif upload.media == "multipart/form-data":
            diff_text = (upload.file or b"").decode("utf-8", errors="replace")
            file_name = file_name or upload.filename or upload.fields.get("filename", "")
            note_text = note_text or upload.fields.get("note", "")
        else:
            diff_text = upload.body.decode("utf-8", errors="replace")
        with acting(who) as db:
            return planning.attach_diff(db, who, item_id, diff=diff_text, note=note_text, filename=file_name)

    @router.get("/items/{item_id}/export")
    def export_item(
        item_id: str, who: Who,
        format: Literal["md", "txt", "diff"] = "md",
        download: bool = False,
    ) -> Response:
        with acting(who) as db:
            detail = planning.item_detail(db, item_id)
            if format == "diff":
                content = diffs.extract_item_diff(detail)
                if not content:
                    diff_att = next(
                        (att for att in detail.get("attachments") or [] if att.get("kind") == "diff" and not att.get("expired")),
                        None,
                    )
                    if diff_att is not None:
                        _, blob = attachments.download_blob(db, diff_att["id"])
                        content = blob.decode("utf-8", errors="replace")
        if format == "diff":
            if not content:
                raise HTTPException(404, f"{detail['id']} 还没有关联的 .diff 补丁")
            media = "text/x-diff; charset=utf-8"
            ext = "diff"
        elif format == "txt":
            content = diffs.render_item_text(detail)
            media = "text/plain; charset=utf-8"
            ext = "txt"
        else:
            content = diffs.render_item_markdown(detail)
            media = "text/markdown; charset=utf-8"
            ext = "md"
        headers = {}
        if download:
            headers["Content-Disposition"] = f'attachment; filename="{detail["id"]}.{ext}"'
        return Response(content=content, media_type=media, headers=headers)

    @router.post("/items/{item_id}/lessons", status_code=201)
    def add_lessons(item_id: str, body: LessonsIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return learning.add(db, who, item_id, body.lessons)

    @router.patch("/lessons/{lesson_id}")
    def decide_lesson(lesson_id: int, body: LessonDecision, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return learning.decide(db, who, lesson_id, body.status)

    @router.post("/items/{item_id}/revisions")
    def add_revisions(item_id: str, body: RevisionsIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.add_revisions(db, who, item_id, body.revisions)

    @router.delete("/items/{item_id}/revisions/{revision}")
    def remove_revision(item_id: str, revision: str, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.remove_revision(db, who, item_id, revision)

    @router.post("/items/{item_id}/approve")
    def approve(item_id: str, body: Note, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.approve(db, who, item_id, note=body.note)

    @router.post("/items/{item_id}/reject")
    def reject(item_id: str, body: Reason, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.reject(db, who, item_id, reason=body.reason)

    @router.post("/items/{item_id}/select")
    def select(item_id: str, who: Who, body: Body | None = None) -> dict[str, Any]:
        with acting(who) as db:
            return planning.select_for_release(db, who, item_id, True)

    @router.post("/items/{item_id}/unselect")
    def unselect(item_id: str, who: Who, body: Body | None = None) -> dict[str, Any]:
        with acting(who) as db:
            return planning.select_for_release(db, who, item_id, False)

    @router.post("/items/{item_id}/shelve")
    def shelve(item_id: str, body: Reason, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.shelve(db, who, item_id, reason=body.reason)

    @router.post("/items/{item_id}/drop")
    def drop(item_id: str, body: Reason, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.drop(db, who, item_id, reason=body.reason)

    @router.post("/items/{item_id}/reopen")
    def reopen(item_id: str, body: Reason, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.reopen(db, who, item_id, reason=body.reason)

    @router.post("/items/{item_id}/comment")
    def comment(item_id: str, body: Comment, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.comment(db, who, item_id, body=body.body)

    @router.post("/items/{item_id}/breakdown", status_code=201)
    def breakdown(item_id: str, body: BreakdownIn, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return planning.propose_breakdown(
                db, who, item_id, items=[entry.model_dump() for entry in body.items], note=body.note,
            )

    # ---- skills

    @router.post("/items/{item_id}/process")
    def report_process(item_id: str, body: ProcessIn, who: Who) -> dict:
        with acting(who) as db:
            return planning.report_process(db, who, item_id, body)

    @router.post("/skill-changes/{change_id}/adopt")
    def adopt(change_id: int, body: Note, who: Who) -> dict:
        with acting(who) as db:
            return skill_changes.decide(db, who, change_id, "adopted", note=body.note)

    @router.post("/skill-changes/{change_id}/dismiss")
    def dismiss(change_id: int, body: Note, who: Who) -> dict:
        with acting(who) as db:
            return skill_changes.decide(db, who, change_id, "dismissed", note=body.note)

    @router.post("/skills/{name}/restore")
    def restore_skill(name: str, body: SkillRestore, who: Who) -> dict:
        with acting(who) as db:
            skill_changes.restore(db, who, name, body.file, body.version)
            return planning.load_skill(db, None, name, file=body.file)

    @router.get("/skills")
    def list_skills(who: Who) -> dict[str, Any]:
        with acting(who) as db:
            linked = planning.skill_items(db)
            return {
                "skills": skill_library.overview(db, linked),
                "scopes": skills.SCOPES, "statuses": skills.STATUSES,
                "reads": planning.skill_reads(db),
                "changes": skill_changes.recent(db, limit=100, diff=True),
                "activity": skill_library.activity(db),
            }

    @router.post("/skill-changes", status_code=201)
    async def propose_skill_changes(request: Request, who: Who) -> dict[str, Any]:
        """Propose a skill or a change from a command line, pictures included, without passing them through a model.

        JSON takes the same `changes` as the MCP tool. A multipart form takes `skill`, `reason` and one `files` part per
        file, whose filename is its path inside the skill; pictures are told by their extension. Like `propose_skill`,
        it hangs on no work item: what a delivery proposes still goes with `submit_task`.
        """
        limit = skill_changes.MAX_PROPOSED * (skills.MAX_IMAGE * 4 // 3 + 4096) + 65536
        message = f"一次提议的总体积不能超过 {limit // (1024 * 1024)} MB"
        media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media == "multipart/form-data":
            entries = await _proposal_form(uploads._bounded(request, limit, message))
        else:
            upload = await uploads.read(request, limit=limit, message=message, file_fields=())
            try:
                parsed = SkillProposal.model_validate(json.loads(upload.body.decode("utf-8")))
            except Exception as error:
                raise HTTPException(422, f"JSON 格式不正确：{error}") from None
            entries = [entry.model_dump() for entry in parsed.changes]
        # It came from a command line, not from the page: say so, and which program sent it. What the aipm bridge
        # sends is an Agent's `propose_skill` call whose files it read itself, and counts as that Agent's.
        sender = sent_by_bridge(request.headers, who) or replace(
            who, via="cli", agent=request.headers.get("user-agent", "").split(" ", 1)[0][:60])
        return await run_in_threadpool(_propose, sender, entries)

    async def _proposal_form(request: Request) -> list[dict[str, str]]:
        try:
            form = await request.form(max_files=skill_changes.MAX_PROPOSED + 1, max_fields=20,
                                      max_part_size=skills.MAX_IMAGE + 4096)
        except HTTPException as error:
            if error.status_code == 413:
                raise
            raise HTTPException(422, "无法解析 multipart 表单") from None
        except (MultiPartException, ValueError, KeyError):
            raise HTTPException(422, "无法解析 multipart 表单") from None
        try:
            fields = {name: value for name, value in form.multi_items() if isinstance(value, str)}
            entries = []
            for name, value in form.multi_items():
                if not isinstance(value, UploadFile) or name not in ("files", "file"):
                    continue
                file = (value.filename or "").replace("\\", "/").lstrip("./")
                payload = await value.read()
                if skills.image_type(file):
                    content, encoding = base64.b64encode(payload).decode("ascii"), "base64"
                else:
                    try:
                        content, encoding = payload.decode("utf-8"), "utf-8"
                    except UnicodeDecodeError:
                        raise HTTPException(422, f"{file or '文件'} 不是 UTF-8 文本，也不是 png、jpg、webp、gif 图片") from None
                entries.append({"skill": fields.get("skill", "").strip(), "file": file, "content": content,
                                "encoding": encoding, "reason": fields.get("reason", "")})
        finally:
            await form.close()
        if not entries:
            raise HTTPException(422, "请用 files 字段带上至少一个文件，文件名写它在技能里的相对路径")
        return entries

    def _propose(who: Actor, entries: list[dict[str, str]]) -> dict[str, Any]:
        with acting(who) as db:
            filed = skill_changes.propose(db, who, None, entries)
            return {"proposed": filed, "changes": skill_changes.views(
                db, [db.get(SkillChange, change_id) for change_id in filed], diff=False),
                "next": "提议已提交，等管理者在网页的「技能库」页采纳或不采纳。"}

    @router.get("/skill-changes/{change_id}/raw")
    def proposed_picture(change_id: int, who: Who) -> Response:
        """The picture a proposal carries, for the web page to show before it is adopted."""
        with acting(who) as db:
            payload, kind, digest = skill_changes.picture(db, change_id)
        return Response(content=payload, media_type=kind, headers={
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600", "ETag": f'"{digest}"',
        })

    @router.get("/skills/{name}/history")
    def skill_history(name: str, who: Who) -> dict[str, Any]:
        """How a skill came in and what has been done to it since."""
        with acting(who) as db:
            return {"skill": name, "events": skill_library.history(db, name)}

    @router.put("/skills/{name}")
    def save_skill(name: str, body: SkillSave, who: Who, folder: bool = False) -> dict:
        """`folder` says the files are a folder brought from elsewhere, not an edit of what the page showed.

        It is asked in the address and not in the body, which refuses a field it does not know: the page reaches
        the team as soon as it is saved, and a platform not yet restarted must still take the upload.
        """
        with acting(who) as db:
            return skill_changes.save(db, who, name, [entry.model_dump() for entry in body.files], note=body.note,
                                      folder=folder)

    @router.patch("/skills/{name}/meta")
    def file_skill(name: str, body: SkillMeta, who: Who) -> dict:
        with acting(who) as db:
            return skill_changes.set_meta(db, who, name, body.model_dump(exclude_none=True))

    @router.delete("/skills/{name}/files")
    def remove_skill_file(name: str, file: str, who: Who) -> dict:
        with acting(who) as db:
            return skill_changes.remove(db, who, name, file)

    @router.get("/skills/{name}/raw")
    def skill_image(name: str, file: str, who: Who) -> Response:
        """A picture a skill carries, for the web page to show."""
        _, payload, kind, digest = skills.read_image(name, file)
        return Response(content=payload, media_type=kind, headers={
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache", "ETag": f'"{digest}"',
        })

    @router.get("/skills/{name}")
    def skill(name: str, who: Who, file: str = skills.ENTRY, version: str | None = None) -> dict[str, Any]:
        with acting(who) as db:
            return planning.load_skill(db, None, name, file=file, version=version)

    return router
