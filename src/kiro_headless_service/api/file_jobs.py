"""Bounded multipart file jobs, separate from JSON and session limits."""

import asyncio
import hashlib
import io
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal

from fastapi import Request
from PIL import Image
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from kiro_headless_service.application.contracts import JobRequest, StrictModel, parse_json
from kiro_headless_service.application.service import JobService
from kiro_headless_service.domain.model import BatchInput, Consumer, ServiceError
from kiro_headless_service.infrastructure.config import Settings

FILE_BODY = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["request"],
                "oneOf": [{"required": ["file"]}, {"required": ["files[]"]}],
                "additionalProperties": False,
                "properties": {
                    "request": {"type": "string", "description": "JSON-encoded JobRequest"},
                    "file": {"type": "string", "format": "binary"},
                    "files[]": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 8,
                        "items": {"type": "string", "format": "binary"},
                        "description": "Repeated parts; request JSON must include attachment_count",
                    },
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
PDF = "application/pdf"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
VISUAL_TYPES = {"png", "jpg", "pdf"}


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


class AttachmentReceipt(StrictModel):
    id: str
    name: str
    kind: Literal["pdf", "xlsx", "png", "jpg", "csv", "txt", "md", "json"]
    size: int
    sha256: str


@dataclass(frozen=True)
class BatchPart:
    name: str
    kind: str
    raw: bytes

    def receipt(self, index: int) -> dict[str, Any]:
        return {
            "id": f"F{index}",
            "name": self.name,
            "kind": self.kind,
            "size": len(self.raw),
            "sha256": hashlib.sha256(self.raw).hexdigest(),
        }


def batch_kind(media: str, raw: bytes) -> str:
    if media == PDF and raw.startswith(b"%PDF-"):
        return "pdf"
    if media == XLSX and raw.startswith(b"PK\x03\x04"):
        return "xlsx"
    if media in {PDF, XLSX}:
        raise ServiceError("INVALID_FILE", "Invalid file signature", 422)
    return validate_content(media, raw)


async def read_part(file: UploadFile, settings: Settings) -> tuple[str, bytes]:
    raw = await file.read(settings.max_file_bytes + 1)
    if len(raw) > settings.max_file_bytes:
        raise ServiceError("REQUEST_TOO_LARGE", "File exceeds the limit", 413)
    media = (file.content_type or "").split(";")[0].strip().lower()
    return media, raw


def check_manifest(data: Any, count: int) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ServiceError("INVALID_INPUT", "Expected a request object", 422)
    expected = data.pop("attachment_count", None)
    if type(expected) is not int or expected != count:
        raise ServiceError("ATTACHMENT_COUNT_MISMATCH", "Attachment count does not match", 422)
    if data.get("response_format") is not None:
        raise ServiceError("INVALID_INPUT", "Batch jobs use the built-in response schema", 422)
    return data


def validate_job(data: Any, settings: Settings) -> JobRequest:
    try:
        body = JobRequest.model_validate(data)
    except (ValueError, RecursionError) as exc:
        raise ServiceError("INVALID_INPUT", "Invalid job request", 422) from exc
    if body.profile != settings.file_input_profile:
        raise ServiceError("ACCESS_DENIED", "Use the authorized file profile", 403)
    return body


def batch_payload(parts: list[BatchPart], body: JobRequest, settings: Settings) -> BatchInput:
    if any(part.kind in VISUAL_TYPES for part in parts):
        if not settings.file_batch_vision_model:
            raise ServiceError("FILE_BATCH_VISION_DISABLED", "Visual batch input is disabled", 403)
        if body.model and body.model != settings.file_batch_vision_model:
            raise ServiceError("ACCESS_DENIED", "Use the configured batch vision model", 403)
        body.model = settings.file_batch_vision_model
    return BatchInput(
        [part.receipt(index) for index, part in enumerate(parts, 1)],
        b"".join(part.raw for part in parts),
    )


async def read_batch(files: list[Any], settings: Settings) -> list[BatchPart]:
    parts: list[BatchPart] = []
    remaining = settings.max_file_batch_bytes
    for file in files:
        if not isinstance(file, UploadFile):
            raise ServiceError("INVALID_INPUT", "Expected binary files[] parts", 422)
        media, raw = await read_part(file, settings)
        remaining -= len(raw)
        if remaining < 0:
            raise ServiceError("REQUEST_TOO_LARGE", "Batch exceeds the limit", 413)
        kind = await asyncio.to_thread(batch_kind, media, raw)
        base = PurePosixPath((file.filename or "").replace("\\", "/")).name
        name = "".join(c for c in base if c.isprintable())[:160] or f"attachment.{kind}"
        parts.append(BatchPart(name, kind, raw))
    return parts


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

    total = 0
    file_limit = settings.max_file_bytes
    batch_limit = settings.max_file_batch_bytes if settings.file_batch_enabled else 0

    async def bounded() -> AsyncGenerator[bytes]:
        nonlocal total
        async for chunk in request.stream():
            total += len(chunk)
            if total > max(file_limit, batch_limit) + settings.max_body_bytes:
                raise UploadTooLarge("Request too large")
            yield chunk

    parser = MultiPartParser(
        request.headers,
        bounded(),
        max_files=settings.max_file_batch_count if settings.file_batch_enabled else 1,
        max_fields=1,
        max_part_size=settings.max_body_bytes,
    )
    try:
        form = await parser.parse()
    except UploadTooLarge as exc:
        raise ServiceError("REQUEST_TOO_LARGE", "Upload exceeds the limit", 413) from exc
    except (MultiPartException, ValueError) as exc:
        raise ServiceError("INVALID_INPUT", "Invalid multipart request", 422) from exc
    try:
        field = form.get("request")
        if not isinstance(field, str):
            raise ServiceError("INVALID_INPUT", "Expected a request field", 422)
        try:
            data = parse_json(field)
        except (ValueError, RecursionError) as exc:
            raise ServiceError("INVALID_INPUT", "Invalid job request", 422) from exc
        if (files := form.getlist("files[]")) and set(form) == {"request", "files[]"}:
            if not settings.file_batch_enabled:
                raise ServiceError("FILE_BATCH_DISABLED", "File batches are disabled", 403)
            body = validate_job(check_manifest(data, len(files)), settings)
            payload = batch_payload(await read_batch(files, settings), body, settings)
            return await asyncio.to_thread(
                service.submit_batch, who, body, key, request.state.correlation_id, payload
            )
        file = form.get("file")
        if not isinstance(file, UploadFile) or len(form.multi_items()) != 2:
            raise ServiceError("INVALID_INPUT", "Use either file or files[] parts", 422)
        if total > file_limit + settings.max_body_bytes:
            raise ServiceError("REQUEST_TOO_LARGE", "Upload exceeds the limit", 413)
        body = validate_job(data, settings)
        mime, raw = await read_part(file, settings)
        suffix = await asyncio.to_thread(validate_content, mime, raw)
        return await asyncio.to_thread(
            service.submit_file, who, body, key, request.state.correlation_id, suffix, raw
        )
    finally:
        await form.close()
