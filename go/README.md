# Ichna Go plugin runner

Go + [Wazero](https://wazero.io/) runner for the Ichna plugin manifest contract.
It validates manifests, runs a WASM guest and returns decisions. It does not
open the archive, write records or delete records.

## Scope

This runner implements the Cull policy class end to end. A policy is pure logic
over metadata, so it needs no host capability, archive access or redaction.
Mnemai and Stele use the Python hosts; their manifest schemas are shared with
this runner.

## Build and test

```sh
cd go
make guest   # build guests/cull-age -> host/plugins/cull/age.wasm.gz
make host    # build bin/ichna-host
make test
```

Only the gzipped guest is committed. The raw `.wasm` is a build artifact; the
host decompresses it at load.

## Use

```sh
./bin/ichna-host list
./bin/ichna-host inspect age
./bin/ichna-host validate
./bin/ichna-host plan --input records.json --retention-days 180 --decisions
```

`plan` reads a JSON array of metadata records (`id`, `time`, `source`, `kind`,
`host`, `session_id`), runs the checked-in age policy and prints a bounded
summary. It is a preview; `ichna prune --confirm` performs backup and deletion.

## ABI

A guest is a WASI reactor exporting:

```text
alloc(size) -> pointer
dealloc(pointer, size)
run(pointer, length) -> (pointer << 32) | length
```

The host writes `{"records": [...], "options": {...}}` into guest memory and
reads `{"decisions": [...]}` back. Every decision is revalidated: an unknown id,
unknown outcome, empty or oversized reason, or missing decision keeps the record.
A guest failure keeps every record with `policy-error`.

Discovery is the explicit `shipped` allowlist in `host/manifest.go`, not a scan
of a writable directory. The manifest schemas under `host/schemas/` are copies
of `schema/*.json`; a Go test fails if they drift.
