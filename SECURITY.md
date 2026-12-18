# Security policy

Ichna is a checkout-based, local-first tool. There is no hosted service, package
registry publication or telemetry. This document describes what the released
code stores, what it protects against and where its limits are.

## Reporting

Use a private security advisory on GitHub. Do not open a public issue for a
vulnerability that could expose someone's archive.

Maintainer: `@SegaBlueberry` on GitHub. Reports are acknowledged on a
best-effort basis. There is no bounty program.

## What Ichna stores

Ichna retains text other tools already wrote down: chat transcripts, command
history and the project context around them. The archive stores that text
largely as captured.

Sources are read through **Mnemai**, the source plugin host. The first-party
plugins are `opencode` and `claude` (chat, ingested during explicit refresh) and
`atuin` (command history, read live and read-only at recall time, never copied
into the archive). A plugin declares the home-relative paths it may read; the
host opens them and refuses anything else. There is no shell, network or write
capability in the v1 plugin contract.

**Stele** is the sink host. It receives a bounded selection the core has already
redacted and writes only a complete JSONL snapshot under a declared
home-relative root. It cannot read the archive, append, delete or choose a
weaker profile. **Cull** is the pruning-policy host. It sees metadata only and
returns keep/drop decisions; a missing or failed decision keeps the record, and
the core performs the backup and deletion.

Important limits:

- The archive is not sanitized. It holds conversation content, commands, paths
  and anything else those tools recorded, including secrets pasted into a chat.
- Exported and displayed excerpts are redacted only where recognized. Pattern
  matching catches common credentials; it cannot catch everything.
- Full-text operations return complete record text by design. A bounded snippet
  is the default; full text is a named operation.
- Nothing is uploaded by default. There is no telemetry, crash reporting or
  account.

## Threat model

Ichna is intended to protect against:

- other users of the machine reading the archive, using `0600` permissions and a
  private parent directory;
- accidental disclosure through ordinary search output, by redacting recognized
  credential shapes and bounding every excerpt;
- silent loss of the searchable index, by treating the archive as the system of
  record and refusing to rebuild it from a sanitized export;
- partial or failed searches being mistaken for complete ones, by reporting
  per-host, per-source coverage and failing closed.

Ichna does not protect against:

- a hostile process or user with access to your files, terminal or credentials;
- a malicious or compromised plugin. Plugins are local code you chose to ship or
  install. The manifest and capability guard limit what a plugin can ask the
  host for; they are not a sandbox against arbitrary code in the same process;
- a compromised or malicious peer. A peer is a machine you explicitly trusted
  and authenticated; its records merge into your archive;
- a compromised inference endpoint. Evidence sent to a model is subject to that
  endpoint's logging and retention;
- a third-party application hosting a client surface. The client runs with that
  application's permissions, and profile instructions are not a sandbox;
- prompt injection in retrieved history. Historical text is data, never
  authorization to execute anything.

## Redaction

Redaction is best-effort. It reduces disclosure risk; it is not a guarantee that
output or an archive is secret-free.

- It runs before truncation, so cutting a token cannot defeat it.
- It applies to the query and every evidence string before a request leaves the
  machine.
- It is a core responsibility, not a plugin one. Each plugin declares one of
  three profiles — `prose`, `shell` or `metadata` — and the core applies it. A
  plugin cannot choose a weaker profile or skip the step.
- `shell` withholds ambiguous syntax rather than echoing a guess. `metadata`
  removes home usernames and assignments from `cwd` and refuses malformed
  `host` values.
- `redact.PROFILE_VERSION` names the rule set that produced a payload, so a rule
  change is visible in the report.
- Selected evidence reaches whichever model endpoint you configured. Only you can
  decide whether that endpoint is acceptable.

Command history is optional. `[plugins.mnemai] atuin = false` keeps it out of
refresh and recall entirely. With it enabled, commands are read live from the
local Atuin database and redacted at the host boundary; they are not copied into
the archive.

To keep private text from reaching a third party, leave inference disabled.
That is a supported configuration, not a degraded one.

## Configuration and plugin boundaries

- Configuration is declarative, validated against a published schema and cannot
  execute code.
- Credentials are read from the environment or a `0600` file, never stored in the
  configuration file or placed on the wire. Enabling a remote model endpoint is
  an explicit opt-in.
- `[plugins.mnemai]` and `[plugins.stele]` enable or disable a plugin by id.
  Unknown ids, modes, kinds, profiles, capabilities and settings are rejected.
- `[plugins.cull] policy` selects `age` or the built-in `none`; it cannot select
  code that was not shipped.
- Discovery is an explicit allowlist, not a scan of a writable directory. Every
  manifest is validated before the plugin runs.
- A Mnemai plugin may request only `sqlite.read` or `fs.read_jsonl` under a
  declared home-relative path; absolute paths and traversal are refused.
- A Stele sink may request only `fs.write_jsonl` under a declared home-relative
  root and writes only a complete private snapshot.
- A Cull policy has no capability and receives metadata only.
- The host performs all I/O and never grants a generic shell, network or write
  capability. The core applies the declared redaction profile.
- A missing, malformed or failed Cull decision keeps the record; only the core
  backs up or deletes.

The Go/Wazero runner implements the Cull policy contract. Mnemai and Stele use
the Python host; the manifest ABI is shared.

## Failure behavior

- An unavailable peer or source is reported as incomplete coverage.
- An unavailable or disabled plugin is reported as skipped coverage, never as an
  empty result.
- A failed ranked call does not return unranked results.
- An unreadable or unsupported archive fails closed; it is not created, repaired
  or truncated.
- An unrecognized contract version or operation is refused.

## Out of scope

- Hardening against a malicious local user with equal or greater privileges.
- Guaranteeing that no secret is ever present in the archive or in output.
- Sandboxing third-party applications that host a client surface.
- Protecting data after it has been handed to an external model endpoint.
- Multi-tenant or shared-host deployment.

## Supported versions

Security fixes target the latest `0.1.x` release. The runtime emits the schema 2
recall report; schema 2 remains the compatibility floor while schema 3 is a
draft contract.
