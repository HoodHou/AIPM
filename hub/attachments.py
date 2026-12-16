"""Work-item attachments (.diff, .md/.markdown, .txt, images, files) with archive+7d lifecycle retention."""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import mimetypes
import os
import tempfile
import time
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from hub import diffs
from hub.db import session
from hub.models import ATTACHMENT_KINDS, Attachment, Claim, WorkItem
from hub.people import Actor, Refused, iso, names, now, record, writable

ROOT = Path(__file__).resolve().parent.parent
ARCHIVED_STATUSES = ("done", "live", "dropped")
TEXT_KINDS = ("diff", "markdown", "text")

DEFAULT_RETENTION_DAYS = 7
SWEEP_EVERY_SECONDS = 3600
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_MCP_BYTES = 2 * 1024 * 1024
MAX_MCP_BASE64_READ_BYTES = 512 * 1024
MAX_PER_ITEM = 50
DEFAULT_MAX_TOTAL_MB = 1024
DEFAULT_READ_LINES = 400
MAX_READ_LINES = 1000
MAX_READ_CHARS = 64_000
MAX_NOTE_CHARS = 2000

_DIFF_EXTS = {".diff", ".patch"}
_MARKDOWN_EXTS = {".md", ".markdown", ".mdx"}
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".avif"}
_TEXT_EXTS = {
    ".txt", ".log", ".json", ".yaml", ".yml", ".toml", ".xml", ".csv", ".tsv", ".ini", ".cfg", ".conf", ".env",
    ".cs", ".lua", ".erl", ".hrl", ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".css", ".html", ".htm",
    ".sh", ".bash", ".zsh", ".bat", ".cmd", ".ps1", ".sql", ".proto", ".shader", ".hlsl", ".glsl", ".cginc",
    ".c", ".cc", ".cpp", ".h", ".hpp", ".go", ".rs", ".java", ".kt", ".swift", ".rb", ".php", ".cmake", ".mk",
}

_EXT_MIME = {
    ".diff": "text/x-diff; charset=utf-8",
    ".patch": "text/x-diff; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".markdown": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    ".7z": "application/x-7z-compressed",
    ".gz": "application/gzip",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ogv": "video/ogg",
}
# 浏览器能直接播的视频容器；编码不认识时前端会退回下载。
PLAYABLE_VIDEO_TYPES = frozenset({"video/mp4", "video/webm", "video/quicktime", "video/ogg"})

logger = logging.getLogger("hub.attachments")


def storage_root() -> Path:
    raw = os.environ.get("AIPM_ATTACHMENTS_DIR", "").strip()
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else ROOT / path
    return ROOT / ".local" / "attachments"


def retention_days() -> int:
    raw = os.environ.get("AIPM_ATTACHMENT_RETENTION_DAYS", "").strip()
    if not raw:
        return DEFAULT_RETENTION_DAYS
    try:
        return max(1, min(int(raw), 365))
    except ValueError:
        return DEFAULT_RETENTION_DAYS


def max_total_bytes() -> int:
    raw = os.environ.get("AIPM_ATTACHMENTS_MAX_MB", "").strip()
    if not raw:
        return DEFAULT_MAX_TOTAL_MB * 1024 * 1024
    try:
        return max(16, int(raw)) * 1024 * 1024
    except ValueError:
        return DEFAULT_MAX_TOTAL_MB * 1024 * 1024


