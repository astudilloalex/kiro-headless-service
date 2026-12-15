# Installation on a restricted server

This procedure uses Compose. For systemd user services, follow the
[air-gapped Podman Quadlet installation guide (español)](podman-quadlet-air-gapped.md).

The server may lack access to GHCR/download sites while retaining approved connectivity to
Kiro/AWS through a firewall, proxy or private network. The steps below move installation
artifacts separately. Real inference still uses Kiro's remote services; this does not provide
local-model inference in a fully isolated network. Consult the official
[firewall requirements](https://kiro.dev/docs/privacy-and-security/firewalls/).

Use a connected preparation machine with the same CPU architecture as the server. Podman,
its Compose provider and transfer tools must already be installed on the destination.
Replace the service image below with a published **bootstrap** release newer than v1.0.0.

## Prepare on the connected machine

```sh
export KHS_IMAGE=ghcr.io/OWNER/REPO:vX.Y.Z
export PG_IMAGE=docker.io/library/postgres:19.0-bookworm@sha256:f8b826440669ad283328d2ac8326682539eddd91867904ad5abf4ec19269d241
podman pull "$KHS_IMAGE"
podman pull "$PG_IMAGE"
podman tag "$PG_IMAGE" localhost/khs-postgres:19.0-bookworm
mkdir -p runtime-cache
podman run --rm --userns=keep-id:uid=10001,gid=10001 --user 10001:10001 \
  -v "$PWD/runtime-cache:/var/lib/kiro:z" "$KHS_IMAGE" prepare-runtime
podman save --format oci-archive -o service.oci.tar "$KHS_IMAGE"
podman save --format oci-archive -o postgres.oci.tar localhost/khs-postgres:19.0-bookworm
tar -czf runtime-cache.tar.gz -C runtime-cache .
sha256sum service.oci.tar postgres.oci.tar runtime-cache.tar.gz > SHA256SUMS
```

prepare-runtime needs no config, database, KIRO_API_KEY or inference. It verifies the official
archive and executable version/V3 help. The cache contains executables/provenance, not account
credentials. Transfer these four files, the Compose files, and your external service/agent
configuration through your approved channel. Keep the integrity manifest through a trusted
channel. Supply runtime secrets separately; do not bundle them in the archive.

If you already have the official matching archive, preparation can avoid downloads as well:

```sh
podman run --rm --network=none --userns=keep-id:uid=10001,gid=10001 \
  -v "$PWD/runtime-cache:/var/lib/kiro:z" \
  -v "$PWD/kirocli.tar.gz:/transfer/kirocli.tar.gz:ro,z" \
  "$KHS_IMAGE" prepare-runtime --archive /transfer/kirocli.tar.gz
```

## Import on the server

```sh
sha256sum -c SHA256SUMS
podman load -i service.oci.tar
podman load -i postgres.oci.tar
mkdir -p runtime-cache
tar -xzf runtime-cache.tar.gz -C runtime-cache
export KHS_CLI_CACHE_HOST_DIR="$PWD/runtime-cache"
```

Configure .env with KHS_IMAGE, SERVICE_API_TOKEN, POSTGRES_PASSWORD, KIRO_API_KEY and your
external configuration paths. For bundled PostgreSQL, point Compose at the local image tag
preserved by the OCI archive. The registry digest in compose.yaml identifies the upstream
image selected during preparation. Start with the imported cache mounted read-only.

```sh
cat > compose.imported-postgres.yaml <<'YAML'
services:
  postgres:
    image: localhost/khs-postgres:19.0-bookworm
YAML
podman compose -f compose.yaml -f compose.podman.yaml -f compose.offline.yaml \
  -f compose.imported-postgres.yaml \
  up -d --no-build --pull never
```

Use a Compose provider supporting --pull never, such as Docker Compose v2 through
PODMAN_COMPOSE_PROVIDER=docker-compose. Keep the image reference identical to its imported tag.
If your provider lacks that option, configure its equivalent never-pull policy explicitly.
External PostgreSQL uses compose.external.yaml as its base and omits the PostgreSQL OCI
archive and compose.imported-postgres.yaml. After changing the release, import its matching
architecture cache and recreate the containers. Never copy a populated PostgreSQL data
volume between live servers.

The bundled PostgreSQL 19 image persists data under `/var/lib/postgresql/19/docker`.
Compose mounts the named volume at `/var/lib/postgresql`. If upgrading a bundled 17
installation, drain jobs and back up the 17 database first. Assign a fresh named volume
to the Compose `postgres` volume, start only PostgreSQL 19, restore and verify the data,
then start migrations, API and worker. Keep the 17 volume for rollback. External deployments
connect directly to the database managed by the DBA. [PostgreSQL upgrade policy](https://www.postgresql.org/support/versioning/)

The offline worker never attempts to fetch Kiro. Missing, wrong-release or corrupt caches
produce KIRO_RUNTIME_CACHE_MISSING/INVALID before accepting work. Cache verification does not
modify its read-only mount. It is distinct from disposable per-job HOME/workspaces.
Prepare and import the 3.10.3 cache for each deployment architecture before upgrading workers.
The cache key includes the CLI version, architecture and archive hash. Drain jobs pinned to
the previous CLI before switching the API and worker together.

## Proxy and private connectivity

If an explicit proxy is required, set HTTPS_PROXY (and HTTP_PROXY if needed) in the worker
deployment environment. Compose forwards them for installer downloads. Authorize the exact
variables for the isolated Kiro child, for example in .env:

```dotenv
HTTPS_PROXY=http://proxy.internal:8080
NO_PROXY=localhost,127.0.0.1,postgres
KHS_KIRO_PROXY_ENV_REFS={"HTTPS_PROXY":"env:HTTPS_PROXY","NO_PROXY":"env:NO_PROXY"}
```

These are service secret references; resolved proxy values are excluded from job snapshots
and rejected if echoed into results. file: references also work for child proxy settings.
Proxy values are resolved by the worker, not ordinary HTTP consumers. A private routed
connection that needs no proxy requires no proxy variables. Follow your network team's TLS
trust, DNS and endpoint requirements. Real proxy/private-endpoint inference was not tested
without credentials; an allowed-domain list alone does not demonstrate successful inference.
