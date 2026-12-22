"""Refuse oversized uploads while they arrive, before the whole body is written to a temporary file."""

from __future__ import annotations

from fastapi import HTTPException, status
from fastapi.responses import JSONResponse

from datadigest.config import get_settings

UPLOAD_PATH = "/api/datasets"
# Multipart boundaries and part headers come on top of the file itself.
OVERHEAD_BYTES = 64 * 1024


class UploadSizeLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"].rstrip("/") != UPLOAD_PATH:
            return await self.app(scope, receive, send)
        settings = get_settings()
        limit = settings.max_upload_bytes + OVERHEAD_BYTES
        message = f"File is larger than {settings.max_upload_mb} MB"
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            response = JSONResponse({"detail": message}, status_code=status.HTTP_413_CONTENT_TOO_LARGE)
            return await response(scope, receive, send)

        received = 0

        async def counted():  # a chunked request declares no length, so count what arrives
            nonlocal received
            event = await receive()
            received += len(event.get("body", b""))
            if received > limit:
                raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, message)
            return event

        await self.app(scope, counted, send)