def _safe_blob_path(rel_path: str) -> Path:
    root = storage_root().resolve()
    candidate = (root / rel_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise Refused("附件存储路径异常", 500) from None
    return candidate


def _decode_utf8(payload: bytes) -> str | None:
    if b"\x00" in payload:
        return None
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return None


def classify(
    filename: str,
    payload: bytes,
    *,
    requested_kind: str = "auto",
    content_type: str = "",
) -> tuple[str, str, str | None]:
    """Classify an attachment into (kind, mime_type, decoded_text_or_none)."""
    ext = Path(filename).suffix.lower()
    req = (requested_kind or "auto").strip().lower()
    if req != "auto" and req not in ATTACHMENT_KINDS:
        raise Refused(f"附件类型只能是 auto 或 {'、'.join(ATTACHMENT_KINDS)}", 422)

    text = _decode_utf8(payload)
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    guessed = _EXT_MIME.get(ext) or mimetypes.guess_type(filename)[0] or ""

    if req == "auto":
        if ext in _DIFF_EXTS or (text is not None and diffs.looks_like_diff(text)):
            kind = "diff"
        elif ext in _MARKDOWN_EXTS:
            kind = "markdown"
        elif ext in _IMAGE_EXTS or mime.startswith("image/"):
            kind = "image"
        elif ext in _TEXT_EXTS or mime.startswith("text/") or mime in ("application/json", "application/xml"):
            kind = "text" if text is not None else "binary"
        elif text is not None:
            kind = "text"
        else:
            kind = "binary"
    else:
        kind = req
        if kind in TEXT_KINDS and text is None:
            raise Refused(f"指定为 {kind} 的附件必须是有效的 UTF-8 文本", 422)

    if kind == "diff":
        final_mime = "text/x-diff; charset=utf-8"
    elif kind == "markdown":
        final_mime = "text/markdown; charset=utf-8"
    elif kind == "text":
        final_mime = guessed if guessed.startswith(("text/", "application/json")) else "text/plain; charset=utf-8"
    elif kind == "image":
        final_mime = guessed if guessed.startswith("image/") else (mime if mime.startswith("image/") else "application/octet-stream")
    else:
        final_mime = guessed or (mime if mime and mime != "application/octet-stream" else "application/octet-stream")

    return kind, final_mime, text if kind in TEXT_KINDS else None


def _build_meta(kind: str, text: str | None) -> dict[str, Any]:
    if text is None:
        return {}
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.splitlines()
    meta: dict[str, Any] = {"line_count": len(lines), "char_count": len(normalized)}
    if kind == "diff":
        meta["diff_stats"] = diffs.parse_diff_stats(normalized)
    else:
        snippet = "\n".join(lines[:6]).strip()
        if len(snippet) > 300:
            snippet = snippet[:300] + "…"
        if snippet:
            meta["preview"] = snippet
    return meta


def _write_blob(item_id: str, att_id: int, digest: str, payload: bytes) -> str:
    root = storage_root()
    item_dir = root / item_id
    item_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{att_id}-{digest[:12]}.blob"
    target = item_dir / filename
    with tempfile.NamedTemporaryFile(dir=item_dir, prefix=".tmp-", delete=False) as tmp:
        tmp.write(payload)
        tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return f"{item_id}/{filename}"


def _remove_blob(rel_path: str) -> int:
    try:
        path = _safe_blob_path(rel_path)
    except Refused:
        return 0
    freed = 0
    if path.is_file():
        try:
            freed = path.stat().st_size
        except OSError:
            freed = 0
        path.unlink(missing_ok=True)
    parent = path.parent
    root = storage_root().resolve()
    if parent != root and parent.is_dir():
        try:
            parent.rmdir()
        except OSError:
            pass
    return freed


def _cleanup_stale_temps() -> None:
    root = storage_root()
    if not root.is_dir():
        return
    cutoff = time.time() - 3600
    for tmp in root.rglob(".tmp-*"):
        try:
            if tmp.is_file() and tmp.stat().st_mtime < cutoff:
                tmp.unlink(missing_ok=True)
        except OSError:
            continue


def schedule_expiry(db: Session, item_ids: Sequence[str], *, archived_at: datetime | None = None) -> int:
    """Start (or refresh) the 7-day retention countdown when work items finish or archive."""
    ids = [iid for iid in item_ids if iid]
    if not ids:
        return 0
    deadline = (archived_at or now()) + timedelta(days=retention_days())
    result = db.execute(
        update(Attachment)
        .where(Attachment.item_id.in_(ids), Attachment.purged_at.is_(None))
        .values(expires_at=deadline)
    )
    return int(result.rowcount or 0)


def clear_expiry(db: Session, item_ids: Sequence[str]) -> int:
    """Clear expiry when a finished or dropped work item is reopened."""
    ids = [iid for iid in item_ids if iid]
    if not ids:
        return 0
    result = db.execute(
        update(Attachment)
        .where(Attachment.item_id.in_(ids), Attachment.purged_at.is_(None))
        .values(expires_at=None)
    )
    return int(result.rowcount or 0)


def _purge_rows(db: Session, rows: Sequence[Attachment], moment: datetime) -> dict[str, int]:
    freed = 0
    purged = 0
    for row in rows:
        freed += _remove_blob(row.storage_path)
        row.purged_at = moment
        purged += 1
    if purged:
        db.flush()
    _cleanup_stale_temps()
    return {"purged": purged, "freed_bytes": freed}


def purge_expired(db: Session | None = None, *, reference_time: datetime | None = None) -> dict[str, int]:
    """Delete expired attachment blobs from disk and mark their DB rows purged."""
    moment = reference_time or now()
    if db is not None:
        rows = db.scalars(
            select(Attachment).where(
                Attachment.purged_at.is_(None),
                Attachment.expires_at.is_not(None),
                Attachment.expires_at <= moment,
            ).with_for_update()
        ).all()
        return _purge_rows(db, rows, moment)

    if not os.environ.get("AIPM_DATABASE_URL"):
        return {"purged": 0, "freed_bytes": 0}
    with session() as owned:
        rows = owned.scalars(
            select(Attachment).where(
                Attachment.purged_at.is_(None),
                Attachment.expires_at.is_not(None),
                Attachment.expires_at <= moment,
            ).with_for_update()
        ).all()
        result = _purge_rows(owned, rows, moment)
        if result["purged"]:
            logger.info("已清理 %d 个归档超期附件，释放 %.1f KB", result["purged"], result["freed_bytes"] / 1024)
        return result


def _person(people: dict[str, str], member_id: str | None) -> dict[str, str] | None:
    return {"id": member_id, "name": people.get(member_id, member_id)} if member_id else None


def playable(row: Attachment) -> bool:
    """Whether a browser can play this attachment in place (a binary upload with a video container type)."""
    return row.kind == "binary" and row.content_type.split(";", 1)[0].strip().lower() in PLAYABLE_VIDEO_TYPES


def _view(row: Attachment, people: dict[str, str], moment: datetime) -> dict[str, Any]:
    expired = row.purged_at is not None or (row.expires_at is not None and row.expires_at <= moment)
    return {
        "id": row.id,
        "item_id": row.item_id,
        "filename": row.filename,
        "kind": row.kind,
        "content_type": row.content_type,
        "size_bytes": row.size_bytes,
        "sha256": row.sha256,
        "note": row.note,
        "meta": row.meta or {},
        "by": _person(people, row.uploaded_by),
        "via": row.via,
        "agent": row.agent,
        "created_at": iso(row.created_at),
        "expires_at": iso(row.expires_at),
        "purged_at": iso(row.purged_at),
        "expired": expired,
        "retention_days": retention_days(),
        "playable": not expired and playable(row),
        "download_url": None if expired else f"/api/v1/attachments/{row.id}/download",
    }


def _get_item(db: Session, item_id: str, *, lock: bool = False) -> WorkItem:
    key = (item_id or "").strip().upper()
    query = select(WorkItem).where(WorkItem.id == key)
    if lock:
        query = query.with_for_update()
    item = db.scalar(query)
    if item is None:
        raise Refused(f"找不到工作项 {item_id}", 404)
    return item


def _open_claim(db: Session, item_id: str) -> Claim | None:
    return db.scalar(select(Claim).where(Claim.item_id == item_id, Claim.ended_at.is_(None)))


def _clean_note(value: str | None) -> str:
    if not value:
        return ""
    text = value.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "").strip()
    if len(text) > MAX_NOTE_CHARS:
        raise Refused(f"附件说明最长 {MAX_NOTE_CHARS} 个字符", 422)
    return text


