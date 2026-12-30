# Kiro as an n8n AI Agent Chat Model

This adapter implements the text and function-calling subset of OpenAI **Chat Completions**.
It does not use the OpenAI inference service. n8n sends the conversation and function definitions
to the adapter; the service runs Kiro, and n8n executes any requested function.

## Send one file as a job

Use the [inactive PNG example](../examples/n8n/file-job.json) with an HTTP Request node.
Chat Completions remains text-only. The example submits a synthetic PNG and stops after
acceptance. Replace the three example input nodes with your upstream binary item for actual use.

1. On an isolated development deployment mount the same **dedicated** private directory at
   the same absolute path on API, workers and cleanup. Use a persistent volume owned by the
   service UID (10001 in Compose), mode 0700, with an appropriate capacity limit. Do not share
   it between deployments. Keep it separate from the CLI cache, agent files and temporary
   workspaces. Drain pending jobs before changing the path or the provider version.
2. Merge the following keys into your existing service configuration, preserving other profiles.
   Add `document-analysis` to the authorized n8n consumer's `profiles`. Restart the API and
   workers together. Omitting `file_input_dir` keeps uploads disabled.
3. Replace the placeholder URL with the service URL ending in `/v1/file-jobs`. Select
   **Header Auth** with `Authorization` set to `Bearer <consumer token>`. Keep redirects off.
   Use **Form-Data**, a text field named `request` containing the JSON below, and an
   **n8n Binary File** field named `file` from `data`. Let n8n set the multipart boundary.
4. For safe retries set `Idempotency-Key` to a stable value per source file and version.
   The job identity covers the content digest and normalized format. Changed input under
   the same key returns 409. A 202 response includes the job ID and a Location header.
   Poll `GET /v1/jobs/{jobId}` or use an approved callback. On `SUCCEEDED`, read
   `GET /v1/jobs/{jobId}/result` with the same consumer credential.

Example configuration fragment

```json
{
  "file_input_dir": "/var/lib/khs-inputs",
  "profiles": {
    "default": {},
    "document-analysis": {"tools": ["read_file"]}
  }
}
```

Example request field

```json
{"profile":"document-analysis","input":"Describe the visible image in Markdown."}
```

- Use a vision-capable model for images. The worker stages the file in a fresh workspace,
  authorizes only its generated path and rejects agent or MCP selections. A profile is a
  permission boundary within Kiro. Use OS isolation and an approved provider for sensitive data.
- Accepts single-frame PNG/JPEG (up to 12 million pixels, also recognized as
  `application/octet-stream`), UTF-8 `text/plain`, `text/markdown`, `text/csv` or
  `application/json`. File names supplied by clients are ignored. Use **Extract From File**
  for text PDFs and spreadsheets, then send text through ordinary JSON jobs or as UTF-8 files.
  Convert scanned pages into individual PNG/JPEG items. Convert Office documents upstream.
  Only submit trusted or scanned files. Enforce proxy limits and restrict n8n execution retention.
- The file limit defaults to 4 MiB. The whole multipart stream is capped at the file limit
  plus the usual body limit. Split long documents to fit the selected model's context.
  Oversize inputs return 413, unsupported types 415, invalid content 422 and disabled or
  unauthorized profiles 403. File inputs are private and never listed as output artifacts.
  The staged copy survives safe queue retries. Terminal transitions remove it after commit.
  Run normal cleanup to sweep orphaned uploads and partial files older than one hour.
  A same-key replay needs temporary disk space while the new upload is compared.
- To roll back, stop submissions, drain jobs, run cleanup, then remove the file configuration
  and restart the service components together. No schema change is required.
- On an isolated Linux runner with Docker and a dedicated test PostgreSQL database, run
  `RUN_N8N_UPLOAD=1 uv run pytest -q tests/test_file_jobs.py::test_n8n_container`.
  The test imports the example into a disposable n8n container, exercises HTTP and checks
  delivery with a CLI test double. It does not call a model.

## Analyze a batch from the n8n Chat Trigger

[Inactive Chat Trigger workflow](../examples/n8n/chat-file-batch.json) for n8n 2.45.7:
attach one to three files to a single question. The example validates distinct binary keys from
`json.files[].binaryKey`, forwards them as repeated `files[]` Form-Data parts using HTTP Request
4.2, checks the job's receipt, and polls for **one** answer. It never sends one model request per
attachment. The old single-file example and text/SSE chat workflows are unchanged.

