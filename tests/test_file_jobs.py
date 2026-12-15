import asyncio
import json
import os
import socket
import subprocess
import threading
import time
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import func, update

from kiro_headless_service.api.app import create_app
from kiro_headless_service.api.file_jobs import validate_content
from kiro_headless_service.application.worker import Runner
from kiro_headless_service.domain.model import RuntimeFailure, ServiceError
from kiro_headless_service.infrastructure.config import Profile, Settings
from kiro_headless_service.infrastructure.runtime import KiroRuntime
from kiro_headless_service.infrastructure.store import Store
from kiro_headless_service.infrastructure.tables import Job

HEADERS = {"Authorization": "Bearer a-test-token-at-least-24-characters"}
BOB = {"Authorization": "Bearer b-test-token-at-least-24-characters"}
URL = "/v1/file-jobs"


def picture(fmt="PNG"):
    data = BytesIO()
    Image.new("RGB", (2, 3), "blue").save(data, format=fmt)
    return data.getvalue()


def upload(client, data=b"sample", media="text/plain", headers=HEADERS, **options):
    body = {"profile": "document-analysis", "input": "scenario:file"} | options
    return client.post(
        URL,
        headers=headers,
        data={"request": json.dumps(body)},
        files={"file": ("client-name.dat", data, media)},
    )


@pytest.fixture
def enabled(settings, tmp_path):
    directory = tmp_path / "uploads"
    directory.mkdir(mode=0o700)
    settings.file_input_dir = str(directory)
    settings.kiro_key_ref = "env:TEST_KIRO_KEY"
    settings.profiles["document-analysis"] = Profile(tools=["read_file"])
    settings.consumers["alice"].profiles.append("document-analysis")
    return Settings.model_validate(settings.model_dump(mode="json", by_alias=True))


def test_disabled_unless_explicit(settings):
    with TestClient(create_app(settings)) as client:
        assert upload(client).status_code == 403
        assert upload(client, headers={}).status_code == 401


def test_scope_and_limits(enabled):
    enabled.max_file_bytes = 256
    with TestClient(create_app(enabled)) as client:
        assert upload(client, headers=BOB).status_code == 403
        assert upload(client, profile="default").status_code == 403
        assert upload(client, agent="custom").status_code == 403
        assert upload(client, mcp_servers=["echo"]).status_code == 403
        assert upload(client, b"a" * 257).status_code == 413
        assert upload(client, b"a" * 300000).status_code == 413
        assert upload(client, b"bad", "image/jpeg").status_code == 422
        assert upload(client, picture(), "image/jpeg").status_code == 422
        assert upload(client, b"bad", "application/pdf").status_code == 415
        assert upload(client, b"").status_code == 422
        assert upload(client, b"\0").status_code == 422
        assert upload(client, b"{}", "text/plain", input="").status_code == 422
        assert client.post(URL, json={}, headers=HEADERS).status_code == 415
        body = {"profile": "document-analysis", "input": "plain"}
        assert client.post("/v1/jobs", json=body, headers=HEADERS).status_code == 403
        duplicate = [("file", ("a", b"one")), ("file", ("b", b"two"))]
        assert client.post(URL, files=duplicate, headers=HEADERS).status_code == 422
    assert not list(Path(enabled.file_input_dir).iterdir())


def test_profile_rejects_excess_permissions(enabled):
    enabled.profiles["document-analysis"].tools.append("shell")
    with pytest.raises(ValueError, match="read_file"):
        Settings.model_validate(enabled.model_dump(mode="json", by_alias=True))


def test_private_directory_required(enabled):
    directory = Path(enabled.file_input_dir)
    directory.chmod(0o755)
    with pytest.raises(ValueError, match="private mode"):
        Settings.model_validate(enabled.model_dump(mode="json", by_alias=True))


def test_supported_content():
    assert validate_content("image/jpeg", picture("JPEG")) == "jpg"
    assert validate_content("application/octet-stream", picture()) == "png"
    assert validate_content("text/markdown", b"# Hello") == "md"
    assert validate_content("text/csv", b"a,b\n1,2") == "csv"
    assert validate_content("application/json", b"{}") == "json"
    with pytest.raises(ServiceError):
        validate_content("application/json", b"{oops")


