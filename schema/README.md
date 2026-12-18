# Recall contract, version 3

Draft contract for Ichna's read interface. The Python runtime currently emits
schema 2, which remains the compatibility floor. Schema 3 has no encoder,
decoder or negotiation implementation yet; this directory defines the target
contract, profiles and fixtures.

| File | Purpose |
| --- | --- |
| `recall-v3.schema.json` | Request and response wire format |
| `profiles.json` | Server-side capability profiles |
| `ichna-config.schema.json` | Configuration contract |
| `mnemai-plugin-v1.schema.json` | Source plugin manifest contract |
| `stele-plugin-v1.schema.json` | Sink plugin manifest contract |
| `cull-plugin-v1.schema.json` | Pruning-policy manifest contract |
| `fixtures/` | Conformance messages every client validates before shipping |
| `fixtures/config/` | Valid and invalid configuration examples |

## Entry points

Validate against a definition, not the document root:

- request: `#/$defs/request`
- response: `#/$defs/response`

`#/$defs/response` is `oneOf` the `describe` response and the result-bearing
response, so a surface can distinguish a handshake from a search.

Every message carries `contract: "ichna.recall"`, `version: 3` and the
`request_id` echoed from the request. A client that cannot parse the answer must
fail closed; it must not retry with a narrower request and present the result as
complete.

## Negotiation

A surface starts with `describe`, which takes no arguments and is granted to
every profile. The response lists supported `versions`, the operations the
profile may call, available modes and sources, known profile ids and enforced
limits.

- An unknown capability is rejected, never ignored.
- A surface that cannot parse `describe` must not send `search`.
- `describe` is the only operation guaranteed to every profile. Naming a
  different `profile` in a later request cannot widen a client's powers: the
  server looks up the id in `profiles.json` and rejects anything not granted.

## Profiles

A surface names a profile id; the helper looks it up and grants exactly that
set of operations, modes, sources and limits. An undeclared id, or an operation
outside the profile, returns `policy_denied`.

`describe`, `search`, `provenance`, `record` and `session` are the only
operations. `refresh`, `sync`, `handoff`, `prune`, `export` and `import` are not
part of this contract; they remain separate operator commands.

## Configuration

`ichna-config.schema.json` defines the declarative configuration file. It uses
the same dependency-free subset validator as the wire contract.

Defaults for absent keys:

| Key | Default |
| --- | --- |
| `archive.path` | `~/.local/share/ichna/archive.sqlite3` |
| `archive.mode` | `0600` (the only permitted value) |
| `recall.mode` | `quick` |
| `recall.max_results` | `32` |
| `recall.deadline_seconds` | `45` (one budget for all peers) |
| `recall.local_only` | `false` |
| `peers` | none |
| `plugins.mnemai.opencode` | `true` (availability reported separately) |
| `plugins.mnemai.claude` | `true` (availability reported separately) |
| `plugins.mnemai.atuin` | `true` (availability reported separately) |
| `remote.runtime` | `~/.local/share/ichna` (peer-side script directory) |
| `inference.provider` | `none` |
| `inference.model` | none; one name or ordered fallback chain (up to 8) |
| `inference.thinking_models` | `[]` (aliases that need `think:false`) |
| `inference.allow_remote` | `false` |
| `inference.timeout_seconds` | `120` |

Configuration path, highest precedence first: `--path`, `ICHNA_CONFIG`,
`$XDG_CONFIG_HOME/ichna/ichna.toml`, `~/.config/ichna/ichna.toml`.
Command-line and environment overrides for individual settings are not part of
this contract.

Rules enforced by `config_check.py` in addition to the schema:

- **Peer identities are unique.** Peer names and lowercase-compared peer routes
  must not repeat.
- **Remote endpoints need explicit consent.** An endpoint is local only when its
  host is a loopback, private or link-local literal. Every hostname except
  `localhost` requires `allow_remote = true`, because the check never resolves
  names.

Additional checks:

- `recall.mode = "ranked"` with `inference.provider = "none"` is invalid, never a
  silent downgrade to unranked search.
- `recall.local_only = true` with configured peers warns that peers are never
  searched.
- A plain-`http` non-loopback endpoint warns that traffic is visible to other
  observers.
- A missing credential variable warns. Only its presence is reported; the value
  is never read, printed or stored.
- A missing archive warns. The checker never creates, opens or repairs it.

`config_check.py` exits 0 for a valid configuration (warnings allowed) and 2
for an invalid one. It never opens the archive, contacts a peer, starts a
process or writes a file.

## Mnemai plugin manifest

`mnemai-plugin-v1.schema.json` defines the source-plugin manifest. A manifest
names its stable `id`, `kind` (`chat` or `command`), `mode` (`ingest`
or `live`), the core `redaction_profile` for its records and every host
capability it may use.

