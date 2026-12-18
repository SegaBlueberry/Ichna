#!/usr/bin/env python3
"""Mnemai source plugin: Claude Code transcripts (chat, ingest).

Reads the local Claude Code JSONL transcripts (falling back to the flat
``history.jsonl``) and emits canonical Ichna records. Only explicit user and
assistant text is imported. The host redacts the records with the ``prose``
profile before export or disclosure.
"""
import json
from pathlib import Path

DEFAULT = ".claude"

MANIFEST = {
    "contract": "ichna.mnemai.plugin",
    "version": 1,
    "id": "claude",
    "kind": "chat",
    "mode": "ingest",
    "redaction_profile": "prose",
    "client": "claude",
    "client_aliases": ("claude_code",),
    "description": "Ingest explicit Claude Code user and assistant text.",
    "capabilities": (
        {"kind": "fs.read_jsonl", "path": "~/" + DEFAULT},
    ),
}


def source_root(home):
    return Path(home) / DEFAULT


def available(home):
    root = source_root(home)
    return (root / "projects").is_dir() or (root / "history.jsonl").is_file()


def ingest(ctx, home, path=None):
    root = source_root(home)
    transcripts = sorted((root / "projects").glob("**/*.jsonl"))
    paths = transcripts if transcripts else ([root / "history.jsonl"] if (root / "history.jsonl").exists() else [])
    changed = 0
    for item_path in paths:
        item_path = ctx.guard("fs.read_jsonl", item_path)
        with item_path.open(encoding="utf-8") as stream:
            for lineno, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                    if not isinstance(item, dict):
                        raise ValueError("expected object")
                except ValueError as exc:
                    raise ctx.IchnaError(f"Invalid Claude JSONL at {item_path}:{lineno}; refresh rolled back") from exc
                if item.get("isMeta") or item.get("type") == "api-request-blob":
                    continue
                message = item.get("message") or {}
                if not isinstance(message, dict):
                    continue
                if transcripts:
                    role = message.get("role", item.get("type"))
                    if item.get("type") not in ("user", "assistant") or role not in ("user", "assistant"):
                        continue
                    text = ctx.text_content(message.get("content"))
                else:
                    role, text = "user", item.get("display", "")
                if not isinstance(text, str) or not text.strip():
                    continue
                sid = str(item.get("sessionId") or item.get("session_id") or item_path.stem)
                mid = item.get("uuid")
                if not mid and message.get("id"):
                    # Claude can emit multiple blocks with one API message ID.
                    block = item.get("apiBlockIndex", ctx.stable_id(text))
                    mid = f"{message['id']}:{block}"
                if not mid:
                    mid = "fallback:" + ctx.stable_id(role, item.get("timestamp"), text)
                changed += ctx.emit({
                    "source": "claude", "source_id": f"{sid}:{mid}",
                    "kind": role, "text": text, "time": ctx.timestamp(item.get("timestamp")),
                    "session_id": sid, "directory": item.get("cwd", ""),
                    "project_path": item.get("project", ""), "host": ctx.host,
                    "origin": ctx.origin(item_path), "metadata": {"message_id": str(mid),
                    "history_fallback": not bool(transcripts)}})
    return changed
