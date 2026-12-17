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
from kiro_headless_service.domain.model import RuntimeFailure, ServiceError, State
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


def upload_batch(client, attachments, count=None, **options):
    body = {
        "profile": "document-analysis",
        "input": "Compare the attachments.",
        "attachment_count": len(attachments) if count is None else count,
    } | options
    return client.post(
        URL,
        headers={**HEADERS, "Idempotency-Key": "batch-key"},
        data={"request": json.dumps(body)},
        files=[("files[]", attachment) for attachment in attachments],
    )


def test_batch_count_gate_and_vision_opt_in(enabled):
    attachments = [("same.csv", b"id,value\n1,2", "text/csv")]
    with TestClient(create_app(enabled)) as client:
        assert upload_batch(client, attachments).status_code == 403
        enabled.file_batch_enabled = True
        assert upload_batch(client, attachments, count=2).status_code == 422
        assert upload_batch(client, [("a.png", picture(), "image/png")]).status_code == 403
        assert (
            client.post(
                URL,
                headers=HEADERS,
                files=[("file", ("a", b"text")), ("files[]", attachments[0])],
            ).status_code
            == 422
        )


@pytest.mark.integration
def test_batch_receipt_idempotency_and_cancel(enabled, store):
    import hashlib

    enabled.file_batch_enabled = True
    store.settings = enabled
    attachments = [
        ("same.csv", b"id,value\n1,2", "text/csv"),
        ("same.csv", b"id,value\n1,3", "text/csv"),
        ("note.txt", b"original", "text/plain"),
    ]
    with TestClient(create_app(enabled, store)) as client:
        submitted = upload_batch(client, attachments)
        assert submitted.status_code == 202, submitted.text
        job = submitted.json()["id"]
        receipt = f"/v1/file-jobs/{job}/inputs"
        assert client.get(receipt, headers=BOB).status_code == 404
        result = client.get(receipt, headers=HEADERS)
        assert result.status_code == 200
        assert [(x["id"], x["name"], x["sha256"]) for x in result.json()] == [
            (f"F{i}", name, hashlib.sha256(raw).hexdigest())
            for i, (name, raw, _) in enumerate(attachments, 1)
        ]
        assert upload_batch(client, attachments).json()["id"] == job
        changed = [*attachments[:2], ("note.txt", b"changed", "text/plain")]
        assert upload_batch(client, changed).status_code == 409
        assert len(list(Path(enabled.file_input_dir).glob("*.upload"))) == 1
        assert store.cancel("alice", job)["state"] == "CANCELLED"
        assert not list(Path(enabled.file_input_dir).iterdir())


@pytest.mark.integration
@pytest.mark.parametrize("state", [State.QUEUED, State.RUNNING])
def test_cleanup_preserves_active_file_batch(enabled, store, state):
    enabled.file_batch_enabled = True
    store.settings = enabled
    attachments = [("a.txt", b"first", "text/plain"), ("b.txt", b"second", "text/plain")]
    with TestClient(create_app(enabled, store)) as client:
        submitted = upload_batch(client, attachments)
        assert submitted.status_code == 202, submitted.text
        job = submitted.json()["id"]

    claim = store.claim("runner:test") if state == State.RUNNING else None
    assert store.job("alice", job)["state"] == state
    directory = Path(enabled.file_input_dir)
    staged = directory / f"{job}.upload"
    orphan = directory / f"{uuid4()}.upload"
    orphan.write_bytes(b"orphan")

    store.cleanup()

    assert staged.read_bytes() == b"firstsecond"
    assert not orphan.exists()
    if claim:
        assert store.finish(job, claim["token"], State.SUCCEEDED, {"text": "done"}, [])
    else:
        assert store.cancel("alice", job)["state"] == State.CANCELLED
    assert not staged.exists()


def worksheet():
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = "Totals"
    book.active.append(["invoice", 812])
    book.active.append(["uncomputed", "=B1+3"])
    content = BytesIO()
    book.save(content)
    book.close()
    return content.getvalue()


def scanned_pdf(color):
    output = BytesIO()
    Image.new("RGB", (70, 60), color).save(output, format="PDF")
    return output.getvalue()


def visual_settings(settings):
    settings.file_batch_enabled = True
    settings.models = ["approved-vision-test"]
    settings.file_batch_vision_model = "approved-vision-test"


