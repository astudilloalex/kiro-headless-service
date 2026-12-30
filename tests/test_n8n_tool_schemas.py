"""Chat tools keep n8n's identifier constraints through request and result validation."""

from typing import Any

import pytest
from pydantic import ValidationError

from kiro_headless_service.api.chat_models import ChatRequest
from kiro_headless_service.application.chat import validated_chat_result
from kiro_headless_service.application.contracts import ResponseFormat
from kiro_headless_service.domain.model import RuntimeFailure, ServiceError

HISTORY_REF = "^[a-zA-Z0-9_-]{43}$"
PLAN_ID = "^new:[A-Za-z0-9_-]+$"


def make_request(name: str, schema: dict[str, Any]) -> ChatRequest:
    return ChatRequest.model_validate(
        {
            "model": "kiro",
            "messages": [{"role": "user", "content": "hola"}],
            "tools": [{"type": "function", "function": {"name": name, "parameters": schema}}],
        }
    )


@pytest.mark.parametrize(
    "name, field, pattern, valid, invalid",
    [
        ("read_history", "toolCallRef", HISTORY_REF, "aA0_-" + "b" * 38, "b" * 42),
        ("read_history", "toolCallRef", HISTORY_REF, "a" * 43, "a" * 42 + "!"),
        ("create_plan", "id", PLAN_ID, "new:task_1", "new:"),
    ],
)
def test_identifier_constraints_survive_round_trip(name, field, pattern, valid, invalid):
    schema = {
        "type": "object",
        "properties": {field: {"type": "string", "pattern": pattern}},
        "additionalProperties": False,
    }
    job = make_request(name, schema).to_job("default", None)
    snapshot = {"request": job.model_dump(mode="json", by_alias=True)}
    assert snapshot["request"]["input"]["tools"][0]["parameters"] == schema

    call = {"name": name, "arguments": {field: valid}}
    assert validated_chat_result({"tool_call": call}, snapshot, {})["data"] == call
    bad_call = {"name": name, "arguments": {field: invalid}}
    with pytest.raises(RuntimeFailure, match="INVALID_TOOL_CALL"):
        validated_chat_result({"tool_call": bad_call}, snapshot, {})

    # Clients cannot opt into the same patterns in job output schemas.
    with pytest.raises(ValidationError):
        ResponseFormat(type="json_schema", schema=schema)


@pytest.mark.parametrize(
    "invalid",
    [
        {"properties": {"value": {"pattern": "a+"}}},
        {"anyOf": [{"type": "string", "pattern": HISTORY_REF + "."}]},
        {"patternProperties": {"^key": {"type": "string"}}},
        {"$ref": "https://example.org/private"},
        {"$dynamicRef": "https://example.org/private"},
        {"type": "string"},
        {"description": "x" * 33000},
    ],
)
def test_rejected_schema_identifies_only_the_function(invalid):
    with pytest.raises(ServiceError) as err:
        make_request("read_history", invalid).to_job("default", None)
    assert (err.value.status, err.value.code) == (422, "INVALID_TOOL_SCHEMA")
    assert err.value.message == "Invalid or unsupported tool schema: read_history"
