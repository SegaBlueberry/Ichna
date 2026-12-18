"""Isolated CLI regression tests for the persistent Ichna archive.

All homes, source stores, exports and SQLite databases live in a temporary
fixture directory. No installed archive or network access is needed.
"""

from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


QUERY = (
    Path(__file__).resolve().parents[1]
    / "query.py"
)
UTC = dt.timezone.utc


class IchnaHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="ichna-test-",
            dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None,
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.db = self.root / "archive.sqlite3"
        self.env = os.environ.copy()
        self.env.update(
            HOME=str(self.home),
            XDG_DATA_HOME=str(self.home / ".local/share"),
            XDG_CONFIG_HOME=str(self.home / ".config"),
            XDG_CACHE_HOME=str(self.home / ".cache"),
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.now = dt.datetime.now(UTC)
        self.serial = 0

    def cli(self, *args, db=None, success=True):
        database_args = [] if db is False else ["--db", str(db or self.db)]
        result = subprocess.run(
            [sys.executable, str(QUERY), *database_args,
             "--home", str(self.home), *map(str, args)],
            env=self.env,
            cwd=self.root,
            text=True,
            capture_output=True,
            timeout=30,
        )
        if success:
            self.assertEqual(
                result.returncode, 0,
                f"CLI failed: {args!r}\nstdout: {result.stdout}\nstderr: {result.stderr}",
            )
        return result

    def test_export_refuses_source_wal_destination(self):
        self.import_records([self.record("sidecar preservation")])
        wal = self.home / ".local/share/opencode/opencode.db-wal"
        wal.parent.mkdir(parents=True)
        wal.write_bytes(b"source-sidecar-sentinel")
        result = self.cli("--export-recent", wal, success=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(wal.read_bytes(), b"source-sidecar-sentinel")

    def test_export_redacts_structured_legacy_credentials(self):
        secret = "ordinary-" + "private-value"
        row = self.record("metadata redaction fixture")
        row["password"] = secret
        self.import_records([row])
        path, _ = self.export()
        self.assertNotIn(secret, path.read_text())

    def search_text(self, term, *, db=None):
        # The CLI may bracket matched terms in FTS snippets. Highlighting is
        # presentation, not part of the archived text or the search contract.
        return self.cli("--search", term, db=db).stdout.replace("[", "").replace("]", "")

    def record(self, text, *, days_ago=0, seq=1, session="fixture-session"):
        return {
            "source": "opencode",
            "kind": "user",
            "time": (self.now - dt.timedelta(days=days_ago)).isoformat(),
            "text": text,
            "session_id": session,
            "session_title": "Fixture conversation",
            "seq": seq,
        }

    def import_records(self, records, *, db=None):
        self.serial += 1
        path = self.root / f"import-{self.serial}.jsonl"
        path.write_text(
            "".join(json.dumps(record) + "\n" for record in records),
            encoding="utf-8",
        )
        self.cli("--import-jsonl", path, db=db)
        return path

    def export(self, *, db=None, days=36500, max_records=10000, max_bytes=10000000):
        self.serial += 1
        path = self.root / f"export-{self.serial}.jsonl"
        self.cli(
            "--export-recent", path, "--days", days,
            "--max-records", max_records, "--max-bytes", max_bytes, db=db,
        )
        self.assertTrue(path.is_file())
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                   if line.strip()]
        return path, records

    def test_legacy_import_and_current_export_import_are_idempotent(self):
        records = [self.record("first preserved message", seq=1),
                   self.record("second preserved message", seq=2)]
        legacy = self.import_records(records)
        self.cli("--import-jsonl", legacy)
        exported, current = self.export()
        self.assertEqual(len(current), 2)
        self.assertEqual({r["text"] for r in current}, {r["text"] for r in records})
        self.cli("--import-jsonl", exported)
        self.cli("--import-jsonl", exported)
        self.assertEqual(len(self.export()[1]), 2)
        other = self.root / "roundtrip.sqlite3"
        self.cli("--import-jsonl", exported, db=other)
        self.cli("--import-jsonl", exported, db=other)
        self.assertEqual(len(self.export(db=other)[1]), 2)

    def test_old_records_survive_recent_export_and_additive_import(self):
        self.import_records([
            self.record("old archive must survive", days_ago=400, seq=1),
            self.record("recent archive message", seq=2),
        ])
        recent, records = self.export(days=30)
        self.assertEqual([r["text"] for r in records], ["recent archive message"])
        self.cli("--import-jsonl", recent)
        self.assertEqual(len(self.export()[1]), 2)
        self.assertIn("old archive must survive", self.search_text("old archive"))

    def test_empty_recent_export_cannot_delete_older_database(self):
        self.import_records([self.record("only old durable record", days_ago=400)])
        empty, records = self.export(days=30)
        self.assertEqual(records, [])
        self.cli("--import-jsonl", empty)
        self.assertEqual([r["text"] for r in self.export()[1]], ["only old durable record"])

    def test_backup_is_readable_and_refuses_to_overwrite_existing_file(self):
        self.import_records([self.record("backup durability marker")])
        backup = self.root / "backup.sqlite3"
        self.cli("--backup", backup)
        self.assertTrue(backup.is_file())
        self.assertIn("backup durability marker", self.cli("--recent", 10, db=backup).stdout)
        before = backup.read_bytes()
        refused = self.cli("--backup", backup, success=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(backup.read_bytes(), before)
        sentinel = self.root / "existing-not-a-database"
        sentinel.write_bytes(b"must not be overwritten")
        refused = self.cli("--backup", sentinel, success=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(sentinel.read_bytes(), b"must not be overwritten")

    def test_rebuild_refuses_without_deleting_records(self):
        self.import_records([self.record("survives forbidden rebuild")])
        refused = self.cli("--rebuild", success=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertTrue(self.db.is_file())
        self.assertIn("survives forbidden rebuild", self.cli("--recent", 10).stdout)

    def test_legacy_exchange_flags_fail_closed_before_any_io(self):
        spec = importlib.util.spec_from_file_location("ichna_query", QUERY)
        query = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(query)
        for name in ("sync_peer", "handoff", "dump_retention"):
            self.assertFalse(hasattr(query, name), f"Unsafe implementation remains: {name}")

        pending = self.root / "pending.jsonl"
        pending.write_text(json.dumps(self.record("must not be imported")) + "\n",
                           encoding="utf-8")
        actions = [
            "--refresh", "--import-jsonl", str(pending),
            "--export-recent", str(self.root / "blocked-export.jsonl"),
            "--backup", str(self.root / "blocked-backup.sqlite3"),
            "--prune", "--confirm-prune", "--stats", "--recent", "10",
        ]
        cases = [
            (("--sync-peer", "fixture.invalid"), "--sync-peer", "sync.py"),
            (("--sync-peer", ""), "--sync-peer", "sync.py"),
            (("--handoff", "ses_fixture"), "--handoff", "handoff.py"),
            (("--handoff", "ses_fixture", "--directory", "/fixture/project",
              "--peer", "fixture.invalid"), "--handoff", "handoff.py"),
            (("--handoff", ""), "--handoff", "handoff.py"),
            (("--directory", "/fixture/project"), "--directory", "handoff.py"),
            (("--peer", "fixture.invalid"), "--peer", "handoff.py"),
            (("--dump-retention", "180"), "--dump-retention", "--export-recent"),
            (("--dump-retention", "0"), "--dump-retention", "--export-recent"),
            (("--dump-retention", "-1"), "--dump-retention", "--export-recent"),
        ]

        def snapshot():
            return {path.relative_to(self.root):
                    (path.stat().st_mode, path.read_bytes() if path.is_file() else None)
                    for path in self.root.rglob("*")}

        for populated in (False, True):
            if populated:
                self.import_records([self.record("private archive must not leak or change")])
            before = snapshot()
            with ExitStack() as stack:
                # Run main in-process so these guards intercept EVERY subprocess
                # (SSH/session export/import) and source/archive access attempt.
                guards = [(subprocess, "Popen"), (subprocess, "run")]
                guards += [(query, name) for name in (
                    "source_paths", "connect_db", "refresh", "import_jsonl",
                    "import_opencode", "import_claude", "export_recent", "backup", "prune",
                )]
                mocks = [stack.enter_context(patch.object(
                    owner, name, side_effect=AssertionError(f"Unexpected call: {name}")
                )) for owner, name in guards]
                for options, flag, guidance in cases:
                    for extra in ([], actions):
                        with self.subTest(populated=populated, options=options, combined=bool(extra)):
                            stdout, stderr = io.StringIO(), io.StringIO()
                            with redirect_stdout(stdout), redirect_stderr(stderr):
                                with self.assertRaises(SystemExit) as refused:
                                    query.main([
                                        "--home", str(self.home), "--db", str(self.db),
                                        *options, *extra,
                                    ])
                            self.assertEqual(refused.exception.code, 2)
                            self.assertEqual(stdout.getvalue(), "")
                            self.assertIn(flag, stderr.getvalue())
                            self.assertIn("disabled", stderr.getvalue())
                            self.assertIn(guidance, stderr.getvalue())
                            self.assertNotIn("private archive must not leak or change", stderr.getvalue())
                            self.assertEqual(snapshot(), before)
                for mock in mocks:
                    mock.assert_not_called()
            self.assertFalse((self.home / ".local/share/opencode").exists())
            self.assertFalse((self.home / ".claude").exists())

    def prune_fixture(self):
        unknown = self.record("unknown timestamp must be retained", seq=3)
        unknown["time"] = None
        self.import_records([
            self.record("expired retention marker", days_ago=400, seq=1),
            self.record("within retention marker", days_ago=10, seq=2),
            unknown,
        ])

    def test_prune_preview_preserves_all_records(self):
        self.prune_fixture()
        for options in (("--prune",), ("--prune", "--retention-days", 30)):
            self.cli(*options)
            recent = self.cli("--recent", 100).stdout
            for marker in ("expired retention marker", "within retention marker",
                           "unknown timestamp must be retained"):
                self.assertIn(marker, recent)

    def test_confirmed_prune_keeps_unknown_times_and_creates_private_unique_backup(self):
        self.prune_fixture()
        # A second pruning run must not overwrite the backup from the first.
        snapshots = []
        for _ in range(2):
            before = {path for path in self.root.rglob("*") if path.is_file()}
            self.cli("--prune", "--retention-days", 180, "--confirm-prune")
            recent = self.cli("--recent", 100).stdout
            self.assertIn("within retention marker", recent)
            self.assertIn("unknown timestamp must be retained", recent)
            self.assertNotIn("expired retention marker", recent)
            self.assertNotIn("second expired marker", recent)
            backups = []
            for path in self.root.rglob("*"):
                if path in before or not path.is_file() or path == self.db:
                    continue
                with path.open("rb") as stream:
                    if stream.read(16) == b"SQLite format 3\x00":
                        backups.append(path)
            self.assertTrue(backups, "Confirmed prune must create a fresh SQLite backup")
            for path in backups:
                self.assertEqual(path.stat().st_mode & 0o077, 0, "Backup must be private")
                snapshots.append((path, path.read_bytes()))
            for path, content in snapshots:
                self.assertEqual(path.read_bytes(), content, "Existing backup was overwritten")
            # Make the second run eligible for deletion too.
            if len(snapshots) == len(backups):
                self.assertIn(
                    "expired retention marker",
                    self.search_text("expired retention", db=backups[0]),
                )
                self.import_records([
                    self.record("second expired marker", days_ago=500, seq=4)
                ])

    def test_sql_looking_search_is_literal_and_does_not_change_database(self):
        needle = "' OR 1=1; DROP TABLE records; --"
        self.import_records([
            self.record("literal " + needle, seq=1),
            self.record("unrelated unique marker", seq=2),
        ])
        output = self.search_text(needle)
        self.assertIn(needle, output)
        self.assertNotIn("unrelated unique marker", output)
        self.assertEqual(len(self.export()[1]), 2)

    def test_export_redacts_credentials_constructed_at_runtime(self):
        # Build synthetic credential-shaped values rather than checking
        # anything resembling a usable secret into the repository.
        token = "sk-" + "test" * 12
        github = "ghp_" + "x" * 36
        bearer = "fixture" + "9" * 32
        self.import_records([self.record(
            f"keep this ordinary prose api_key={token} github_token={github} "
            f"Authorization: Bearer {bearer}"
        )])
        path, records = self.export()
        content = path.read_text(encoding="utf-8")
        self.assertEqual(len(records), 1)
        self.assertIn("keep this ordinary prose", content)
        for secret in (token, github, bearer):
            self.assertNotIn(secret, content)

    def test_export_enforces_record_and_byte_limits(self):
        self.import_records([
            self.record(f"bounded record {i} " + "x" * 200, seq=i)
            for i in range(12)
        ])
        path, records = self.export(max_records=3, max_bytes=2048)
        self.assertLessEqual(len(records), 3)
        self.assertLessEqual(path.stat().st_size, 2048)
        self.assertEqual(len(self.export()[1]), 12)

    def test_default_database_is_persistent_under_isolated_home(self):
        source = self.import_records([self.record("default database marker")])
        self.cli("--import-jsonl", source, db=False)
        default_db = self.home / ".local/share/ichna/archive.sqlite3"
        self.assertTrue(default_db.is_file())
        self.assertIn("default database marker", self.cli("--recent", 10, db=False).stdout)

    def test_missing_sources_are_not_created_by_refresh(self):
        self.cli("--refresh")
        self.assertFalse((self.home / ".local/share/opencode/opencode.db").exists())
        self.assertFalse((self.home / ".claude").exists())
        self.assertEqual(self.export()[1], [])

    def test_stats_is_json_and_show_accepts_exported_id(self):
        self.import_records([self.record("show full message marker")])
        stats = json.loads(self.cli("--stats").stdout)
        self.assertIsInstance(stats, dict)
        _, records = self.export()
        identifier = records[0].get("id") or records[0].get("record_id")
        self.assertIsNotNone(identifier, "Current export should expose a stable record ID")
        shown = self.cli("--show", identifier)
        self.assertIn("show full message marker", shown.stdout)

    def make_opencode_source(self):
        source = self.home / ".local/share/opencode/opencode.db"
        source.parent.mkdir(parents=True)
        timestamp = int(self.now.timestamp() * 1000)
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.executescript("""
                CREATE TABLE session_v2 (
                    id TEXT PRIMARY KEY, title TEXT, directory TEXT,
                    time_created INTEGER, time_updated INTEGER
                );
                CREATE TABLE session_message (
                    id TEXT PRIMARY KEY, session_id TEXT, role TEXT,
                    content TEXT, time_created INTEGER, time_updated INTEGER
                );
            """)
            conn.execute("INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?)",
                         ("oc-fixture", "OpenCode fixture", "/fixture/project", timestamp, timestamp))
            for i in range(65):
                conn.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?)",
                             (f"user-{i}", "oc-fixture", "user", f"oc-user-marker-{i:03}",
                              timestamp + i, timestamp + i))
            content = [
                {"type": "text", "text": "oc-assistant-visible-marker"},
                {"type": "reasoning", "text": "oc-hidden-reasoning-marker"},
                {"type": "tool", "text": "oc-hidden-tool-marker", "output": "oc-hidden-output-marker"},
                {"type": "tool-result", "content": "oc-hidden-result-marker"},
            ]
            conn.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?)",
                         ("assistant-1", "oc-fixture", "assistant", json.dumps(content),
                          timestamp + 100, timestamp + 100))
        return source

    def make_claude_source(self):
        projects = self.home / ".claude/projects/-fixture-project"
        projects.mkdir(parents=True)
        timestamp = self.now.isoformat()
        entries = []
        for i in range(65):
            entries.append({
                "uuid": f"claude-user-{i}", "type": "user", "sessionId": "claude-fixture",
                "timestamp": timestamp, "cwd": "/fixture/project",
                "message": {"role": "user", "content": f"claude-user-marker-{i:03}"},
            })
        entries.extend([
            {"uuid": "claude-assistant-plain", "type": "assistant", "sessionId": "claude-fixture",
             "timestamp": timestamp,
             "message": {"role": "assistant", "content": "claude-assistant-plain-marker"}},
            {"uuid": "claude-assistant-blocks", "type": "assistant", "sessionId": "claude-fixture",
             "timestamp": timestamp, "message": {"role": "assistant", "content": [
                 {"type": "text", "text": "claude-assistant-visible-marker"},
                 {"type": "thinking", "thinking": "claude-hidden-thinking-marker"},
                 {"type": "tool_use", "name": "shell", "input": {"command": "claude-hidden-tool-marker"}},
                 {"type": "tool_result", "content": "claude-hidden-result-marker"},
             ]}},
            {"uuid": "claude-api", "type": "api-request-blob", "sessionId": "claude-fixture",
             "timestamp": timestamp,
             "message": {"role": "user", "content": "claude-hidden-api-blob-marker"}},
        ])
        # Exact UUID duplicate must not become a second archived message.
        entries.append(dict(entries[0]))
        path = projects / "claude-fixture.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in entries), encoding="utf-8")
        return path

    def test_refresh_sources_text_only_idempotent_and_no_first_fifty_cap(self):
        source = self.make_opencode_source()
        claude = self.make_claude_source()
        before = {path: path.read_bytes() for path in (source, claude)}
        self.cli("--refresh")
        _, records = self.export()
        texts = "\n".join(record["text"] for record in records)
        for prefix in ("oc-user-marker-", "claude-user-marker-"):
            for i in range(65):
                self.assertIn(f"{prefix}{i:03}", texts)
        for marker in ("oc-assistant-visible-marker", "claude-assistant-plain-marker",
                       "claude-assistant-visible-marker"):
            self.assertIn(marker, texts)
        self.assertNotIn("hidden-", texts)
        self.assertEqual(texts.count("claude-user-marker-000"), 1)
        self.cli("--refresh")
        self.assertEqual(len(self.export()[1]), len(records))
        for path, original in before.items():
            self.assertEqual(path.read_bytes(), original, f"Refresh modified source {path}")


if __name__ == "__main__":
    unittest.main()
