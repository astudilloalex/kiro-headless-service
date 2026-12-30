import asyncio
import json
import secrets
import socket
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from kiro_headless_service.api.app import create_app
from kiro_headless_service.application.service import build_prompt
from kiro_headless_service.application.worker import Runner
from kiro_headless_service.domain.model import RuntimeFailure, ServiceError, State
from kiro_headless_service.infrastructure.runtime import KiroRuntime
from kiro_headless_service.infrastructure.store import Store
from kiro_headless_service.infrastructure.tables import ChatFragment, Job

pytestmark = pytest.mark.integration
ALICE = {"Authorization": "Bearer a-test-token-at-least-24-characters"}
BOB = {"Authorization": "Bearer b-test-token-at-least-24-characters"}
PATH = "/v1/chat/completions"
TOOL = {
    "type": "function",
    "function": {
        "name": "obtener_codigo",
        "description": "Returns a new code from n8n.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}
COUNT_TOOL = {
    "type": "function",
    "function": {
        "name": "obtener_codigo",
        "description": "Returns a code for a count.",
        "parameters": {
            "type": "object",
            "properties": {"count": {"$ref": "#/$defs/positive"}},
            "$defs": {"positive": {"type": "integer", "minimum": 1}},
            "required": ["count"],
            "additionalProperties": False,
        },
    },
}


def body(text="hello", **kwargs):
    return {"model": "kiro", "messages": [{"role": "user", "content": text}], **kwargs}


def chat_job_id(completion):
    return completion["id"].removeprefix("chatcmpl-")


def job_count(store):
    with store.db() as db:
        return db.scalar(select(func.count()).select_from(Job))


@pytest.fixture
def chat_settings(settings):
    settings.engine = "kiro"
    settings.kiro_key_ref = "env:TEST_KIRO_KEY"
    settings.poll_seconds = 0.05
    settings.profiles["default"].timeout_seconds = 8
    return settings


@pytest.fixture
async def chat_server(chat_settings, store, fake_cli):
    # Use a real socket; ASGI TestClient buffers responses and cannot prove first-token latency.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    config = uvicorn.Config(create_app(chat_settings, store), log_level="error", access_log=False)
    server = uvicorn.Server(config)
    api_task = asyncio.create_task(server.serve(sockets=[sock]))
    worker_store = Store(chat_settings)
    runtime = KiroRuntime(str(fake_cli), chat_settings.temp_dir)
    active = asyncio.Event()
    active.set()
    stop = asyncio.Event()

    async def run():
        runner = Runner(worker_store, runtime, chat_settings.lease_seconds)
        while not stop.is_set():
            if not active.is_set() or not await runner.once():
                await asyncio.sleep(0.02)

    workers = [asyncio.create_task(run()) for _ in range(2)]
    try:
        async with asyncio.timeout(5):
            while not server.started:  # noqa: ASYNC110 -- Uvicorn exposes a flag, not an event.
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(base_url=url, timeout=12, trust_env=False) as client:
            yield client, active
    finally:
        stop.set()
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        server.should_exit = True
        await asyncio.wait_for(api_task, timeout=5)
        sock.close()
        worker_store.engine.dispose()


async def frames(response):
    async for line in response.aiter_lines():
        if line.startswith("data: "):
            payload = line[6:]
            yield payload if payload == "[DONE]" else json.loads(payload)


async def read_frames(client, payload, headers=ALICE):
    async with client.stream("POST", PATH, json=payload, headers=headers) as response:
        assert response.status_code == 200, await response.aread()
        assert response.headers["content-type"].startswith("text/event-stream")
        return [frame async for frame in frames(response)]


def content(events):
    return "".join(
        frame["choices"][0]["delta"].get("content", "")
        for frame in events
        if isinstance(frame, dict) and frame.get("choices")
    )


def check_success(events, reason="stop"):
    assert events[-1] == "[DONE]"
    assert events[0]["choices"][0]["delta"]["role"] == "assistant"
    assert events[-2]["choices"][0]["finish_reason"] == reason
    for event in events[:-1]:
        assert event["object"] == "chat.completion.chunk"
        assert event["model"] == "kiro"
        assert event["id"] == events[0]["id"] and event["created"] == events[0]["created"]
        assert event["choices"][0]["index"] == 0


def test_discovery_policy_and_rejected_options(chat_settings, store):
    client = TestClient(create_app(chat_settings, store))
    assert client.get("/v1/models").status_code == 401
    assert client.get("/v1/models", headers={"Authorization": "Bearer bad"}).status_code == 401
    assert client.get("/v1/models", headers=ALICE).json() == {
        "object": "list",
        "data": [{"id": "kiro", "object": "model", "owned_by": "kiro", "created": 0}],
    }
    assert client.post(PATH, json=body()).status_code == 401
    assert client.post(PATH, headers=ALICE, json=body(model="unknown")).status_code == 404
    for option in [
        {"n": 2},
        {"temperature": 0.4},
        {"max_tokens": 100},
        {"parallel_tool_calls": True},
        {"tool_choice": "required"},
        {"response_format": {"type": "json_object"}},
        {"stream_options": {"include_usage": True}},
        {"unknown_option": True},
        {
            "messages": [
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}
            ]
        },
    ]:
        result = client.post(PATH, json=body(**option), headers=ALICE)
        assert result.status_code == 422, result.text
        assert result.json()["error"]["code"] == "INVALID_CHAT_REQUEST"
    chat_settings.sse_enabled = False
    assert (
        client.post(PATH, json=body(stream=True), headers=ALICE).json()["error"]["code"]
        == "CAPABILITY_UNAVAILABLE"
    )
    chat_settings.profiles["private"] = chat_settings.profiles["default"]
    chat_settings.chat_profile = "private"
    assert client.get("/v1/models", headers=BOB).json()["data"] == []
    assert client.post(PATH, json=body(), headers=BOB).status_code == 403
    assert job_count(store) == 0


async def test_json_completion_and_history_once(chat_settings, store, chat_server):
    client, _ = chat_server
    messages = [
        {"role": "system", "content": "One unique instruction"},
        {"role": "user", "content": [{"type": "text", "text": "hello"}]},
    ]
    chat_settings.models = ["native-model"]
    chat_settings.chat_model = "native-model"
    chat_settings.profiles["default"].tools = ["shell"]
    result = await client.post(PATH, headers=ALICE, json=body(messages=messages))
    assert result.status_code == 200, result.text
    response = result.json()
    assert response["object"] == "chat.completion" and response["model"] == "kiro"
    assert response["choices"] == [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Chat reply"},
            "finish_reason": "stop",
        }
    ]
    assert "usage" not in response
    with store.db() as db:
        job = db.get(Job, chat_job_id(response))
        assert job.state == State.SUCCEEDED and job.session_id is None
        assert job.snapshot["request"]["model"] == "native-model"
        assert job.snapshot["tools"] == [] and job.snapshot["mcp"] == {}
        prompt = build_prompt(job.snapshot, [])
        assert prompt.count("One unique instruction") == 1
        assert json.loads(prompt.split("Current consumer input:\n", 1)[1])["messages"] == messages
        assert job.result["text"] == "Chat reply"
        assert job.result["usage"]["metering"] == [{"value": 1, "unit": "credit"}]


