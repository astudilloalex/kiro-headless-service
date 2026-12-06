# Errors and diagnosis

HTTP errors contain `error.code`, safe `message` and `correlation_id`. Runtime codes appear
on terminal job status; unsuccessful jobs never expose a persisted successful result. Chat
Completions SSE can have delivered provisional text before a failure; an SSE error rather
than a finish reason or `[DONE]` terminates such a response.

| Condition | Code / status | Resolution |
|---|---|---|
| Invalid input | INVALID_INPUT / 422 | Follow OpenAPI; unknown fields are rejected |
| Unsupported/invalid Chat Completions request | INVALID_CHAT_REQUEST / 422 | Keep to the documented text/function subset; leave unsupported n8n options unset |
| Unknown chat alias | MODEL_NOT_FOUND / 404 | Select `kiro` in the OpenAI Chat Model node |
| Invalid prior tool call/result IDs or JSON | INVALID_TOOL_HISTORY / 422 | Send the ordered conversation, including exactly one tool result for each prior call ID |
| Duplicate/invalid/unsupported function schema | INVALID_TOOL_SCHEMA / 422 | Use the supported bounded JSON Schema subset and distinct function names |
| Oversized HTTP body | REQUEST_TOO_LARGE / 413 | Keep the complete request within `max_body_bytes` (default 256 KiB). In chat, shorten the history or reduce tool output. |
| Oversized normalized chat input | INVALID_CHAT_REQUEST / 422 | Keep messages and tool definitions within `max_chat_input_bytes` (default 128 KiB). The error description gives the configured limit. |
| Wrong API token | UNAUTHENTICATED / 401 | Supply the independent consumer bearer token |
| Unauthorized selection | ACCESS_DENIED / 403 | Check administrator permissions |
| Missing/other consumer's resource | NOT_FOUND / 404 | Check owner and retention |
| Key reused with different input | IDEMPOTENCY_CONFLICT / 409 | Use another key |
| Session busy/closed | SESSION_CONFLICT / 409 | Wait/cancel active work or create a session |
| History/context limit | CONTEXT_LIMIT / 409 (sessions), 422 (Chat Completions) | Start another conversation explicitly or shorten the supplied chat history |
| Queue full | QUOTA_EXCEEDED / 429 | Back off |
| Disabled model/SSE | CAPABILITY_UNAVAILABLE / 422 | Query enabled capabilities |
| Missing worker/migration | NOT_READY / 503 | Run diagnose and apply migrations |
| Mixed configuration | CONFIGURATION_MISMATCH / 503 | Drain/restart all processes consistently |
| Provider key missing | KIRO_CREDENTIAL_MISSING | Supply the configured provider secret |
| Missing offline runtime | KIRO_RUNTIME_CACHE_MISSING | Import the prepared cache for this exact image/architecture; see offline-installation.md |
| Changed or incomplete cached runtime | KIRO_RUNTIME_CACHE_INVALID | Replace the damaged cache with a verified preparation; no silent download/recovery |
| Download/archive installation failed | KIRO_INSTALL_FAILED | Check official download reachability, archive SHA-256/size, proxy and writable cache |
| Concurrent installation timeout | KIRO_INSTALL_LOCK_TIMEOUT | Check another worker's preparation; cache installation lock wait is bounded |
| Unsupported platform | KIRO_ARCHITECTURE_UNSUPPORTED | Use a tested amd64/arm64 image on the matching platform |
| Missing proxy secret | KIRO_PROXY_CREDENTIAL_MISSING | Supply the explicit proxy environment/file references |
| Wrong binary | KIRO_VERSION_MISMATCH | Use the exact CLI selected by the image release manifest |
| Missing V3 interface | KIRO_V3_CAPABILITY_UNAVAILABLE | Verify the CI image contains the required V3 CLI capabilities |
| Old queued release | JOB_RELEASE_INCOMPATIBLE | Drain work before upgrading; do not reinterpret old V2 jobs as V3 |
| Provider auth rejection | KIRO_AUTHENTICATION_FAILED | Revalidate the deployer's key |
| MCP missing | MCP_STARTUP_FAILED / MCP_CREDENTIAL_MISSING | Check installed server, endpoint and secret refs |
| Runtime failure | KIRO_RUNTIME_FAILED / RUNTIME_REJECTED / RUNTIME_INTERRUPTED | Check provider and tool permissions |
| Protocol failure | RUNTIME_PROTOCOL_* | Check supported version; partial output is rejected |
| Output/events too large | RUNTIME_OUTPUT_LIMIT / RUNTIME_EVENT_LIMIT / RUNTIME_STDERR_LIMIT | Reduce work or adjust trusted limits |
| Timeout | EXECUTION_TIMED_OUT | Reconcile side effects before resubmitting |
| Chat HTTP wait (including queue) expired | CHAT_WAIT_TIMEOUT / 504 | Check the worker/queue and profile timeout; a durable job is not cancelled by an HTTP timeout |
| Chat execution cancelled | EXECUTION_CANCELLED / 409 | Check job state; a cancelled result is not a chat response |
| Worker disappeared | EXECUTION_AMBIGUOUS_WORKER_* | Reconcile external changes; no automatic replay |
| Bad business output | INVALID_RESULT | Change instructions/schema; no extraction/repair |
| Invalid generated function arguments | INVALID_TOOL_CALL | Check the offered function/schema; the function call is not forwarded |
| Provisional chat text disagrees with final output | CHAT_OUTPUT_MISMATCH | Discard the incomplete streamed turn; check the provider/protocol |
| File rejected | ARTIFACT_* | Use bounded direct regular files under artifacts/ |
| Literal credential exposure | SENSITIVE_OUTPUT_REJECTED | Fix trusted instructions/tools |

`kiro-service diagnose` performs no inference and cannot prove provider acceptance or MCP
availability. Raw provider stderr and exception strings are omitted from public logs. Use a
separate controlled provider invocation for investigation; never include credentials in reports.

For Chat Completions, worker failures before the first safe content/final decision normally
return HTTP 502 (503 for a missing provider credential or runtime launch failure, 504 on
execution timeout). Errors after SSE headers are JSON `data: {"error":...}` events without
`[DONE]`. See [n8n integration](n8n.md) for details and idempotent retries.
