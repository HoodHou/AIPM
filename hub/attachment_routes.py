"""REST routes and MCP tools for work-item attachments (.diff, .md/.markdown, .txt, images, files)."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import Callable
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from starlette.concurrency import run_in_threadpool
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from hub import attachments, uploads
from hub.db import session
from hub.models import Member
from hub.people import Actor, Identify, Refused, acting
from hub.tools import READ, STEP, Task, caller, sent_by_bridge

AttachmentKind = Literal["auto", "diff", "markdown", "text", "image", "binary"]
AttachmentEncoding = Literal["utf-8", "base64"]

# `path` is read on the member's own machine by the aipm bridge, which sends the file straight to the REST route below.
# A call that still carries it when it gets here did not pass through a bridge that knows how.
PATH_NEEDS_BRIDGE = (
    "path 由本机接入程序 aipm 读文件上传，这次调用没有经过它（接入程序版本太旧，或是直连 /mcp）。"
    "经接入程序连接的：重启 Agent，接入程序会自动更新，再试一次。"
    '直连的改用命令行：curl -H "Authorization: Bearer <令牌>" -F "file=@<文件路径>" <平台地址>/api/v1/items/<工作项编号>/attachments'
)




class AttachmentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str
    content: str
    encoding: AttachmentEncoding = "utf-8"
    note: str = ""
    kind: AttachmentKind = "auto"


def _content_disposition(filename: str, *, inline: bool = False) -> str:
    mode = "inline" if inline else "attachment"
    ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "attachment"
    encoded = quote(filename, safe="")
    return f'{mode}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


# <video src> 带不了 Authorization 头，所以播放用一张短时票据：只认一个附件、一个人、一小段时间。
PLAY_TICKET_SECONDS = 15 * 60


def _file_headers(filename: str, *, inline: bool) -> dict[str, str]:
    return {
        "Content-Disposition": _content_disposition(filename, inline=inline),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
    }


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(key: bytes, attachment_id: int, expires: int, member: str) -> str:
    message = f"{attachment_id}\n{expires}\n{member}".encode()
    return _b64(hmac.new(key, message, hashlib.sha256).digest())


def build(identify: Identify) -> APIRouter:
    """Build authenticated JSON/file API routes for work-item attachments."""
    # 密钥只在进程内存里，重启后旧票据全部作废；票据本来就短命，前端会重新领。
    ticket_key = secrets.token_bytes(32)

    def signed_in(request: Request) -> Actor:
        who = identify(request.headers.get("authorization"))
        if who is None:
            raise HTTPException(401, "需要有效的个人令牌", headers={"WWW-Authenticate": "Bearer"})
        return who

    Who = Annotated[Actor, Depends(signed_in)]
    router = APIRouter(prefix="/api/v1")

    @router.get("/items/{item_id}/attachments")
    def list_item_attachments(item_id: str, who: Who, include_expired: bool = False) -> dict[str, Any]:
        with acting(who) as db:
            rows = attachments.list_for_item(db, item_id, include_expired=include_expired)
            return {
                "task": item_id.strip().upper(),
                "retention_days": attachments.retention_days(),
                "attachments": rows,
            }

    @router.post("/items/{item_id}/attachments", status_code=201)
    async def upload_item_attachment(
        item_id: str,
        request: Request,
        who: Who,
        filename: str = "",
        note: str = "",
        kind: str = "auto",
    ) -> dict[str, Any]:
        upload = await uploads.read(
            request, limit=attachments.MAX_FILE_BYTES + 262_144,
            message=f"上传体积不能超过 {attachments.MAX_FILE_BYTES // (1024 * 1024)} MB",
            file_fields=("file", "attachment", "content"),
        )
        # A file the aipm bridge sent for an Agent's `upload_attachment` call counts as that Agent's upload.
        sender = sent_by_bridge(request.headers, who) or who
        return await run_in_threadpool(_store_upload, item_id, sender, upload, filename, note, kind)

    def _store_upload(item_id: str, who: Actor, upload: uploads.Upload, filename: str, note: str, kind: str) -> dict[str, Any]:
        file_name = filename
        note_text = note
        kind_text = kind
        part_mime = upload.media
        payload: bytes = b""

        if upload.media == "application/json":
            try:
                parsed = AttachmentIn.model_validate(json.loads(upload.body.decode("utf-8")))
            except Exception as error:
                raise HTTPException(422, f"JSON 格式不正确：{error}") from None
            file_name = parsed.filename or file_name
            note_text = parsed.note or note_text
            kind_text = parsed.kind or kind_text
            payload = attachments.decode_content(parsed.content, parsed.encoding)
            part_mime = ""
        elif upload.media == "multipart/form-data":
            payload = upload.file or b""
            part_mime = upload.file_type if upload.file is not None else ""
            # A name given as its own field is exact; the one on the file part has been through header escaping.
            file_name = file_name or upload.fields.get("filename", "").strip() or upload.filename
            note_text = note_text or upload.fields.get("note", "")
            if kind_text == "auto":
                kind_text = upload.fields.get("kind", "").strip() or "auto"
        else:
            payload = upload.body
            if not file_name:
                if upload.media in ("text/x-diff", "text/x-patch"):
                    file_name = f"{item_id.strip().upper()}.diff"
                elif upload.media == "text/markdown":
                    file_name = f"{item_id.strip().upper()}.md"
                elif upload.media.startswith("text/"):
                    file_name = f"{item_id.strip().upper()}.txt"

        with acting(who) as db:
            return attachments.upload(
                db, who, item_id,
                filename=file_name, payload=payload, note=note_text, kind=kind_text, content_type=part_mime,
                max_bytes=attachments.MAX_FILE_BYTES,
            )

    @router.get("/attachments/{attachment_id}")
    def get_attachment(
        attachment_id: int,
        who: Who,
        start_line: int = 1,
        end_line: int | None = None,
        as_base64: bool = False,
    ) -> dict[str, Any]:
        with acting(who) as db:
            return attachments.read_attachment(
                db, attachment_id, start_line=start_line, end_line=end_line, as_base64=as_base64,
            )

    @router.get("/attachments/{attachment_id}/download")
    def download_attachment(attachment_id: int, who: Who, inline: bool = False) -> Response:
        with acting(who) as db:
            row, blob = attachments.locate_blob(db, attachment_id)
            safe_inline = inline and row.kind in ("image", "text", "markdown", "diff")
            # FileResponse 从磁盘分块发送，并自己处理 Range（206 / 416），大文件不进内存。
            return FileResponse(
                blob, media_type=row.content_type, headers=_file_headers(row.filename, inline=safe_inline),
            )

    @router.post("/attachments/{attachment_id}/play")
    def play_attachment(attachment_id: int, who: Who) -> dict[str, Any]:
        """Hand a signed-in person a short-lived address a <video> element can load without a header."""
        with acting(who) as db:
            row, _ = attachments.locate_blob(db, attachment_id)
            if not attachments.playable(row):
                raise Refused("这个附件不是浏览器能直接播放的视频，请下载查看", 415)
            expires = int(time.time()) + PLAY_TICKET_SECONDS
            ticket = ".".join((str(expires), _b64(who.id.encode()), _sign(ticket_key, row.id, expires, who.id)))
            return {
                "url": f"/api/v1/attachments/{row.id}/stream?ticket={ticket}",
                "content_type": row.content_type,
                "expires_in": PLAY_TICKET_SECONDS,
            }

    @router.get("/attachments/{attachment_id}/stream")
    def stream_attachment(attachment_id: int, ticket: str = "") -> Response:
        denied = HTTPException(401, "播放地址无效或已过期，请重新打开视频")
        try:
            expires_text, member_text, signature = ticket.split(".")
            expires = int(expires_text)
            member_id = _unb64(member_text).decode()
        except ValueError:  # 也包括 base64 和 UTF-8 解不出来
            raise denied from None
        if not hmac.compare_digest(signature, _sign(ticket_key, attachment_id, expires, member_id)):
            raise denied
        if expires < time.time():
            raise denied
        # 票据只证明"当时登录过"；人被停用后，没过期的票据也不再放行。
        with session() as db:
            member = db.scalar(select(Member).where(Member.id == member_id, Member.active))
            if member is None:
                raise denied
            who = Actor(member.id, member.name, member.role)
        with acting(who) as db:
            row, blob = attachments.locate_blob(db, attachment_id)
            if not attachments.playable(row):
                raise Refused("这个附件不是浏览器能直接播放的视频，请下载查看", 415)
            return FileResponse(blob, media_type=row.content_type, headers=_file_headers(row.filename, inline=True))

    @router.delete("/attachments/{attachment_id}")
    def remove_attachment(attachment_id: int, who: Who) -> dict[str, Any]:
        with acting(who) as db:
            return attachments.delete_attachment(db, who, attachment_id)

    return router


def register(server: MCPServer, identify: Identify) -> None:
    """Register MCP tools for uploading, listing, and reading work-item attachments."""
    def run(ctx: Context, action: Callable[[Session, Actor], dict[str, Any]]) -> dict[str, Any]:
        who = caller(identify, ctx)
        try:
            with acting(who) as db:
                return action(db, who)
        except Refused as refusal:
            raise ToolError(str(refusal)) from None

    @server.tool(annotations=STEP)
    def upload_attachment(
        ctx: Context,
        task: Task,
        path: Annotated[str, Field(description="本机文件的绝对路径，如 /Users/me/shots/preview.png 或 C:\\work\\demo.mp4。截图、录屏、压缩包等已经在磁盘上的文件都用它：本机接入程序直接读文件上传，内容不经过你，单个文件最大 20 MB。填了 path 就不要填 content")] = "",
        filename: Annotated[str, Field(description="附件文件名，如 battle-fix.diff、design-notes.md、trace.txt。用 content 时必填；用 path 时默认取文件本来的名字")] = "",
        content: Annotated[str, Field(description="附件正文，只用于你手上现写的短文本（.diff/.md/.txt）：直接传 UTF-8 字符串，最大 2 MB。图片、视频不要转成 base64 填在这里，改填 path")] = "",
        encoding: Annotated[AttachmentEncoding, Field(description="content 的编码：utf-8（默认）或 base64。用 path 时不用填")] = "utf-8",
        note: Annotated[str, Field(description="简短说明这份附件要传达的关键信息，方便其他 Agent 或成员接手")] = "",
        kind: Annotated[AttachmentKind, Field(description="附件类型，默认 auto 按后缀与内容自动识别")] = "auto",
    ) -> dict[str, Any]:
        """向工作项上传截图、录屏、.diff 补丁、.md/.markdown 文档、日志或任意附件，用于跨 Agent / 远端团队成员传达关键上下文。

        磁盘上已有的文件（截图、录屏、压缩包、日志）填 path，由本机接入程序读文件直传，最大 20 MB；现写的短文本填 filename 和 content。
        附件在任务进行期间长期保留，工作项完成/上线/放弃归档后保留 7 天自动清理。
        """
        def action(db: Session, who: Actor) -> dict[str, Any]:
            if path.strip():
                raise Refused("path 和 content 只填一个" if content else PATH_NEEDS_BRIDGE, 422)
            if not content:
                raise Refused("请填 path（本机文件路径），或者 filename 加 content（现写的文本）", 422)
            if not filename.strip():
                raise Refused("用 content 上传时要填 filename（如 fix.diff、notes.md）", 422)
            payload = attachments.decode_content(content, encoding)
            if len(payload) > attachments.MAX_MCP_BYTES:
                raise Refused(
                    f"经 content 上传不能超过 {attachments.MAX_MCP_BYTES // (1024 * 1024)} MB。"
                    f"把文件存到本机后改填 path，可以传到 {attachments.MAX_FILE_BYTES // (1024 * 1024)} MB", 413,
                )
            created = attachments.upload(
                db, who, task,
                filename=filename, payload=payload, note=note, kind=kind,
                max_bytes=attachments.MAX_MCP_BYTES,
            )
            days = attachments.retention_days()
            return {
                "attachment": created,
                "next": f"附件 #{created['id']}（{created['filename']}）已上传。任务未归档期间长期保留，归档后保留 {days} 天自动清理。",
            }
        return run(ctx, action)

    @server.tool(annotations=READ)
    def list_attachments(
        ctx: Context,
        task: Task,
        include_expired: Annotated[bool, Field(description="是否包含任务归档超过 7 天已自动清理的历史记录")] = False,
    ) -> dict[str, Any]:
        """查看工作项下的附件列表（含 .diff、.md/.markdown、文本与文件），返回编号、类型、大小、说明与过期时间。"""
        def action(db: Session, who: Actor) -> dict[str, Any]:
            del who
            rows = attachments.list_for_item(db, task, include_expired=include_expired)
            return {
                "task": task.strip().upper(),
                "retention_days": attachments.retention_days(),
                "count": len(rows),
                "attachments": rows,
            }
        return run(ctx, action)

    @server.tool(annotations=READ)
    def read_attachment(
        ctx: Context,
        attachment_id: Annotated[int, Field(ge=1, description="附件编号，来自 get_task().attachments 或 list_attachments")],
        start_line: Annotated[int, Field(ge=1, description="文本类附件的起始行号（从 1 开始）")] = 1,
        end_line: Annotated[int | None, Field(ge=1, description="文本类附件的结束行号，省略时每次最多返回 400 行")] = None,
        as_base64: Annotated[bool, Field(description="对 <=512 KB 的二进制/图片附件，设为 true 可返回 Base64 内容")] = False,
    ) -> dict[str, Any]:
        """读取工作项附件的正文内容（支持 .diff、.md/.markdown、文本按行分页读取；归档超过 7 天的附件会自动过期清理）。"""
        return run(ctx, lambda db, who: attachments.read_attachment(
            db, attachment_id, start_line=start_line, end_line=end_line, as_base64=as_base64,
        ))
