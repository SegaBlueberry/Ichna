# Ichna usage

Ichna requires Python 3.11 or newer with SQLite FTS5. It uses only the standard
library. `zsh` is needed only for ranked recall, which runs through
`run-recall.zsh` to load the configured credential environment.

## Installation

Clone the repository to a directory you control and link the CLI:

```sh
git clone https://github.com/SegaBlueberry/Ichna.git ~/.local/share/ichna
cd ~/.local/share/ichna
./install.sh
mkdir -p ~/.config/ichna
cp ichna.example.toml ~/.config/ichna/ichna.toml
```

Using `~/.local/share/ichna` also matches the default peer `remote.runtime`
path. `install.sh` links `ichna` into `~/.local/bin` (override with
`ICHNA_BIN_DIR`). It refuses to overwrite a regular file. The CLI resolves its
runtime from the symlink target, so it works from any working directory; set
`ICHNA_HOME` only to point at a different checkout.

Private data is never committed. The archive defaults to
`~/.local/share/ichna/archive.sqlite3` (mode `0600`), exports go only to the
destination you name, and session handoffs go under
`~/.local/share/ichna/handoffs/`. The checkout ignores the archive, `exports/`
and `handoffs/` through `.gitignore`; never commit the archive, exports or
handoffs to Git.

## First run

Create the private archive from the local sources you have:

```sh
python3 query.py --refresh
python3 query.py --stats
```

`--refresh` reads OpenCode and Claude Code text through the Mnemai `ingest`
plugins and writes the private archive. It does not modify the original
application stores, fetch a peer or import a live session. It is safe to repeat:
stable identities deduplicate.

To import an older exported JSONL snapshot, run
`python3 query.py --import-jsonl FILE`. Imports merge additively and never delete
older records. `--rebuild` is disabled.

## Configuration

The configuration file is declarative and validated against
[`schema/ichna-config.schema.json`](../schema/ichna-config.schema.json). The
effective path is, highest precedence first:

1. `--path` on the checker,
2. `ICHNA_CONFIG`,
3. `$XDG_CONFIG_HOME/ichna/ichna.toml`,
4. `~/.config/ichna/ichna.toml`.

A missing file means built-in defaults: quick mode, no peers, every shipped
source plugin enabled and `provider = "none"`.

```toml
[archive]
path = "~/.local/share/ichna/archive.sqlite3"

[recall]
mode = "quick"

[plugins.mnemai]
opencode = true
claude = true
atuin = true

[plugins.stele]
jsonl = true

[plugins.cull]
policy = "age"
```

Validate the file without opening the archive or contacting a peer:

```sh
python3 config_check.py
python3 config_check.py --json
```

An unknown key, plugin id or unsupported value is rejected, never ignored.

## Mnemai source plugins

Inspect the installed source plugins and whether their local store is present:

```sh
ichna plugin list
ichna plugin mnemai inspect atuin
```

| Plugin | Mode | Record class | Reads |
| --- | --- | --- | --- |
| `opencode` | `ingest` | chat | OpenCode's local SQLite store |
| `claude` | `ingest` | chat | Claude Code JSONL transcripts |
| `atuin` | `live` | command | Atuin's local history database, on demand |

`ingest` plugins add records to the archive during refresh. The `live` plugin
answers recall directly and never copies command history into the archive. Each
plugin opens only the paths its manifest declares, through a host-managed
read-only snapshot; it cannot request a shell, network or write capability.

Atuin is enabled by default. Disable it explicitly:

```toml
[plugins.mnemai]
atuin = false
```

With that setting, command history is skipped in refresh and recall and reported
as skipped coverage. No stored data is deleted. Only redacted command text
crosses the recall boundary, and a command the structural redactor cannot parse
confidently becomes `[withheld]`.

## Stele sink plugins

Inspect the installed sink and its declared capability:

```sh
ichna stele list
ichna stele inspect jsonl
```

`jsonl` writes one complete, private JSONL snapshot of the newest bounded
selection. It replaces the destination rather than appending:

```sh
ichna stele export --output ~/.local/share/ichna/exports/review.jsonl \
  --days 30 --max-records 300 --max-bytes 1048576
```

The core selects, bounds and redacts the records before the sink sees them. The
sink may write only under its declared home-relative root; `/tmp`, a symlink or
an archive path is refused. Set `[plugins.stele] jsonl = false` to disable it.
Enabling the host never authorizes a destination by itself.

## Cull pruning policies

Inspect the policy host and preview what it would drop:

```sh
ichna cull list
ichna cull inspect age
ichna cull plan --retention-days 180
```

`age` drops records older than the window and keeps unknown or invalid
timestamps. A policy sees provenance and time only, never record text, and has
no host capability. A policy failure keeps everything.

The policy does not delete. The core's `prune` command re-evaluates it, takes a
consistent backup, then deletes the finalized set:

```sh
ichna prune --retention-days 180           # preview
ichna prune --retention-days 180 --confirm # back up, then delete
```

To keep the built-in age rule without loading a plugin:

```toml
[plugins.cull]
policy = "none"
```

## Search

The CLI entry point is `ichna`:

```sh
ichna "display profiles"
ichna --source chat "display profiles"
ichna --source command --quick "git"
ichna --quick --local-only "display profiles"
ichna --json "display profiles"
```