async def test_tools_and_idempotent_replay(store, chat_server):
    client, _ = chat_server
    key = {**ALICE, "Idempotency-Key": "tool-round-1"}
    request = body("chat:tool-valid", tools=[COUNT_TOOL])
    response = await client.post(PATH, headers=key, json=request)
    assert response.status_code == 200, response.text
    value = response.json()
    choice = value["choices"][0]
    assert choice["finish_reason"] == "tool_calls" and choice["message"]["content"] is None
    call = choice["message"]["tool_calls"][0]
    assert call["type"] == "function" and call["function"]["name"] == "obtener_codigo"
    assert json.loads(call["function"]["arguments"]) == {"count": 2}
    replay = await read_frames(
        client, {**request, "stream": True, "stream_options": {"include_usage": True}}, key
    )
    check_success(replay, "tool_calls")
    assert replay[0]["id"] == value["id"]
    call_chunks = [
        c for event in replay[:-1] for c in event["choices"][0]["delta"].get("tool_calls", [])
    ]
    assert call_chunks == [{"index": 0, **call}]
    assert all(event["usage"] is None for event in replay[:-1])
    assert job_count(store) == 1
    assert (await client.post(PATH, headers=key, json=body("changed"))).status_code == 409
    assert (
        await client.post("/v1/jobs", headers=key, json={"input": "other operation"})
    ).status_code == 202

    code = secrets.token_hex(6)
    messages = request["messages"] + [
        choice["message"],
        {"role": "tool", "tool_call_id": call["id"], "content": code},
    ]
    follow = await client.post(
        PATH, headers=ALICE, json=body(messages=messages, tools=[COUNT_TOOL])
    )
    assert follow.status_code == 200, follow.text
    assert follow.json()["choices"][0]["message"]["content"] == code
    assert follow.json()["choices"][0]["finish_reason"] == "stop"
    with store.db() as db:
        job = db.get(Job, chat_job_id(follow.json()))
        payload = json.loads(
            build_prompt(job.snapshot, []).split("Current consumer input:\n", 1)[1]
        )
        assert payload["messages"] == messages