1. Set up the shared private staging directory and read-only `document-analysis` profile as above.
   Add `"file_batch_enabled": true` to the same configuration on API, workers and cleanup.
   Batches do not require a migration. Text files and XLSX work without a vision model.
2. **Development-only for visual input pending provider acceptance:** set `file_batch_vision_model`
   to the exact pre-approved native Kiro model ID, and also include it in `models`. With no
   configuration, the endpoint rejects any batch with PNG, JPEG or PDF before queueing it.
   Prefer synthetic, non-sensitive examples until local model selection and recognition are verified.
3. Import the workflow into a test n8n instance and open its private test chat. Leave it unpublished
   unless you configure authenticated, authorized access. Replace every `https://example.invalid`
   origin with the service origin and bind the same dedicated **Header Auth** bearer consumer to
   the submit, receipt, status and result nodes. Do not expose this consumer's job API token to chat
   users. Using one consumer behind the workflow is an example for isolated testing, not a
   multi-tenant auth boundary. Publish only after reviewing retention and access in your environment.
4. Attach the documents and send the instruction together. The Last Node mode waits up to roughly
   42 seconds of polling, plus HTTP time; proxy and chat deadlines still apply. If inference takes
   longer, keep the job ID returned and use the existing authorized status/result routes rather
   than submitting the batch again. Use a permitted completion callback for long jobs. The attachment
   path is asynchronous, not token streaming; the text-only streaming workflow remains separate.

For other clients, keep `request` and binary `file` unchanged for legacy jobs. For a batch send
`request` containing a normal job request plus an integer `attachment_count`, then exactly that
many `files[]` binary parts, all under the **same** multipart field name. Do not mix legacy and batch
fields. This example uses the original operations and endpoints:

```sh
curl -X POST "$KHS_URL/v1/file-jobs" \
  -H "Authorization: Bearer $TEST_CONSUMER_TOKEN" \
  -H "Idempotency-Key: unique-logical-attachment-turn" \
  -F 'request={"profile":"document-analysis","input":"Compare these sources and cite discrepancies.","attachment_count":3}' \
  -F 'files[]=@test.pdf;type=application/pdf' \
  -F 'files[]=@diagram.png;type=image/png' \
  -F 'files[]=@sheet.xlsx;type=application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
```

The result of submission is a 202 with one durable job ID. Read
`GET /v1/file-jobs/{jobId}/inputs` with the same consumer for ordered labels `F1`, `F2`, etc.,
display names, kinds, byte sizes and SHA-256 digests of the exact inputs. Original binary data is not
downloadable. Names are labels only; matching basenames are safe. The full ordered manifest and
request define idempotency for batch submissions. The same key and same batch replay the job;
different content, metadata or order with that key returns 409. Batch keys and single-file keys have
separate scopes. Original filenames are retained as job metadata for batches; staged bytes and
derived files are cleaned separately, so apply the job-retention policy as well.

- Limits: 3 files by default (configurable up to 8, example n8n workflow limited to 3),
  4 MiB each (configurable up to 10 MiB), 12 MiB combined (configurable up to 32 MiB), plus
  the request/body framing budget. PDF: max 8 pages per file and max 12 visual inputs overall,
  including PNG/JPEG. XLSX: macro-free only, up to 8 sheets, 1,000 rows per sheet and 64 columns,
  bounded archive expansion. A 64 KiB combined budget covers extracted XLSX data and text files.
- PDF renders every accepted page locally to a bounded PNG, including scans and diagrams.
  The attached page numbers stay in the generated names. There is no OCR service or external
  converter. Local render success does not prove Kiro read the pixels or preserved fine print.
  XLSX includes sheet names, row numbers and cell data; formulas are uncalculated text. Macros
  and external workbook fetching are unsupported. No XLS, DOCX, PPTX or password-protected files
  in this batch contract.
- The profile still exposes only the generated paths through `read_file`; no attachments are
  forwarded to any new provider or cloud session. The worker requests the configured Kiro model
  and rejects an observed model warning; this is not independently verified actual model selection.
  The local preparation process is resource-limited and gets no Kiro credentials; deploy outside
  of privileged/shared workloads with your own OS isolation, separate from confidential systems.
- Invalid structure or oversize data is rejected; if decoding in the worker fails, the entire
  job fails with the attachment ID (e.g. `ATTACHMENT_F2_UNREADABLE`). A successful result uses the
  built-in schema `{analysis, coverage}`, with `reviewed`, `partial` or `unreadable` and evidence
  for each ID. Coverage is a model report, not proof; verify citations and don't treat a partial
  result as complete. The batch does not accept a custom response format. Other job modes do.

