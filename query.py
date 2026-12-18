#!/usr/bin/env python3
"""Private, append-preserving Ichna archive and bounded JSONL exports.

Standard library only. The archive is the system of record and is not sanitized.
Export redaction is best-effort. Refresh never deletes records; pruning is
explicit, preview-first and backed up. SSH record exchange and session handoff
are separate helpers. Search never imports an application session."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
import tempfile
import uuid

sys.dont_write_bytecode = True
import ichna_config
import redact

BASE = Path(__file__).resolve().parent
JSONL = BASE / "ichna.jsonl"
SCHEMA_VERSION = 1
APPLICATION_ID = 0x43484D45
HOST = socket.gethostname()
COLUMNS = ("id", "source", "source_id", "kind", "time", "session_id",
           "session_title", "directory", "project", "project_path", "seq",
           "text", "host", "origin", "metadata")
SCHEMA = """
CREATE TABLE records (
 id TEXT PRIMARY KEY, source TEXT NOT NULL, source_id TEXT NOT NULL,
 kind TEXT NOT NULL, time TEXT NOT NULL, session_id TEXT NOT NULL DEFAULT '',
 session_title TEXT NOT NULL DEFAULT '', directory TEXT NOT NULL DEFAULT '',
 project TEXT NOT NULL DEFAULT '', project_path TEXT NOT NULL DEFAULT '',
 seq INTEGER, text TEXT NOT NULL, host TEXT NOT NULL, origin TEXT NOT NULL,
 metadata TEXT NOT NULL DEFAULT '{}', ingested_at TEXT NOT NULL,
 updated_at TEXT NOT NULL, UNIQUE(host, source, source_id)
);
CREATE INDEX records_time ON records(time DESC, id DESC);
CREATE VIRTUAL TABLE records_fts USING fts5(text, content='records', content_rowid='rowid');
CREATE TRIGGER records_ai AFTER INSERT ON records BEGIN
 INSERT INTO records_fts(rowid,text) VALUES(new.rowid,new.text);
END;
CREATE TRIGGER records_ad AFTER DELETE ON records BEGIN
 INSERT INTO records_fts(records_fts,rowid,text) VALUES('delete',old.rowid,old.text);
END;
CREATE TRIGGER records_au AFTER UPDATE ON records BEGIN
 INSERT INTO records_fts(records_fts,rowid,text) VALUES('delete',old.rowid,old.text);
 INSERT INTO records_fts(rowid,text) VALUES(new.rowid,new.text);