@pytest.mark.parametrize(
    "scenario,error",
    [("chat:tool-invalid", "INVALID_TOOL_CALL"), ("chat:tool-unknown", "INVALID_RESULT")],
)
async def test_invalid_provider_tool_response(scenario, error, chat_server):
    client, _ = chat_server
    for streaming in [False, True]:
        response = await client.post(
            PATH, headers=ALICE, json=body(scenario, tools=[COUNT_TOOL], stream=streaming)
        )
        assert response.status_code == 502 and response.json()["error"]["code"] == error


def test_invalid_tool_history_and_schema(chat_settings, store):
    client = TestClient(create_app(chat_settings, store))
    call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "call_x", "type": "function", "function": {"name": "f", "arguments": "{}"}}
        ],
    }
    tool = {"role": "tool", "tool_call_id": "call_x", "content": "result"}
    for messages in [[tool], [call], [call, tool, tool], [call, tool, call, tool]]:
        response = client.post(PATH, headers=ALICE, json=body(messages=messages))
        assert (
            response.status_code == 422
            and response.json()["error"]["code"] == "INVALID_TOOL_HISTORY"
        )
    for schema in [
        {"$ref": "https://example.com/schema"},
        {"properties": {"a": {"pattern": "a+"}}},
        {"description": "a" * 33000},
    ]:
        response = client.post(
            PATH,
            headers=ALICE,
            json=body(
                tools=[{"type": "function", "function": {"name": "f", "parameters": schema}}]
            ),
        )
        assert (
            response.status_code == 422
            and response.json()["error"]["code"] == "INVALID_TOOL_SCHEMA"
        )
    assert job_count(store) == 0


@pytest.mark.parametrize(
    "settings, expected_status",
    [({}, 422), ({"max_chat_input_bytes": 192 * 1024}, 200)],
    indirect=["settings"],
    ids=["default-128-KiB", "configured-192-KiB"],
)
async def test_150_kib_tool_result(chat_server, store, expected_status):
    client, _ = chat_server
    tool_result = "a" * (150 * 1024)
    call = {
        "id": "call_demo",
        "type": "function",
        "function": {"name": "leer_informe", "arguments": "{}"},
    }
    request = body(
        messages=[
            {"role": "user", "content": "Resume el informe"},
            {"role": "assistant", "tool_calls": [call], "content": None},
            {"role": "tool", "tool_call_id": call["id"], "content": tool_result},
        ]
    )
    response = await client.post(PATH, headers=ALICE, json=request)
    assert response.status_code == expected_status
    if expected_status == 422:
        error = response.json()["error"]
        assert error["code"] == "INVALID_CHAT_REQUEST"
        assert "chat input limit 128 KiB" in error["message"]
        assert "Reduce tool output" in error["message"]
        assert job_count(store) == 0
    else:
        completion = response.json()
        assert completion["choices"][0]["finish_reason"] == "stop"
        assert completion["choices"][0]["message"]["content"] == tool_result
        assert store.job("alice", chat_job_id(completion))["state"] == State.SUCCEEDED