## Configure the service and n8n

1. Apply `kiro-service migrate` (or `uv run alembic upgrade head` for source execution) and
   restart API and worker together. The `0002` migration adds the private chat fragment table.
2. In the common service configuration, set `engine: "kiro"`, `chat_profile: "default"`
   (or an existing profile), and `sse_enabled: true` if streaming is needed. Optional
   `chat_model` selects a native model from `models`; otherwise Kiro uses its CLI default.
   Authorize that profile in the n8n consumer's `profiles`. The alias is `kiro` regardless of
   the native model name; the HTTP caller cannot choose a different native model or profile.
   For source execution these keys also have `KHS_*` environment overrides. In Compose
   configure them in the mounted service JSON. See [configuration](configuration.md).
3. Create an **OpenAI API** credential in n8n. Set **API Key** to the service's consumer
   bearer token, and **Base URL** to `https://<service-host>/v1` (not `/v1/chat/completions`).
   The service's `KIRO_API_KEY` remains in the worker; do not use it for the n8n credential.
   For isolated local tests an HTTP loopback URL is sufficient. Configure the service's
   reverse proxy to pass `Authorization`, not buffer SSE, and allow the configured wait.
4. Import one of the sample workflows below, attach the new credential in **OpenAI Chat
   Model**, select `kiro` in the model selector, and turn **Use Responses API** off. Keep other
   model options unset unless listed as supported below. Do not connect another chat model.

| Workflow | Chat Trigger response mode | AI Agent Enable Streaming |
|---|---|---|
| [Complete JSON reply](../examples/n8n/chat-json.json) | Last Node | Off |
| [Streaming reply](../examples/n8n/chat-stream.json) | Streaming | On |

The examples use `Chat Trigger → AI Agent`, with `OpenAI Chat Model` on Chat Model and Code
Tool `obtener_codigo` on Tool. The Code Tool creates a fresh random value when called. Its
schema allows extra object properties because n8n Agent 3.1 merges workflow item information
into tool invocation inputs; the code ignores those properties. Both workflows are inactive,
with Public Chat disabled, and contain no credentials.

In n8n, open the workflow's test chat and ask:

> Call obtener_codigo once and reply with the code only.

Inspect the execution: `OpenAI Chat Model` should run twice, `obtener_codigo` once, and the
agent's final reply should be exactly the Tool node's `response` value. With streaming, the
chat presents the text incrementally. Repeat with the other workflow; the generated values
must differ. If you prefer automated webhooks in a disposable instance, set the trigger's
mode to Webhook and enable Public Chat **only in that test instance**, publish it, then POST
to its `/webhook/<webhookId>/chat` with `{"action":"sendMessage","sessionId":"<fresh id>",
"chatInput":"Call obtener_codigo once and reply with the code only."}`. For stream mode the
chat endpoint returns n8n's own incremental event protocol; the service itself sends SSE to
the OpenAI Chat Model node.

