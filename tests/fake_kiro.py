#!/usr/bin/env python3
"""Subprocess test double; never packaged as a provider CLI."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit


def emit(kind, data):
    print(json.dumps({"type": kind, "data": data}), flush=True)


def message_text(message):
    content = message.get("content")
    return "".join(part["text"] for part in content) if isinstance(content, list) else content


def code_from_tool(message):
    text = message_text(message)
    # n8n Agent 3.1 wraps Code Tool output in a JSON array. Simulate the model following
    # the test instruction to return the code itself, not the serialized wrapper.
    try:
        value = json.loads(text)
        if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
            code = value[0].get("response")
            if isinstance(code, str):
                return code
    except (TypeError, ValueError):
        pass
    return text


def chat_chunk(text):
    emit(
        "sessionUpdate",
        {
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            }
        },
    )


def gate(name):
    release = Path(sys.argv[0]).parent / ("release-" + name)
    until = time.monotonic() + 12
    while not release.exists() and time.monotonic() < until:
        time.sleep(0.02)
    if not release.exists():
        sys.exit(1)


def chat(prompt, agent):
    assert agent["tools"] == [] and agent["mcpServers"] == {}
    assert "--require-mcp-startup" not in sys.argv
    payload = json.loads(prompt.split("Current consumer input:\n", 1)[1])
    messages, tools = payload["messages"], payload["tools"]
    user = message_text(next(m for m in reversed(messages) if m["role"] == "user"))
    results = [m for m in messages if m["role"] == "tool"]
    emit("runStarted", {"payloadSchema": "acp", "acpProtocolVersion": 1})
    emit("sandboxStatus", {"sessionId": "test", "status": "disabled"})
    if user == "chat:fail-before":
        emit("runError", {"stage": "prompt"})
        sys.exit(1)
    if user.startswith("chat:slow:"):
        name = user.split(":", 2)[2]
        first = f"first {name} "
        final = json.dumps({"content": first + "last"})
        chat_chunk('{"content":"' + first)
        gate(name)
        chat_chunk('last"}')
    elif user in {"chat:fail-after", "chat:split-secret", "chat:mismatch", "chat:timeout"}:
        first = '{"content":"safe text '
        if user == "chat:split-secret":
            key = os.environ["KIRO_API_KEY"]
            first += key[: len(key) // 2]
        chat_chunk(first)
        gate(user.removeprefix("chat:"))
        if user == "chat:fail-after":
            emit("runError", {"stage": "interrupted"})
            sys.exit(1)
        if user == "chat:split-secret":
            chat_chunk(key[len(key) // 2 :] + '"}')
            final = json.dumps({"content": "safe text " + key})
        elif user == "chat:mismatch":
            final = json.dumps({"content": "different"})
        else:
            final = json.dumps({"content": "safe text last"})
    else:
        if user == "chat:tool-chain" and len(results) < 2:
            decision = {"tool_call": {"name": tools[len(results)]["name"], "arguments": {}}}
        elif results:
            decision = {"content": code_from_tool(results[-1])}
        elif tools and (user.startswith("chat:tool") or "obtener_codigo" in user):
            name = "not_offered" if user == "chat:tool-unknown" else tools[0]["name"]
            args = {"count": 2} if user == "chat:tool-valid" else {}
            if user == "chat:tool-invalid":
                args = {"count": "wrong"}
            decision = {"tool_call": {"name": name, "arguments": args}}
        else:
            decision = {"content": "Chat reply"}
        final = json.dumps(decision)
        middle = len(final) // 2
        chat_chunk(final[:middle])
        chat_chunk(final[middle:])
    emit("metadata", {"turnDurationMs": 12, "meteringUsage": [{"value": 1, "unit": "credit"}]})
    emit(
        "runFinished",
        {
            "status": "success",
            "stopReason": "end_turn",
            "finalText": final,
            "finalTextTruncated": False,
        },
    )


if "--version" in sys.argv:
    print("kiro-cli 3.10.3")
    sys.exit(0)
if "--help" in sys.argv:
    print(
        "--agent-engine v3 --trust-workspace --output-format stream-json "
        "--no-interactive --require-mcp-startup"
    )
    sys.exit(0)

prompt = sys.stdin.read()
identifier = sys.argv[sys.argv.index("--agent") + 1]
agent = json.loads(Path(f".kiro/agents/{identifier}.json").read_text())
assert str(Path(sys.argv[0]).parent) in os.environ["PATH"].split(":")
assert sys.argv[sys.argv.index("--agent-engine") + 1] == "v3"
assert "--trust-workspace" in sys.argv
assert "allowedTools" not in agent
assert "permissions" in agent
assert not agent["includeMcpJson"] and not agent["includePowers"]
for resource in agent["resources"]:
    if isinstance(resource, str) and "*" not in resource:
        assert Path(resource.split("://", 1)[1]).exists()
assert "--no-interactive" in sys.argv
assert "--trust-all-tools" not in sys.argv
assert "KHS_DATABASE_URL" not in os.environ
if "scenario:proxy" in prompt:
    assert os.environ["HTTPS_PROXY"] == "http://user:test-only-password@proxy.internal:8080"
    assert os.environ["NO_PROXY"] == "localhost,127.0.0.1"
else:
    assert not {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"} & os.environ.keys()
assert Path(os.environ["HOME"]).is_relative_to(Path.cwd().parent)
settings = json.loads((Path(os.environ["KIRO_HOME"]) / "settings/cli.json").read_text())
assert settings["chat.enableKnowledge"] is False
assert settings["chat.disableInheritingDefaultResources"] is True

if prompt.startswith("Generate the next assistant turn"):
    chat(prompt, agent)
    sys.exit(0)

if "scenario:mcp" in prompt:
    assert "--require-mcp-startup" in sys.argv
    cfg = agent["mcpServers"]["echo"]
    try:
        mcp = subprocess.Popen(
            [cfg["command"], *cfg["args"]],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        wire = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "echo", "arguments": {"message": "MCP works"}},
            },
        ]
        out, _ = mcp.communicate("\n".join(json.dumps(r) for r in wire) + "\n", timeout=5)
        assert json.loads(out.splitlines()[-1])["result"]["content"][0]["text"] == "MCP works"
    except (OSError, AssertionError):
        sys.exit(3)

emit("runStarted", {"payloadSchema": "acp", "acpProtocolVersion": 1})
emit("sandboxStatus", {"sessionId": "test", "status": "disabled"})
if "scenario:malformed" in prompt:
    print("not json", flush=True)
    sys.exit(0)
if "scenario:partial" in prompt:
    sys.exit(0)
if "scenario:oversized" in prompt:
    print("x" * 2000000, flush=True)
    sys.exit(0)
if "scenario:many" in prompt:
    for _ in range(3000):
        emit("metadata", {})
    sys.exit(0)
if "scenario:stderr" in prompt:
    sys.stderr.write("x" * 300000)
    sys.stderr.flush()
    sys.exit(1)
if "scenario:wait" in prompt:
    time.sleep(30)
if "scenario:child" in prompt:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    Path("artifacts/child.pid").write_text(str(child.pid))
    time.sleep(30)
if "scenario:refused" in prompt:
    emit("runError", {"stage": "prompt"})
    sys.exit(1)
if "scenario:auth" in prompt:
    print("Authentication failed: invalid API key", file=sys.stderr)
    sys.exit(1)

text = "Runtime reply"
if "scenario:file" in prompt:
    path = Path("inputs/source.png")
    assert str(path) in prompt and path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert agent["tools"] == ["read_file"] and not agent["mcpServers"]
    assert agent["permissions"]["rules"] == [
        {"capability": "fs_read", "effect": "deny", "exclude": [str(path)]},
        {"capability": "fs_read", "effect": "allow", "match": [str(path)]},
    ]
    text = "File received"
if "scenario:batch" in prompt:
    paths = ["inputs/F1-p01.png", "inputs/F2.png", "inputs/F3.jsonl"]
    assert sys.argv[sys.argv.index("--model") + 1] == "approved-vision-test"
    assert agent["tools"] == ["read_file"] and not agent["mcpServers"]
    assert agent["permissions"]["rules"] == [
        {"capability": "fs_read", "effect": "deny", "exclude": paths},
        {"capability": "fs_read", "effect": "allow", "match": paths},
    ]
    assert all(path in prompt for path in paths)
    for path in paths[:2]:
        assert Path(path).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert '"cells": ["invoice", 812]' in Path(paths[2]).read_text()
    text = json.dumps(
        {
            "analysis": "Joint synthetic batch",
            "coverage": {
                x: {"status": "reviewed", "evidence": "Synthetic fixture"}
                for x in ["F1", "F2", "F3"]
            },
        }
    )
if "scenario:proxy-secret" in prompt:
    text = urlsplit(os.environ["HTTPS_PROXY"]).password
if "scenario:agent" in prompt:
    assert "custom system instruction" in agent["prompt"]
    text = "Agent reply"
if "scenario:json" in prompt:
    text = '{"answer": 42}'
if "scenario:secret" in prompt:
    text = os.environ["KIRO_API_KEY"]
if "scenario:artifact" in prompt:
    Path("artifacts/result.txt").write_text("downloadable output")
if "scenario:symlink" in prompt:
    Path("artifacts/leak").symlink_to("/etc/passwd")
emit(
    "sessionUpdate",
    {
        "sessionId": "test",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": text},
        },
    },
)
emit("metadata", {"turnDurationMs": 12, "meteringUsage": [{"value": 1, "unit": "credit"}]})
emit(
    "runFinished",
    {
        "sessionId": "test",
        "status": "success",
        "stopReason": "end_turn",
        "finalText": text,
        "finalTextTruncated": False,
    },
)