@pytest.mark.parametrize("settings", [{"max_body_bytes": 300 * 1024}], indirect=True)
async def test_configured_body_limit_accepts_escaped_unicode(chat_server):
    client, _ = chat_server
    wire = json.dumps(body("é" * 45000), ensure_ascii=True).encode()
    assert 256 * 1024 < len(wire) < 300 * 1024
    response = await client.post(
        PATH, headers={**ALICE, "Content-Type": "application/json"}, content=wire
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "Chat reply"


@pytest.mark.parametrize("settings", [{"max_chat_input_bytes": 192 * 1024}], indirect=True)
def test_larger_chat_input_preserves_job_session_and_context_limits(chat_settings, store):
    client = TestClient(create_app(chat_settings, store))
    large_input = "a" * (150 * 1024)
    session_id = client.post("/v1/sessions", json={}, headers=ALICE).json()["id"]
    for path in ["/v1/jobs", f"/v1/sessions/{session_id}/messages"]:
        response = client.post(path, json={"input": large_input}, headers=ALICE)
        assert response.status_code == 422 and response.json()["error"]["code"] == "INVALID_INPUT"
    chat_settings.max_context_bytes = 150 * 1024
    for payload in [body(large_input), body(messages=[{"role": "user", "content": "a"}] * 101)]:
        response = client.post(PATH, json=payload, headers=ALICE)
        assert response.status_code == 422 and response.json()["error"]["code"] == "CONTEXT_LIMIT"
    assert job_count(store) == 0


async def test_incremental_socket_two_consumers_and_public_events(store, chat_server, fake_cli):
    client, _ = chat_server
    both_started = asyncio.Event()
    observed = []

    async def one(name, headers):
        release = Path(fake_cli).parent / f"release-{name}"
        async with client.stream(
            "POST", PATH, headers=headers, json=body(f"chat:slow:{name}", stream=True, tools=[TOOL])
        ) as response:
            assert response.status_code == 200
            incoming = frames(response)
            role = await anext(incoming)
            first = await asyncio.wait_for(anext(incoming), timeout=3)
            assert first["choices"][0]["delta"]["content"] == f"first {name} "
            assert not release.exists()
            job_id = chat_job_id(role)
            assert store.job(name, job_id)["state"] == State.RUNNING
            other = "alice" if name == "bob" else "bob"
            with pytest.raises(ServiceError, match="not found"):
                store.chat_progress(other, job_id, 0)
            public = (await client.get(f"/v1/jobs/{job_id}/events", headers=headers)).json()[
                "items"
            ]
            assert any(event["type"] == "text" for event in public)
            assert all(
                set(event["data"]) == {"bytes"} for event in public if event["type"] == "text"
            )
            assert all(event["type"] != "chat_fragment" for event in public)
            observed.append(name)
            if len(observed) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=3)
            release.touch()
            tail = [frame async for frame in incoming]
            events = [role, first, *tail]
            check_success(events)
            assert content(events) == f"first {name} last"
            assert store.result(name, job_id)["text"] == content(events)

    await asyncio.gather(one("alice", ALICE), one("bob", BOB))


@pytest.mark.parametrize(
    "scenario,error",
    [
        ("fail-after", "RUNTIME_INTERRUPTED"),
        ("split-secret", "SENSITIVE_OUTPUT_REJECTED"),
        ("mismatch", "CHAT_OUTPUT_MISMATCH"),
    ],
)
async def test_stream_fails_after_first_text_without_exposing_secret(
    scenario, error, store, chat_server, fake_cli
):
    client, _ = chat_server
    async with client.stream(
        "POST", PATH, headers=ALICE, json=body("chat:" + scenario, stream=True)
    ) as response:
        assert response.status_code == 200
        incoming = frames(response)
        role = await anext(incoming)
        first = await anext(incoming)
        assert content([first]) == "safe text "
        (Path(fake_cli).parent / f"release-{scenario}").touch()
        tail = [frame async for frame in incoming]
        assert tail[-1]["error"]["code"] == error
        assert "[DONE]" not in tail and all("choices" not in f for f in tail)
        job_id = chat_job_id(role)
        with store.db() as db:
            assert list(
                db.scalars(select(ChatFragment.content).where(ChatFragment.job_id == job_id))
            ) == ["safe text "]
        assert store.job("alice", job_id)["state"] == State.FAILED