END;
"""


class IchnaError(Exception):
    """A safe, user-facing operational failure."""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def timestamp(value):
    """Normalize comparable UTC timestamps. Unknown dates stay unknown, not 'now'."""
    if value is None or value == "":
        return ""
    try:
        if isinstance(value, (int, float)):
            value = float(value)
            if abs(value) > 100000000000:
                value /= 1000
            dt = datetime.fromtimestamp(value, timezone.utc)
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, TypeError, OverflowError, OSError):
        return ""


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_id(*parts):
    return hashlib.sha256(canonical(parts).encode("utf-8")).hexdigest()


def same_path(a, b):
    a, b = Path(a).expanduser(), Path(b).expanduser()
    if a.resolve() == b.resolve():
        return True
    try:
        return a.samefile(b)
    except (OSError, ValueError):
        return False


def private_parent(path):
    """Create missing ancestors privately; never chmod a pre-existing shared parent."""
    missing = []
    parent = Path(path).parent
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for parent in reversed(missing):
        parent.mkdir(mode=0o700)


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def connect_db(path=None):
    """Open/create only our versioned schema; unknown databases are never modified.

    ``path`` defaults to the configured archive path, so an unconfigured install
    still resolves to one deterministic location.
    """
    if path is None:
        path = ichna_config.archive_path()
    path = Path(path).expanduser()
    exists = path.exists()
    if path.is_symlink():
        raise IchnaError("Refusing a symlink database path")
    if exists:
        probe = readonly(path)
        try:
            app = probe.execute("PRAGMA application_id").fetchone()[0]
            version = probe.execute("PRAGMA user_version").fetchone()[0]
            tables = {r[0] for r in probe.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            cols = {r[1] for r in probe.execute("PRAGMA table_info(records)")}
            if (app != APPLICATION_ID or version != SCHEMA_VERSION or
                    not {"records", "records_fts"} <= tables or
                    not set(COLUMNS + ("ingested_at", "updated_at")) <= cols):
                raise IchnaError("Unknown database/schema version; refusing to modify it (use a new --db)")
        finally:
            probe.close()
    else:
        private_parent(path)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    os.chmod(path, 0o600)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        if not exists:
            # executescript contains its own explicit transaction: no half schema.
            conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA +
                               f"PRAGMA application_id={APPLICATION_ID};\n"
                               f"PRAGMA user_version={SCHEMA_VERSION};\nCOMMIT;")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn
    except Exception:
        conn.close()
        raise


def put_record(conn, record):
    """Upsert one complete record. Returns 1 if inserted/changed, otherwise 0."""
    r = dict(record)
    r.setdefault("host", HOST)
    r.setdefault("origin", "")
    r.setdefault("source", "import")
    r.setdefault("kind", "unknown")
    r.setdefault("source_id", stable_id(r))
    r.setdefault("id", stable_id(r["host"], r["source"], r["source_id"]))
    r["time"] = timestamp(r.get("time"))
    for key in ("session_id", "session_title", "directory", "project", "project_path", "text"):
        r[key] = str(r.get(key) or "")
    r.setdefault("seq", None)
    r["metadata"] = canonical(r.get("metadata") or {})
    stamp = now()
    names = ",".join(COLUMNS)
    update = ",".join(f"{k}=excluded.{k}" for k in COLUMNS if k != "id")
    changed = " OR ".join(f"records.{k} IS NOT excluded.{k}" for k in COLUMNS if k != "id")
    cursor = conn.execute(
        f"INSERT INTO records({names},ingested_at,updated_at) VALUES({','.join('?' for _ in range(len(COLUMNS)+2))}) "
        f"ON CONFLICT(id) DO UPDATE SET {update},updated_at=excluded.updated_at WHERE records.updated_at='' OR {changed}",
        [r[k] for k in COLUMNS] + [stamp, stamp])
    return cursor.rowcount


def import_jsonl(conn, path, host=HOST):
    """Strict, streaming import. Caller owns transaction; bad lines fail, never skip.

    Legacy records are retained verbatim in metadata. Exact duplicate legacy lines
    deduplicate by canonical JSON. Our own exports retain their original IDs.
    """
    path = Path(path).expanduser()
    changed = 0
    with path.open(encoding="utf-8") as stream:
        for lineno, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
                if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                    raise ValueError("expected an object with string text")
                is_export = (item.get("memory_schema") == SCHEMA_VERSION and
                             all(isinstance(item.get(k), str) and item[k]
                                 for k in ("id", "source_id", "host", "source")))
                if is_export:
                    # A redacted export must never overwrite an unredacted canonical row.
                    if conn.execute("SELECT 1 FROM records WHERE id=?", (item["id"],)).fetchone():
                        continue
                    r = {k: item[k] for k in COLUMNS if k in item}
                    r["metadata"] = item.get("metadata", {})
                else:
                    r = dict(item)
                    r["host"] = str(item.get("host") or host)
                    r["source"] = str(item.get("source") or "legacy-jsonl")
                    r["source_id"] = "legacy:" + stable_id(item)
                    r["id"] = stable_id(r["host"], r["source"], r["source_id"])
                    r["origin"] = str(path.resolve())
                    r["metadata"] = {"legacy_record": item}
                changed += put_record(conn, r)
                if is_export:
                    # Sanitized imports have no authoritative private revision.
                    # A direct owner sync may replace them even if ingested later.
                    conn.execute("UPDATE records SET updated_at='' WHERE id=?", (r["id"],))
            except (ValueError, TypeError) as exc:
                raise IchnaError(f"Invalid JSONL at {path}:{lineno}; import rolled back") from exc
    return changed


def text_content(content):
    """Extract only explicit text blocks, never tool input/results or reasoning."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part["text"] for part in content
                         if isinstance(part, dict) and part.get("type") == "text"
                         and isinstance(part.get("text"), str))
    return ""


