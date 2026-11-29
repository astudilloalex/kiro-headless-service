# Verification ledger

## PostgreSQL 19.0 deployment (2026-11-29)

The release uses the official `19.0-bookworm` multi-architecture image in Compose,
the local Quadlet package and CI. The external Quadlet profile connects to the DBA's
server over TLS. These checks used disposable databases on Linux amd64.

| Check | Result |
|---|---|
| Alembic and Python regression suite on 19.0 | Upgrade to head, schema check, downgrade to base and upgrade to head passed. 182 tests passed. The opt-in Kiro inference test was skipped. |
| Local rootless Quadlet | The server reported `/var/lib/postgresql/19/docker`. Three completed jobs survived removal and re-creation of the database container. A second run brought the total to six. All six were restored from a custom-format dump. |
| External rootless Quadlet | Three simulated jobs completed with a non-superuser role on an independent 19.0 server. The connection used TLS 1.3 with `verify-full`, rejected a mismatched hostname and reached schema `0002`. The database stayed available after the application stopped. |
| Upgrade from 17 | A PostgreSQL 17 dump restored transactionally into a fresh 19.0 database. The Alembic revision and an application record matched the source. |

Previous Quadlet testing on 17.11 also covered importing both OCI images into empty
storage, checking the cached CLI with networking disabled and enabling a separate worker
egress network.

## Kiro CLI 3.7.1 release pin (2026-11-29)

