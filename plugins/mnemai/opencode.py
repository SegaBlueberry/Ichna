#!/usr/bin/env python3
"""Mnemai source plugin: OpenCode session messages (chat, ingest).

Reads the local OpenCode SQLite store through a read-only snapshot and emits
canonical Ichna records. Only explicit user/assistant text is imported; tool
output, reasoning and other parts are never archived. The host redacts the
records with the ``prose`` profile before export or disclosure.
"""
import json
from pathlib import Path

DEFAULT = ".local/share/opencode/opencode.db"

MANIFEST = {
    "contract": "ichna.mnemai.plugin",
    "version": 1,
    "id": "opencode",
    "kind": "chat",
    "mode": "ingest",
    "redaction_profile": "prose",
    "client": "opencode",
    "description": "Ingest explicit OpenCode user and assistant text.",
    "capabilities": (
        {"kind": "sqlite.read", "path": "~/" + DEFAULT},
    ),
}


def source_path(home):
    return Path(home) / DEFAULT


def available(home):
    return source_path(home).is_file()


def ingest(ctx, home, path=None):
    target = Path(path) if path is not None else source_path(home)
    if not target.exists():
        return 0
    changed = 0
    origin = ctx.origin(target)
    with ctx.read_sqlite(target) as src:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "session_message" in tables:
            sessions = {}
            if "session_v2" in tables:
                sessions = {r["id"]: dict(r) for r in src.execute("SELECT * FROM session_v2")}
            columns = {r[1] for r in src.execute("PRAGMA table_info(session_message)")}
            native = {"type", "data"} <= columns
            if not native and not {"role", "content"} <= columns:
                raise ctx.IchnaError("Unsupported OpenCode message columns; refresh rolled back")
            role_column = "type" if native else "role"
            order = "session_id,seq,id" if "seq" in columns else "session_id,id"
            for row in src.execute(
                    f"SELECT * FROM session_message WHERE {role_column} IN ('user','assistant') ORDER BY {order}"):
                role = row[role_column]
                if native:
                    data = json.loads(row["data"])
                    text = data.get("text", "") if role == "user" else ctx.text_content(data.get("content"))
                else:
                    data = {}
                    content = row["content"]
                    if isinstance(content, str) and content.lstrip().startswith(("[", "{")):
                        try:
                            content = json.loads(content)
                        except ValueError:
                            pass
                    text = ctx.text_content(content)
                if not isinstance(text, str) or not text.strip():
                    continue
                s = sessions.get(row["session_id"], {})
                t = data.get("time") or {}
                changed += ctx.emit({
                    "source": "opencode", "source_id": f"{row['session_id']}:{row['id']}",
                    "kind": role, "text": text, "time": ctx.timestamp(t.get("created", row["time_created"])),
                    "session_id": row["session_id"], "seq": row["seq"] if "seq" in columns else None,
                    "session_title": s.get("title", ""), "directory": s.get("directory", ""),
                    "project": s.get("project_id", ""), "host": ctx.host, "origin": origin,
                    "metadata": {"message_id": row["id"], "schema": "session_message"}})
        elif {"message", "part"} <= tables:
            # Older local SQLite schema. Still explicit text parts only.
            sessions = {r["id"]: dict(r) for r in src.execute('SELECT * FROM "session"')} if "session" in tables else {}
            for row in src.execute("SELECT * FROM message ORDER BY id"):
                data = json.loads(row["data"])
                role = data.get("role")
                if role not in ("user", "assistant"):
                    continue
                parts = []
                for p in src.execute("SELECT data FROM part WHERE message_id=? ORDER BY id", (row["id"],)):
                    part = json.loads(p["data"])
                    if part.get("type") == "text" and not part.get("synthetic") and not part.get("ignored"):
                        parts.append(part)
                text = ctx.text_content(parts)
                if not text.strip():
                    continue
                sid = row["session_id"]
                s = sessions.get(sid, {})
                changed += ctx.emit({
                    "source": "opencode", "source_id": f"{sid}:{row['id']}",
                    "kind": role, "text": text, "session_id": sid,
                    "time": ctx.timestamp((data.get("time") or {}).get("created", row["time_created"])),
                    "session_title": s.get("title", ""), "directory": s.get("directory", ""),
                    "host": ctx.host, "origin": origin,
                    "metadata": {"message_id": row["id"], "schema": "message/part"}})
        else:
            raise ctx.IchnaError(f"Unsupported OpenCode source schema: {target}; nothing pruned")
    return changed