@contextmanager
def source_snapshot(path):
    """Online SQLite backup includes WAL; no queries against mutable source tables."""
    preferred = "/tmp/opencode" if Path("/tmp/opencode").is_dir() else None
    with tempfile.TemporaryDirectory(prefix="ichna-", dir=preferred) as tmp:
        os.chmod(tmp, 0o700)
        target = Path(tmp) / "source.sqlite3"
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        src = readonly(path)
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        snap = readonly(target)
        snap.row_factory = sqlite3.Row
        try:
            yield snap
        finally:
            snap.close()


def import_opencode(conn, path, host=HOST):
    """Deprecated compatibility entry; ``refresh`` reads sources through Mnemai.

    A caller that passes a path outside this machine's home fails closed at the
    plugin capability guard, which is the intended behaviour.
    """
    import mnemai
    return mnemai.ingest_one("opencode", conn, path=path, host=host)


def import_claude(conn, home, host=HOST):
    """Deprecated compatibility entry; ``refresh`` reads sources through Mnemai."""
    import mnemai
    return mnemai.ingest_one("claude", conn, home=home, host=host)


def source_paths(home):
    home = Path(home)
    source = home / ".local/share/opencode/opencode.db"
    return [source, *(Path(str(source) + suffix) for suffix in ("-wal", "-shm", "-journal")),
            *sorted((home / ".claude/projects").glob("**/*.jsonl")),
            home / ".claude/history.jsonl"]


def refresh(conn, home=None, host=HOST):
    """Import all available local text through the Mnemai hosts; no caps or pruning."""
    import mnemai
    return mnemai.ingest(conn, home or Path.home(), host)


# Export sanitization applies to ALL string values, including provenance/metadata.
# The implementation is owned by the core redaction engine so plugins, surfaces
# and exports share exactly one rule set. These names remain for existing callers.
sanitize = redact.sanitize
sanitized = redact.sanitized
placeholder = redact.placeholder
TOKEN = redact.TOKEN
BEARER = redact.BEARER
USERINFO = redact.USERINFO
ASSIGNMENT = redact.ASSIGNMENT
PEM = redact.PEM
OTHER_TOKEN = redact.OTHER_TOKEN
CREDENTIAL_KEY = redact.CREDENTIAL_KEY


def guard_destination(conn, path, forbidden=()):
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    blocked = [db_path, *(db_path + suffix for suffix in ("-wal", "-shm", "-journal")), *forbidden]
    if any(same_path(path, src) for src in blocked):
        raise IchnaError("Destination collides with the database or an input source")
    if Path(path).is_symlink():
        raise IchnaError("Refusing a symlink destination")


def select_export(conn, days=30, max_records=300, max_bytes=1048576):
    """Return the newest contiguous selection satisfying ALL three bounds.

    Redaction happens here, in the core, so a sink can never receive raw text.
    Oversized newest records stop selection rather than truncating text or
    silently substituting older records. Order is chronological (time, id).
    """
    if days < 0 or max_records < 0 or max_bytes < 0:
        raise IchnaError("Export bounds must be nonnegative")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="microseconds").replace("+00:00", "Z")
    records, lines, size = [], [], 0
    rows = conn.execute("SELECT * FROM records WHERE time>=? ORDER BY time DESC,id DESC LIMIT ?", (cutoff, max_records))
    for row in rows:
        obj = {k: row[k] for k in COLUMNS}
        obj["metadata"] = json.loads(obj["metadata"])
        obj["memory_schema"] = SCHEMA_VERSION
        safe = sanitized(obj)
        data = (canonical(safe) + "\n").encode("utf-8")
        if size + len(data) > max_bytes:
            break
        records.append(safe)
        lines.append(data)
        size += len(data)
    # Selection walks newest-first so the byte bound rejects the oldest edge;
    # the returned snapshot is chronological, matching the archived order.
    return records[::-1], lines[::-1], size


