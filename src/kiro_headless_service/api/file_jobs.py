"""One bounded multipart upload, separate from JSON and session limits."""

import asyncio
import io
from collections.abc import AsyncGenerator
from typing import Any

from fastapi import Request
from PIL import Image
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from kiro_headless_service.application.contracts import JobRequest, parse_json
from kiro_headless_service.application.service import JobService
from kiro_headless_service.domain.model import Consumer, ServiceError
from kiro_headless_service.infrastructure.config import Settings

FILE_BODY = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["request", "file"],
                "additionalProperties": False,
                "properties": {
                    "request": {"type": "string", "description": "JSON-encoded JobRequest"},
                    "file": {"type": "string", "format": "binary"},
                },
            }
        }
    },
}
TEXT_TYPES = {
    "text/plain": "txt",
    "text/markdown": "md",
    "text/csv": "csv",
    "application/json": "json",
}
IMAGE_TYPES = {"image/jpeg": "JPEG", "image/png": "PNG"}


def validate_content(media: str, content: bytes) -> str:
    if not content:
        raise ServiceError("INVALID_FILE", "Empty file", 422)
    try:
        if media in TEXT_TYPES:
            value = content.decode("utf-8-sig")
            if not value.strip() or any(ord(c) < 32 and c not in "\r\n\t" for c in value):
                raise ValueError
            if media == "application/json":
                parse_json(value)
            return TEXT_TYPES[media]
        if media in IMAGE_TYPES or media == "application/octet-stream":
            with Image.open(io.BytesIO(content), formats=("PNG", "JPEG")) as image:
                if media in IMAGE_TYPES and image.format != IMAGE_TYPES[media]:
                    raise ValueError
                if image.width * image.height > 12_000_000 or getattr(image, "n_frames", 1) != 1:
                    raise ValueError
                image.load()
                return "png" if image.format == "PNG" else "jpg"
    except (OSError, ValueError, SyntaxError, RecursionError, Image.DecompressionBombError) as exc:
        raise ServiceError("INVALID_FILE", "Invalid or oversized file content", 422) from exc
    raise ServiceError("UNSUPPORTED_FILE", "Use PNG, JPEG or supported UTF-8 text", 415)


class UploadTooLarge(MultiPartException):
    pass


async def submit_upload(
    request: Request, settings: Settings, service: JobService, who: Consumer, key: str | None
) -> dict[str, Any]:
    if not settings.file_input_dir:
        raise ServiceError("FILE_INPUT_DISABLED", "File input is disabled", 403)
    if settings.file_input_profile not in who.profiles:
        raise ServiceError("ACCESS_DENIED", "File profile is not authorized", 403)
    media = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media != "multipart/form-data":
        raise ServiceError("UNSUPPORTED_MEDIA", "Expected multipart/form-data", 415)

    async def bounded() -> AsyncGenerator[bytes]:
        remaining = settings.max_file_bytes + settings.max_body_bytes
        async for chunk in request.stream():
            remaining -= len(chunk)
            if remaining < 0:
                raise UploadTooLarge("Request too large")
            yield chunk

    parser = MultiPartParser(
        request.headers, bounded(), max_files=1, max_fields=1, max_part_size=settings.max_body_bytes
    )
    try:
        form = await parser.parse()
    except UploadTooLarge as exc:
        raise ServiceError("REQUEST_TOO_LARGE", "Upload exceeds the limit", 413) from exc
    except (MultiPartException, ValueError) as exc:
        raise ServiceError("INVALID_INPUT", "Invalid multipart request", 422) from exc
    try:
        field, file = form.get("request"), form.get("file")
        if not isinstance(field, str) or not isinstance(file, UploadFile):
            raise ServiceError("INVALID_INPUT", "Expected request and file fields", 422)
        try:
            body = JobRequest.model_validate(parse_json(field))
        except (ValueError, RecursionError) as exc:
            raise ServiceError("INVALID_INPUT", "Invalid job request", 422) from exc
        if body.profile != settings.file_input_profile:
            raise ServiceError("ACCESS_DENIED", "Use the authorized file profile", 403)
        raw = await file.read(settings.max_file_bytes + 1)
        if len(raw) > settings.max_file_bytes:
            raise ServiceError("REQUEST_TOO_LARGE", "File exceeds the limit", 413)
        mime = (file.content_type or "").split(";")[0].strip().lower()
        suffix = await asyncio.to_thread(validate_content, mime, raw)
        return await asyncio.to_thread(
            service.submit_file, who, body, key, request.state.correlation_id, suffix, raw
        )
    finally:
        await form.close()
