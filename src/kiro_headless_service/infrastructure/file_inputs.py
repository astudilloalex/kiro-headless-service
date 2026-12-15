"""Private staging for a single file. Paths and names are always service-generated."""

import hashlib
import os
import stat
from contextlib import suppress
from pathlib import Path
from typing import Any

from kiro_headless_service.domain.model import RuntimeFailure, ServiceError


def discard(path: Path) -> None:
    # Cleanup also sweeps abandoned files after crashes or transient storage errors.
    with suppress(OSError):
        path.unlink(missing_ok=True)


def stage(path: Path, content: bytes) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError:
            discard(path)
            raise
    except OSError as exc:
        raise ServiceError("FILE_STORAGE_UNAVAILABLE", "Cannot stage file input", 503) from exc


def materialize_input(snapshot: dict[str, Any], workspace: Path) -> None:
    source = snapshot["request"]["file_input"]
    relative = source["path"]
    try:
        fd = os.open(snapshot["staged_input"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != source["size"]:
                raise RuntimeFailure("FILE_INPUT_INVALID")
            raw = stream.read(info.st_size + 1)
        if hashlib.sha256(raw).hexdigest() != source["sha256"]:
            raise RuntimeFailure("FILE_INPUT_INVALID")
        (workspace / "inputs").mkdir(mode=0o700)
        target = workspace / relative
        target.write_bytes(raw)
        target.chmod(0o400)
    except OSError as exc:
        raise RuntimeFailure("FILE_INPUT_UNAVAILABLE") from exc