`--quick` returns bounded, redacted literal matches without a model or credential
loading. `--json` emits the validated report on stdout and status on stderr. The
archive and every source are read-only during search; no refresh, sync or
pruning happens automatically.

Quick search still contacts configured SSH peers unless `--local-only` is also
given. Plain `ichna` (without `--quick`) is the ranked path: it uses the
configured `[inference]` provider and requires `zsh` for `run-recall.zsh`. The
launcher loads credentials from the environment, or from an explicitly private
`0600` shell snippet: `ICHNA_ENV_FILE` if set, otherwise
`~/.config/ichna/env.zsh` if present, otherwise
`~/.config/litellm/env.zsh`. Only the named variable from
`inference.api_key_env` is used; its value is never printed.

Shell quotes group words into one argument; they do not request phrase matching.
Terms are matched literally and all terms must match. Use a few terms (at most
eight words and 200 characters), not a long question. Results are paginated with
`--page N` (32 results per page), and coverage reports skipped or unavailable
sources and peers. "No matches" is not proof that a discussion never happened.

`--head N` and `--tail N` request the oldest or newest N matching records
(1–10000, returned in pages of at most 128), selected before ranking and ordered
chronologically. `--from YYYY-MM-DD` and `--to YYYY-MM-DD` are inclusive local
calendar date bounds in the initiating host's timezone. Ordered and dated
searches exclude chat records without a valid UTC timestamp. Paging one of them
is an independent query, not a snapshot, and overlapping peer archives can
repeat records across pages. Each page of an ordered search is fetched before
model selection, so ask for a specific range or count rather than paging through
everything.

Exit status is `0` for a valid report (including partial coverage), `1` for a
failure and `130` for cancellation. Scripts that need certainty must inspect
`coverage` in the JSON report, not only the exit status.

Additional archive commands:

```sh
python3 query.py --search "topic"
python3 query.py --recent 10
python3 query.py --provenance RECORD_ID
python3 query.py --show RECORD_ID --show-max-chars 0
python3 query.py --session-from RECORD_ID
```

`--show` returns complete archived text by design and can reveal private
material.

## Redaction

Redaction is a core step applied before content reaches an export, model or
peer. It is best-effort: recognized credential shapes are masked and ambiguous
input is withheld, but it is not a secrecy guarantee.

Profiles:

- `prose` for chat and prose text,
- `shell` for a single command, with ambiguous syntax becoming `[withheld]`,
- `metadata` for `cwd` and `host` provenance.

The archive itself is not sanitized; it is the system of record and holds
conversation text largely as captured. Treat the archive, exports and displayed
results as private.

```sh
# Bounded, redacted export for private review before publishing.
python3 query.py --export-recent ~/ichna-review.jsonl
ichna stele export --output ~/.local/share/ichna/exports/review.jsonl
```

## Sync and handoff

Peer sync and session handoff are separate operator commands, never search
options:

```sh
ichna --sync [--peer DEST ...]
python3 sync.py --peer DEST
python3 handoff.py --fetch-record RECORD_ID
```

A peer is a machine you configured and authenticated; only the configured roster
is eligible. An unavailable or failed peer is incomplete coverage, not an empty
result. Do not delete an archive to fix a sync. Retry is safe when the exchange
is idempotent, though one side may already have merged.

## Troubleshooting

| Symptom | Likely cause | Action |
| --- | --- | --- |
| `command not found: ichna` | Checkout not linked into `PATH` | Run `./install.sh` and ensure `~/.local/bin` is on `PATH`, or call the checkout directly |
| No local matches | Sources were never refreshed or the archive is empty | Run `query.py --refresh`, then `query.py --stats` |
| A source is missing | Its local store is absent or the plugin is disabled | `ichna plugin mnemai inspect ID`; check `[plugins.mnemai]` |
| Command history is absent | Atuin is not installed or `atuin = false` | Install Atuin or enable the plugin |
| A plugin command fails | Unknown host or plugin id, or a broken checkout | Use `ichna plugin list` and `ichna plugin mnemai inspect ID` |
| A sink refuses the destination | Path is outside the declared root or points at the archive | Export under `~/` and never into the archive |
| Config is rejected | Unknown key, plugin id or unsupported value | Fix the reported path; do not relax the schema; run `config_check.py` |
| Ranked search says `Local inference failed.` or `Recall gateway environment unavailable.` | Inference disabled, credentials missing or endpoint/model failed | Check `config_check.py`, `[inference]` and the credential variable; use `--quick` for no-model search |
| Peer search is partial | Peer offline, unauthenticated or no checkout at `remote.runtime` | Check SSH, both checkouts and reported coverage; retry |
| Sync is incomplete | SSH, host key, peer checkout or merge failed; one side may have merged | Check the reported peer status and retry; do not delete the archive |
| Archive rejected or unreadable | Wrong path, symlink, unsupported schema or permission problem | Stop writes, preserve the archive and WAL/SHM sidecars, and restore from a verified backup. Never rebuild from a bounded JSONL export |
| `prune --confirm` or `--backup` refuses | Destination exists or collides with an input or archive path | Choose a new private backup filename outside the repository |
| Handoff import refused | File is not private, is a symlink, is outside the handoff directory or was already attempted | Use a freshly fetched private handoff under `~/.local/share/ichna/handoffs/` and verify the session ID |