def export_recent(conn, path, days=30, max_records=300, max_bytes=1048576, forbidden=()):
    """Atomically write the newest bounded, redacted selection to one JSONL file.

    This is the legacy core writer. Stele sinks use :func:`select_export` plus
    their own host-mediated atomic writer, so both paths share one selector and
    one redaction rule set.
    """
    path = Path(path).expanduser()
    guard_destination(conn, path, forbidden)
    # Replacing an existing legacy JSONL is permitted only AFTER explicit
    # migration. No implicit import (including on queries) and no silent loss.
    if path.exists():
        with path.open(encoding="utf-8") as existing:
            for lineno, line in enumerate(existing, 1):
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                    if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                        raise ValueError("not a record")
                except ValueError as exc:
                    raise IchnaError("Existing export target is not valid history JSONL; refusing overwrite") from exc
                if item.get("memory_schema") == SCHEMA_VERSION:
                    continue
                host = str(item.get("host") or HOST)
                source = str(item.get("source") or "legacy-jsonl")
                rid = stable_id(host, source, "legacy:" + stable_id(item))
                if not conn.execute("SELECT 1 FROM records WHERE id=?", (rid,)).fetchone():
                    raise IchnaError("Legacy export target has unmigrated records; run --import-jsonl FILE first")
    _, lines, size = select_export(conn, days, max_records, max_bytes)
    private_parent(path)
    fd, temp = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.writelines(lines)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        # Persist the rename on filesystems supporting directory fsync.
        directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return {"records": len(lines), "bytes": size}


def backup(conn, path, forbidden=()):
    """Consistent SQLite backup. O_EXCL prevents overwriting any existing file."""
    path = Path(path).expanduser()
    guard_destination(conn, path, forbidden)
    if conn.in_transaction:
        raise IchnaError("Commit imports before taking a backup")
    private_parent(path)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        dst = sqlite3.connect(path)
        try:
            conn.backup(dst)
        finally:
            dst.close()
        os.chmod(path, 0o600)
    except Exception:
        path.unlink(missing_ok=True)  # only the file exclusively created above
        raise


def prune(conn, retention_days=180, confirm=False, policy=None):
    """Preview expiry; confirmation backs up the whole DB before any deletion.

    The core owns deletion. A Cull policy supplies metadata-only keep/drop
    decisions; ``policy="none"`` uses the built-in age rule and loads no plugin.
    A policy failure keeps every record. Unknown/invalid timestamps are retained
    and reported separately. Retention is never enforced by refresh or search.
    """
    if retention_days < 0:
        raise IchnaError("Retention days must be nonnegative")
    if conn.in_transaction:
        raise IchnaError("Commit imports before pruning")
    policy = ichna_config.cull_policy() if policy is None else str(policy)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat(timespec="microseconds").replace("+00:00", "Z")

    def collect():
        total, unknown = conn.execute(
            "SELECT count(*),coalesce(sum(time=''),0) FROM records").fetchone()
        error = None
        if policy == "none":
            ids = [row[0] for row in conn.execute(
                "SELECT id FROM records WHERE time<>'' AND time<?", (cutoff,))]
        else:
            try:
                import cull
                records = [dict(row) for row in conn.execute(
                    "SELECT id,time,source,kind,host,session_id FROM records")]
                decision = cull.decide(policy, records,
                                       {"retention_days": retention_days})
                error = decision["error"]
                ids = [item["id"] for item in decision["decisions"]
                       if item["decision"] == "drop"]
            except Exception:
                # Drop is destructive; an unavailable or broken policy keeps.
                ids, error = [], "policy-error"
        result = {"retention_days": retention_days, "cutoff": cutoff,
                  "total": total, "eligible": len(ids),
                  "unknown_timestamps_retained": unknown, "deleted": 0,
                  "backup": None, "preview": not confirm, "policy": policy}
        if error:
            result["policy_error"] = error
        return result, ids

    if not confirm:
        return collect()[0]
    # Reserve the writer before snapshotting; use a second read-only connection
    # for backup, since backing up this connection in a transaction can deadlock.
    conn.execute("BEGIN IMMEDIATE")
    try:
        result, ids = collect()
        if ids:
            db_path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
            backup_path = db_path.with_name(db_path.name + ".pre-prune-" +
                                           datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") +
                                           "-" + uuid.uuid4().hex + ".sqlite3")
            reader = readonly(db_path)
            try:
                backup(reader, backup_path)
            finally:
                reader.close()
            result["backup"] = str(backup_path)
            deleted = 0
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ",".join("?" * len(chunk))
                deleted += conn.execute(
                    f"DELETE FROM records WHERE id IN ({marks})", chunk).rowcount
            result["deleted"] = deleted
        conn.commit()
        result["remaining"] = result["total"] - result["deleted"]
        return result
    except Exception:
        conn.rollback()
        raise


