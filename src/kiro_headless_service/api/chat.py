import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.params import Depends, Header
from fastapi.responses import StreamingResponse

from kiro_headless_service.api.chat_models import ChatCompletion, ChatModel, ChatRequest, ModelList
from kiro_headless_service.api.models import ErrorEnvelope
from kiro_headless_service.application.contracts import bounded_json
from kiro_headless_service.application.service import JobService
from kiro_headless_service.domain.model import TERMINAL, ChatProgress, Consumer, ServiceError, State
from kiro_headless_service.infrastructure.config import Settings
from kiro_headless_service.infrastructure.store import Store

MODEL = "kiro"


def sse(value: dict[str, Any]) -> str:
    return "data: " + json.dumps(value, ensure_ascii=False) + "\n\n"


def check_progress(progress: ChatProgress) -> None:
    if progress.state == State.TIMED_OUT:
        raise ServiceError("EXECUTION_TIMED_OUT", "Kiro execution timed out", 504)
    if progress.state == State.CANCELLED:
        raise ServiceError("EXECUTION_CANCELLED", "Chat completion was cancelled", 409)
    if progress.state == State.FAILED:
        code = progress.error or "CHAT_EXECUTION_FAILED"
        status = 503 if code in {"KIRO_CREDENTIAL_MISSING", "RUNTIME_LAUNCH_FAILED"} else 502
        raise ServiceError(code, "Kiro did not produce a valid chat completion", status)
    if progress.state == State.SUCCEEDED and progress.result is None:
        raise ServiceError("RESULT_UNAVAILABLE", "Chat completion result is missing", 502)