async def test_failure_before_headers_and_queue_timeout(chat_settings, store, chat_server):
    client, active = chat_server
    response = await client.post(PATH, headers=ALICE, json=body("chat:fail-before", stream=True))
    assert response.status_code == 502 and response.headers["content-type"].startswith(
        "application/json"
    )
    assert response.json()["error"]["code"] == "RUNTIME_REJECTED"
    active.clear()
    await asyncio.sleep(0.08)
    chat_settings.profiles["default"].timeout_seconds = 1
    for streaming in [False, True]:
        response = await client.post(PATH, headers=ALICE, json=body(stream=streaming))
        assert (
            response.status_code == 504 and response.json()["error"]["code"] == "CHAT_WAIT_TIMEOUT"
        )
    with store.db() as db:
        assert (
            db.scalar(select(func.count()).select_from(Job).where(Job.state == State.QUEUED)) == 2
        )


async def test_disconnect_detaches_and_replay_uses_same_job(store, chat_server, fake_cli):
    client, _ = chat_server
    headers = {**ALICE, "Idempotency-Key": "disconnect"}
    request = body("chat:slow:detached", stream=True)
    async with client.stream("POST", PATH, headers=headers, json=request) as response:
        incoming = frames(response)
        first = await anext(incoming)
        assert content([await anext(incoming)]) == "first detached "
        job_id = chat_job_id(first)
    assert store.job("alice", job_id)["state"] == State.RUNNING
    (Path(fake_cli).parent / "release-detached").touch()
    replay = await read_frames(client, request, headers)
    check_success(replay)
    assert chat_job_id(replay[0]) == job_id and content(replay) == "first detached last"
    assert store.job("alice", job_id)["attempts"] == 1 and job_count(store) == 1


async def test_timeout_after_sse_started(chat_settings, store, chat_server):
    client, _ = chat_server
    chat_settings.profiles["default"].timeout_seconds = 2
    async with client.stream(
        "POST", PATH, headers=ALICE, json=body("chat:timeout", stream=True)
    ) as response:
        assert response.status_code == 200
        events = [event async for event in frames(response)]
        assert content(events) == "safe text "
        assert events[-1]["error"]["code"] in {"CHAT_WAIT_TIMEOUT", "EXECUTION_TIMED_OUT"}
        assert "[DONE]" not in events
    job_id = chat_job_id(events[0])
    async with asyncio.timeout(5):
        # The independent worker only communicates terminal state through PostgreSQL.
        while store.job("alice", job_id)["state"] != State.TIMED_OUT:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    assert store.job("alice", job_id)["error"] == "EXECUTION_TIMED_OUT"


async def test_pre_header_disconnect_and_retry(chat_server, store):
    client, active = chat_server
    active.clear()
    await asyncio.sleep(0.08)
    headers = {**ALICE, "Idempotency-Key": "before-headers"}
    request = asyncio.create_task(client.post(PATH, headers=headers, json=body()))
    async with asyncio.timeout(3):
        while job_count(store) == 0:  # noqa: ASYNC110 -- observe the actual durable queue.
            await asyncio.sleep(0.02)
    request.cancel()
    await asyncio.gather(request, return_exceptions=True)
    with store.db() as db:
        job = db.scalar(select(Job))
        assert job is not None and job.state == State.QUEUED
        job_id = job.id
    active.set()
    retried = await client.post(PATH, headers=headers, json=body())
    assert retried.status_code == 200 and chat_job_id(retried.json()) == job_id
    assert job_count(store) == 1