MAX_SEARCH_OFFSET = 319_968
SEARCH_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")


def validate_search_window(since, until, order):
    """Validate strict UTC bounds and return fixed-width UTC strings for SQL."""
    if not isinstance(order, str) or order not in ("relevance", "oldest", "newest"):
        raise ValueError("Invalid search order.")

    def bound(value):
        if value is None:
            return None
        if (not isinstance(value, str) or not SEARCH_TIMESTAMP.fullmatch(value) or
                value[11:13] > "23" or value[14:16] > "59" or value[17:19] > "59"):
            raise ValueError("Invalid search timestamp.")
        try:
            normalized = datetime.fromisoformat(value[:-1] + "+00:00").isoformat(
                timespec="microseconds").replace("+00:00", "Z")
        except (ValueError, OverflowError):
            raise ValueError("Invalid search timestamp.") from None
        if normalized != value:
            raise ValueError("Invalid search timestamp.")
        return value

    since, until = bound(since), bound(until)
    if since is not None and until is not None and since > until:
        raise ValueError("Invalid search timestamp range.")
    return since, until


# put_record stores exactly six fractional digits. Validate the full stored value,
# including calendar dates, before comparing it lexically or ordering by time.
VALID_STORED_TIME = (
    "typeof(r.time)='text' AND length(r.time)=27 AND instr(r.time,char(0))=0 AND r.time GLOB "
    "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T"
    "[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z' "
    "AND substr(r.time,1,4)<>'0000' "
    "AND strftime('%Y-%m-%d',substr(r.time,1,10),'+0 days')=substr(r.time,1,10) "
    "AND substr(r.time,12,2)<='23' AND substr(r.time,15,2)<='59' "
    "AND substr(r.time,18,2)<='59'"
)


def search(conn, query, limit=15, snippet=600, source=None, kind=None, offset=0,
           since=None, until=None, order="relevance"):
    """Literal AND search; offset is bounded to 0-319968.

    Optional UTC bounds require YYYY-MM-DDTHH:MM:SS.ffffffZ: since is
    inclusive, until exclusive. Date-bounded and chronological searches omit
    invalid or unknown dates; time ties use lowercase id in the same direction,
    then the original binary id to make even case-colliding IDs deterministic.
    """
    if type(offset) is not int or not 0 <= offset <= MAX_SEARCH_OFFSET:
        raise ValueError("Invalid search offset.")
    since, until = validate_search_window(since, until, order)
    terms = re.findall(r"\w+", query, re.UNICODE)
    if not terms:
        return []
    match = " AND ".join('"' + term + '"' for term in terms)
    sql = ("SELECT r.*,snippet(records_fts,0,'[',']',' … ',48) AS snippet "
           "FROM records_fts JOIN records r ON r.rowid=records_fts.rowid WHERE records_fts MATCH ?")
    params = [match]
    for key, value in (("source", source), ("kind", kind)):
        if value:
            sql += f" AND r.{key}=?"
            params.append(value)
    if since is not None or until is not None or order != "relevance":
        sql += " AND " + VALID_STORED_TIME
    if since is not None:
        sql += " AND r.time>=?"
        params.append(since)
    if until is not None:
        sql += " AND r.time<?"
        params.append(until)
    if order == "relevance":
        sql += " ORDER BY bm25(records_fts),r.time DESC,r.id DESC"
    elif order == "oldest":
        sql += " ORDER BY r.time ASC,lower(r.id) COLLATE BINARY ASC,r.id COLLATE BINARY ASC"
    else:
        sql += " ORDER BY r.time DESC,lower(r.id) COLLATE BINARY DESC,r.id COLLATE BINARY DESC"
    sql += " LIMIT ? OFFSET ?"
    params.extend((limit, offset))
    result = []
    for row in conn.execute(sql, params):
        item = dict(row)
        item["snippet"] = item["snippet"][:snippet]
        result.append(item)
    return result