class ChatWire:
    def __init__(self, job: dict[str, Any], include_usage: bool):
        self.base = {
            "id": "chatcmpl-" + job["id"],
            "model": MODEL,
            "created": int(datetime.fromisoformat(job["created_at"]).timestamp()),
        }
        self.call_id = "call_" + job["id"].replace("-", "")
        self.include_usage = include_usage

    def tool_call(self, result: dict[str, Any]) -> dict[str, Any]:
        call = result["data"]
        return {
            "id": self.call_id,
            "type": "function",
            "function": {"name": call["name"], "arguments": bounded_json(call["arguments"])},
        }

    def completion(self, result: dict[str, Any]) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant"}
        if result["format"] == "text":
            message["content"], finish = result["text"], "stop"
        else:
            message.update(content=None, tool_calls=[self.tool_call(result)])
            finish = "tool_calls"
        return {
            **self.base,
            "object": "chat.completion",
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        }

    def chunk(self, delta: dict[str, Any], finish: str | None = None) -> str:
        value: dict[str, Any] = {
            **self.base,
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        if self.include_usage:
            # Kiro's ACP metadata does not supply prompt/completion token counts.
            value["usage"] = None
        return sse(value)


class ChatReader:
    """One HTTP reader, no transaction or database connection held between polls."""

    def __init__(self, store: Store, owner: str, job_id: str, deadline: float, poll_seconds: float):
        self.store, self.owner, self.job_id = store, owner, job_id
        self.deadline, self.poll_seconds = deadline, poll_seconds

    @staticmethod
    def timeout_error() -> ServiceError:
        return ServiceError(
            "CHAT_WAIT_TIMEOUT", "Chat wait deadline (including queue) exceeded", 504
        )

    async def poll(self, after: int | None) -> ChatProgress:
        if asyncio.get_running_loop().time() >= self.deadline:
            raise self.timeout_error()
        try:
            async with asyncio.timeout_at(self.deadline):
                return await asyncio.to_thread(
                    self.store.chat_progress, self.owner, self.job_id, after
                )
        except TimeoutError as exc:
            raise self.timeout_error() from exc

    async def pause(self) -> None:
        remaining = self.deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise self.timeout_error()
        await asyncio.sleep(min(remaining, self.poll_seconds))

    async def first(self, request: Request, stream: bool) -> ChatProgress:
        while True:
            if await request.is_disconnected():
                raise ServiceError("CLIENT_DISCONNECTED", "Chat client disconnected", 499)
            progress = await self.poll(0 if stream else None)
            check_progress(progress)
            if progress.state in TERMINAL or progress.fragments:
                return progress
            await self.pause()

    async def stream(
        self, first: ChatProgress, wire: ChatWire, correlation: str
    ) -> AsyncIterator[str]:
        cursor = 0
        sent: list[str] = []
        progress = first
        next_keepalive = asyncio.get_running_loop().time() + 5
        try:
            yield wire.chunk({"role": "assistant", "content": ""})
            while True:
                check_progress(progress)
                for fragment_id, fragment in progress.fragments:
                    cursor = fragment_id
                    sent.append(fragment)
                    yield wire.chunk({"content": fragment})
                if progress.state == State.SUCCEEDED:
                    result = progress.result
                    assert result is not None
                    prefix = "".join(sent)
                    if result["format"] == "text":
                        text = result["text"]
                        if not text.startswith(prefix):
                            raise ServiceError(
                                "CHAT_OUTPUT_MISMATCH", "Final text differs from stream", 502
                            )
                        if remainder := text[len(prefix) :]:
                            yield wire.chunk({"content": remainder})
                        yield wire.chunk({}, "stop")
                    else:
                        if prefix:
                            raise ServiceError(
                                "CHAT_OUTPUT_MISMATCH", "Final decision differs from stream", 502
                            )
                        yield wire.chunk({"tool_calls": [{"index": 0, **wire.tool_call(result)}]})
                        yield wire.chunk({}, "tool_calls")
                    yield "data: [DONE]\n\n"
                    return
                if not progress.fragments:
                    now = asyncio.get_running_loop().time()
                    if now >= next_keepalive:
                        yield ": keepalive\n\n"
                        next_keepalive = now + 5
                    await self.pause()
                progress = await self.poll(cursor)
        except Exception as exc:
            error = (
                exc
                if isinstance(exc, ServiceError)
                else ServiceError("INTERNAL_ERROR", "Internal chat streaming failure", 500)
            )
            # HTTP headers are already sent. OpenAI clients recognize an SSE error object;
            # do not emit a finish reason or [DONE] on interruption.
            yield sse(
                {
                    "error": {
                        "code": error.code,
                        "message": error.message,
                        "type": "server_error",
                        "correlation_id": correlation,
                    }
                }
            )


def register_chat_routes(
    app: FastAPI,
    settings: Settings,
    store: Store,
    service: JobService,
    auth: Depends,
    key_header: Header,
) -> None:
    consumer_dependency = cast(Any, auth)
    idempotency_header = cast(Any, key_header)

    @app.get("/v1/models", response_model=ModelList, tags=["chat completions"])
    def models(who: Consumer = consumer_dependency) -> ModelList:
        enabled = settings.engine == "kiro" and settings.chat_profile in who.profiles
        return ModelList(data=[ChatModel(id=MODEL, created=0, owned_by="kiro")] if enabled else [])

    @app.post(
        "/v1/chat/completions",
        response_model=ChatCompletion,
        response_model_exclude_unset=True,
        tags=["chat completions"],
        responses={
            200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}},
            500: {"model": ErrorEnvelope},
            502: {"model": ErrorEnvelope},
            504: {"model": ErrorEnvelope},
        },
    )
    async def completions(
        body: ChatRequest,
        request: Request,
        who: Consumer = consumer_dependency,
        key: str | None = idempotency_header,
    ) -> Any:
        if body.model != MODEL:
            raise ServiceError("MODEL_NOT_FOUND", "Chat model is not available", 404)
        if settings.engine != "kiro":
            raise ServiceError(
                "CAPABILITY_UNAVAILABLE", "Chat completions require the Kiro engine", 422
            )
        if settings.chat_profile not in who.profiles:
            raise ServiceError("ACCESS_DENIED", "Chat model profile is not authorized", 403)
        if body.stream and not settings.sse_enabled:
            raise ServiceError("CAPABILITY_UNAVAILABLE", "SSE is disabled", 422)
        job_request = body.to_job(
            settings.chat_profile,
            settings.chat_model,
            max_input_bytes=settings.max_chat_input_bytes,
        )
        timeout = min(
            settings.profiles[settings.chat_profile].timeout_seconds, settings.max_timeout_seconds
        )
        deadline = asyncio.get_running_loop().time() + timeout
        correlation = request.state.correlation_id
        try:
            async with asyncio.timeout_at(deadline):
                job = await asyncio.to_thread(
                    service.submit_chat, who, job_request, key, correlation
                )
        except TimeoutError as exc:
            raise ChatReader.timeout_error() from exc
        reader = ChatReader(store, who.id, job["id"], deadline, min(settings.poll_seconds, 0.25))
        progress = await reader.first(request, body.stream)
        wire = ChatWire(job, bool(body.stream_options and body.stream_options.include_usage))
        if not body.stream:
            assert progress.result is not None
            return wire.completion(progress.result)
        return StreamingResponse(
            reader.stream(progress, wire, correlation),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
