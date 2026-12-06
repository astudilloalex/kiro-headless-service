import json
import os
import secrets
import shutil

import pytest

from kiro_headless_service.application.contracts import JobRequest
from kiro_headless_service.application.service import build_prompt
from kiro_headless_service.infrastructure.config import Policy
from kiro_headless_service.infrastructure.runtime import KiroRuntime

pytestmark = [
    pytest.mark.kiro,
    pytest.mark.skipif(
        os.environ.get("RUN_KIRO_SMOKE") != "1",
        reason="RUN_KIRO_SMOKE=1 explicitly enables provider inference",
    ),
]


async def run_with_provider(settings, request):
    policy = Policy(settings)
    snapshot = policy.snapshot(
        policy.authenticate("a-test-token-at-least-24-characters"),
        request.model_dump(mode="json", by_alias=True),
    )
    snapshot["engine"] = "kiro"

    async def emit(kind, data):
        pass

    return await KiroRuntime(
        os.environ.get("KHS_CLI_PATH", shutil.which("kiro-cli") or "/opt/kiro/bin/kiro-cli"),
        settings.temp_dir,
    ).execute(snapshot, build_prompt(snapshot, []), emit)


async def test_real_provider_headless(settings):
    output = await run_with_provider(settings, JobRequest(input="Reply with the single word OK."))
    assert output.text.strip() == "OK"


async def test_real_provider_calls_native_mcp(settings, tmp_path):
    # Record the JSON-RPC requests received by the example server over its real stdin.
    trace = tmp_path / "echo-requests.jsonl"
    server = settings.mcp_servers["echo"]
    server.args = [
        "-c",
        'trace=$1; shift; tee "$trace" | "$@"',
        "trace-echo",
        str(trace),
        server.command,
        *server.args,
    ]
    server.command = "/bin/sh"
    message = secrets.token_hex(12)
    request = JobRequest(
        input=f"Call the echo MCP tool exactly once with message {message}. "
        "Reply only with the tool's returned text.",
        mcp_servers=["echo"],
    )
    output = await run_with_provider(settings, request)
    records = [json.loads(line) for line in trace.read_text().splitlines()]
    calls = [record["params"] for record in records if record.get("method") == "tools/call"]
    assert len(calls) == 1
    assert calls[0]["name"] == "echo"
    assert calls[0]["arguments"]["message"] == output.text.strip() == message
