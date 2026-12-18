#!/usr/bin/env python3
"""Mnemai source plugin: Atuin shell history (command, live).

Reads the local Atuin history database on demand, read-only, and returns bounded
raw candidates to the host. It does not redact: the host applies the
``shell`` profile to every command and the ``metadata`` profile to every cwd
before the record is merged, ranked, exported or sent to a peer.

Command history is optional. It is enabled by default when Atuin is present, and
can be disabled explicitly with ``[plugins.mnemai] atuin = false``.
"""
import atuin_read

DEFAULT = ".local/share/atuin/history.db"

MANIFEST = {
    "contract": "ichna.mnemai.plugin",
    "version": 1,
    "id": "atuin",
    "kind": "command",
    "mode": "live",
    "redaction_profile": "shell",
    "description": "Read redacted shell command history from the local Atuin database.",
    "capabilities": (
        {"kind": "sqlite.read", "path": "~/" + DEFAULT},
    ),
}


def source_path(home):
    from pathlib import Path
    return Path(home) / DEFAULT


def available(home):
    return source_path(home).is_file()


def search(text, queried_pc, **options):
    return atuin_read.search(text, queried_pc=queried_pc, **options)


def recent(queried_pc, **options):
    return atuin_read.recent(queried_pc=queried_pc, **options)