`ingest` plugins read a local store during refresh and emit canonical records
into the archive. `live` plugins answer bounded on-demand reads during recall
and never copy their store. A manifest can request only `sqlite.read` or
`fs.read_jsonl`, always under a home-relative path; there is no generic shell,
network or write capability in v1.

The host enforces:

- discovery is an explicit allowlist, not a scan of a writable directory;
- every manifest is validated against the published schema before it runs;
- a plugin can open only a path its manifest declared; traversal and absolute
  paths are refused;
- the core applies the declared redaction profile before content reaches an
  export, peer or model; a plugin cannot select a weaker profile or skip it;
- unknown plugin ids, modes, kinds, profiles or capabilities fail closed.

`[plugins.mnemai]` sets one boolean per plugin id. A missing key defaults to
`true`; `atuin = false` excludes command history from refresh and recall.
Unknown ids are a schema error.

## Stele plugin manifest

`stele-plugin-v1.schema.json` defines the sink manifest. A sink declares
`kind: "sink"`, `mode: "export"`, the `prose` profile it expects and a
`fs.write_jsonl` capability under a home-relative path. There is no append,
delete, rename, network or generic file capability in v1.

The core selects and redacts bounded records before the sink runs. The sink
writes one complete file atomically with mode `0600`; re-running replaces the
snapshot. A destination outside the declared root, or one that collides with the
archive, is refused. `[plugins.stele] jsonl = false` disables the sink.

## Cull plugin manifest

`cull-plugin-v1.schema.json` defines the pruning-policy manifest. A policy
declares `kind: "policy"`, `mode: "evaluate"`, the `metadata` profile and
an empty capability list. It receives ids, timestamps and provenance, never
record text, and returns one keep/drop decision per record.

The core owns deletion. It validates every decision, keeps anything missing or
malformed, takes a backup and deletes only the finalized drop set. A policy error
keeps every record. `[plugins.cull] policy = "age"` selects the shipped policy;
`"none"` uses the core's built-in age rule and loads no plugin.

The Go/Wazero runner in [`go/`](../go/README.md) serves this contract for the
policy class. Its embedded schema copy is checked against this directory.

## Schema 3 changes from schema 2

- **Cursors instead of page numbers.** A page is no longer an independent search
  that may repeat or skip records. `page.snapshot` names the archive watermark;
  a cursor presented after it moves fails with `cursor_expired`.
- **Fixed error codes.** No free-form message field, so a failure cannot echo
  private input or upstream text.
- **Outcome separated from truncation.** `outcome` is `ok | partial | failed |
  cancelled`; per-host, per-source `coverage` is mandatory; `page.complete` only
  means the result set is exhausted. Output truncation is an `output_limit` error
  or an `output_truncated` notice.
- **Declared redaction.** `redaction.version` names the rule set that produced
  the payload; `guarantee` is `best-effort`.
- **Explicit selection.** `selection.mode` says whether a model ranked the
  results. There is no automatic promotion from `quick` to `ranked`.
- **Source vocabulary.** v3 uses `chat` and `command`. Schema-2 peers spell the
  command source `atuin`; a v3 implementation translates at its version boundary.

## Versioning and compatibility

`version` is a single integer. Negotiation picks the highest version both sides
support.

Schema 3 becomes append-only once a client ships against it. Allowed without a
version bump:

- a new optional field on a request or response;
- a new `error.code`, `notice.code`, operation or profile id;
- a new optional argument;
- relaxing a limit that proved too tight.

Requires schema 4:

- renaming or removing a field, operation or enum value;
- changing a `const`, a `required` list or the meaning of an existing field;
- tightening a constraint so a previously valid message becomes invalid;
- changing how `page.cursor`, `page.snapshot` or `outcome` is interpreted.

Clients must tolerate values they do not recognize: an unknown `error.code` is
treated as a non-retryable failure, an unknown `notice.code` is ignored, and an
unknown operation in `describe` is never called. An unknown code is never
assumed to mean success.

Removing support for a published version is breaking. Drop it from
`capabilities.versions` only after every profile in `profiles.json` has a client
that negotiates a newer version, and record the removal in the changelog. Every
additive change ships with at least one fixture.

## Fixtures

Each file is one complete message. `tests/test_recall_schema.py` validates every
fixture against the contract, checks that each `$ref` resolves, and fails if the
schema uses a JSON Schema keyword the dependency-free validator does not
implement.

Add a fixture for every new operation, outcome, error code and per-surface
restriction before implementing it. A client is conformant when it accepts every
valid fixture and rejects the negative cases.

## Implementation

The Python runtime emits schema 2; schema 3 is a draft contract with no encoder,
decoder or negotiation implementation yet. Mnemai, Stele and Cull run on the
Python host, and the Go/Wazero runner implements Cull against the same manifest
contract.

See [`docs/design.md`](../docs/design.md) for the architecture and
[`docs/usage.md`](../docs/usage.md) for setup and troubleshooting.
