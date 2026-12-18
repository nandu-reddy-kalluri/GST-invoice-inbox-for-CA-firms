"""Bound and validate local invoice uploads before extraction."""

from pathlib import PurePosixPath
from tempfile import SpooledTemporaryFile
from typing import BinaryIO

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + 64 * 1024
MAX_BATCH_FILES = 5
MAX_BATCH_BYTES = MAX_UPLOAD_BYTES * MAX_BATCH_FILES + 64 * 1024
SPOOL_THRESHOLD = 1024 * 1024
READ_CHUNK = 64 * 1024
SIZE_MESSAGE = "Upload one PDF, PNG, or JPEG file of at most 10 MiB."
_FILE_SIGNATURES = {
    ".pdf": b"%PDF-",
    ".png": b"\x89PNG\r\n\x1a\n",
    ".jpeg": b"\xff\xd8\xff",
    ".jpg": b"\xff\xd8\xff",
}


class UploadRejected(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def read_upload(filename: str | None, stream: BinaryIO) -> tuple[str, str, bytes]:
    """Return the normalized name, verified suffix, and size-bounded content."""
    normalized = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    normalized = "".join(char for char in normalized if char.isprintable()).strip()
    name = PurePosixPath(normalized)
    suffix = name.suffix.lower()
    if suffix not in _FILE_SIGNATURES:
        raise UploadRejected("Choose a PDF, PNG, or JPEG file.", status_code=415)

    data = stream.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise UploadRejected(SIZE_MESSAGE, status_code=413)
    if not data:
        raise UploadRejected("The uploaded file is empty. Choose a nonempty invoice.")
    if not data.startswith(_FILE_SIGNATURES[suffix]):
        raise UploadRejected("The file contents do not match the file extension.", status_code=415)

    display_name = name.stem[: 240 - len(name.suffix)] + name.suffix
    return display_name, suffix, data


class UploadBodyLimit:
    """Preflight the multipart body with a bounded spool before form parsing."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] not in {"/upload", "/upload/batch", "/reconcile"}:
            await self.app(scope, receive, send)
            return

        batch = scope["path"] == "/upload/batch"
        limit = MAX_BATCH_BYTES if batch else MAX_REQUEST_BYTES
        message_for_size = "Upload up to five files of at most 10 MiB each." if batch else SIZE_MESSAGE
        if scope["path"] == "/reconcile":
            message_for_size = "Upload a GSTR-2B JSON file of at most 10 MiB."
        content_length = Headers(scope=scope).get("content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
                if declared_length < 0:
                    raise ValueError
            except ValueError:
                await PlainTextResponse("Invalid Content-Length.", status_code=400)(scope, receive, send)
                return
            if declared_length > limit:
                await PlainTextResponse(message_for_size, status_code=413)(scope, receive, send)
                return

        with SpooledTemporaryFile(max_size=SPOOL_THRESHOLD) as body:
            size = 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"")
                size += len(chunk)
                if size > limit:
                    await PlainTextResponse(message_for_size, status_code=413)(scope, receive, send)
                    return
                if chunk:
                    await run_in_threadpool(body.write, chunk)
                if not message.get("more_body", False):
                    break

            await run_in_threadpool(body.seek, 0)
            remaining = size
            ended = False

            async def replay() -> Message:
                nonlocal remaining, ended
                if ended:
                    return await receive()
                chunk = await run_in_threadpool(body.read, READ_CHUNK) if remaining else b""
                remaining -= len(chunk)
                ended = remaining == 0
                return {"type": "http.request", "body": chunk, "more_body": not ended}

            await self.app(scope, replay, send)
