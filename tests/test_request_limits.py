import json

import httpx
import pytest
from pydantic import ValidationError

from kiro_headless_service.api.app import create_app
from kiro_headless_service.api.chat_models import ChatRequest
from kiro_headless_service.application.contracts import bounded_json
from kiro_headless_service.domain.model import ServiceError
from kiro_headless_service.infrastructure.config import load_settings


@pytest.mark.parametrize("field", ["max_body_bytes", "max_chat_input_bytes"])
def test_size_limit_config_file_and_environment(settings, field, tmp_path, monkeypatch):
    config = settings.model_dump(mode="json", by_alias=True)
    config[field] = 2 * 1024 * 1024
    path = tmp_path / "service.json"
    path.write_text(json.dumps(config))
    monkeypatch.setenv("KHS_CONFIG", str(path))
    assert getattr(load_settings(), field) == config[field]
    env_name = "KHS_" + field.upper()
    monkeypatch.setenv(env_name, "196608")
    assert getattr(load_settings(), field) == 192 * 1024
    for invalid in (0, 2 * 1024 * 1024 + 1):
        monkeypatch.setenv(env_name, str(invalid))
        with pytest.raises(ValidationError):
            load_settings()


@pytest.mark.parametrize(
    "settings, path, limit_text",
    [
        ({}, "/v1/chat/completions", "256 KiB"),
        ({"max_body_bytes": 1537}, "/v1/jobs", "1537 bytes"),
    ],
    indirect=["settings"],
)
async def test_chunked_http_body_limit(settings, path, limit_text):
    limit = settings.max_body_bytes
    first = b'{"model":"kiro","messages":[{"role":"user","content":"hi"}],"stream":true}'
    if path == "/v1/jobs":
        first = b'{"input":"hi"}'

    async def chunks(extra):
        yield first
        yield b" " * (limit - len(first) + extra)
        if extra:
            pytest.fail("the API continued reading after the body exceeded its limit")

    headers = {"Content-Type": "application/json", "X-Correlation-ID": "limited-request"}
    transport = httpx.ASGITransport(app=create_app(settings), root_path="/kiro")
    async with httpx.AsyncClient(transport=transport, base_url="http://test/kiro") as client:
        at_limit = await client.post(path, content=chunks(0), headers=headers)
        # At the exact byte limit the request reaches the route's authentication check.
        assert at_limit.status_code == 401
        response = await client.post(path, content=chunks(1), headers=headers)
    assert "content-length" not in response.request.headers
    assert response.status_code == 413
    assert response.headers["content-type"] == "application/json"
    error = response.json()["error"]
    assert error["code"] == "REQUEST_TOO_LARGE"
    assert error["correlation_id"] == response.headers["X-Correlation-ID"] == "limited-request"
    assert limit_text in error["message"]
    if path == "/v1/chat/completions":
        assert "Reduce tool output or shorten the conversation history" in error["message"]
    else:
        assert "HTTP body" in error["message"] and "conversation" not in error["message"]


def test_chat_input_limit_counts_normalized_utf8_messages_and_tools():
    messages = [{"role": "user", "content": "café"}]
    function = {"name": "buscar", "description": "búsqueda", "parameters": {"type": "object"}}
    request = ChatRequest.model_validate(
        {
            "model": "kiro",
            "messages": messages,
            "tools": [{"type": "function", "function": function}],
        }
    )
    limit = len(bounded_json({"messages": messages, "tools": [function]}).encode())
    request.to_job("default", None, max_input_bytes=limit)
    with pytest.raises(ServiceError) as failure:
        request.to_job("default", None, max_input_bytes=limit - 1)
    assert failure.value.code == "INVALID_CHAT_REQUEST" and failure.value.status == 422
    assert f"chat input limit {limit - 1} bytes" in failure.value.message