async def test_prepare_scans_and_spreadsheets_with_exact_receipt(enabled, tmp_path, monkeypatch):
    from kiro_headless_service.api.file_jobs import BatchPart
    from kiro_headless_service.infrastructure.batch_runtime import prepare_inputs

    monkeypatch.setenv("KIRO_API_KEY", "must-not-pass-to-file-parser")
    parts = [
        BatchPart("scan.pdf", "pdf", scanned_pdf("green")),
        BatchPart("visual.png", "png", picture()),
        BatchPart("data.xlsx", "xlsx", worksheet()),
    ]
    stage = tmp_path / "batch.upload"
    stage.write_bytes(b"".join(x.raw for x in parts))
    receipt = [x.receipt(i) for i, x in enumerate(parts, 1)]
    settings = {
        "request": {"file_batch": receipt},
        "staged_input": str(stage),
        "timeout_seconds": 10,
    }
    work = tmp_path / "work"
    work.mkdir()
    context, paths = await prepare_inputs(settings, work)
    assert paths == ["inputs/F1-p01.png", "inputs/F2.png", "inputs/F3.jsonl"]
    assert "scan.pdf" in context and "Use read_file on all listed paths" in context
    with Image.open(work / paths[0]) as page:
        r, g, b = page.convert("RGB").getpixel((1, 1))
        assert g > r + 50 and g > b + 50
    assert (work / paths[1]).read_bytes() == picture()
    rows = [json.loads(line) for line in (work / paths[2]).read_text().splitlines()]
    assert rows == [
        {"sheet": "Totals", "row": 1, "cells": ["invoice", 812]},
        {"sheet": "Totals", "row": 2, "cells": ["uncomputed", "=B1+3"]},
    ]
    assert not (work / "inputs/F1.pdf").exists()
    assert not (work / "inputs/F3.xlsx").exists()


