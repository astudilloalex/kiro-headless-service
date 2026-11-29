import re
from typing import Any

from kiro_headless_service.application.chat import CHAT_FRAGMENT
from kiro_headless_service.application.contracts import parse_json
from kiro_headless_service.application.ports import EventSink
from kiro_headless_service.domain.model import RuntimeFailure

_WHITESPACE = " \t\r\n"
_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_HEX = re.compile(r"[0-9a-fA-F]{4}\Z")


class DecisionText:
    """Incrementally decode only the first, literal `content` JSON string.

    Tool decisions (and any unrecognized prefix) are deliberately opaque until final validation.
    The complete object is still checked by the worker; this is not a JSON validator.
    """

    def __init__(self) -> None:
        self.prefix = '{"content":"'
        self.position = 0
        self.closed = False
        self.pending = ""

    def feed(self, fragment: str) -> str:
        if self.closed:
            return ""
        offset = 0
        while self.position < len(self.prefix) and offset < len(fragment):
            char = fragment[offset]
            offset += 1
            if self.position in (0, 1, 10, 11) and char in _WHITESPACE:
                continue
            if char != self.prefix[self.position]:
                self.closed = True
                return ""
            self.position += 1
        if self.position < len(self.prefix):
            return ""
        value = self.pending + fragment[offset:]
        out: list[str] = []
        i = 0
        while i < len(value):
            char = value[i]
            if char == '"':
                self.closed = True
                i = len(value)
                break
            if char != "\\":
                if ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF:
                    raise RuntimeFailure("INVALID_RESULT")
                out.append(char)
                i += 1
                continue
            if i + 1 == len(value):
                break
            escape = value[i + 1]
            if escape in _ESCAPES:
                out.append(_ESCAPES[escape])
                i += 2
                continue
            if escape != "u":
                raise RuntimeFailure("INVALID_RESULT")
            if i + 6 > len(value):
                break
            codepoint = self._codepoint(value[i + 2 : i + 6])
            size = 6
            if 0xD800 <= codepoint <= 0xDBFF:
                if i + 12 > len(value):
                    break
                if value[i + 6 : i + 8] != "\\u":
                    raise RuntimeFailure("INVALID_RESULT")
                low = self._codepoint(value[i + 8 : i + 12])
                if not 0xDC00 <= low <= 0xDFFF:
                    raise RuntimeFailure("INVALID_RESULT")
                codepoint = 0x10000 + ((codepoint - 0xD800) << 10) + low - 0xDC00
                size = 12
            if codepoint == 0 or 0xDC00 <= codepoint <= 0xDFFF:
                raise RuntimeFailure("INVALID_RESULT")
            out.append(chr(codepoint))
            i += size
        self.pending = value[i:]
        return "".join(out)

    @staticmethod
    def _codepoint(value: str) -> int:
        if not _HEX.fullmatch(value):
            raise RuntimeFailure("INVALID_RESULT")
        return int(value, 16)


class SecretGuard:
    """Release text except a suffix that could still become a configured secret."""

    def __init__(self, secrets: list[str]):
        self.secrets = tuple(dict.fromkeys(value for value in secrets if value))
        self.pending = ""

    def check(self, value: Any) -> None:
        if isinstance(value, str):
            if any(secret in value for secret in self.secrets):
                raise RuntimeFailure("SENSITIVE_OUTPUT_REJECTED")
        elif isinstance(value, dict):
            for key, child in value.items():
                self.check(key)
                self.check(child)
        elif isinstance(value, list):
            for child in value:
                self.check(child)

    def feed(self, fragment: str) -> str:
        value = self.pending + fragment
        self.check(value)
        hold = 0
        for secret in self.secrets:
            # Consider only suffixes shorter than that secret; full matches already failed.
            start = value.find(secret[0], max(0, len(value) - len(secret) + 1))
            while start != -1 and len(value) - start > hold:
                if secret.startswith(value[start:]):
                    hold = len(value) - start
                    break
                start = value.find(secret[0], start + 1)
        boundary = len(value) - hold
        self.pending = value[boundary:]
        return value[:boundary]


class ChatTextStream:
    def __init__(self, secrets: list[str], emit: EventSink):
        self.decoder, self.guard, self.emit = DecisionText(), SecretGuard(secrets), emit

    async def feed(self, fragment: str) -> None:
        safe = self.guard.feed(self.decoder.feed(fragment))
        if safe:
            await self.emit(CHAT_FRAGMENT, {"text": safe})

    def check_final(self, text: str) -> None:
        # Check decoded strings as well as the raw JSON (secrets can be JSON-escaped).
        try:
            value = parse_json(text)
        except (ValueError, RecursionError) as exc:
            raise RuntimeFailure("INVALID_RESULT") from exc
        self.guard.check(value)
