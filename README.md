<p align="center">
  <img src="assets/ichna-icon.jpeg" alt="Ichna icon" width="128">
</p>

# Ichna

Ichna is a private, local-first search layer for the work your coding tools
already record. Chat sessions from OpenCode and Claude Code, shell commands from
Atuin, and records synced from your other machines stay in a SQLite archive you
own. Ichna lets you ask where a topic came up, what was decided, or which
machine holds the full context — from a terminal, an editor skill, or a
launcher — without uploading your history to a hosted service.

That context is normally split across applications and machines, each with its
own search. Ichna indexes it once, preserves where each result came from and
which sources were available, and returns bounded, redacted excerpts. Quick
search works offline with no model, key or network. Model ranking is optional.
Records can be shared between machines you configure and authenticate, with no
account, telemetry or cloud dependency.

Tools are not hard-wired into the core. Chat and command sources, export sinks
and pruning rules are plugins behind versioned, capability-limited JSON
manifests; adding a tool is an adapter, not a fork.

See [docs/usage.md](docs/usage.md) for configuration, sync, handoff, pruning and
troubleshooting, and [docs/plugins.md](docs/plugins.md) for the plugin API.

## Installation

Ichna requires Python 3.11 or newer with SQLite FTS5. `zsh` is required only
for ranked recall. Keep a checkout somewhere you control:

```sh
git clone https://github.com/SegaBlueberry/Ichna.git ~/.local/share/ichna
cd ~/.local/share/ichna
./install.sh
mkdir -p ~/.config/ichna
cp ichna.example.toml ~/.config/ichna/ichna.toml
```

Review `~/.config/ichna/ichna.toml` before use. The defaults use quick mode,
no peers and `provider = "none"`, so no key or network is needed. Create the
private archive from local sources, then search:

```sh
python3 query.py --refresh
ichna --quick --local-only "some topic"
```