@pytest.mark.integration
async def test_one_worker_reads_one_mixed_batch(enabled, store, fake_cli):
    visual_settings(enabled)
    store.settings = enabled
    attachments = [
        ("scanned.pdf", scanned_pdf("green"), "application/pdf"),
        ("diagram.png", picture(), "image/png"),
        (
            "totals.xlsx",
            worksheet(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
    ]
    with TestClient(create_app(enabled, store)) as client:
        job = upload_batch(client, attachments, input="scenario:batch")
        assert job.status_code == 202, job.text
        job_id = job.json()["id"]
        runtime = KiroRuntime(str(fake_cli), enabled.temp_dir)
        assert await Runner(store, runtime, 6).once()
        completed = client.get(f"/v1/jobs/{job_id}", headers=HEADERS).json()
        assert completed["state"] == "SUCCEEDED", completed
        result = client.get(f"/v1/jobs/{job_id}/result", headers=HEADERS).json()
        assert set(result["data"]["coverage"]) == {"F1", "F2", "F3"}
        assert completed["attempts"] == 1
        assert not list(Path(enabled.file_input_dir).iterdir())
        assert not list(Path(enabled.temp_dir).glob("run-*"))


@pytest.mark.integration
async def test_invalid_pdf_reports_file_and_cleans_batch(enabled, store, fake_cli):
    visual_settings(enabled)
    store.settings = enabled
    with TestClient(create_app(enabled, store)) as client:
        job = upload_batch(
            client,
            [
                ("note.txt", b"sample", "text/plain"),
                ("broken.pdf", b"%PDF-1.7\nbroken", "application/pdf"),
            ],
        )
        assert job.status_code == 202, job.text
        assert await Runner(store, KiroRuntime(str(fake_cli), enabled.temp_dir), 6).once()
        result = client.get(f"/v1/jobs/{job.json()['id']}", headers=HEADERS).json()
        assert result["state"] == "FAILED"
        assert result["error"] == "ATTACHMENT_F2_UNREADABLE"
        assert not list(Path(enabled.file_input_dir).iterdir())
        assert not list(Path(enabled.temp_dir).glob("run-*"))


@pytest.mark.integration
@pytest.mark.skipif(not os.getenv("N8N_TEST_BIN"), reason="requires an isolated n8n 2.45.7 binary")
def test_n8n_chat_trigger_batch(enabled, store, fake_cli, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    import httpx

    visual_settings(enabled)
    store.settings = enabled
    n8n_bin = os.environ["N8N_TEST_BIN"]
    example = json.loads(Path("examples/n8n/chat-file-batch.json").read_text())
    workflow_id = uuid4().hex[:16]
    example["id"] = workflow_id
    trigger = example["nodes"][0]
    trigger["webhookId"] = str(uuid4())
    trigger["parameters"].update(public=True, mode="webhook", authentication="none")
    attachments = [
        ("scan.pdf", scanned_pdf("green"), "application/pdf"),
        ("diagram.png", picture(), "image/png"),
        (
            "totals.xlsx",
            worksheet(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
    ]
    with socket.socket() as api_socket, socket.socket() as chat_socket:
        api_socket.bind(("127.0.0.1", 0))
        chat_socket.bind(("127.0.0.1", 0))
        http_port = chat_socket.getsockname()[1]
        chat_socket.close()
        api_url = f"http://127.0.0.1:{api_socket.getsockname()[1]}"
        for node in example["nodes"]:
            if node["type"] != "n8n-nodes-base.httpRequest":
                continue
            params = node["parameters"]
            params["url"] = params["url"].replace("https://example.invalid", api_url)
            params.pop("genericAuthType")
            params.update(authentication="none", sendHeaders=True)
            headers = params.setdefault("headerParameters", {}).setdefault("parameters", [])
            headers.append({"name": "Authorization", "value": HEADERS["Authorization"]})
        workflow = tmp_path / "n8n-batch.json"
        workflow.write_text(json.dumps(example))
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "N8N_USER_FOLDER": str(tmp_path),
            "N8N_DIAGNOSTICS_ENABLED": "false",
            "N8N_VERSION_NOTIFICATIONS_ENABLED": "false",
            "N8N_TEMPLATES_ENABLED": "false",
            # The CLI publishes to the DB directly; let the disposable server
            # register active workflows synchronously during startup.
            "N8N_USE_WORKFLOW_PUBLICATION_SERVICE": "false",
            "N8N_LISTEN_ADDRESS": "127.0.0.1",
            "N8N_PORT": str(http_port),
            "N8N_RUNNERS_BROKER_PORT": str(http_port + 1),
            "N8N_LOG_LEVEL": "info",
        }
        if db_url := os.getenv("N8N_TEST_DATABASE_URL"):
            from urllib.parse import urlsplit

            db = urlsplit(db_url)
            env.update(
                DB_TYPE="postgresdb",
                DB_POSTGRESDB_HOST=db.hostname or "127.0.0.1",
                DB_POSTGRESDB_PORT=str(db.port or 5432),
                DB_POSTGRESDB_USER=db.username or "",
                DB_POSTGRESDB_PASSWORD=db.password or "",
                DB_POSTGRESDB_DATABASE=db.path.lstrip("/"),
            )
        for args in (
            ["import:workflow", f"--input={workflow}"],
            ["publish:workflow", f"--id={workflow_id}"],
        ):
            subprocess.run([n8n_bin, *args], env=env, check=True, timeout=120)
        log = tmp_path / "n8n-batch.log"
        server = uvicorn.Server(uvicorn.Config(create_app(enabled, store), log_level="error"))
        api_thread = threading.Thread(target=server.run, kwargs={"sockets": [api_socket]})
        api_thread.start()
        try:
            with (
                log.open("w+") as logs,
                subprocess.Popen(
                    [n8n_bin, "start"], env=env, stdout=logs, stderr=subprocess.STDOUT
                ) as n8n,
                ThreadPoolExecutor(max_workers=1) as executor,
            ):
                try:
                    chat = f"http://127.0.0.1:{http_port}"
                    for _ in range(200):
                        try:
                            health = httpx.get(
                                chat + "/healthz/readiness", timeout=1, trust_env=False
                            )
                            ready = "Editor is now accessible" in log.read_text()
                            if server.started and health.is_success and ready:
                                break
                        except httpx.RequestError:
                            pass
                        if n8n.poll() is not None:
                            pytest.fail(log.read_text()[-5000:])
                        time.sleep(0.2)
                    else:
                        pytest.fail(log.read_text()[-5000:])
                    request = executor.submit(
                        httpx.post,
                        chat + f"/webhook/{trigger['webhookId']}/chat",
                        data={
                            "action": "sendMessage",
                            "sessionId": "file-batch-test",
                            "chatInput": "scenario:batch",
                        },
                        files=[("files", a) for a in attachments],
                        timeout=45,
                        trust_env=False,
                    )
                    assert run_submitted_batch(store, enabled, fake_cli, request, attachments)
                    outcome = request.result()
                    assert outcome.status_code == 200, outcome.text
                    assert "Joint synthetic batch" in outcome.text, outcome.text
                finally:
                    n8n.terminate()
                    try:
                        n8n.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        n8n.kill()
                        n8n.wait()
        finally:
            server.should_exit = True
            api_thread.join(timeout=10)


def run_submitted_batch(store, enabled, fake_cli, response, attachments):
    import hashlib

    from sqlalchemy import select

    for _ in range(180):
        with store.db() as db:
            row = db.scalar(select(Job))
        if row is not None:
            break
        if response.done():
            pytest.fail(response.result().text)
        time.sleep(0.2)
    else:
        pytest.fail("n8n did not submit the mixed batch")
    expected = [(name, hashlib.sha256(raw).hexdigest()) for name, raw, _ in attachments]
    assert [(x["name"], x["sha256"]) for x in store.input_receipt("alice", row.id)] == expected
    return asyncio.run(Runner(store, KiroRuntime(str(fake_cli), enabled.temp_dir), 6).once())


def test_xlsx_macro_marker_is_rejected(tmp_path):
    from zipfile import ZipFile

    from kiro_headless_service.infrastructure.batch_prepare import check_workbook

    path = tmp_path / "workbook.xlsx"
    path.write_bytes(worksheet())
    with ZipFile(path, "a") as archive:
        archive.writestr("xl/vbaProject.bin", b"synthetic-marker-no-executable-content")
    with pytest.raises(ValueError, match="macro"):
        check_workbook(path)


def test_batch_total_limit_counts_all_parts(enabled):
    enabled.file_batch_enabled = True
    enabled.max_file_batch_bytes = 10
    attachments = [("data.txt", b"a" * 6, "text/plain")] * 2
    with TestClient(create_app(enabled)) as client:
        assert upload_batch(client, attachments).status_code == 413