def list_for_item(
    db: Session, item_id: str, *, include_expired: bool = False, people: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return attachments on a work item (newest first), lazily purging any already-expired ones."""
    item = _get_item(db, item_id)
    moment = now()
    rows = db.scalars(
        select(Attachment).where(Attachment.item_id == item.id).order_by(Attachment.id.desc())
    ).all()
    due = [row for row in rows if row.purged_at is None and row.expires_at is not None and row.expires_at <= moment]
    if due:
        _purge_rows(db, due, moment)
    roster = people if people is not None else names(db)
    views = [_view(row, roster, moment) for row in rows]
    if not include_expired:
        views = [entry for entry in views if not entry["expired"]]
    return views


def upload(
    db: Session,
    who: Actor,
    item_id: str,
    *,
    filename: str,
    payload: bytes,
    note: str = "",
    kind: str = "auto",
    content_type: str = "",
    max_bytes: int = MAX_FILE_BYTES,
) -> dict[str, Any]:
    """Store an attachment on disk, record DB metadata & event, and attach archive-based expiry."""
    writable(who)
    item = _get_item(db, item_id, lock=True)
    if item.pipeline_id is not None and item.pipeline_step is None:
        raise Refused(f"{item.id} 按管线分步进行，请把附件上传到具体步骤上", 409)
    if item.status in ("live", "dropped"):
        raise Refused(f"{item.id} 已归档（{item.status}），不再接受新附件上传", 409)

    held = _open_claim(db, item.id)
    is_holder = held is not None and held.member_id == who.id
    allowed = (
        who.manages
        or item.assignee == who.id
        or item.assignee is None
        or item.created_by == who.id
        or is_holder
    )
    if not allowed:
        raise Refused("附件由执行者、当前认领人、创建者或管理者上传", 403)

    clean_name = diffs.clean_filename(filename)
    if not clean_name:
        raise Refused("请提供有效的文件名（如 fix.diff、design.md、notes.txt）", 422)
    if not payload:
        raise Refused("附件内容不能为空", 422)
    if len(payload) > max_bytes:
        limit_mb = max_bytes / (1024 * 1024)
        raise Refused(f"单个附件不能超过 {limit_mb:.1f} MB", 413)

    final_kind, final_mime, text = classify(clean_name, payload, requested_kind=kind, content_type=content_type)
    clean_note = _clean_note(note)

    # Check per-item active count and global storage ceiling (reclaiming expired blobs first if needed).
    purge_expired(db)
    active_count = db.scalar(
        select(func.count(Attachment.id)).where(Attachment.item_id == item.id, Attachment.purged_at.is_(None))
    ) or 0
    if active_count >= MAX_PER_ITEM:
        raise Refused(f"单个工作项最多保留 {MAX_PER_ITEM} 个有效附件，请先删除旧附件", 409)

    used_bytes = db.scalar(
        select(func.coalesce(func.sum(Attachment.size_bytes), 0)).where(Attachment.purged_at.is_(None))
    ) or 0
    cap = max_total_bytes()
    if int(used_bytes) + len(payload) > cap:
        raise Refused(f"平台附件总空间已达上限（{cap // (1024 * 1024)} MB），请先清理旧附件", 507)

    # Normalize UTF-8 text line endings to LF so cross-OS Agents (Windows/macOS) read clean text.
    if text is not None:
        normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
        payload = normalized_text.encode("utf-8")
        text = normalized_text

    digest = hashlib.sha256(payload).hexdigest()
    meta = _build_meta(final_kind, text)
    moment = now()
    expires = moment + timedelta(days=retention_days()) if item.status in ARCHIVED_STATUSES else None

    row = Attachment(
        item_id=item.id,
        filename=clean_name,
        kind=final_kind,
        content_type=final_mime,
        size_bytes=len(payload),
        sha256=digest,
        storage_path="",
        note=clean_note,
        meta=meta,
        uploaded_by=who.id,
        via=who.via,
        agent=who.agent,
        created_at=moment,
        expires_at=expires,
    )
    db.add(row)
    db.flush()
    rel_path = _write_blob(item.id, row.id, digest, payload)
    row.storage_path = rel_path
    item.updated_at = moment

    event_data: dict[str, Any] = {
        "attachment_id": row.id,
        "filename": clean_name,
        "kind": final_kind,
        "size_bytes": len(payload),
    }
    if final_kind == "diff" and meta.get("diff_stats"):
        event_data["diff_stats"] = meta["diff_stats"]
    record(db, who, "attachment.uploaded", item=item.id, version=item.version_id, body=clean_note, data=event_data)
    db.flush()
    return _view(row, names(db), moment)


def decode_content(content: str, encoding: str = "utf-8") -> bytes:
    enc = (encoding or "utf-8").strip().lower()
    if enc in ("utf-8", "utf8", "text"):
        return content.encode("utf-8")
    if enc == "base64":
        try:
            return base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError):
            raise Refused("base64 内容格式无效", 422) from None
    raise Refused("encoding 只能是 utf-8 或 base64", 422)


def _load_active(db: Session, attachment_id: int, *, lock: bool = False) -> tuple[Attachment, Path]:
    query = select(Attachment).where(Attachment.id == attachment_id)
    if lock:
        query = query.with_for_update()
    row = db.scalar(query)
    if row is None:
        raise Refused(f"找不到附件 #{attachment_id}", 404)
    moment = now()
    if row.purged_at is not None:
        raise Refused(f"附件 {row.filename} 已过期或已删除", 410)
    if row.expires_at is not None and row.expires_at <= moment:
        _purge_rows(db, [row], moment)
        raise Refused(f"附件 {row.filename} 已随任务归档超过 {retention_days()} 天并自动清理", 410)
    path = _safe_blob_path(row.storage_path)
    if not path.is_file():
        raise Refused(f"附件 {row.filename} 文件已不存在", 410)
    return row, path


def read_attachment(
    db: Session,
    attachment_id: int,
    *,
    start_line: int = 1,
    end_line: int | None = None,
    as_base64: bool = False,
) -> dict[str, Any]:
    """Read attachment metadata plus bounded text content (or optional base64 for small binaries)."""
    row, path = _load_active(db, attachment_id)
    moment = now()
    view = _view(row, names(db), moment)
    raw = path.read_bytes()

    if row.kind in TEXT_KINDS and not as_base64:
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        start = max(1, start_line)
        requested_end = end_line if end_line is not None else start + DEFAULT_READ_LINES - 1
        capped_end = min(total, max(start - 1, min(requested_end, start + MAX_READ_LINES - 1)))
        sliced = lines[start - 1 : capped_end] if start <= total else []
        out_lines: list[str] = []
        used_chars = 0
        char_truncated = False
        for line in sliced:
            if out_lines and used_chars + len(line) + 1 > MAX_READ_CHARS:
                char_truncated = True
                break
            out_lines.append(line)
            used_chars += len(line) + 1
        actual_end = start + len(out_lines) - 1 if out_lines else start - 1
        truncated = char_truncated or actual_end < total
        return {
            **view,
            "encoding": "utf-8",
            "binary": False,
            "content": "\n".join(out_lines),
            "start_line": start,
            "end_line": actual_end,
            "total_lines": total,
            "truncated": truncated,
            "next_start_line": actual_end + 1 if truncated else None,
        }

    if as_base64:
        if len(raw) > MAX_MCP_BASE64_READ_BYTES:
            raise Refused(
                f"该附件大小 {len(raw) // 1024} KB 超过直接 Base64 读取上限（{MAX_MCP_BASE64_READ_BYTES // 1024} KB），请通过 download_url 下载",
                413,
            )
        return {
            **view,
            "encoding": "base64",
            "binary": row.kind not in TEXT_KINDS,
            "content_base64": base64.b64encode(raw).decode("ascii"),
            "truncated": False,
        }

    return {
        **view,
        "encoding": "binary",
        "binary": True,
        "content": None,
        "truncated": False,
        "hint": "这是二进制/图片附件，可传入 as_base64=true 读取（<=512 KB）或直接通过 download_url 下载。",
    }


def download_blob(db: Session, attachment_id: int) -> tuple[Attachment, bytes]:
    row, path = _load_active(db, attachment_id)
    return row, path.read_bytes()


def locate_blob(db: Session, attachment_id: int) -> tuple[Attachment, Path]:
    """The attachment and where its bytes sit on disk, for sending in pieces instead of from memory."""
    return _load_active(db, attachment_id)


def delete_attachment(db: Session, who: Actor, attachment_id: int) -> dict[str, Any]:
    writable(who)
    row, _ = _load_active(db, attachment_id, lock=True)
    item = _get_item(db, row.item_id, lock=True)
    if item.status == "live":
        raise Refused(f"{item.id} 已随版本上线，附件不可手动删除（将在归档 {retention_days()} 天后自动清理）", 409)
    if not who.manages and row.uploaded_by != who.id:
        raise Refused("只有上传者本人或管理者可以删除附件", 403)
    moment = now()
    _purge_rows(db, [row], moment)
    record(
        db, who, "attachment.deleted", item=item.id, version=item.version_id,
        data={"attachment_id": row.id, "filename": row.filename, "kind": row.kind},
    )
    return _view(row, names(db), moment)
