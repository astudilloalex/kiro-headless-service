# Implementation progress

## Current direction: public bootstrap image and pinned Kiro CLI / V3

1. [done] Pin official release metadata and verify amd64 CLI version/V3 help.
2. [done] Native external JSON/Markdown agents, immutable resource snapshots and isolated runs.
3. [done] Repair CI tmpfs YAML/readiness races and preserve failure diagnostics.
4. [done] Public image carries an installer/manifest; it acquires the CLI on the deployer's machine.
5. [done] Verified cache by version/architecture/archive hash, serialized atomic preparation,
   explicit offline mode and offline archive preparation.
6. [done] Rootless Podman volumes/UID mapping, offline cache overlay, proxy references and docs.
7. [done] Publish runtime target with anonymous-pull verification; remove private binary-image workflow.
8. [done] Available local verification; external provider/hosted checks recorded as unavailable.

## User decisions

- The service/image must be publicly downloadable without registry login.
- User has no separate redistribution authorization and selected downloading Kiro from its
  official origin at installation/startup. A private package does not itself grant rights.
- Restricted server cannot fetch installation artifacts but can reach Kiro/AWS through its
  approved network/proxy. Ship OCI archives and a prepared cache; inference still reaches Kiro.
- CI owns the release manifest/version/engine. Runtime cannot select another CLI version.
- Custom agents remain in a user-owned read-only external directory; no custom agent is
  required for ordinary requests. Restart API/workers after configuration changes.

## Implemented foundation

FastAPI v1 API, separate worker/dispatcher, PostgreSQL jobs/leases/fencing/idempotency/quotas,
ordered persistent chat, validated results, events/SSE, bounded artifacts and webhook outbox.
Domain/application remain independent of Kiro commands and SQLAlchemy. No graphical UI.

## Verification

- Full regression with temporary PostgreSQL: 136 passed, 1 skipped (real provider inference).
- Ruff (58 Python files), strict mypy (25 source files), OpenAPI, Alembic and wheel/sdist passed.
- Public bootstrap image built. Rootless Podman smoke passed: verified initial download,
  API/worker/PostgreSQL/native-agent jobs, restart, UID 10001 and cache reuse without network
  using a read-only cache/root. Application inference was explicitly simulated.
- Existing public GHCR v1.0.0 was anonymously queried/pulled and run offline: service-only,
  default kiro-service api, no CLI installed. It remains unchanged; use a new release tag.
- Proxy references tested with an actual subprocess double, including secret-echo rejection.
- Docker daemon access is denied locally. Hosted CI, native arm64 execution and credentialed
  provider/proxy/private-endpoint inference were not performed. No publication/visibility
  change was performed. Full ledger: docs/verification.md.

## Issue #1: n8n Chat Completions (2026-11-29)

- [done] `GET /v1/models`, `POST /v1/chat/completions`, JSON and incremental SSE, and
  caller-executed validated functions, sharing the existing queue and worker.
- [done] Private fenced PostgreSQL fragments, per-consumer ownership, secret filtering,
  idempotent replay, timeout/disconnection handling and unchanged public job events.
- [done] Importable n8n JSON/streaming workflows and anonymized actual client requests.
- [done] Full regression on disposable PostgreSQL: 165 passed, 1 opt-in provider test skipped;
  Ruff, mypy, migration, OpenAPI and packaging checks passed.
- [done] Separate credentialed Kiro CLI 2.37.1 / V3 headless smoke passed. Both n8n 2.45.7
  workflows passed with real Kiro, each with a single tool execution and exact returned code.
  A real SSE text probe delivered content while its durable job was still running.
- [done] Evidence in [verification](docs/verification.md#n8n-chat-completions-issue-1) and
  configuration in [n8n integration](docs/n8n.md). No production deployment or native MCP
  verification was attempted for this issue.

## Kiro CLI 3.7.1 release pin (2026-11-29)

- [done] Pin 3.7.1/V3 and official AMD64/ARM64 archive sizes and SHA-256 values.
- [done] Declare the single standalone executable in the release manifest; adapt extraction,
  managed binary replacement and exact cache validation. Legacy versioned caches remain separate.
- [done] Download and verify both official archives, execute actual AMD64 version/help,
  and verify offline cache reuse and the Debian Bookworm runtime.
- [done] Full regression on PostgreSQL: 182 passed, 1 opted-out real-provider smoke;
  frozen dependencies, Ruff, mypy, Alembic, OpenAPI and wheel/sdist checks passed.
- [done] The new wheel passed actual CLI `runtime-info` inside the existing service OCI
  runtime with no network and a read-only cache/root. A full image rebuild remains unverified
  locally due to dependency-download timeouts; the Dockerfile and dependency lock are unchanged.
- [done] Real 3.7.1 uncovered a new sandboxStatus record. The strict decoder now accepts
  the informational record without exposing data, and the corrected real smoke passed.
- [done] Both actual n8n 2.45.7 workflows passed with 3.7.1, exactly one tool execution each,
  original call IDs and exact tool results. Actual long-text SSE delivered 130 chunks with
  the first received while the job was running. Evidence is in the verification ledger.
- [done] Credentialed 3.7.1 inference with the corrected wheel passed in the existing OCI
  runtime under the deployment's read-only mounts, 512 MiB temporary filesystem, 1 GiB
  memory limit and UID 10001; no production image was published.
