# Ichna plugin API

Ichna extends through plugins, not per-tool branches. A **plugin class** is an
extension point owned by the core; a **plugin** is one implementation of that
class, described by a versioned JSON manifest and a small module. The host
validates the manifest, enforces the capabilities it declares, applies the
declared redaction profile, and keeps every security-sensitive step — paths,
archive writes, backup and deletion — in the core.

This page is the contract and authoring guide. Behavior, configuration and
troubleshooting for the shipped plugins are in
[usage](usage.md); the class model and privacy boundaries are in
[design](design.md).

## Contracts

| Class | Host | Manifest schema | Contract string | Shipped plugins |
| --- | --- | --- | --- | --- |
| Mnemai | `mnemai.py` (Python) | [`schema/mnemai-plugin-v1.schema.json`](../schema/mnemai-plugin-v1.schema.json) | `ichna.mnemai.plugin` | `opencode`, `claude`, `atuin` |
| Stele | `stele.py` (Python) | [`schema/stele-plugin-v1.schema.json`](../schema/stele-plugin-v1.schema.json) | `ichna.stele.plugin` | `jsonl` |
| Cull | `cull.py` (Python) or `go/` (Wazero) | [`schema/cull-plugin-v1.schema.json`](../schema/cull-plugin-v1.schema.json) | `ichna.cull.plugin` | `age` |

All three manifests are JSON Schema 2020-12 and are validated by the same
dependency-free validator as the read contract (`schema_validate.py`). The Go
runner embeds a copy of the schemas under `go/host/schemas/` and a test fails if
they drift from `schema/`. Version 1 is the current manifest version; an
unsupported contract, version, kind, mode, profile or capability fails closed.

## What the host owns

| The host owns | The plugin supplies |
| --- | --- |
| Opening and bounding every path | A manifest that declares the paths it needs |
| Applying the redaction profile | The profile its records require |
| Schema validation and discovery | A fixed interface implementation |
| Archive writes, backups and deletion | Records, decisions or an export call |
| Coverage and provenance reporting | Source-specific parsing |

There is no generic shell, network, append or delete capability in version 1.
A plugin cannot widen its own reach at runtime: the host resolves every path
against the declared capability root and refuses anything outside it.

## Mnemai: source plugins

A source plugin has one `MANIFEST` and implements one of two modes. Both return
the same canonical record shape, so recall, ranking, provenance and pagination
do not depend on which tool produced a candidate.

Manifest fields:

| Field | Values |
| --- | --- |
| `contract` | `ichna.mnemai.plugin` |
| `version` | `1` |
| `id` | Stable `[a-z][a-z0-9_-]*`, up to 32 characters |
| `kind` | `chat` or `command` |
| `mode` | `ingest` or `live` |
| `redaction_profile` | `prose` (chat) or `shell` (command) |
| `description` | One non-sensitive sentence |
| `client` | Optional, `chat` only; the wire client name it contributes |
| `client_aliases` | Optional historical wire values, `chat` only |
| `capabilities` | 1–8 `sqlite.read` / `fs.read_jsonl` entries with `~/...` paths |

### Mode: `ingest`

An ingest plugin reads a local client store during an explicit refresh and emits
records into the archive. It implements:

```python
MANIFEST = { ... }
def available(home): ...                 # is the local store present?
def ingest(ctx, home, path=None): ...    # emit records; return changed count
```

Use `ctx.read_sqlite(target)` for a host-managed read-only SQLite snapshot, or
`ctx.guard("fs.read_jsonl", path)` before opening a declared JSONL path. Emit
with `ctx.emit(record)`; the host assigns identity, validates and redacts.
Return the number of changed rows.

### Mode: `live`

A live plugin answers bounded reads during recall and never copies its store.
It implements:

```python
MANIFEST = { ... }
def available(home): ...
def search(text, queried_pc, **options): ...
def recent(queried_pc, **options): ...
```

`atuin` is the shipped live plugin. Command text stays in Atuin's database and
is read read-only at query time, then redacted with the `shell` profile before
it is merged, ranked or disclosed.

### The host context

The `ctx` passed to a plugin is the only way it touches I/O. It exposes
`read_sqlite`, `guard`, `emit`, `text_content`, `timestamp`, `stable_id`,
`origin`, `host` and the fixed `IchnaError`. The host, not the plugin, applies
redaction; a plugin must not redact, choose a weaker profile, or write the
archive directly.

### Adding a source plugin

