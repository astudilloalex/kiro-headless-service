from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from kiro_headless_service.application.chat import decision_format
from kiro_headless_service.application.contracts import (
    DEFAULT_INPUT_BYTES,
    JobRequest,
    StrictModel,
    format_byte_limit,
    parse_json,
    validate_json_schema,
)
from kiro_headless_service.domain.model import ServiceError

FunctionName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
CallId = Annotated[str, Field(min_length=1, max_length=128)]

# Only these exact n8n identifier constraints are accepted on chat tools. Keep
# the original schema intact for argument validation in validated_chat_result.
_N8N_TOOL_PATTERNS = frozenset({"^[a-zA-Z0-9_-]{43}$", "^new:[A-Za-z0-9_-]+$"})


def chat_size_message(budget: str, limit: int) -> str:
    return (
        f"Conversation too large ({budget} limit {format_byte_limit(limit)}). "
        "Reduce tool output or shorten the conversation history."
    )


class TextPart(StrictModel):
    type: Literal["text"]
    text: str


TextContent = str | list[TextPart]


class FunctionArguments(StrictModel):
    name: FunctionName
    arguments: str


class FunctionCall(StrictModel):
    id: CallId
    type: Literal["function"]
    function: FunctionArguments


class TextMessage(StrictModel):
    name: str | None = None
    content: TextContent


class SystemMessage(TextMessage):
    role: Literal["system"]


class UserMessage(TextMessage):
    role: Literal["user"]


class ToolMessage(TextMessage):
    role: Literal["tool"]
    tool_call_id: CallId


class AssistantMessage(StrictModel):
    role: Literal["assistant"]
    name: str | None = None
    content: TextContent | None = None
    tool_calls: list[FunctionCall] | None = Field(default=None, min_length=1)


ChatMessage = Annotated[
    SystemMessage | UserMessage | AssistantMessage | ToolMessage, Field(discriminator="role")
]


class FunctionDefinition(StrictModel):
    name: FunctionName
    description: str | None = None
    parameters: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "additionalProperties": False}
    )
    strict: Literal[False] | None = None


class OfferedTool(StrictModel):
    type: Literal["function"]
    function: FunctionDefinition


class StreamOptions(StrictModel):
    include_usage: bool = False


class TextResponseFormat(StrictModel):
    type: Literal["text"]


class ChatRequest(StrictModel):
    model: str = Field(min_length=1, max_length=128)
    messages: list[ChatMessage] = Field(min_length=1)
    tools: list[OfferedTool] = Field(default_factory=list, max_length=128)
    tool_choice: Literal["auto"] | None = None
    stream: bool = False
    stream_options: StreamOptions | None = None

    # Explicit neutral defaults accepted from OpenAI-compatible clients, not silently applied.
    n: Literal[1] | None = None
    frequency_penalty: Literal[0] | None = None
    presence_penalty: Literal[0] | None = None
    top_p: Literal[1] | None = None
    logprobs: Literal[False] | None = None
    parallel_tool_calls: Literal[False] | None = None
    max_tokens: Literal[-1] | None = None
    max_completion_tokens: Literal[-1] | None = None
    response_format: TextResponseFormat | None = None

    def check_history(self) -> None:
        seen: set[str] = set()
        pending: set[str] = set()
        for message in self.messages:
            if pending and not isinstance(message, ToolMessage):
                raise ServiceError("INVALID_TOOL_HISTORY", "Previous tool calls need results", 422)
            if isinstance(message, AssistantMessage):
                if message.content is None and not message.tool_calls:
                    raise ServiceError("INVALID_TOOL_HISTORY", "Assistant message is empty", 422)
                for call in message.tool_calls or []:
                    if call.id in seen:
                        raise ServiceError("INVALID_TOOL_HISTORY", "Duplicate tool call ID", 422)
                    try:
                        if not isinstance(parse_json(call.function.arguments), dict):
                            raise ValueError("not an object")
                    except (ValueError, RecursionError) as exc:
                        raise ServiceError(
                            "INVALID_TOOL_HISTORY", "Tool call arguments must be a JSON object", 422
                        ) from exc
                    seen.add(call.id)
                    pending.add(call.id)
            elif isinstance(message, ToolMessage):
                if message.tool_call_id not in pending:
                    raise ServiceError(
                        "INVALID_TOOL_HISTORY", "Orphan or duplicate tool result ID", 422
                    )
                pending.remove(message.tool_call_id)
        if pending:
            raise ServiceError("INVALID_TOOL_HISTORY", "Previous tool calls need results", 422)

    def to_job(
        self, profile: str, native_model: str | None, *, max_input_bytes: int = DEFAULT_INPUT_BYTES
    ) -> JobRequest:
        if self.stream_options is not None and not self.stream:
            raise ServiceError("INVALID_CHAT_REQUEST", "stream_options requires stream=true", 422)
        self.check_history()
        tools = []
        names: set[str] = set()
        for tool in self.tools:
            spec = tool.function
            if spec.name in names:
                raise ServiceError("INVALID_TOOL_SCHEMA", "Duplicate offered function name", 422)
            names.add(spec.name)
            try:
                validate_json_schema(spec.parameters, allowed_patterns=_N8N_TOOL_PATTERNS)
                types = spec.parameters.get("type", "object")
                if types != "object" and not (isinstance(types, list) and "object" in types):
                    raise ValueError("function parameters must describe a JSON object")
            except (ValueError, RecursionError) as exc:
                raise ServiceError(
                    "INVALID_TOOL_SCHEMA", f"Invalid or unsupported tool schema: {spec.name}", 422
                ) from exc
            tools.append(spec.model_dump(mode="json", exclude_none=True, exclude={"strict"}))
        messages = []
        for message in self.messages:
            item = message.model_dump(mode="json", exclude_none=True)
            if isinstance(message, AssistantMessage) and message.content is None:
                item["content"] = None
            messages.append(item)
        try:
            return JobRequest.model_validate(
                {
                    "input": {"messages": messages, "tools": tools},
                    "profile": profile,
                    "model": native_model,
                    "response_format": decision_format([tool["name"] for tool in tools]),
                },
                context={"max_input_bytes": max_input_bytes},
            )
        except ValidationError as exc:
            if any(error["type"] == "input_too_large" for error in exc.errors(include_input=False)):
                raise ServiceError(
                    "INVALID_CHAT_REQUEST", chat_size_message("chat input", max_input_bytes), 422
                ) from exc
            raise ServiceError(
                "INVALID_CHAT_REQUEST", "Chat input exceeds service limits or is invalid", 422
            ) from exc


class ChatModel(StrictModel):
    id: str
    object: Literal["model"] = "model"
    created: int
    owned_by: str


class ModelList(StrictModel):
    object: Literal["list"] = "list"
    data: list[ChatModel]


class CompletionMessage(StrictModel):
    role: Literal["assistant"] = "assistant"
    content: str | None
    tool_calls: list[FunctionCall] | None = None


class CompletionChoice(StrictModel):
    index: int
    message: CompletionMessage
    finish_reason: Literal["stop", "tool_calls"]


class ChatCompletion(StrictModel):
    id: str
    object: Literal["chat.completion"]
    created: int
    model: str
    choices: list[CompletionChoice]
