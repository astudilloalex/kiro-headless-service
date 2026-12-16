"""Local child process for data-only attachment preparation; it gets no provider credentials."""

import hashlib
import json
import math
import os
import resource
import stat
import sys
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pypdfium2 as pdfium  # type: ignore[import-untyped]
from defusedxml.ElementTree import fromstring
from openpyxl import load_workbook

MAX_VISUALS = 12
MAX_PAGES = 8
MAX_TEXT = 65536
WORKBOOK_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"


def write_input(path: Path, data: bytes) -> str:
    path.write_bytes(data)
    path.chmod(0o400)
    return path.as_posix()


def check_workbook(path: Path) -> None:
    with ZipFile(path) as archive:
        parts = archive.infolist()
        if len(parts) > 512 or sum(x.file_size for x in parts) > 32 * 1024 * 1024:
            raise ValueError("Workbook exceeds archive limits")
        names = [x.filename.casefold() for x in parts]
        if len(names) != len(set(names)) or any("vbaproject" in name for name in names):
            raise ValueError("Workbook includes duplicate or macro parts")
        if any(x.flag_bits & 1 for x in parts):
            raise ValueError("Encrypted workbook is unsupported")
        types = fromstring(archive.read("[Content_Types].xml"))
        workbook_type = [
            entry.get("ContentType")
            for entry in types
            if (entry.get("PartName") or "").casefold() == "/xl/workbook.xml"
        ]
        if workbook_type != [WORKBOOK_TYPE] or any(
            "macro" in (entry.get("ContentType") or "").casefold() for entry in types
        ):
            raise ValueError("Only macro-free XLSX is supported")


def worksheet_data(path: Path, limit: int) -> bytes:
    check_workbook(path)
    workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    lines = bytearray()
    try:
        if not 1 <= len(workbook.worksheets) <= 8:
            raise ValueError("Workbook exceeds sheet limits")
        for sheet in workbook.worksheets:
            sheet.reset_dimensions()
            for number, row in enumerate(sheet.values, 1):
                if number > 1000 or len(row) > 64:
                    raise ValueError("Workbook exceeds row or column limits")
                line = (
                    json.dumps(
                        {"sheet": sheet.title, "row": number, "cells": row},
                        ensure_ascii=False,
                        default=str,
                    ).encode("utf-8")
                    + b"\n"
                )
                if len(line) + len(lines) > limit:
                    raise ValueError("Workbook exceeds extraction limit")
                lines.extend(line)
    finally:
        workbook.close()
    return bytes(lines) or b"Workbook has no populated rows.\n"


def pdf_pages(source: Path, remaining: int) -> list[str]:
    paths: list[str] = []
    with pdfium.PdfDocument(source) as doc:
        if not 1 <= len(doc) <= min(remaining, MAX_PAGES):
            raise ValueError("PDF exceeds page limits")
        for number, page in enumerate(doc, 1):
            try:
                width, height = page.get_size()
                if min(width, height) <= 0 or not math.isfinite(width + height):
                    raise ValueError("Invalid PDF page dimensions")
                target = source.with_name(f"{source.stem}-p{number:02}.png")
                # Bound total pixels; preserve page proportions without cropping.
                scale = min(2.0, 1800 / max(width, height))
                bitmap = page.render(scale=scale)
                try:
                    bitmap.to_pil().save(target, format="PNG")
                finally:
                    bitmap.close()
                target.chmod(0o400)
                paths.append(target.as_posix())
            finally:
                page.close()
    return paths


def prepare_batch(source: Path, manifest: list[dict[str, Any]]) -> dict[str, list[str]]:
    directory = Path("inputs")
    directory.mkdir(mode=0o700)
    result: dict[str, list[str]] = {}
    visual_left, text_left = MAX_VISUALS, MAX_TEXT
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != sum(p["size"] for p in manifest):
            raise ValueError("Invalid staged batch")
        for attachment in manifest:
            identity = attachment["id"]
            try:
                raw = stream.read(attachment["size"])
                if hashlib.sha256(raw).hexdigest() != attachment["sha256"]:
                    raise ValueError("Attachment checksum mismatch")
                path = directory / f"{identity}.{attachment['kind']}"
                paths = write_derivatives(path, raw, visual_left, text_left)
                result[identity] = paths
                if paths[0].endswith((".png", ".jpg")):
                    visual_left -= len(paths)
                else:
                    text_left -= Path(paths[0]).stat().st_size
            except Exception as exc:
                # Own receipt IDs, never parser errors, paths, contents or uploaded filenames.
                print(json.dumps({"failed": identity}), flush=True)
                raise ValueError("Attachment preparation failed") from exc
    return result


def write_derivatives(path: Path, raw: bytes, visual_left: int, text_left: int) -> list[str]:
    match path.suffix:
        case ".pdf":
            write_input(path, raw)
            images = pdf_pages(path, visual_left)
            path.unlink()
            return images
        case ".xlsx":
            write_input(path, raw)
            data = worksheet_data(path, text_left)
            path.unlink()
            return [write_input(path.with_suffix(".jsonl"), data)]
        case ".png" | ".jpg":
            if visual_left < 1:
                raise ValueError("Batch image limit reached")
        case _:
            if len(raw) > text_left:
                raise ValueError("Batch text limit reached")
    return [write_input(path, raw)]


def main() -> int:
    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        manifest = json.load(sys.stdin)
        print(json.dumps({"paths": prepare_batch(Path(sys.argv[1]), manifest)}), flush=True)
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