def recent(conn, count=15, source=None, kind=None):
    sql, params = "SELECT * FROM records WHERE 1=1", []
    for key, value in (("source", source), ("kind", kind)):
        if value:
            sql += f" AND {key}=?"
            params.append(value)
    return [dict(r) for r in conn.execute(sql + " ORDER BY time DESC,id DESC LIMIT ?", params + [count])]


def stats(conn):
    return {"schema_version": SCHEMA_VERSION,
            "records": conn.execute("SELECT count(*) FROM records").fetchone()[0],
            "text_bytes": conn.execute("SELECT coalesce(sum(length(CAST(text AS BLOB))),0) FROM records").fetchone()[0],
            "oldest": conn.execute("SELECT min(nullif(time,'')) FROM records").fetchone()[0],
            "newest": conn.execute("SELECT max(nullif(time,'')) FROM records").fetchone()[0],
            "by_source_kind": [dict(r) for r in conn.execute(
                "SELECT source,kind,count(*) AS records FROM records GROUP BY source,kind ORDER BY source,kind")]}


def print_results(rows, snippet):
    for r in rows:
        print("---", r["id"], " | ".join(str(r[k]) for k in ("time", "host", "source", "kind", "session_id", "session_title") if r.get(k)))
        print(r.get("snippet", r["text"][:snippet]))
        print()
    print(f"{len(rows)} result(s)")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", type=Path, default=None, help="private canonical SQLite path")
    ap.add_argument("--home", type=Path, default=Path.home(), help="local source home (also default database home)")
    ap.add_argument("--rebuild", action="store_true", help="removed: always fails without writing")
    ap.add_argument("--import-jsonl", type=Path, action="append", default=[])
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--prune", action="store_true", help="preview expiry without deleting records")
    ap.add_argument("--retention-days", type=float, default=180)
    ap.add_argument("--confirm-prune", action="store_true", help="with --prune: back up, then delete expired known-date records")
    ap.add_argument("--export-recent", type=Path)
    ap.add_argument("--days", "--export-days", dest="days", type=float, default=30)
    ap.add_argument("--max-records", "--export-max-records", dest="max_records", type=int, default=300)
    ap.add_argument("--max-bytes", "--export-max-bytes", dest="max_bytes", type=int, default=1048576)
    ap.add_argument("--backup", type=Path)
    ap.add_argument("--search")
    ap.add_argument("--recent", type=int)
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--show", metavar="ID")
    ap.add_argument("--provenance", metavar="ID", help="origin metadata only, no transcript")
    ap.add_argument("--session-from", metavar="ID", help="archived session scoped to record origin host/client")
    ap.add_argument("--show-max-chars", type=int, default=1000000, help="0 prints complete --show text")
    ap.add_argument("--source")
    ap.add_argument("--kind")
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--snippet", type=int, default=600)
    ap.add_argument("--sync-peer", metavar="HOST", help="disabled: use the separate sync.py helper")
    ap.add_argument("--dump-retention", type=int, metavar="DAYS", help=argparse.SUPPRESS)
    ap.add_argument("--handoff", metavar="ID", help="disabled: use the separate handoff.py helper")
    ap.add_argument("--directory", help=argparse.SUPPRESS)
    ap.add_argument("--peer", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    # Compatibility errors must precede all source/database access and mutations,
    # even when these obsolete options are combined with otherwise valid actions.
    if args.sync_peer is not None:
        ap.error("--sync-peer is disabled in query.py; review the separate sync.py helper's --help for private exchange; no SSH or import was attempted")
    if args.handoff is not None or args.directory is not None or args.peer is not None:
        ap.error("--handoff, --directory and --peer are disabled in query.py; review the separate handoff.py helper's --help for explicit session handoff; no session export or import was attempted")
    if args.dump_retention is not None:
        ap.error("--dump-retention is disabled: raw records must not be streamed to stdout; use --export-recent FILE for a bounded, best-effort redacted export, or review the separate sync.py helper's --help for private exchange")
    if args.rebuild:
        ap.error("--rebuild is disabled: durable history must never be destructively rebuilt; use --refresh or --import-jsonl")
    if args.confirm_prune and not args.prune:
        ap.error("--confirm-prune requires --prune")
    if not any((args.import_jsonl, args.refresh, args.export_recent, args.backup, args.prune,
                args.search is not None, args.recent is not None, args.stats, args.show,
                args.provenance, args.session_from)):
        ap.print_help()
        return 0
    if (min(args.limit, args.snippet, args.show_max_chars, args.days, args.max_records, args.max_bytes, args.retention_days) < 0
            or (args.recent is not None and args.recent < 0)):
        ap.error("limits must be nonnegative")
    home = args.home.expanduser()
    db = (args.db or ichna_config.archive_path(home=home)).expanduser()
    inputs = source_paths(home) + args.import_jsonl + [JSONL, BASE / "index.sqlite"]
    try:
        if any(same_path(db, p) for p in inputs):
            raise IchnaError("--db collides with an input or the legacy index; use a new private database")
        # Reject collisions BEFORE opening a database or importing anything.
        forbidden = source_paths(home) + args.import_jsonl + [BASE / "index.sqlite"]
        for dest in (args.export_recent, args.backup):
            if dest is not None and (same_path(dest, db) or any(same_path(dest, p) for p in forbidden)):
                raise IchnaError("Destination collides with the database or an input source")
        if args.backup and (args.backup.exists() or args.backup.is_symlink()):
            raise IchnaError("Backup destination already exists; refusing to overwrite")
        if args.backup and args.export_recent and same_path(args.backup, args.export_recent):
            raise IchnaError("Export and backup destinations must differ")
        # Legacy migration is explicit. export_recent verifies an existing
        # legacy target has already been imported before replacing it.
        if args.backup and same_path(args.backup, JSONL):
            raise IchnaError("Backup destination collides with legacy JSONL")
        old_umask = os.umask(0o077)
        try:
            conn = connect_db(db)
            try:
                changed = 0
                with conn:
                    for path in args.import_jsonl:
                        changed += import_jsonl(conn, path)
                    if args.refresh:
                        changed += refresh(conn, home)
                if args.refresh or args.import_jsonl:
                    print(f"Imported/updated {changed} record(s); no records pruned")
                if args.export_recent:
                    result = export_recent(conn, args.export_recent, args.days, args.max_records, args.max_bytes, forbidden)
                    print(f"Exported {result['records']} record(s), {result['bytes']} bytes (redaction is best effort)")
                if args.backup:
                    backup(conn, args.backup, forbidden + [JSONL])
                    print("Private SQLite backup created")
                if args.prune:
                    print(json.dumps(prune(conn, args.retention_days, args.confirm_prune), indent=2))
                if args.stats:
                    print(json.dumps(stats(conn), indent=2))
                if args.search is not None:
                    print_results(search(conn, args.search, args.limit, args.snippet, args.source, args.kind), args.snippet)
                if args.recent is not None:
                    print_results(recent(conn, args.recent, args.source, args.kind), args.snippet)
                if args.show or args.provenance or args.session_from:
                    row = conn.execute("SELECT * FROM records WHERE id=?", (args.show or args.provenance or args.session_from,)).fetchone()
                    if row is None:
                        raise IchnaError("Record not found (use the complete ID from --search/--recent)")
                    print(json.dumps({k: row[k] for k in ("id", "host", "source", "source_id", "session_id", "session_title", "directory", "origin", "time")}, indent=2))
                    if args.session_from:
                        if not row["session_id"]:
                            raise IchnaError("Record has no session identity")
                        rows = conn.execute("SELECT * FROM records WHERE host=? AND source=? AND session_id=? ORDER BY time,seq,id", (row["host"], row["source"], row["session_id"])).fetchall()
                        print_results([dict(r) for r in rows], args.snippet)
                    if not args.show:
                        return 0
                    limit = args.show_max_chars
                    print(row["text"] if limit == 0 else row["text"][:limit])
                    if limit and len(row["text"]) > limit:
                        print("[Display limited; use --show-max-chars 0 for complete private text]", file=sys.stderr)
            finally:
                conn.close()
        finally:
            os.umask(old_umask)
    except (IchnaError, OSError, sqlite3.Error, ValueError, TypeError) as exc:
        # Do not print exception details from SQLite/JSON parsers (may contain text).
        message = str(exc) if isinstance(exc, IchnaError) else type(exc).__name__ + ": operation failed; no records pruned"
        print("error:", message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