The official [stable distribution index](https://prod.download.cli.kiro.dev/stable/index.json)
listed 3.7.1 as the latest stable release. The service now pins that release and V3;
the immutable manifest declares the single `kiro-cli` executable instead of the three
legacy 2.x binaries. The installer replaces the verified managed binary layout, and the
version/architecture/hash-specific offline cache validates only the declared executable
and its exact integrity metadata. Prior-release jobs/caches are not reinterpreted.

| Check | Result |
|---|---|
| Official AMD64 download via updated `prepare-runtime` | Passed (142,287,052 bytes, manifest SHA-256 matched) |
| Official ARM64 download via updated installer | Passed (138,419,237 bytes, manifest SHA-256 matched; arch verified by ELF, not executed) |
| Actual AMD64 3.7.1 / V3 version and headless help | Passed; required flags retained |
| Offline cache reuse / `runtime-info` | Passed; standalone executable and provenance verified |
| Actual AMD64 binary on Debian Bookworm (glibc 2.36), no network/read-only root | Version/help passed; missing-key headless run ended with `runError`, `stage: auth`, exit 1, as expected |
| Full PostgreSQL regression after the protocol correction | **182 passed, 1 skipped** (credentialed provider smoke opt-in, run separately); existing TestClient deprecation warning |
| Frozen dependency sync, Ruff, strict mypy, Alembic and OpenAPI | Passed |
| Wheel and source distribution | Passed; packaged manifest contains 3.7.1 and the standalone executable layout |
| Newly built wheel inside existing service OCI image (UID 10001) with read-only cache/root and no network | `runtime-info` passed using the actual 3.7.1 binary |
| Credentialed real inference with corrected wheel inside existing service OCI runtime | Passed with read-only cache/root, 512 MiB `/tmp`, 1 GiB memory limit, UID 10001 and a local test network connection |
| Full Dockerfile rebuild | Not completed: PyPI timed out fetching locked dependencies; offline retry lacked a compatible cached wheel. The dependency lock and Dockerfile were unchanged. |

### Real provider acceptance on 3.7.1

A temporary provider credential made real 3.7.1 testing possible on 2026-11-29. The first
headless smoke exposed an actual wire-protocol change: after `runStarted`, the CLI emits
`sandboxStatus` with a session ID and status (`disabled` in the observed run). The original
strict decoder rejected this previously unknown record. A diagnostic inference observed
the complete sequence `runStarted → sandboxStatus → sessionUpdate → metadata → runFinished`.
The decoder now explicitly recognizes and validates the informational status without
publishing its data or claiming OS sandboxing; malformed/unknown records and invalid
terminal results still fail closed. The subprocess double and regression tests cover it.

The corrected credentialed smoke **passed** (`1 passed`, 11.86 seconds). The API and worker
then ran as separate processes against PostgreSQL 17.12, using the actual 3.7.1 binary from
its verified offline cache. The n8n 2.45.7 credential test and model selector returned OK
and `kiro`; both sample workflows passed with the same node versions previously verified.

| Real workflow | Local n8n execution | Tool runs | Model calls | Tool value = final reply |
|---|---:|---:|---:|---|
| JSON (`stream: false`) | 1 | 1 | 2 | `NZPK4GU9BH9M0NPCE7YJDQX` |
| SSE (`stream: true`) | 2 | 1 | 2 | `NUZMF0A0URRHUAVR2L52RVB` |

The tool results were generated randomly in n8n, not supplied to Kiro beforehand. Persisted
n8n execution data and service job snapshots independently confirmed the original tool-call
ID, two successful 3.7.1 jobs per workflow, and exact equality between the final agent
reply and the tool value. The streaming workflow delivered `NUZ`, `MF0A0URRH`, `UAVR2L52R`
and `VB` as four text items. These are harmless test outputs, not credentials.

An additional real HTTP SSE text probe received its first content at **9.808 seconds**
while a separate HTTP GET confirmed the job was still `RUNNING`. The final response arrived
at **15.009 seconds**, with 130 text chunks totaling 1,422 UTF-8 bytes, the correct
`finish_reason: "stop"` and `[DONE]`; reconstructed text equaled the stored result exactly.

Unlike the observed 2.37.1 runs, 3.7.1 reported actual `turnDurationMs` and credit metering
in its provider metadata. For example, the text probe recorded 5,366 ms and 0.07164016799
credits in the durable job result. These are not token counts: the Chat Completions adapter
continues to omit unavailable token usage, and n8n accepts `usage: null` when requested in
SSE. No provider credential or raw private metadata was included in the evidence.

Both 3.7.1 and the previous 2.37.1 n8n acceptance runs have now been performed with actual
Kiro inference. The earlier results below remain historical. No global CLI replacement
or production deployment was performed. A separate real headless `OK` inference also
passed with the corrected wheel in the existing service OCI runtime, mounted offline cache
and the deployment limits above; this does not imply a successful full image rebuild.

## n8n Chat Completions (issue #1)

Verified on 2026-11-29 (America/Guayaquil), using PostgreSQL 17.12 in a disposable database
and an isolated local n8n instance from the cached image `ghcr.io/n8n-io/n8n:2.45.7`.
The API and worker were separate processes; the worker used the executable subprocess
double from `tests/fake_kiro.py`, not Kiro inference. The installed actual Kiro binary
reported `kiro-cli 2.37.1`; the release manifest selects engine V3.

| Actual client | Version |
|---|---|
| n8n | 2.45.7 |
| Chat Trigger | 1.5 |
| AI Agent (Tools Agent) | 3.1 |
| OpenAI Chat Model | 1.3 (Responses API off) |
| Code Tool | 1.3 |
| `@langchain/openai` | 1.4.4 |

n8n's actual credential test returned `status: OK` and its actual model-selector request
returned `kiro`. The two [sample workflows](n8n.md#configure-the-service-and-n8n) were
imported into the isolated instance and executed through their Chat Trigger webhooks.
Inspection of persisted n8n execution data confirmed two model calls and **one** run of
the Code Tool per execution, distinct random tool results, matching assistant/tool IDs
in the second HTTP request, and exact equality between the tool's value and the final
agent reply. The following are harmless random test outputs (not credentials):

| Mode | Local execution | n8n tool runs | Model calls | Tool value = final reply |
|---|---:|---:|---:|---|
| JSON (`stream: false`) | 8 | 1 | 2 | `N3ZRM5A6VA7UB016E4WCSDG` |
| Streaming (`stream: true`) | 9 | 1 | 2 | `NUR06WEDI7ADRBA26Q9129` |

The streamed n8n chat emitted `NUR06` and `WEDI7ADRBA26Q9129` as two text items for the
second reply; concatenation matched the generated code. Its model request included `stream_options.include_usage: true` and
the SDK accepted the response without fabricated token usage. A separate failed-stream
execution (10) received `safe text `, followed by an n8n `error` event (`APIError`); the execution
status was `error`, not `success`.

The [anonymized HTTP fixture](../tests/fixtures/n8n_chat_completions_2_45_7.json) captures
both rounds in each mode, including `strict: false`, the draft-07 tool schema, assistant
`content: []`, the tool-result wrapper and streaming usage option. It omits headers and
credentials. Chat HTTP tests use a real socket, an independent database connection for
the worker and a process that waits for an explicit release after the first text chunk;
the slow-provider test receives content while both concurrent consumers' jobs are still
running. Failure tests cover split and escaped secrets, invalid tool arguments/names,
idempotent reattachment/replay, timeouts, disconnects, and unchanged public job events.
Multiple sequential tool rounds retain distinct call IDs and their associated results.

Full regression on PostgreSQL 17.12: **165 passed, 1 skipped** (the opt-in real-provider
test), with the existing Starlette/httpx TestClient deprecation warning. Frozen dependency
sync, Ruff format/check, strict mypy, Alembic schema check and the 0001→0002 migration
downgrade/re-upgrade, and regenerated OpenAPI consistency all passed.
An offline source distribution and wheel build also passed; the source distribution
contains migration 0002, and the new adapter modules and pinned CLI manifest are packaged.

### Real Kiro provider follow-up

Also verified on 2026-11-29 with a temporary provider credential, using the installed
**Kiro CLI 2.37.1 / V3** (not the subprocess double) and a fresh disposable PostgreSQL
17.12 database and n8n 2.45.7 instance. The API and worker ran as separate processes;
only the worker resolved the provider credential. The opt-in headless provider smoke
passed (`1 passed`, 12.97 seconds).

The same two sample workflows then completed with real inference. Persisted n8n run data
and service job snapshots/results independently confirmed two model calls, exactly one
Code Tool invocation, the original tool-call ID in the second request, two successful
service jobs, and an exact match between the freshly generated code and the final agent
reply. No OpenAI inference service was used.

| Mode | Local execution | Tool runs | Model calls | Tool value = final reply |
|---|---:|---:|---:|---|
| JSON (`stream: false`) | 1 | 1 | 2 | `NLOM0JC9FIB0WZCUEPM3O9` |
| SSE (`stream: true`) | 2 | 1 | 2 | `NZ8AMF7Z55PHCG9Z4RKEDE` |

In the streaming workflow the n8n chat delivered four text items (`NZ`, `8AMF7Z55`,
`PHCG9Z4`, `RKEDE`); their concatenation equaled the tool's code. The values above are
random test outputs, not credentials. The durable provider usage dictionaries were empty
in these runs; no token metrics were fabricated.

An additional real HTTP SSE probe (a longer, ordinary text-only request for 24 home-library
organization tips) received its first two text bytes at **9.074 seconds**, while a separate
HTTP GET confirmed the job was still `RUNNING`. The stream reconstructed 1,412 UTF-8 bytes
across 147 text chunks, matching the persisted final result exactly. It ended at **14.905
seconds** with `finish_reason: "stop"` and `[DONE]`, demonstrating actual incremental output
from the real provider, not only the controlled subprocess double.

All five implementation/acceptance areas of issue #1 have therefore been exercised,
including actual n8n client and Kiro provider inference. No production instance was
deployed. Native provider-side MCP usage and proxy/private-endpoint inference are outside
this verification. The temporary credential was not included in configuration/evidence or
committed files.

## Earlier verification (2026-11-03)

Previous implementation verified on 2026-11-03 (America/Guayaquil), Linux amd64. The release
manifest fixes **Kiro CLI 2.37.1 / engine V3**. Earlier V2 and runtime-version-selection designs
have been superseded. No KIRO_API_KEY was available; provider inference tests were not enabled.

| Check | Actual result |
|---|---|
| Ruff format/check across repository | Passed, 58 formatted Python files |
| Strict mypy | Passed, 25 source files |
| Frozen dependency lock | Passed with uv lock --check --offline, 46 packages |
| Full suite with PostgreSQL 17 | **136 passed, 1 skipped** (explicit provider smoke), 6.75 seconds |
| Alembic check | Passed; no model/schema drift. Initial upgrade/downgrade/re-upgrade previously passed; this migration changes no database schema |
| Separate API/worker source HTTP smoke | Passed before and after restart: no-agent job, JSON/Markdown native-agent jobs and persisted four-message conversation, explicitly simulated inference |
| Python wheel and source distribution | Built with uv build --no-sources --offline; release JSON present in both; isolated wheel resource import returns 2.37.1/v3 |
| OpenAPI JSON versus implemented routes | Passed via scripts/check_openapi.py |
| Compose configurations | Base/external PostgreSQL variants, with and without the Podman overlay, produce one valid /tmp tmpfs mount per service; read-only mounts and rootless UID mapping checked |
| Workflow YAML, shell syntax and local documentation links | Parsed/checked successfully; parsing does not execute hosted Actions or an OCI engine |
| Official Kiro amd64 archive | Downloaded, size/SHA-256 verified against official release metadata, selected companion binaries extracted |
| Actual Kiro version/help | 2.37.1 verified; V3/headless/stream-json/trust-workspace/required-MCP flags checked by scripts/check_cli.py and kiro-service runtime-info |
| Actual Kiro isolated settings | chat.enableKnowledge=false and chat.enableCodeIntelligence=false written/read through the official CLI in a temporary HOME |
| Actual native-agent validation | Signed-out agent validate probe returned login-required; **not a successful validation** |
| Real provider authentication/inference/MCP | Not verified; no valid credential. Executable-double success does not verify provider wire compatibility |
| Docker image build/startup | Not executed: Docker daemon socket access denied; sudo fallback blocked by no-new-privileges |
| Rootless Podman image build/startup | **Passed**: public bootstrap amd64 image build, first official CLI download/checksum verification, PostgreSQL/migrations/API/worker, native-agent jobs, UID 10001, restart, cleanup and no-network/read-only CLI-cache verification; inference explicitly simulated |
| Native arm64 Kiro execution | Not executed locally; official metadata pinned and native arm64 build/runtime-info job prepared in CI |
| GitHub-hosted CI | User supplied failing Docker/Podman logs; fixes tested locally. No hosted rerun dispatched during this repair |
| GHCR publication / anonymous pull | Existing public v1.0.0 queried anonymously, pulled and inspected offline: no CLI in /opt or PATH. No new image publication or visibility change performed |

The final suite covers strict input, schema validation, ownership, idempotency, shared quotas,
leases/fencing, conservative retries, ordered chat, retention, SSE, artifacts, webhook outbox
atomicity, repeated notification IDs and destination restrictions. Native-agent cases cover
JSON/Markdown parsing, unsafe/duplicate YAML, file limits, link/path rejection, prompt/resources,
immutable snapshots, profile tool ceilings, required native MCP and secret references. The
publication tests require the installer-based target and anonymous pull verification.

Subprocess tests use an executable double and exercise the real process supervisor, V3
arguments/configuration, required MCP handshake/tool calls, malformed/partial/excessive output,
timeouts, cancellation, child-process cleanup and files. One earlier sandboxed subset run timed
out waiting for an exited test process; the final full suite passed outside that sandbox. No
skip or production workaround was introduced for that transient failure.

The test client emits one Starlette/httpx deprecation warning. It was not suppressed.

## CI startup regression repair

User-supplied CI logs exposed two deployment-test bugs:

- The unquoted YAML flow list for tmpfs split its comma-separated options into separate
  mounts. Docker rejected size=512m as a nonabsolute mount path. Both Compose files now use
  one quoted entry. docker compose config alone had accepted the malformed list; new tests
  check the interpreted mounts as well as the read-only root filesystem.
- Podman's port could accept a connection and reset/close it before the API finished startup.
  The readiness probe now retries connection resets, refusal, disconnects, timeouts and HTTP
  503 within a bounded deadline. HTTP 401/403/404/500 still fail immediately. Job-submission
  requests are not retried. Each job has a separate completion deadline.

Fourteen regression cases include an actual HTTP server that closes its first connection,
then returns 503, then succeeds. PostgreSQL readiness now probes TCP to avoid accepting the
entrypoint's temporary Unix-socket-only initialization server. Docker and Podman report
container state/logs before cleaning up failed checks; their output does not inspect secret
environment values. The repaired scripts/podman_smoke.sh passed against the built complete
image, including a restart and credential-free actual Kiro version/help checks. The temporary
containers/network/database volume were cleaned up.

Docker daemon access remains denied locally, so the Docker-engine run and hosted CI rerun
remain unverified. The Compose-generated Docker configuration was checked structurally for
all four deployment combinations. No provider inference or publication was performed.

## Public installer image and restricted-server support

The public default target now ships the installer and pinned manifest, with no CLI binary.
Users chose download-on-start after reviewing the standard redistribution restrictions.
The worker acquires/verifies its exact runtime on the deployer's machine. An imported cache
supports servers that cannot reach registries/download sites but can reach Kiro/AWS.
The earlier private preinstalled-image workflow was removed; its access restriction did not
itself grant redistribution rights.

- First acquisition and immutable cache reuse are tested; checksum failures never publish a
  partial runtime. Cache corruption/symlinks fail explicitly without automatic replacement.
- Offline missing-cache checks perform no network access and create no cache directory.
- Prepared-cache reuse performs no writes and passed inside an actual container with
  --network=none, read-only root and a read-only cache volume.
- The new public bootstrap image built and passed scripts/podman_smoke.sh end-to-end locally.
- Base/external PostgreSQL Compose variants and their rootless/offline overlays were checked
  structurally. The offline overlay selects offline mode and a read-only external cache.
- Explicit proxy env:/file: references reach the actual executable double; resolved proxy
  credentials stay out of snapshots and result echoes are rejected. Real proxy/private-route
  inference remains unverified without KIRO_API_KEY.
- After the final proxy-password component redaction adjustment, the installer/bootstrap/
  publication/runtime subset passed again: 38 tests. The full regression above preceded that
  narrow adjustment; unrelated database behavior did not change.
- Wheel/sdist built after this change and contain the immutable release manifest.

The old published v1.0.0 remains unchanged. Its anonymous GHCR metadata reports kiro-service api
as the default command; running that artifact offline confirmed that /opt/kiro/bin/kiro-cli
does not exist and kiro-cli is absent from PATH. A new release is needed for the bootstrap
behavior. The publication workflow verifies a genuinely anonymous pull using fresh Docker
credentials; it was not dispatched here.

## Repeat the checks

Use a **dedicated disposable database**: the integration fixture truncates service tables.

```sh
uv sync --frozen
export KHS_DATABASE_URL='postgresql+psycopg://USER:PASSWORD@localhost/kiro_test'
export TEST_DATABASE_URL="$KHS_DATABASE_URL"
uv run alembic upgrade head
uv run alembic check
uv run ruff format --check .
uv run ruff check .
uv run mypy src
uv run pytest -q
uv run python scripts/check_openapi.py
uv build --no-sources
uv run python scripts/check_distribution.py
```

With a working rootless Podman host, CI builds the default bootstrap image, prepares its CLI,
then runs scripts/podman_smoke.sh against API/worker/PostgreSQL and restarts. The Docker job
does the equivalent simulated application smoke. The native arm64 job executes the actual CLI
version/help inside the image; Python compilation alone is not treated as platform support.
These hosted jobs still need to run successfully; local source checks do not replace them.

Real inference remains opt-in:

```sh
RUN_KIRO_SMOKE=1 KHS_CLI_PATH=/path/to/kiro-cli uv run pytest -q -m kiro
```

Provide KIRO_API_KEY separately. This consumes provider inference when credentials are valid.
Verify successful stream completion, real MCP usage and target-platform execution before
claiming those provider capabilities have been demonstrated. See
[compatibility](kiro-compatibility.md) and [publishing](publishing.md) for evidence and release
constraints.