The tested versions and observed execution evidence are in [verification](verification.md#n8n-chat-completions-issue-1).
Both workflows passed with actual Kiro CLI **3.8.2 / V3**, including caller-executed tools
and streamed text. [3.8.2 acceptance results](verification.md#kiro-cli-382-acceptance-2026-12-06)
and [earlier 3.7.1 results](verification.md#real-provider-acceptance-on-371) record the
tool round trips and streaming observations.
The [captured request fixture](../tests/fixtures/n8n_chat_completions_2_45_7.json) is anonymized
and exercised by the HTTP integration suite. For reference, see the standard [OpenAI Chat Model](https://docs.n8n.io/integrations/builtin/cluster-nodes/sub-nodes/n8n-nodes-langchain.lmchatopenai/)
and [AI Agent](https://docs.n8n.io/integrations/builtin/cluster-nodes/root-nodes/n8n-nodes-langchain.agent/tools-agent/)
documentation.

To repeat the credential-free n8n client test, use a disposable PostgreSQL database, the
same workflows, and a separate source API/worker configuration pointing `cli_bootstrap`
to `installed` and `cli_path` at an executable copy of `tests/fake_kiro.py` named
`kiro-cli`. Set a dummy `KIRO_API_KEY` in the worker only, start both processes, and use
a dedicated test consumer token in n8n. The test double does not run provider inference.
For real provider acceptance, use the actual pinned Kiro CLI and a valid worker key instead;
the workflow and verification steps are otherwise identical.

## Supported HTTP subset

Both endpoints use the service's existing Bearer authentication.

- `GET /v1/models` lists `kiro` for a consumer authorized for `chat_profile` on the Kiro
  engine; other consumers or an explicitly simulated installation see an empty list. The
  alias has `created: 0` because it has no provider creation timestamp.
- `POST /v1/chat/completions` accepts `model: "kiro"`, ordered `messages`, optional
  `tools`, and `stream` (`false` by default). Roles are `system`, `user`, `assistant`, `tool`;
  content can be a string or an array of text-only `{ "type": "text", "text": "..." }`
  parts. Assistant content may be null/omitted with tool calls. Optional names and prior
  calls/IDs are carried through, not interpreted as local capabilities.
- Each `tools` entry must be type `function`, with name, optional description and object
  JSON Schema `parameters`. Omitting the schema allows only an empty arguments object.
  At most 128 uniquely named functions, one generated call per response, multiple rounds.
  `tool_choice` may be omitted, null, or `"auto"`; `function.strict` can be omitted, null,
  or `false`. The worker always validates arguments; constrained decoding is not offered.
- `stream_options: {"include_usage": true/false}` is accepted only with `stream: true`.
  The tested n8n version sends `include_usage: true` when streaming. It accepts null usage
  in normal chunks without a final usage-only chunk. The CLI's credits/duration are not
  prompt/completion token counts, so JSON completions omit `usage` and streaming includes
  `usage: null` only when requested. Whitelisted provider metering is available in the
  durable job result when the CLI reports it (the observed 3.7.1 real runs returned
  credits and turn duration, not tokens); no token counts are fabricated.
- The following optional neutral defaults are accepted (or null/omitted): `n: 1`,
  `frequency_penalty: 0`, `presence_penalty: 0`, `top_p: 1`, `logprobs: false`,
  `parallel_tool_calls: false`, `response_format: {"type":"text"}`,
  `max_tokens: -1` or `max_completion_tokens: -1` (unset limit in n8n terms; service
  byte/time limits still apply). These do not set native sampling parameters.
- Other requested settings (temperature, positive token limits, stop sequences, seed,
  log probabilities, forced/disabled/parallel calls, JSON output mode, etc.) are rejected
  with HTTP 422 rather than silently ignored. Responses API, developer/legacy function
  messages, images, audio, and built-in OpenAI tools are outside the supported scope.

Each request must fit three separate byte budgets.

| What the service measures | Service JSON setting | Default | Error when exceeded |
|---|---|---|---|
| Complete HTTP body as sent, including JSON escapes | `max_body_bytes` | 256 KiB | 413 `REQUEST_TOO_LARGE` |
| UTF-8 JSON for normalized messages (including tool results) and offered tools | `max_chat_input_bytes` | 128 KiB | 422 `INVALID_CHAT_REQUEST` |
| Assembled prompt including service instructions | `max_context_bytes` | 256 KiB | 422 `CONTEXT_LIMIT` |

For example, to accept a 150 KiB tool result with a short history, set
`"max_chat_input_bytes": 196608` (192 KiB) in the common service JSON and restart the API
and worker. The body and final prompt must still fit their own budgets. Environment overrides
and bounds are listed in the [configuration reference](configuration.md).

The configured `max_history_messages`, `max_output_bytes`, `max_events` and queue/running
quotas also apply. Each tool schema is limited to 32768 JSON characters, with bounded depth
and local references only. Chat Completions accepts two exact n8n identifier patterns in
offered function schemas, `^[a-zA-Z0-9_-]{43}$` for history references and
`^new:[A-Za-z0-9_-]+$` for temporary plan IDs. The service preserves both constraints
and validates the returned arguments against the original Draft 2020-12 schema.
Other patterns and `patternProperties` remain unsupported. Job response schemas
still reject all regex keywords.

The service validates every offered tool before submitting a chat job, even for a greeting.
For HTTP 422 with `INVALID_TOOL_SCHEMA`, check the function named in the error message.
An agent can include built-in tools such as `read_history` even when the user has
attached no workflow tools. Keep prompts, schemas and credentials out of diagnostic logs.

## Tool calling protocol

Example offered function:

```json
{"type":"function","function":{"name":"obtener_codigo","description":"Return a new code","parameters":{"type":"object","properties":{},"additionalProperties":false}}}
```

The worker privately asks Kiro for a structured choice of text or a single function. An
assistant text completion has `finish_reason: "stop"`. A function response has
`finish_reason: "tool_calls"` and a `message.tool_calls` array with `id`, `type: "function"`,
`function.name` and `function.arguments` (a JSON **string**, not an object).
Send the full history, including the assistant call followed by its tool result, on the
next request. For example, append these messages to the original conversation:

```json
[
  {"role":"assistant","content":null,"tool_calls":[{"id":"call_example","type":"function","function":{"name":"obtener_codigo","arguments":"{}"}}]},
  {"role":"tool","tool_call_id":"call_example","content":"N7Q4"}
]
```

Call IDs must be unique within the request's history. Every call must have exactly one
matching tool result before continuing with another non-tool message. The original history
and new tool results are sent to Kiro once, without a service session. The service never
executes the functions, provisions local Kiro tools, loads native agents, or starts MCP
servers based on a chat request. The server profile's instructions and limits still apply.

## Streaming, retries and durable execution

For `stream: true`, the same POST returns `text/event-stream` when enabled. Normal events
are `data: <JSON>` records with `object: "chat.completion.chunk"`, stable completion ID,
creation time, model and `choices[0].index: 0`. The assistant role precedes `delta.content`
or `delta.tool_calls`; tool IDs, name and the complete validated arguments have tool index
0. A successful response ends with `finish_reason: "stop"` or `"tool_calls"` and then `[DONE]`.

Kiro's ACP text fragments carry a private structured decision. Only the decoded answer
string can be streamed provisionally; the worker releases safe text as it arrives and
retains a suffix if it could become a configured secret across fragment boundaries. Tool
requests are sent only after the complete decision and arguments have been validated. If
the provider produces no recognizable answer-string chunks, text cannot be emitted until
its final response is validated. The real-socket test uses a process that deliberately
waits for a signal after its first fragment; a client receives that fragment before releasing
the process. No raw decision envelope, stderr or provider metadata is emitted to the chat.

PostgreSQL persists private, fenced fragments separately from public job events. Public
`/v1/jobs/{jobId}/events` continues to return byte counts for `text` events, never chat
fragments. The successful durable job result is normalized to `format: "text"` with
`text`, or `format: "json"` with the validated function name and arguments in `data`.
Provisional fragments are not successful results and share job retention/cascade cleanup.

The HTTP wait deadline is the lesser of the selected profile's `timeout_seconds` and
`max_timeout_seconds`, measured per request from submission, including queue time. The
worker separately enforces the same execution ceiling after claiming the job. An HTTP
timeout or disconnect detaches the reader; it does not cancel a durable queued/running job.
There is no database transaction held during inference or between stream polls.

Use `Idempotency-Key` when a client can keep the same key for a retry of one logical turn.
The key is scoped to the consumer and chat operation. The same normalized input (including
history, tools and server-selected profile/model) reattaches to the original job and returns
the same completion/tool-call IDs. JSON versus SSE, `include_usage` and neutral defaults
do not change the inference request. A different input with the same key returns 409.
Replay starts at the beginning; discard the incomplete prior response rather than appending
it to the retry. A worker does not retry a job after publishing a private text fragment.
Without a key, a new POST is a new job; n8n may retry automatically. Do not configure a
constant idempotency key across different turns. For manual diagnostics, the completion ID
is `chatcmpl-` followed by the job UUID, which is subject to the existing owner checks.

## Diagnose failures

- For a 413 or a size-related 422, open the failed OpenAI Chat Model node in the n8n execution
  and read the error description. n8n 2.45.7 can show a generic title while the description
  includes the service's message and the effective body or chat input limit. Reduce tool
  output or shorten the history retained in memory before retrying.
- 401: check the n8n consumer token (not the Kiro key). An empty model selector or 403
  indicates the chat profile is not authorized; 404 indicates an unknown model alias.
- 422: inspect the rejected field, tool/history schema or disabled SSE. Enable SSE in the
  service and restart both API/worker before selecting streaming in n8n.
- 429: queue capacity exhausted. 503: unavailable/mismatched worker or provider credential.
- 502: Kiro returned an invalid/rejected result; the service did not forward a function.
- 504: queue/HTTP wait or actual execution timed out. Check readiness (`/health/ready`),
  profile/server time limits, worker logs and the durable job. If streaming already started,
  a failure is `data: {"error":{...}}` and the stream closes without a success finish or
  `[DONE]`. Discard provisional text from failed streams.

See the detailed [errors](errors.md) reference. No raw provider stderr or credentials appear
in the error response.