`install.sh` links `ichna` into `~/.local/bin` (override with
`ICHNA_BIN_DIR`). Private data is never committed: the archive is a `0600`
SQLite file at the configured path (default
`~/.local/share/ichna/archive.sqlite3`), and exports and handoffs live under the
same data directory. `.gitignore` excludes them. The shipped plugins live in the
checkout too; `install.sh` downloads no per-tool code. See
[Sources and selective setup](#sources-and-selective-setup) to choose which ones
you use.

## Scope

| Ichna is | Ichna is not |
| --- | --- |
| A local SQLite archive you own | A hosted service or cloud sync product |
| A read-only recall contract with thin clients | A web application or search engine |
| Provenance-first: every result names its origin and coverage | An unattributed answer service |
| One plugin host with reviewed, capability-limited plugins | A plugin marketplace |
| Optional inference over redacted evidence | A service that requires an LLM |

Design principles:

- **Local-first.** The archive is a SQLite file on your machine. Data leaves
  only for a configured peer or model endpoint.
- **Read by default.** Search is read-only. Refresh, sync, export, handoff and
  pruning are separate operator commands, not query options.
- **Declarative configuration.** Settings are validated against a schema and
  never execute code.
- **Quick by default.** Unranked search needs no model or network. Ranking is
  explicit, and a failed model call does not fall back to quick results.
- **Provenance and coverage.** Results carry host, source, session and record
  identity. Unavailable sources or peers are reported as partial coverage.
- **Best-effort redaction.** Recognized credentials are masked and ambiguous
  input is withheld, but output is not guaranteed secret-free.

## Architecture

![Ichna architecture: Mnemai input plugins feed the Ichna core; read-only recall serves surface clients, optional inference uses redacted evidence, Stele exports snapshots, Cull prunes, and trusted peers sync bidirectionally](assets/ichna-architecture.jpg)

*The diagram labels the recall contract "Schema 3"; the runtime emits schema 2
and schema 3 is a draft contract. Atuin command history is read live at recall
time and is not copied into the archive.*

Ichna is built on one reviewed plugin model rather than per-tool integrations. A
*plugin class* is an extension point; a *plugin* is one implementation of it,
described by a versioned JSON manifest and a small module. Discovery is an
explicit shipped allowlist, the host enforces every declared capability, and the
core — never a plugin — owns paths, redaction, backup and deletion. The Python
hosts and the Go/Wazero runner validate the same published manifests.

| Class | Role | Manifest contract | Shipped |
| --- | --- | --- | --- |
| **Mnemai** | Source plugins: bring records in | [`mnemai-plugin-v1`](schema/mnemai-plugin-v1.schema.json) | `opencode`, `claude`, `atuin` |
| **Stele** | Sink plugins: send redacted exports out | [`stele-plugin-v1`](schema/stele-plugin-v1.schema.json) | `jsonl` |
| **Cull** | Pruning policies: decide what may be deleted | [`cull-plugin-v1`](schema/cull-plugin-v1.schema.json) | `age` |

A Mnemai source is one of two modes with the same record shape, so recall,
provenance and pagination never depend on which tool produced a candidate:

- **`ingest`** copies explicit user and assistant chat text into the archive on
  refresh — the shipped `opencode` (OpenCode SQLite store) and `claude` (Claude
  Code JSONL transcripts) plugins.
- **`live`** answers bounded reads on demand and never copies its store — the
  shipped `atuin` plugin reads redacted Atuin shell history.

The list is intentionally small and reviewed, because a plugin is code you run.
Adding a source means adding a manifest and a module to the allowlist, not
patching the core; the same contract lets the Go runner implement other plugin
classes. Planned first-party adapters include Hermes and, later, a self-hosted
LibreChat instance on the LAN; neither is implemented yet.

Peers are machines you configure and authenticate. Records merge in both
directions; each peer is an explicit trust decision.

## Sources and selective setup

A source plugin ships with the checkout; there is no per-tool download and no
installer prompt. `install.sh` links only the `ichna` CLI. Every source is
enabled by default and its availability is reported separately, so a tool you do
not have is reported as unavailable coverage rather than an error.

To run with only the sources you use, set the others to `false` in
`[plugins.mnemai]` (a missing key means `true`). `opencode` and `claude` are the
two chat sources; `atuin` is the optional command-history source.

```toml
# OpenCode only, no Claude Code and no command history
[plugins.mnemai]
opencode = true
claude = false
atuin = false
```

```toml
# Claude Code only, no OpenCode and no command history
[plugins.mnemai]
opencode = false
claude = true
atuin = false
```

```toml
# Both chat sources, no command history
[plugins.mnemai]
opencode = true
claude = true
atuin = false
```

```toml
# Command history only, no chat sources
[plugins.mnemai]
opencode = false
claude = false
atuin = true
```

A disabled source is skipped in refresh and recall and reported as skipped
coverage; no stored data is deleted. Anything other than "all of them" is a
complete, supported configuration. Inspect the effective state at any time:

```sh
ichna plugin list
ichna plugin mnemai inspect atuin
```

Behavior and coverage: [source plugin selection](docs/usage.md#mnemai-source-plugins).
Manifest contract and adding a source: [docs/plugins.md](docs/plugins.md).

## Contract and layout

Ichna publishes two versioned JSON Schema contracts. The **read contract** is
what surfaces (CLI, editor skills, launchers) use to recall. The **plugin
contract** is what hosts use to load sources, sinks and policies. Both are
validated by the same dependency-free validator, and the plugin manifests are
shared with the Go/Wazero runner so a class can move between hosts without a
schema change.

Read contract:

- [`schema/recall-v3.schema.json`](schema/recall-v3.schema.json) — request and response definitions
- [`schema/profiles.json`](schema/profiles.json) — server-side capability profiles
- [`schema/fixtures/`](schema/fixtures/) — conformance messages
- [`schema/README.md`](schema/README.md) — negotiation, versioning and compatibility rules

Plugin contract, configuration and guides:

- [`schema/mnemai-plugin-v1.schema.json`](schema/mnemai-plugin-v1.schema.json), [`stele-plugin-v1.schema.json`](schema/stele-plugin-v1.schema.json), [`cull-plugin-v1.schema.json`](schema/cull-plugin-v1.schema.json) — plugin manifest contracts
- [`docs/plugins.md`](docs/plugins.md) — plugin API and authoring guide
- [`schema/ichna-config.schema.json`](schema/ichna-config.schema.json) — configuration contract
- [`ichna.example.toml`](ichna.example.toml) — commented configuration example
- [`docs/design.md`](docs/design.md) — plugin classes, modes and redaction profiles
- [`docs/usage.md`](docs/usage.md) — setup, search, sync and troubleshooting
- [`go/README.md`](go/README.md) — Go + Wazero plugin runner

The contract is append-only once a client ships and has no write operations.
Plugins are addressed through `ichna plugin mnemai`, `ichna stele` and
`ichna cull`:

```sh
ichna plugin list
ichna plugin mnemai inspect atuin
ichna stele export --output ~/.local/share/ichna/exports/review.jsonl
ichna cull plan --retention-days 180
```

Each source plugin declares the paths it may read and its redaction profile;
the host enforces both. Sinks write only under a declared home-relative root.
Cull policies see metadata only, and `ichna prune` still owns backup and
deletion. Deployment-specific values — archive path, peer roster, remote
runtime and inference chain — come from validated configuration.

## Troubleshooting

The [runtime guide](docs/usage.md#troubleshooting) has the command-level error
table. Contract-level symptoms:

| Symptom | Likely cause | Action |
| --- | --- | --- |
| A conformance fixture fails | Client pinned a different contract version or checksum | Re-vendor the exact schema and fixtures; the contract is append-only |
| `config_check.py` rejects a file | Bad value, unknown key or literal credential | Read the reported code and the schema rule; do not relax validation |
| `ichna` reports no matches | Sources were never refreshed or the archive is empty | Run `python3 query.py --refresh`, then `python3 query.py --stats` |
| Ranked search says `Local inference failed.` | Inference unconfigured, credentials missing or endpoint failed | Check `python3 config_check.py` and `[inference]`; use `--quick` for no-model search |
| Peer coverage is `unavailable` or `error` | SSH, host key, network or missing peer checkout | Check SSH and the peer's `remote.runtime`; partial coverage is not an empty result |
| Archive is unreadable or rejected | Wrong path, unsupported schema, permission or symlink problem | Stop writes, preserve the file and WAL/SHM sidecars, and restore from a verified backup |

## Security

Read [SECURITY.md](SECURITY.md) before relying on Ichna for private material.
The archive stores raw conversation text by design; redaction is best-effort.

## License

[MIT](LICENSE). You may use, modify and redistribute Ichna under the terms in
that file.

## Contributing

Issues and pull requests are welcome: contract contradictions, missing error
cases, adapter bugs and documentation gaps. Keep private archives, exports,
hostnames and credentials out of issues and fixtures. Run the offline suite
before sending a change:

```sh
python3 -B -m unittest discover -s tests -v
cd go && go test ./...
```

## AI assistance

I wrote part of the Python code and set the project direction. AI assisted in
turning that work into a complete system, including the plugin hosts, Go runner,
tests and documentation. I review and maintain the repository.
