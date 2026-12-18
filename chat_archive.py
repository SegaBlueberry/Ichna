#!/usr/bin/env python3
"""Read-only access to the local Ichna chat archive.

This internal reader emits no wire envelope. Callers use the schema-2 helpers
(`run-recall.zsh` / `ichna`). It has no refresh, sync, prune, export, import,
session resume or network access.

The CLI reads the archive path from Ichna configuration, including previously
synced records. Python callers may pass db_path for isolated tests.

Redaction is best-effort, not a secrecy guarantee. Do not log or publish results.
WAL-mode archives are refused because SQLite read-only access can create WAL/SHM
sidecars; the canonical query.py archive uses rollback-journal mode."""
from contextlib import contextmanager
from pathlib import Path
import re
import sqlite3
import sys

# Importing the shared helpers must not create a bytecode cache either.
sys.dont_write_bytecode = True
import ichna_config
import query as q


MAX_SEARCH_CHARS = 200
MAX_RESULTS = 32  # Per-page ceiling shared with the schema-2 read envelope.
MAX_OFFSET = q.MAX_SEARCH_OFFSET
MAX_SNIPPET_CHARS = 600
ID = re.compile(r"[0-9a-fA-F]{64}")
PROVENANCE_LIMITS = {
    "id": 64, "host": 128, "source": 64, "kind": 32,
    "session_id": 200, "session_title": 240, "time": 64,
}


class ArchiveError(Exception):
    """A fixed, non-sensitive error; never include user input or SQLite details."""


def validate_search(text):
    if (not isinstance(text, str) or not text.strip() or
            len(text) > MAX_SEARCH_CHARS or not re.search(r"\w", text)):
        raise ArchiveError("Search requires 1-200 characters containing a word.")
    return text


def validate_id(identifier):
    if not isinstance(identifier, str) or ID.fullmatch(identifier) is None:
        raise ArchiveError("Record ID must be exactly 64 hexadecimal characters.")
    return identifier.lower()


@contextmanager
def open_archive(db_path=None):
    """Open an existing archive with mode=ro; never use q.connect_db (it writes)."""
    conn = None
    try:
        path = Path(ichna_config.archive_path() if db_path is None
                    else db_path).expanduser()
        if path.is_symlink() or not path.is_file():
            raise ArchiveError("Ichna archive unavailable; no search performed.")
        # Check before SQLite can create shared-memory sidecars. Do not use
        # immutable=1: it can silently ignore committed WAL records on a live DB.
        with path.open("rb") as stream:
            header = stream.read(20)
        if (header[:16] != b"SQLite format 3\x00" or
                header[18:20] != b"\x01\x01"):
            raise ArchiveError("Unsupported Ichna archive; no search performed.")
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA trusted_schema=OFF")
        app = conn.execute("PRAGMA application_id").fetchone()[0]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {row[0]: row[1] for row in conn.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='table'")}
        columns = {row[1] for row in conn.execute("PRAGMA table_info(records)")}
        fts_columns = {row[1] for row in conn.execute("PRAGMA table_info(records_fts)")}
        if (app != q.APPLICATION_ID or version != q.SCHEMA_VERSION or
                not set(q.COLUMNS + ("ingested_at", "updated_at")) <= columns or
                "records" not in tables or "text" not in fts_columns or
                not re.search(r"\bUSING\s+fts5\s*\(", tables.get("records_fts") or "", re.I)):
            raise ArchiveError("Unsupported Ichna archive; no search performed.")
        yield conn
    except (OSError, sqlite3.Error, ValueError, TypeError):
        # SQLite errors and paths can contain private content; never relay them.
        raise ArchiveError("Ichna operation failed; no results returned.") from None
    finally:
        if conn is not None:
            conn.close()


def safe_string(value, limit):
    # Redact BEFORE truncation, so cutting a token cannot defeat the redactor.
    return q.sanitized(str(value or ""))[:limit]


def provenance(row):
    validate_id(row["id"])
    # Exclude origin, directory, source_id, raw metadata and full text.
    return {key: safe_string(row[key], limit)
            for key, limit in PROVENANCE_LIMITS.items()}


def search(text, db_path=None, *, limit=MAX_RESULTS, offset=0,
           since=None, until=None, order="relevance"):
    """Return one FTS page as bounded, redacted row dicts.

    Each row carries provenance plus a snippet.
    Each call opens a fresh archive view; concurrent changes can shift pages.
    """
    text = validate_search(text)
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise ArchiveError("Invalid search limit.")
    if type(offset) is not int or not 0 <= offset <= MAX_OFFSET:
        raise ArchiveError("Invalid search offset.")
    try:
        q.validate_search_window(since, until, order)
    except ValueError:
        raise ArchiveError("Invalid search date range or order.") from None
    options = {}
    if since is not None:
        options["since"] = since
    if until is not None:
        options["until"] = until
    if order != "relevance":
        options["order"] = order
    results = []
    with open_archive(db_path) as conn:
        rows = q.search(conn, text, limit=limit, snippet=MAX_SNIPPET_CHARS,
                        offset=offset, **options)
        for row in rows[:limit]:
            item = provenance(row)
            # q.search's highlights/truncation can split credentials. Instead,
            # redact complete text, then excerpt near the first literal term.
            safe = q.sanitized(row["text"])
            term = re.findall(r"\w+", text)[0]
            match = re.search(re.escape(term), safe, re.I)
            start = max(0, match.start() - 100) if match else 0
            item["snippet"] = safe[start:start + MAX_SNIPPET_CHARS]
            item["truncated"] = start > 0 or len(safe) > start + MAX_SNIPPET_CHARS
            results.append(item)
    return results
