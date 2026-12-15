# Kiro 3.10.3 / V3 compatibility

The single CI-owned manifest is `src/kiro_headless_service/kiro-release.json`. It is packaged
with the wheel and copied into the image build. It selects **3.10.3**, **v3**, the standalone
`kiro-cli` executable layout, and exact official archive URLs, sizes and SHA-256 for Linux
amd64/arm64. Runtime settings cannot change version or engine.
Existing jobs preserve their expected release; incompatible jobs fail rather than
being interpreted using another engine. Update the manifest and rebuild/test to upgrade.

Official documentation reviewed on 2026-11-03 and 2026-11-29:

- [Headless](https://kiro.dev/docs/cli/headless/): API-key auth, stdin, stream-json, explicit V3,
  workspace trust, noninteractive permissions and required MCP startup.
- [Installation](https://kiro.dev/docs/cli/installation/) and the [stable distribution index](https://prod.download.cli.kiro.dev/stable/index.json):
  3.x standalone packaging and immutable Linux headless downloads.
- [Native agents](https://kiro.dev/docs/custom-agents/configuration-reference/): JSON/Markdown,
  prompt file references, tool selectors, permissions, resources and MCP configuration.
- [CLI](https://kiro.dev/docs/reference/cli-commands/): KIRO_HOME and KIRO_RUNTIME_DIR (2.37+).
- [License](https://kiro.dev/license/) and
  [AWS IP terms](https://aws.amazon.com/legal/aws-ip-license-terms/): no public redistribution
  rights are assumed for the proprietary CLI. Service code is MIT independently.

The [3.10.3 release](https://kiro.dev/changelog/cli/3-10-3/) keeps the V3 headless interface.
The integration results below describe the previous provider run. Validate inference separately
with an approved development key before promoting the new release.

The actual official 3.8.2 amd64 and arm64 archives were downloaded and checksum-verified.
Each contains `kirocli/bin/kiro-cli`; the obsolete `kiro-cli-chat` and `kiro-cli-term`
companions are no longer present. The extracted amd64 CLI reports 3.8.2. Its help confirms
every argument used by the adapter:

```text
kiro-cli chat --agent-engine v3 --trust-workspace --no-interactive
  --output-format stream-json --agent <selected-native-id>
  [--model <enabled-id>] [--effort <level>] [--require-mcp-startup]
```

No trust-all or legacy allowedTools flag is used. Native permissions govern preapproval.
Only generated controlled workspaces are trusted; consumer content cannot install agents,
MCP servers or executable hooks. Profile built-in tool ceilings and deny rules remain enforced.

The amd64 version/help checks also ran on Debian Bookworm (glibc 2.36), the current OCI base,
without network and with a read-only root. A missing-credential headless invocation on the
same base returned a JSON `runError` with `stage: auth`. The native arm64 runner also built
the service image and executed its version and V3 help checks.

The actual `settings` command confirmed `.kiro/settings/cli.json` beneath isolated KIRO_HOME.
The adapter disables automatic knowledge/code intelligence and default resource inheritance
there, sets includeMcpJson/includePowers false, and loads only captured resources. KIRO_RUNTIME_DIR
points to a writable directory inside the disposable run. Host accounts/settings are absent.

The decoder handles the supported runStarted/sandboxStatus/sessionUpdate/metadata/runFinished/
runError envelope subset and rejects malformed, incomplete, oversized, unknown or truncated
output. Actual 3.7.1 emits an informational sandboxStatus record after runStarted; its data
is kept private and does not imply operating-system isolation.
Successful completion requires exit zero and a successful nontruncated end_turn record.
Business JSON Schema validation is a separate service step. Conversation continuity reconstructs
service history; there is no ACP/native session recovery claim.

The [3.8.2 acceptance results](verification.md#kiro-cli-382-acceptance-2026-12-06) cover n8n
tool round trips with real inference in JSON and SSE, a provider-initiated native stdio MCP
call, and native arm64 startup.
The earlier [3.7.1 checks](verification.md#real-provider-acceptance-on-371) document
the introduction of the sandbox status event and the JSON and SSE tool round trips.
