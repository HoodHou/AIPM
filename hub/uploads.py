"""Reading an uploaded request body without ever holding more than the allowed size in memory.

A body over the limit is refused as soon as it is announced (Content-Length) or, failing that, as soon as that many
bytes have arrived, instead of being read in full first. Multipart forms go through Starlette's parser, which spools
file parts over 1 MB to a temporary file, so a 20 MB upload is held once rather than copied several times over.
"""

from dataclasses import dataclass, field

from fastapi import HTTPException, Request
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

MAX_FIELDS = 50


@dataclass
class Upload:
    media: str
    body: bytes = b""  # The whole body, for anything that is not a multipart form.
    fields: dict[str, str] = field(default_factory=dict)  # Plain form fields, the first of each name.
    file: bytes | None = None  # The file part (or a plain field) named by one of the file fields; the last one wins.
    filename: str = ""
    file_type: str = ""


def _bounded(request: Request, limit: int, message: str) -> Request:
    declared = request.headers.get("content-length", "").strip()
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, message)
    upstream = request.receive
    received = 0

    async def receive():
        nonlocal received
        event = await upstream()
        if event["type"] == "http.request":
            received += len(event.get("body", b""))
            if received > limit:
                raise HTTPException(413, message)
        return event

    return Request(request.scope, receive)


async def read(request: Request, *, limit: int, message: str, file_fields: tuple[str, ...]) -> Upload:
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    bounded = _bounded(request, limit, message)
    if media != "multipart/form-data":
        chunks = [chunk async for chunk in bounded.stream()]
        return Upload(media, body=b"".join(chunks))

    try:
        form = await bounded.form(max_files=MAX_FIELDS, max_fields=MAX_FIELDS, max_part_size=limit)
    except HTTPException as error:
        if error.status_code == 413:
            raise
        raise HTTPException(422, "无法解析 multipart 表单") from None
    except (MultiPartException, ValueError, KeyError):
        raise HTTPException(422, "无法解析 multipart 表单") from None
    upload = Upload(media)
    try:
        for name, value in form.multi_items():
            if isinstance(value, UploadFile):
                data = await value.read()
                if name in file_fields:
                    upload.file, upload.filename, upload.file_type = data, value.filename or "", value.content_type or ""
                else:
                    upload.fields.setdefault(name, data.decode("utf-8", errors="replace"))
            elif name in file_fields:
                upload.file, upload.filename, upload.file_type = value.encode("utf-8"), "", "text/plain"
            else:
                upload.fields.setdefault(name, value)
    finally:
        await form.close()
    return upload