async def test_worker_cannot_retry_after_private_fragment(chat_settings, store):
    from kiro_headless_service.api.chat_models import ChatRequest
    from kiro_headless_service.application.chat import CHAT_FRAGMENT
    from kiro_headless_service.application.service import JobService
    from kiro_headless_service.infrastructure.config import Policy

    class LateRetry:
        async def execute(self, snapshot, prompt, emit):
            await emit(CHAT_FRAGMENT, {"text": "already observable"})
            raise RuntimeFailure("RUNTIME_LAUNCH_FAILED", safe_to_retry=True)

    policy = Policy(chat_settings)
    job = JobService(store, policy).submit_chat(
        policy.authenticate(ALICE["Authorization"].removeprefix("Bearer ")),
        ChatRequest.model_validate(body()).to_job("default", None),
        "late-retry",
        "correlation",
    )
    assert await Runner(store, LateRetry(), chat_settings.lease_seconds).once()
    assert store.job("alice", job["id"])["state"] == State.FAILED
    assert store.job("alice", job["id"])["attempts"] == 1
    assert store.claim("other-worker") is None


@pytest.mark.parametrize("stream", [False, True])
async def test_n8n_greeting_with_history_and_workflow_tools(chat_server, stream):
    client, _ = chat_server
    history = {
        "name": "read_history",
        "parameters": {
            "type": "object",
            "properties": {
                "toolCallRef": {"type": "string", "pattern": "^[a-zA-Z0-9_-]{43}$"},
                "query": {"type": "string"},
            },
        },
    }
    workflow = {
        "name": "task_effort_metrics",
        "parameters": {"type": "object", "properties": {"request": {"type": "string"}}},
    }
    tools = [{"type": "function", "function": spec} for spec in (history, workflow)]
    payload = body("hola", stream=stream, tools=tools)
    if stream:
        events = await read_frames(client, payload)
        check_success(events)
        assert content(events) == "Chat reply"
    else:
        response = await client.post(PATH, headers=ALICE, json=payload)
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "Chat reply"


async def test_captured_n8n_requests_round_trip(chat_server):
    client, _ = chat_server
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/n8n_chat_completions_2_45_7.json").read_text()
    )
    for mode, exchange in fixture["requests"].items():
        if mode == "json":
            response = await client.post(PATH, headers=ALICE, json=exchange["first"])
            assert response.status_code == 200, response.text
            call = response.json()["choices"][0]["message"]["tool_calls"][0]
        else:
            events = await read_frames(client, exchange["first"])
            check_success(events, "tool_calls")
            assert all(event["usage"] is None for event in events[:-1])
            call = next(
                c
                for event in events[:-1]
                for c in event["choices"][0]["delta"].get("tool_calls", [])
            )
        request = exchange["after_tool"]
        prior, result = request["messages"][-2:]
        assert prior["content"] == [] and call["function"]["name"] == "obtener_codigo"
        prior["tool_calls"][0]["id"] = result["tool_call_id"] = call["id"]
        expected = json.loads(result["content"])[0]["response"]
        if mode == "json":
            response = await client.post(PATH, headers=ALICE, json=request)
            assert response.status_code == 200, response.text
            assert response.json()["choices"][0]["message"]["content"] == expected
        else:
            events = await read_frames(client, request)
            check_success(events)
            assert content(events) == expected


async def test_multiple_tool_rounds_preserve_each_call_id(chat_server):
    client, _ = chat_server
    second_tool = {**TOOL, "function": {**TOOL["function"], "name": "confirmar_codigo"}}
    history = [{"role": "user", "content": "chat:tool-chain"}]
    tools = [TOOL, second_tool]
    ids = []
    for name in ["obtener_codigo", "confirmar_codigo"]:
        response = await client.post(PATH, headers=ALICE, json=body(messages=history, tools=tools))
        assert response.status_code == 200, response.text
        choice = response.json()["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        call = choice["message"]["tool_calls"][0]
        assert call["function"]["name"] == name and call["id"] not in ids
        ids.append(call["id"])
        history.extend(
            [
                choice["message"],
                {"role": "tool", "content": name + " completed", "tool_call_id": call["id"]},
            ]
        )
    reply = await client.post(PATH, headers=ALICE, json=body(messages=history, tools=tools))
    assert reply.status_code == 200, reply.text
    assert reply.json()["choices"][0]["message"]["content"] == "confirmar_codigo completed"
