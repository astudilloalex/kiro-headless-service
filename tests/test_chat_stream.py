import json

import pytest

from kiro_headless_service.domain.model import RuntimeFailure
from kiro_headless_service.infrastructure.chat_stream import (
    ChatTextStream,
    DecisionText,
    SecretGuard,
)


@pytest.mark.parametrize("width", [1, 2, 5, 17, 1000])
def test_incremental_decision_string_with_escapes(width):
    text = 'Quote " backslash \\ newline\n tab\t control\u0001 emoji 😀 español'
    wire = ' \n{ \t"content" \r: ' + json.dumps(text, ensure_ascii=True) + " }\n"
    decoder = DecisionText()
    assert "".join(decoder.feed(wire[i : i + width]) for i in range(0, len(wire), width)) == text


def test_never_expose_tool_decision_or_preamble():
    for payload in ['{"tool_call":{"name":"foo","arguments":{}}}', 'reasoning {"content":"x"}']:
        decoder = DecisionText()
        assert not "".join(decoder.feed(char) for char in payload)


@pytest.mark.parametrize(
    "payload", ['{"content":"\\u0000"}', '{"content":"\\uDC00"}', '{"content":"\\x"}']
)
def test_invalid_json_string_cannot_be_emitted(payload):
    with pytest.raises(RuntimeFailure, match="INVALID_RESULT"):
        DecisionText().feed(payload)


def test_secret_guard_holds_only_possible_suffixes():
    guard = SecretGuard(["secret-key", "secret-other", "zz"])
    assert guard.feed("useful text se") == "useful text "
    assert guard.feed("a") == "sea"
    assert guard.feed(" done secret-") == " done "
    with pytest.raises(RuntimeFailure, match="SENSITIVE_OUTPUT_REJECTED"):
        guard.feed("other")


async def test_secret_filter_after_json_decoding():
    events = []

    async def emit(kind, data):
        events.append((kind, data))

    stream = ChatTextStream(['a"b'], emit)
    await stream.feed('{"content":"safe a\\')
    assert events == [("chat_fragment", {"text": "safe "})]
    with pytest.raises(RuntimeFailure, match="SENSITIVE_OUTPUT_REJECTED"):
        await stream.feed('"b"}')
    with pytest.raises(RuntimeFailure, match="SENSITIVE_OUTPUT_REJECTED"):
        stream.check_final(json.dumps({"tool_call": {"arguments": {"key": 'a"b'}}}))
