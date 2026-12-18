# Changelog

## 0.1.0 — 2026-12-17

Initial release.

- Python 3 runtime for the private SQLite chat and command archive.
- Schema 2 recall CLI (`ichna`): quick local-only search, optional ranked
  inference and configured peer fan-out.
- Declarative configuration schema and read-only `config_check.py`.
- Mnemai source host with `opencode`, `claude` and live `atuin` plugins.
- Stele sink host with the bounded `jsonl` sink.
- Cull pruning-policy host with the `age` policy and core-owned backup/prune.
- Go/Wazero runner for the Cull policy contract.
- Schema 3 draft recall contract, capability profiles and conformance fixtures.
- Checkout installer (`install.sh`), MIT license, usage guide and
  troubleshooting documentation.