1. Add `plugins/mnemai/<id>.py` with a validated `MANIFEST` and the functions
   for its mode.
2. Register the module in `PLUGIN_MODULES` in `mnemai.py`. Discovery is an
   explicit shipped allowlist, never a scan of a writable directory.
3. Keep all reads behind `ctx.read_sqlite` or `ctx.guard`; never open a path the
   manifest did not declare.
4. Let the host redact records. Do not call `redact` yourself.
5. Add tests under `tests/` for the manifest, the parsing and the disabled path.
6. Run `python3 -B -m unittest discover -s tests -v`.

Worked skeleton for a JSONL chat source:

```python
# plugins/mnemai/example.py
import json
from pathlib import Path

STORE = ".example/chat.jsonl"

MANIFEST = {
    "contract": "ichna.mnemai.plugin",
    "version": 1,
    "id": "example",
    "kind": "chat",
    "mode": "ingest",
    "redaction_profile": "prose",
    "client": "example",
    "description": "Ingest explicit example chat text from a local JSONL file.",
    "capabilities": ({"kind": "fs.read_jsonl", "path": "~/" + STORE},),
}


def source_path(home):
    return Path(home) / STORE


def available(home):
    return source_path(home).is_file()


def ingest(ctx, home, path=None):
    target = ctx.guard("fs.read_jsonl", Path(path) if path else source_path(home))
    changed = 0
    with target.open(encoding="utf-8") as stream:
        for line in stream:
            item = json.loads(line)
            if item.get("role") not in ("user", "assistant") or not item.get("text"):
                continue
            changed += ctx.emit({
                "source": "example",
                "source_id": item["id"],
                "kind": item["role"],
                "text": item["text"],
                "time": item.get("time"),
                "session_id": item.get("session", ""),
                "host": ctx.host,
                "origin": ctx.origin(target),
                "metadata": {},
            })
    return changed
```

Then add `"plugins.mnemai.example"` to `PLUGIN_MODULES` and a test. A user can
disable it with `[plugins.mnemai] example = false`.

### Capabilities

| Capability | Meaning | Given to |
| --- | --- | --- |
| `sqlite.read` | Host opens a read-only SQLite snapshot of the declared path | Mnemai |
| `fs.read_jsonl` | Host reads JSONL under the declared path | Mnemai |
| `fs.write_jsonl` | Host writes one complete JSONL file atomically under the declared root | Stele |

Paths must be home-relative (`~/...`). Absolute paths, `..` traversal and
shell-bearing strings are rejected before the plugin runs.

## Stele: sink plugins

A sink receives an already-bounded, already-redacted selection from the core and
writes it to an operator-named destination. The shipped `jsonl` sink implements:

```python
def export(ctx, records, destination): ...
```

`ctx.guard_write(destination)` enforces the declared `fs.write_jsonl` root, and
`ctx.write_lines` replaces one file atomically. A sink never opens the archive,
deletes a record or chooses a weaker profile. `[plugins.stele] jsonl = false`
disables it.

## Cull: pruning policies

A policy receives metadata-only records and returns one decision per record:

```python
def evaluate(records, retention_days=180, now=None):
    return [{"id": ..., "decision": "keep" | "drop",
             "reason": ..., "expires_at": None}]
```

Policies declare no capabilities and never see record text. The core validates
every decision, keeps anything missing or malformed, takes a consistent backup
and deletes only the finalized drop set. `[plugins.cull] policy = "age"` selects
the shipped policy; `"none"` uses the built-in age rule and loads no plugin.

## The Go/Wazero runner

`go/` implements the Cull class end to end: it validates the manifest, runs the
embedded WASI guest over metadata, and revalidates every decision. Mnemai and
Stele currently use the Python hosts; all three share the same manifest schemas
and capability ABI, so a class can gain a second host without a contract change.
See [`go/README.md`](../go/README.md).

## Versioning

The plugin contract follows the same append-only rule as the read contract:
adding a plugin, host or optional manifest field is compatible; renaming or
removing a field, contract string or enum value requires a new manifest version.
Removing a plugin from the shipped allowlist is a release-note change, not a
silent one. Unknown ids, modes or capabilities are rejected, never ignored.

## Planned adapters

The allowlist above is the current set. The contract is designed so a new tool
is one manifest and one module: planned first-party work includes a Hermes
source and, later, a self-hosted LibreChat instance on the LAN. Nothing below is
implemented yet, and no unshipped adapter is loaded at runtime.