@pytest.mark.integration
async def test_n8n_job_survives_restart_and_retries(enabled, store, fake_cli):
    store.settings = enabled
    headers = {**HEADERS, "Idempotency-Key": "unique-file"}
    raw = picture()
    directory = Path(enabled.file_input_dir)
    with TestClient(create_app(enabled, store)) as client:
        accepted = upload(client, raw, "image/png", headers)
        assert accepted.status_code == 202, accepted.text
        job = accepted.json()["id"]
        url = f"/v1/jobs/{job}"
        assert accepted.headers["Location"] == url
        assert client.get(url, headers=BOB).status_code == 404
        assert upload(client, raw, "image/png", headers).json()["id"] == job
        assert upload(client, headers=headers).status_code == 409
        staged = directory / f"{job}.upload"
        assert list(directory.iterdir()) == [staged]
        assert staged.read_bytes() == raw
        assert staged.stat().st_mode & 0o777 == 0o600
        assert client.get(url + "/artifacts", headers=HEADERS).json() == []

        class PrelaunchFailure:
            async def execute(self, snapshot, prompt, emit):
                raise RuntimeFailure("RUNTIME_LAUNCH_FAILED", safe_to_retry=True)

        assert await Runner(store, PrelaunchFailure(), 6).once()
        assert store.job("alice", job)["state"] == "QUEUED"
        with store.db.begin() as db:
            db.execute(update(Job).values(available_at=func.now()))
        orphan = directory / f"{uuid4()}.upload"
        orphan.write_bytes(b"orphan")
        interrupted = directory / f"{uuid4()}.pending"
        interrupted.write_bytes(b"part")
        os.utime(interrupted, (10, 10))
        store.cleanup()
        assert not orphan.exists() and staged.exists()
        assert not interrupted.exists()
        restarted = Store(enabled)
        try:
            runtime = KiroRuntime(str(fake_cli), enabled.temp_dir)
            assert await Runner(restarted, runtime, 6).once()
        finally:
            restarted.engine.dispose()
        assert client.get(url, headers=HEADERS).json()["state"] == "SUCCEEDED"
        assert client.get(url + "/result", headers=HEADERS).json()["text"] == "File received"
        assert upload(client, raw, "image/png", headers).json()["id"] == job
        assert not list(directory.iterdir())
        assert not list(Path(enabled.temp_dir).glob("run-*"))


@pytest.mark.integration
def test_concurrent_uploads_share_one_job(enabled, store):
    from concurrent.futures import ThreadPoolExecutor

    store.settings = enabled
    headers = {**HEADERS, "Idempotency-Key": "parallel-file"}
    with TestClient(create_app(enabled, store)) as client, ThreadPoolExecutor(4) as pool:
        responses = list(pool.map(lambda _: upload(client, headers=headers), range(8)))
        assert {r.status_code for r in responses} == {202}
        (job,) = {r.json()["id"] for r in responses}
        directory = Path(enabled.file_input_dir)
        assert list(directory.iterdir()) == [directory / f"{job}.upload"]
        store.cancel("alice", job)
        assert not list(directory.iterdir())


@pytest.mark.integration
async def test_cancel_and_checksum_mismatch(enabled, store, fake_cli):
    store.settings = enabled
    directory = Path(enabled.file_input_dir)
    with TestClient(create_app(enabled, store)) as client:
        job = upload(client, b"hello").json()["id"]
        assert store.cancel("alice", job)["state"] == "CANCELLED"
        assert not list(directory.iterdir())
        job = upload(client, b"hello").json()["id"]
        (directory / f"{job}.upload").write_bytes(b"other")
        assert await Runner(store, KiroRuntime(str(fake_cli), enabled.temp_dir), 6).once()
        assert store.job("alice", job)["state"] == "FAILED"
        assert not list(directory.iterdir())


@pytest.mark.integration
@pytest.mark.skipif(os.getenv("RUN_N8N_UPLOAD") != "1", reason="opt-in Linux Docker test")
def test_n8n_container(enabled, store, fake_cli):
    """Exercise the shipped workflow against a loopback server and synthetic credentials."""
    store.settings = enabled
    example = json.loads(Path("examples/n8n/file-job.json").read_text())
    example["id"] = "KhsUploadDevTest"
    params = example["nodes"][-1]["parameters"]
    params.pop("genericAuthType")
    params.update(
        authentication="none",
        sendHeaders=True,
        headerParameters={
            "parameters": [{"name": "Authorization", "value": HEADERS["Authorization"]}]
        },
    )
    params["bodyParameters"]["parameters"][0]["value"] = json.dumps(
        {"profile": enabled.file_input_profile, "input": "scenario:file"}
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        params["url"] = f"http://127.0.0.1:{sock.getsockname()[1]}{URL}"
        config = uvicorn.Config(create_app(enabled, store), log_level="error")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            assert server.started
            subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-i",
                    "--network=host",
                    "-e",
                    "N8N_DIAGNOSTICS_ENABLED=false",
                    "-e",
                    "N8N_VERSION_NOTIFICATIONS_ENABLED=false",
                    "--entrypoint=/bin/sh",
                    "n8nio/n8n:2.45.7",
                    "-ec",
                    "cat >/tmp/sample.json && n8n import:workflow --input=/tmp/sample.json && "
                    "n8n execute --id=KhsUploadDevTest",
                ],
                input=json.dumps(example).encode(),
                check=True,
                timeout=240,
            )
        finally:
            server.should_exit = True
            thread.join(timeout=10)
    (staged,) = Path(enabled.file_input_dir).glob("*.upload")
    runtime = KiroRuntime(str(fake_cli), enabled.temp_dir)
    assert asyncio.run(Runner(store, runtime, 6).once())
    assert store.result("alice", staged.stem)["text"] == "File received"
    assert not staged.exists()
