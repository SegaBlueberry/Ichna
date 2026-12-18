"""Isolated Ichna archive-reader tests: synthetic archives only, never live data/network.

This suite covers the internal read-only archive reader for the schema-2 recall
surfaces.

Run: python3 -B -m unittest discover -s tests -p test_chat_archive.py -v
"""
from contextlib import ExitStack, closing
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "chat_archive.py"
with patch.object(sys, "path", [str(ADAPTER.parent), *sys.path]):
    spec = importlib.util.spec_from_file_location("chat_archive_tested", ADAPTER)
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
q = adapter.q


class ChatArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(
            prefix="chat-archive-",
            dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None,
        )
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.db = self.home / ".local/share/ichna/archive.sqlite3"
        self.db.parent.mkdir(parents=True)
        self.make_db(self.db)
        self.serial = 0
        self.guard = ExitStack()
        self.addCleanup(self.guard.close)
        # This reader must never create/chmod/import/export/sync anything.
        for name in ("connect_db", "private_parent", "refresh", "import_jsonl",
                     "import_opencode", "import_claude", "export_recent", "backup",
                     "prune", "source_snapshot"):
            self.guard.enter_context(patch.object(q, name, side_effect=AssertionError(name)))
        self.guard.enter_context(patch("socket.socket", side_effect=AssertionError("network")))
        self.guard.enter_context(patch("os.chmod", side_effect=AssertionError("chmod")))
        self.guard.enter_context(
            patch.object(adapter.ichna_config, "archive_path", return_value=self.db))

    def make_db(self, path, schema=None, app=None, version=None):
        conn = sqlite3.connect(path)
        try:
            conn.executescript(q.SCHEMA if schema is None else schema)
            conn.execute(f"PRAGMA application_id={q.APPLICATION_ID if app is None else app}")
            conn.execute(f"PRAGMA user_version={q.SCHEMA_VERSION if version is None else version}")
            conn.commit()
        finally:
            conn.close()

    def add(self, text="needle evidence", **values):
        self.serial += 1
        values = {"host": "desktop", "source": "opencode", "session_id": "shared-session",
                  "session_title": "History title", "time": "2026-11-01T10:00:00Z",
                  "source_id": str(self.serial), **values}
        identifier = q.stable_id(values["host"], values["source"], values["source_id"])
        with closing(sqlite3.connect(self.db)) as conn, conn:
            q.put_record(conn, {"text": text, "id": identifier, **values})
        return identifier

    def snapshot(self):
        return {str(path.relative_to(self.root)): (hashlib.sha256(path.read_bytes()).hexdigest(),
                                                   path.stat().st_mode, path.stat().st_mtime_ns)
                for path in self.root.rglob("*") if path.is_file()}

    def test_reader_is_not_a_public_surface(self):
        self.assertFalse(hasattr(adapter, "main"))
        self.assertFalse(hasattr(adapter, "envelope"))
        self.add()
        self.assertNotIn("schema_version", json.dumps(adapter.search("needle")))

    def test_search_provenance_cross_host_and_no_private_metadata(self):
        first = self.add(host="desktop", source="opencode", metadata={"raw": "private-metadata"},
                         origin="/private/origin", directory="/private/project")
        second = self.add(host="laptop", source="claude")
        result = adapter.search("needle")
        self.assertEqual(len(result), 2)
        self.assertEqual({r["id"] for r in result}, {first, second})
        self.assertEqual({r["host"] for r in result}, {"desktop", "laptop"})
        self.assertEqual({r["source"] for r in result}, {"opencode", "claude"})
        for row in result:
            self.assertEqual(row["session_id"], "shared-session")
            self.assertEqual(row["session_title"], "History title")
            self.assertEqual(row["time"], "2026-11-01T10:00:00.000000Z")
            self.assertEqual(set(row), set(adapter.PROVENANCE_LIMITS) | {"snippet", "truncated"})
        serialized = json.dumps(result)
        for private in ("private-metadata", "/private/origin", "/private/project", "source_id"):
            self.assertNotIn(private, serialized)

    def test_search_pagination_is_deterministic_and_preserves_query_callers(self):
        self.assertGreaterEqual(adapter.MAX_OFFSET, 32 * (10_000 - 1))
        identifiers = [self.add() for _ in range(70)]
        expected = sorted(identifiers, reverse=True)  # Equal scores and times: id DESC.
        before = self.snapshot()
        self.assertEqual([r['id'] for r in adapter.search('needle')], expected[:32])
        pages = [adapter.search('needle', limit=32, offset=offset)
                 for offset in (0, 32, 64)]
        self.assertEqual([len(page) for page in pages], [32, 32, 6])
        self.assertEqual([r['id'] for page in pages for r in page], expected)
        self.assertEqual(adapter.search('needle', limit=1, offset=adapter.MAX_OFFSET), [])
        with adapter.open_archive(self.db) as conn:
            # Existing positional source/kind callers and non-reader limits remain valid.
            legacy = q.search(conn, 'needle', 40, 600, 'opencode', 'unknown')
            following = q.search(conn, 'needle', 40, 600, 'opencode', 'unknown', 40)
            self.assertEqual([r['id'] for r in legacy + following], expected)
            self.assertEqual(q.search(conn, 'needle', 0), [])
            self.assertEqual(q.search(conn, 'needle', 1, offset=q.MAX_SEARCH_OFFSET), [])
            for offset in (-1, True, False, 1.5, '1', None, q.MAX_SEARCH_OFFSET + 1, 2**100):
                with self.subTest(query_offset=offset), self.assertRaises(ValueError):
                    q.search(conn, 'needle', offset=offset)
        self.assertEqual(before, self.snapshot())

    def test_search_chronology_bounds_and_invalid_stored_times(self):
        early = self.add(time='2026-02-28T23:59:59.999999Z')
        first = self.add(time='2026-03-01T00:00:00.000000Z')
        tied = self.add(time='2026-03-01T00:00:00.000000Z')
        next_us = self.add(time='2026-03-01T00:00:00.000001Z')
        upper = self.add(time='2026-03-01T00:00:01.000000Z')
        unknown = self.add(time='')
        bad = []
        for value in ('2026-02-30T00:00:00.000000Z', '2026-13-01T00:00:00.000000Z',
                      '2026-03-01T24:00:00.000000Z', '2026-03-01T00:60:00.000000Z',
                      '2026-03-01T00:00:60.000000Z', '0000-01-01T00:00:00.000000Z',
                      '2026-03-01T00:00:00Z', '2026-03-01T00:00:00.000000+00:00',
                      '2026-03-01T00:00:00.000000Z\x00hidden', 'zzzz'):
            identifier = self.add()
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute('UPDATE records SET time=? WHERE id=?', (value, identifier))
            bad.append(identifier)
        bounds = dict(since='2026-03-01T00:00:00.000000Z',
                      until='2026-03-01T00:00:01.000000Z')
        expected = sorted((first, tied)) + [next_us]
        ids = lambda result: [row['id'] for row in result]
        self.assertEqual(ids(adapter.search('needle', order='oldest', **bounds)), expected)
        self.assertEqual(ids(adapter.search('needle', order='newest', **bounds)),
                         [next_us] + sorted((first, tied), reverse=True))
        self.assertEqual(ids(adapter.search('needle', order='oldest', limit=1, offset=1, **bounds)),
                         expected[1:2])
        self.assertEqual(ids(adapter.search('needle', order='oldest')),
                         [early, *sorted((first, tied)), next_us, upper])
        self.assertEqual(set(ids(adapter.search('needle', limit=32))),
                         {early, first, tied, next_us, upper, unknown, *bad})
        self.assertEqual(set(ids(adapter.search('needle', limit=32, **bounds))), set(expected))
        self.assertEqual(ids(adapter.search('needle', since=bounds['since'], until=bounds['since'])), [])
        with adapter.open_archive(self.db) as conn:
            legacy = q.search(conn, 'needle', limit=32)
            explicit = q.search(conn, 'needle', limit=32, since=None, until=None, order='relevance')
            self.assertEqual(legacy, explicit)
            self.assertEqual([r['id'] for r in q.search(conn, 'needle', source='opencode',
                             kind='unknown', order='oldest', **bounds)], expected)

    def test_search_leap_day_and_relevance_order_are_distinct(self):
        first = self.add('needle ' * 10, time='2024-02-29T00:00:00.000000Z')
        second = self.add('needle evidence', time='2024-03-01T00:00:00.000000Z')
        ids = lambda result: [row['id'] for row in result]
        bounds = dict(since='2024-02-29T00:00:00.000000Z',
                      until='2024-03-01T00:00:00.000000Z')
        self.assertEqual(ids(adapter.search('needle', order='oldest', **bounds)), [first])
        self.assertEqual(ids(adapter.search('needle', order='oldest')), [first, second])
        self.assertEqual(ids(adapter.search('needle', order='newest')), [second, first])
        self.assertEqual(ids(adapter.search('needle')), [first, second])

    def test_chronological_mixed_case_ids_use_normalized_order_and_binary_ties(self):
        identifiers = ('a' * 64, 'B' * 64, 'b' * 64, 'A' * 64)
        for new_id in identifiers:
            old_id = self.add()
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute('UPDATE records SET id=? WHERE id=?', (new_id, old_id))
        ids = lambda order, offset: [r['id'] for r in
                                     adapter.search('needle', order=order, limit=1,
                                                    offset=offset)]
        oldest = [ids('oldest', n)[0] for n in range(4)]
        newest = [ids('newest', n)[0] for n in range(4)]
        self.assertEqual(oldest, ['A' * 64, 'a' * 64, 'B' * 64, 'b' * 64])
        self.assertEqual(newest, ['b' * 64, 'B' * 64, 'a' * 64, 'A' * 64])
        # Relevance order must keep its prior binary tie-breaker unchanged.
        self.assertEqual([r['id'] for r in adapter.search('needle')],
                         ['b' * 64, 'a' * 64, 'B' * 64, 'A' * 64])

    def test_search_date_validation_before_database_access(self):
        bad_dates = ('', '2026-03-01', '2026-03-01T00:00:00Z',
                     '2026-03-01T00:00:00.1Z', '2026-03-01T00:00:00.0000000Z',
                     '2026-03-01T00:00:00.000000+00:00', '2026-03-01t00:00:00.000000z',
                     '2026-02-29T00:00:00.000000Z', '2026-04-31T00:00:00.000000Z',
                     '2026-03-01T24:00:00.000000Z', '9999-12-31T24:00:00.000000Z',
                     '0000-01-01T00:00:00.000000Z',
                     '2026-03-01T00:00:00.000000Z\n', 0, True, [])
        with patch.object(adapter, 'open_archive', side_effect=AssertionError('database access')):
            for key in ('since', 'until'):
                for value in bad_dates:
                    with self.subTest(key=key, value=value), self.assertRaises(adapter.ArchiveError):
                        adapter.search('needle', **{key: value})
            for value in ('asc', 'NEWEST', '', None, True, []):
                with self.subTest(order=value), self.assertRaises(adapter.ArchiveError):
                    adapter.search('needle', order=value)
            with self.assertRaises(adapter.ArchiveError):
                adapter.search('needle', since='2026-03-02T00:00:00.000000Z',
                               until='2026-03-01T00:00:00.000000Z')
        with adapter.open_archive(self.db) as conn:
            for value in bad_dates:
                with self.subTest(query_date=value), self.assertRaises(ValueError):
                    q.search(conn, '', since=value)
            for value in ('asc', None, []):
                with self.subTest(query_order=value), self.assertRaises(ValueError):
                    q.search(conn, '', order=value)
            with self.assertRaises(ValueError):
                q.search(conn, '', since='2026-03-02T00:00:00.000000Z',
                         until='2026-03-01T00:00:00.000000Z')

    def test_search_only_passes_nondefault_window_options(self):
        self.add()
        original = q.search
        def legacy(conn, text, limit, snippet, offset):
            return original(conn, text, limit=limit, snippet=snippet, offset=offset)
        with patch.object(q, 'search', side_effect=legacy) as mock:
            adapter.search('needle')
            self.assertNotIn('since', mock.call_args.kwargs)
            self.assertNotIn('until', mock.call_args.kwargs)
            self.assertNotIn('order', mock.call_args.kwargs)
        with patch.object(q, 'search', wraps=original) as mock:
            adapter.search('needle', since='2026-01-01T00:00:00.000000Z', order='oldest')
            self.assertEqual(mock.call_args.kwargs['since'], '2026-01-01T00:00:00.000000Z')
            self.assertEqual(mock.call_args.kwargs['order'], 'oldest')
            self.assertNotIn('until', mock.call_args.kwargs)

    def test_search_pagination_rejects_invalid_arguments_before_database_access(self):
        with patch.object(adapter, 'open_archive', side_effect=AssertionError('database access')):
            for limit in (0, -1, True, False, 1.5, '1', None, adapter.MAX_RESULTS + 1, 2**100):
                with self.subTest(limit=limit), self.assertRaises(adapter.ArchiveError):
                    adapter.search('needle', limit=limit)
            for offset in (-1, True, False, 1.5, '1', None, adapter.MAX_OFFSET + 1, 2**100):
                with self.subTest(offset=offset), self.assertRaises(adapter.ArchiveError):
                    adapter.search('needle', offset=offset)

    def test_search_is_read_only_no_files_chmod_or_other_operations(self):
        self.add()
        before = self.snapshot()
        real_connect = sqlite3.connect
        with (patch.object(adapter.sqlite3, "connect", wraps=real_connect) as connect,
              patch("subprocess.Popen", side_effect=AssertionError("source app or sync"))):
            adapter.search("needle", self.db)
            self.assertEqual(connect.call_count, 1)
            for call in connect.call_args_list:
                self.assertEqual(call.args[0], self.db.resolve().as_uri() + "?mode=ro")
                self.assertTrue(call.kwargs["uri"])
        with adapter.open_archive(self.db) as conn:
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM records")
        self.assertEqual(before, self.snapshot())

    def test_missing_archive_or_parent_never_created(self):
        missing = self.root / "missing-parent" / "missing.sqlite3"
        before = self.snapshot()
        with self.assertRaises(adapter.ArchiveError):
            adapter.search("needle", missing)
        self.assertFalse(missing.parent.exists())
        self.assertEqual(before, self.snapshot())

    def test_schema_validation_rejects_application_version_columns_and_non_fts(self):
        schemas = [
            {"app": 0}, {"version": 42},
            {"schema": "CREATE TABLE records(id TEXT); CREATE TABLE records_fts(text TEXT);"},
            {"schema": q.SCHEMA.replace(
                "CREATE VIRTUAL TABLE records_fts USING fts5(text, content='records', content_rowid='rowid');",
                "CREATE TABLE records_fts(text TEXT);")},
        ]
        for index, options in enumerate(schemas):
            with self.subTest(options=options):
                path = self.root / f"invalid-{index}.sqlite3"
                self.make_db(path, **options)
                before = self.snapshot()
                with self.assertRaises(adapter.ArchiveError):
                    adapter.search("needle", path)
                self.assertEqual(before, self.snapshot())

    def test_invalid_file_and_symlink_refused_without_mutation(self):
        invalid = self.root / "not-an-archive.sqlite3"
        invalid.write_bytes(b"password=private-file-content")
        link = self.root / "archive-link.sqlite3"
        link.symlink_to(self.db)
        before = self.snapshot()
        for path in (invalid, link):
            with self.subTest(path=path), self.assertRaises(adapter.ArchiveError) as error:
                adapter.search("needle", path)
            self.assertNotIn("private-file-content", str(error.exception))
        self.assertEqual(before, self.snapshot())

    def test_wal_refused_without_sidecar_creation_or_ignoring_wal(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
        # Closing the writer checkpoints/removes its sidecars, but WAL mode stays.
        before = self.snapshot()
        with self.assertRaises(adapter.ArchiveError):
            adapter.search("needle", self.db)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(Path(str(self.db) + "-shm").exists())
        self.assertFalse(Path(str(self.db) + "-wal").exists())

    def test_redaction_of_text_and_all_provenance_before_truncation(self):
        secret = "sk-1234567890abcdefghijk"
        self.add("needle " + "x " * 270 + secret + " password=ordinary-private",
                 host="token=host-private", source="password=source-private",
                 session_id="api_key=session-private",
                 session_title="Bearer title-private")
        serialized = json.dumps(adapter.search("needle"))
        for value in (secret, secret[:12], "ordinary-private", "host-private",
                      "source-private", "session-private", "title-private"):
            self.assertNotIn(value, serialized)
        self.assertIn("[REDACTED]", serialized)
        # If a matching credential is highlighted by FTS, do not split redaction.
        self.add("needle " + secret)
        self.assertNotIn(secret[3:], json.dumps(adapter.search(secret)))

    def test_literal_fts_and_parameterized_search_no_injection(self):
        needle = self.add("needle only")
        self.add("hay only")
        boolean = self.add("needle OR hay")
        self.assertEqual({r["id"] for r in adapter.search("needle OR hay")}, {boolean})
        self.assertEqual(len(adapter.search("needle' OR 1=1 --")), 0)
        self.assertEqual(len(adapter.search('needle\"; DROP TABLE records; --')), 0)
        self.assertIn(needle, {r["id"] for r in adapter.search("needle")})
        self.assertEqual(adapter.search("absentword"), [])

    def test_snippet_and_provenance_limits(self):
        for index in range(12):
            self.add("needle " + "x\x1b\n" * 5000,
                     host="h" * 10000, session_title="t" * 10000,
                     session_id="s" * 10000)
        result = adapter.search("needle", limit=5)
        self.assertEqual(len(result), 5)
        for row in result:
            self.assertLessEqual(len(row["snippet"]), adapter.MAX_SNIPPET_CHARS)
            for key, limit in adapter.PROVENANCE_LIMITS.items():
                self.assertLessEqual(len(row[key]), limit)
        self.assertEqual(len(adapter.search("needle")), 12)

    def test_bad_inputs_rejected_before_any_database_access(self):
        with patch.object(adapter, "open_archive", side_effect=AssertionError("database access")):
            for text in ("", " \n ", "!?", "x" * 201, None, 123):
                with self.subTest(text=text), self.assertRaises(adapter.ArchiveError):
                    adapter.search(text)
        self.assertEqual(adapter.search("x" * 200), [])


if __name__ == "__main__":
    unittest.main()
