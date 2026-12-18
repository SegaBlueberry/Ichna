# Ichna design

Ichna is a private, local-first record of text written by other tools. It
indexes that text, keeps provenance, and answers "where did we discuss this,
and on which machine?" without uploading the archive.

## Architecture

The diagram in the [README](../README.md#architecture) is kept as a rendered
asset; its Mermaid source is below.

```mermaid
flowchart LR
    subgraph In["1. Input & Indexing (Mnemai)"]
        CHAT["Chat Sessions<br/>(OpenCode · Claude Code)"]
        ATUIN["Atuin<br/>(shell history)"]
        MNE["Mnemai<br/>(input plugins)"]
    end

    subgraph Core["2. Ichna Core (Ctrl+F / Recall)"]
        DB[("archive.sqlite3<br/>(private, mode 0600)")]
        CULL["Cull<br/>(pruning plugin system)"]
    end

    subgraph Out["3. Consumers & Boundaries"]
        SURF["Surfaces (read contract v3)<br/>AI Skills / Tools (Claude, OpenCode)<br/>CLI (no human UI yet)"]
        STELE["Stele<br/>(export plugins)"]
        INF["Optional Inference<br/>(explicit opt-in · redacted evidence)"]
        ENDPT["Configured Model Endpoint"]
        PEERS["Trusted Peers<br/>(2-way sync · N-host fan-out)"]
    end

    CHAT & ATUIN --> MNE -->|"index"| DB
    CULL <-->|"prune policy"| DB

    DB -->|"read-only recall"| SURF
    DB -->|"export history"| STELE
    STELE -.->|"confirm export<br/>(e.g. prune only on success)"| CULL

    DB -.->|"redacted evidence only<br/>(no silent fallback)"| INF --> ENDPT
    DB <-->|"authenticated transport"| PEERS
```

## Core and plugin classes

Ichna has one plugin model. A plugin class is a named extension point; a
plugin is one implementation of that class.

| Component | Responsibility |
| --- | --- |
| Ichna core | Schema, archive, sync, recall, pruning and redaction |
| **Mnemai** | Source plugins: bring records in or answer live reads |
| **Stele** | Sink plugins: send redacted exports out |
| **Cull** | Pruning policies: decide what the core may delete |
| Recall surfaces | Clients of the read contract; not plugins |

The core owns every security-sensitive step: paths, capabilities, redaction,
backup and deletion. A plugin supplies data and source-specific logic; it never
owns a write path, redaction rule or retention decision.

## Mnemai: source plugins

A Mnemai plugin has a JSON manifest and a small module. The manifest schema is
[`schema/mnemai-plugin-v1.schema.json`](../schema/mnemai-plugin-v1.schema.json).
Example:

```json
{
  "contract": "ichna.mnemai.plugin",
  "version": 1,
  "id": "atuin",
  "kind": "command",
  "mode": "live",
  "redaction_profile": "shell",
  "description": "Read redacted shell command history from the local Atuin database.",
  "capabilities": [
    {"kind": "sqlite.read", "path": "~/.local/share/atuin/history.db"}
  ]
}
```

### Modes

- **`ingest`** plugins read a local client store during an explicit refresh and
  emit canonical records into the archive. The first-party chat plugins are
  `opencode` and `claude`. Only explicit user and assistant text is imported;
  tool output, reasoning blocks and other parts are skipped.
- **`live`** plugins answer bounded on-demand reads during recall and never copy
  their store into the archive. `atuin` is the live plugin: command history
  stays in Atuin's database and is read read-only at query time.

Both modes return the same record shape, so ranking, provenance and pagination
do not depend on which plugin produced a candidate.

### Capabilities

A manifest declares every host capability it may use. Version 1 defines two:

| Capability | Meaning |
| --- | --- |
| `sqlite.read` | Host opens a read-only SQLite snapshot of the declared path |
| `fs.read_jsonl` | Host reads JSONL under the declared path |

There is no generic shell, network or write capability. The host resolves paths
against the manifest and rejects absolute paths, traversal segments and anything
outside the declared root before the plugin runs.

The host, not the plugin, performs I/O. The same contract can run under a
Go/Wazero host: the guest is pure logic over capability-mediated records, and
WASI does not need to open SQLite WAL or SHM sidecars directly.

### Discovery and enablement

Discovery is an explicit reviewed allowlist in `mnemai.py`, not a scan of a
writable directory. Each plugin id can be disabled declaratively:

```toml
[plugins.mnemai]
atuin = false      # exclude command history from recall
opencode = true
claude = true
```

A missing key uses the default (`true`). An unknown id is a schema error.
Disabling a plugin removes its contribution from refresh or recall and reports
skipped coverage.

```sh
ichna plugin list
ichna plugin mnemai inspect atuin
```

## Stele: sink plugins

A Stele sink receives a bounded, already-redacted selection from the core and
writes it to an operator-named destination. The shipped `jsonl` sink writes one
complete file, replaced atomically with mode `0600`. Re-running replaces the
snapshot rather than appending.

A sink never opens the archive, deletes a record or chooses a weaker profile.
Version 1 grants only `fs.write_jsonl` under a declared home-relative root; there
is no append, delete, network or generic file capability. The core applies the
manifest's `prose` profile before the sink sees a record.

```sh
ichna stele list
ichna stele inspect jsonl
ichna stele export --output ~/.local/share/ichna/exports/review.jsonl
```

`[plugins.stele] jsonl = false` disables the sink. Enabling the host does not
authorize an export; every invocation names an explicit destination.

## Cull: pruning policies

Pruning is a core function. Cull supplies one `keep` or `drop` decision per
metadata-only record, with a short reason. The core backs up the archive and
performs any deletion; a policy can never delete, open a store or see record
text. A missing, malformed or failed decision keeps the record.

The shipped `age` policy drops records older than a retention window and keeps
unknown or invalid timestamps. The built-in age rule remains available without
loading a plugin:

```toml
[plugins.cull]
policy = "age"     # or "none" for the built-in rule
```

```sh
ichna cull list
ichna cull inspect age
ichna cull plan --retention-days 180
ichna prune --retention-days 180 --confirm
```

`cull plan` is a preview. `ichna prune --confirm` re-evaluates the policy,
takes a consistent backup, then deletes only the finalized drop set.

## Go/Wazero runner

The Go runner under [`go/`](../go/README.md) implements the Cull policy class
end to end: it validates the manifest schema, runs the embedded WASM guest over
metadata, then revalidates every decision and keeps anything it cannot prove.
The guest is pure logic and needs no access to SQLite sidecars.

Mnemai and Stele run on the Python host; the Go runner implements Cull. The
manifest and capability ABI are shared between both runners.

## Redaction

Redaction is a core responsibility. Every plugin declares a profile and the core
applies it before content is exported, ranked by a model or sent to a peer.

| Profile | Input | Rules |
| --- | --- | --- |
| `prose` | Chat and prose text | Private-key blocks, token prefixes, bearer credentials, URL userinfo and credential assignments |
| `shell` | One shell command | Structural tokenizer; ambiguous syntax becomes `[withheld]` |
| `metadata` | `cwd` and `host` provenance | Path structure kept, usernames and secrets removed; host must be a DNS name or IP literal |

`redact.py` is the single dispatch point. `redact.PROFILE_VERSION` names the rule
set that produced a payload. Redaction is deterministic and fail-closed:
ambiguous input becomes `[withheld]`, not an echoed guess. It remains
best-effort, not a secrecy guarantee.

## Privacy boundaries

- The archive is a local SQLite file, mode `0600`, excluded from the repository.
- Search is read-only. Refresh, sync, export, handoff and prune are separate
  operator commands.
- The archive is not sanitized; redaction applies to disclosure, not to the
  system of record.
- Peers are machines you configured and authenticated.
- Unavailable plugins, sources and peers are reported as incomplete coverage,
  never as empty results.

## CLI shape

Core operations are verb-first; plugin systems are nouns under `plugin`:

```text
ichna [SEARCH OPTIONS] TERM...
ichna --sync [--peer DEST ...]
ichna plugin list
ichna plugin mnemai inspect ID
ichna stele export --output FILE
ichna cull plan --retention-days N
ichna prune [--retention-days N] [--confirm]
```

`mnemai` is also a top-level alias for the same handler. Plugins ship with the
checkout. `install.sh` links the CLI entry point; it does not fetch plugins or
modify the archive.
