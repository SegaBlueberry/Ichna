#!/usr/bin/env python3
"""Stele sink plugin: a complete JSONL export.

Writes the whole selection to one file atomically with mode 0600. Re-running
replaces the file rather than appending. The core has already bounded and
redacted the records; this plugin only serializes them.
"""
import json

MANIFEST = {
    "contract": "ichna.stele.plugin",
    "version": 1,
    "id": "jsonl",
    "kind": "sink",
    "mode": "export",
    "redaction_profile": "prose",
    "description": "Write a bounded, redacted selection as one private JSONL file.",
    "capabilities": (
        {"kind": "fs.write_jsonl", "path": "~/"},
    ),
}


def export(ctx, records, destination):
    target = ctx.guard_write(destination)
    lines = [json.dumps(record, ensure_ascii=False, sort_keys=True,
                        separators=(",", ":")) + "\n" for record in records]
    return ctx.write_lines(target, lines)
