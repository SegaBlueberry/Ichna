"""Synthetic SQLite only: never access live history, shell out, or use network."""
import contextlib
import io
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ICHNA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ICHNA))
import atuin_read as atuin


SCHEMA = '''CREATE TABLE history (
    id TEXT PRIMARY KEY, timestamp INTEGER, duration INTEGER, exit INTEGER,
    command TEXT, cwd TEXT, session TEXT, hostname TEXT, deleted_at INTEGER)'''
STAMP = 1_700_000_000_123_456_789


class AtuinReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(
            dir='/tmp/opencode' if Path('/tmp/opencode').is_dir() else None)
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.path = self.home / '.local/share/atuin/history.db'
        self.path.parent.mkdir(parents=True)
        self.writer = sqlite3.connect(self.path)
        self.addCleanup(self.writer.close)
        self.writer.execute(SCHEMA)
        self.writer.commit()
        self.kw = dict(home=self.home, env={}, queried_pc='fixture-pc')
        # Every reader call is dependency-injected. Any accidental network fails.
        for target in ('socket.socket', 'socket.create_connection'):
            p = patch(target, side_effect=AssertionError('network forbidden'))
            p.start()
            self.addCleanup(p.stop)

    def add(self, number=1, **changes):
        row = dict(id=f'{number:032x}', timestamp=STAMP + number, duration=12,
                   exit=0, command='echo fixture', cwd='/private/fixture',
                   session='private-session', hostname='recorded-host', deleted_at=None)
        row.update(changes)
        self.writer.execute('INSERT INTO history VALUES (?,?,?,?,?,?,?,?,?)',
                            tuple(row[key] for key in atuin.COLUMNS))
        return row

    def recent(self, **kwargs):
        return atuin.recent(**dict(self.kw, **kwargs))

    def search(self, text, **kwargs):
        return atuin.search(text, **dict(self.kw, **kwargs))

    def test_private_raw_boundary_provenance_integer_time(self):
        self.add(command='TOKEN=synthetic-secret echo fixture', duration=-1, exit=-2)
        self.writer.commit()
        row, = self.search('fixture')
        self.assertIn('synthetic-secret', row['command'])  # NO redaction claim.
        self.assertEqual(row['cwd'], '/private/fixture')
        self.assertEqual(row['session'], 'private-session')
        self.assertEqual(row['origin_host'], 'recorded-host')
        self.assertEqual(row['queried_pc'], 'fixture-pc')
        self.assertEqual(row['timestamp'], STAMP + 1)
        self.assertIs(type(row['timestamp']), int)
        self.assertIsNone(row['duration'])
        self.assertIsNone(row['exit'])
        self.assertEqual(row['id'], '0' * 31 + '1')

    def test_deleted_since_limit_and_deterministic_order(self):
        for n in range(1, 16):
            self.add(n, timestamp=STAMP)
        self.add(16, deleted_at=STAMP)
        self.writer.commit()
        rows = self.recent(since_ns=STAMP)
        self.assertEqual(len(rows), 15)
        self.assertEqual([r['id'] for r in rows], [f'{n:032x}' for n in range(1, 16)])
        self.assertEqual(self.recent(since_ns=STAMP + 2), [])

    def test_pagination_search_and_recent_are_deterministic_and_read_only(self):
        self.assertGreaterEqual(atuin.MAX_OFFSET, 32 * (10_000 - 1))
        for n in range(1, 71):
            self.add(n, timestamp=STAMP)
        self.add(71, timestamp=STAMP, command='unmatched')
        self.add(72, timestamp=STAMP + 1, deleted_at=STAMP)
        self.add(73, timestamp=STAMP - 1)
        self.writer.commit()
        before = self.path.read_bytes()
        files = set(self.path.parent.iterdir())
        expected = [f'{n:032x}' for n in range(1, 71)]
        readers = ((lambda **kw: self.search('echo fixture', **kw), expected),
                   (self.recent, expected + [f'{71:032x}']))
        for read, matching in readers:
            with self.subTest(read=read):
                self.assertEqual([r['id'] for r in read(since_ns=STAMP)], matching[:32])
                pages = [read(since_ns=STAMP, limit=32, offset=offset)
                         for offset in (0, 32, 64)]
                self.assertEqual([len(page) for page in pages], [32, 32, len(matching) - 64])
                self.assertEqual([r['id'] for page in pages for r in page], matching)
                self.assertEqual([r['id'] for r in read(since_ns=STAMP, limit=1, offset=1)],
                                 matching[1:2])
                self.assertEqual(read(since_ns=STAMP, limit=1, offset=atuin.MAX_OFFSET), [])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(set(self.path.parent.iterdir()), files)

    def test_search_date_bounds_order_ties_and_paging(self):
        self.add(1, timestamp=STAMP - 1)
        self.add(2, timestamp=STAMP)
        self.add(3, timestamp=STAMP)
        self.add(4, timestamp=STAMP + 1)
        self.add(5, timestamp=STAMP + 2)
        self.add(6, timestamp=STAMP, deleted_at=STAMP)
        self.add(7, timestamp=STAMP, command='other')
        self.writer.commit()
        ids = lambda rows: [row['id'] for row in rows]
        fmt = lambda values: [f'{n:032x}' for n in values]
        window = dict(since_ns=STAMP, until_ns=STAMP + 2)
        self.assertEqual(ids(self.search('fixture', **window)), fmt([4, 2, 3]))
        self.assertEqual(ids(self.search('fixture', order='newest', **window)), fmt([4, 2, 3]))
        self.assertEqual(ids(self.search('fixture', order='oldest', **window)), fmt([2, 3, 4]))
        self.assertEqual(ids(self.search('fixture', order='oldest', limit=1, offset=1, **window)), fmt([3]))
        self.assertEqual(ids(self.search('fixture', until_ns=STAMP)), fmt([1]))
        self.assertEqual(ids(self.search('fixture', since_ns=STAMP + 2)), fmt([5]))
        self.assertEqual(self.search('fixture', since_ns=STAMP, until_ns=STAMP), [])
        self.assertEqual(ids(self.search('fixture')), fmt([5, 4, 2, 3, 1]))
        self.assertEqual(ids(self.recent()), fmt([5, 4, 2, 3, 7, 1]))

    def test_search_chronological_and_filtered_excludes_invalid_before_pagination(self):
        self.add(1, timestamp=STAMP)
        self.add(2, timestamp=STAMP + 1)
        for number, value in enumerate((None, -1, 1.5, 'invalid'), start=3):
            self.add(number, timestamp=value)
        self.writer.commit()
        self.assertEqual([r['id'] for r in self.search('fixture', order='oldest', limit=1)],
                         [f'{1:032x}'])
        self.assertEqual([r['id'] for r in self.search('fixture', order='oldest', limit=1, offset=1)],
                         [f'{2:032x}'])
        self.assertEqual([r['id'] for r in self.search('fixture', until_ns=STAMP + 1)],
                         [f'{1:032x}'])
        self.assertEqual([r['id'] for r in self.search('fixture', since_ns=STAMP)],
                         [f'{2:032x}', f'{1:032x}'])
        # Legacy unfiltered search and recent fail closed on invalid returned rows.
        with self.assertRaises(atuin.AtuinReadError):
            self.search('fixture')
        with self.assertRaises(atuin.AtuinReadError):
            self.recent()

    def test_mixed_case_ids_use_normalized_order_and_binary_ties(self):
        for number, (identifier, label) in enumerate((('a' * 32, 'lower-a'),
                                                       ('B' * 32, 'upper-b'),
                                                       ('b' * 32, 'lower-b'),
                                                       ('A' * 32, 'upper-a')), start=1):
            self.add(number, id=identifier, timestamp=STAMP, command='fixture ' + label)
        self.writer.commit()
        expected_commands = ['fixture upper-a', 'fixture lower-a',
                             'fixture upper-b', 'fixture lower-b']
        for order in ('oldest', 'newest'):
            rows = [self.search('fixture', order=order, limit=1, offset=n)[0]
                    for n in range(4)]
            self.assertEqual([r['command'] for r in rows], expected_commands)
            # Case collisions remain visible as duplicate normalized IDs to the
            # coordinator, including when split across separate pages.
            self.assertEqual([r['id'] for r in rows], ['a' * 32, 'a' * 32,
                                                      'b' * 32, 'b' * 32])
        legacy = ['fixture upper-a', 'fixture upper-b', 'fixture lower-a', 'fixture lower-b']
        self.assertEqual([r['command'] for r in self.search('fixture')], legacy)
        self.assertEqual([r['command'] for r in self.recent()], legacy)
        self.assertEqual([r['command'] for r in self.search('fixture', since_ns=STAMP)],
                         expected_commands)
        self.assertEqual([r['command'] for r in self.search('fixture', until_ns=STAMP + 1)],
                         expected_commands)

    def test_search_window_validation_before_source_access(self):
        with patch.object(atuin, '_source', side_effect=AssertionError('source access')):
            for key in ('since_ns', 'until_ns'):
                for value in (-1, True, False, 1.5, 2**63, '1', []):
                    with self.subTest(key=key, value=value), self.assertRaises(atuin.AtuinReadError):
                        self.search('fixture', **{key: value})
            for value in ('relevance', 'asc', 'NEWEST', '', True, []):
                with self.subTest(order=value), self.assertRaises(atuin.AtuinReadError):
                    self.search('fixture', order=value)
            with self.assertRaises(atuin.AtuinReadError):
                self.search('fixture', since_ns=STAMP + 1, until_ns=STAMP)

    def test_pagination_rejects_invalid_arguments_before_source_access(self):
        with patch.object(atuin, '_source', side_effect=AssertionError('source access')):
            for read in (lambda **kw: self.search('fixture', **kw), self.recent):
                for limit in (0, -1, True, False, 1.5, '1', None, atuin.MAX_RESULTS + 1, 2**100):
                    with self.subTest(limit=limit), self.assertRaises(atuin.AtuinReadError):
                        read(limit=limit)
                for offset in (-1, True, False, 1.5, '1', None, atuin.MAX_OFFSET + 1, 2**100):
                    with self.subTest(offset=offset), self.assertRaises(atuin.AtuinReadError):
                        read(offset=offset)

    def test_literal_matching_not_sql_or_like(self):
        self.add(command="echo 100% _literal ' OR 1=1 --")
        self.add(2, command='echo other')
        self.writer.commit()
        for text in ('100%', '_literal', "' OR 1=1 --"):
            self.assertEqual(len(self.search(text)), 1)
        self.assertEqual(self.search("' UNION SELECT"), [])
        self.assertEqual(self.search('ECHO'), [])
        self.assertEqual(self.search('echo missing'), [])

    def test_invalid_requests_safe_and_silent(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for value in ('', ' ', 'x' * 257, 'x ' * 9, None, 'x\x00y'):
                with self.assertRaises(atuin.AtuinReadError) as caught:
                    self.search(value)
                self.assertEqual(str(caught.exception),
                                 'Atuin history unavailable or request unsupported.')
            for value in (-1, True, 1.5, 2**63, 'private-input'):
                with self.assertRaises(atuin.AtuinReadError):
                    self.recent(since_ns=value)
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(err.getvalue(), '')

    def test_missing_bad_schema_and_view_fail_closed(self):
        for name, schema in (('missing', None), ('empty', 'CREATE TABLE wrong(x)'),
                             ('columns', 'CREATE TABLE history(id)'),
                             ('view', 'CREATE VIEW history AS SELECT 1 AS id')):
            path = self.home / name
            if schema:
                with contextlib.closing(sqlite3.connect(path)) as conn, conn:
                    conn.execute(schema)
            with self.assertRaises(atuin.AtuinReadError):
                self.recent(db_path=path)
        self.assertFalse((self.home / 'missing').exists())

    def test_invalid_record_ids_types_and_oversized_no_partial_secret(self):
        for changes in (dict(id='not-an-id'), dict(timestamp=1.5),
                        dict(timestamp=-1), dict(duration=1.5), dict(command=None),
                        dict(command='secret' * atuin.MAX_FIELD_BYTES),
                        dict(cwd='x' * (atuin.MAX_FIELD_BYTES + 1))):
            self.writer.execute('DELETE FROM history')
            self.add(**changes)
            self.writer.commit()
            with self.assertRaises(atuin.AtuinReadError) as caught:
                self.recent()
            self.assertNotIn('secret', str(caught.exception))

    def test_total_output_memory_bound(self):
        for n in range(10):
            self.add(n, command='x' * atuin.MAX_FIELD_BYTES)
        self.writer.commit()
        with self.assertRaises(atuin.AtuinReadError):
            self.recent()
        self.assertEqual(len(self.recent(limit=1, offset=1)), 1)
        with self.assertRaises(atuin.AtuinReadError):
            self.recent(limit=9, offset=1)

    def test_fixed_default_and_injection_and_overrides(self):
        self.add()
        self.writer.commit()
        self.assertEqual(len(self.recent()), 1)
        self.assertEqual(len(self.recent(db_path=self.path)), 1)
        for key in ('ATUIN_DB_PATH', 'ATUIN_CONFIG_DIR', 'ATUIN_CONFIG_PATH',
                    'XDG_DATA_HOME', 'XDG_CONFIG_HOME', 'HOME', 'ATUIN_DATABASE_PATH'):
            with self.assertRaises(atuin.AtuinReadError):
                self.recent(env={key: '/unsupported/private'})
        config = self.home / '.config/atuin/config.toml'
        config.parent.mkdir(parents=True)
        for content in ('db_path = "/unsupported/private"', 'db_path = 12',
                        '[broken', 'history_path = "/unsupported/private"'):
            config.write_text(content)
            with self.assertRaises(atuin.AtuinReadError):
                self.recent()
        config.write_text('db_path = "~/.local/share/atuin/history.db"\ninline_height = 20')
        self.assertEqual(len(self.recent()), 1)
        config.write_bytes(b'x' * (atuin.MAX_CONFIG_BYTES + 1))
        with self.assertRaises(atuin.AtuinReadError):
            self.recent()

    def test_readonly_uri_and_bounded_connection_timeout(self):
        self.add()
        self.writer.commit()
        connect = sqlite3.connect
        calls = []

        def capture(database, **kwargs):
            calls.append((database, kwargs))
            return connect(database, **kwargs)

        with patch.object(atuin.sqlite3, 'connect', side_effect=capture):
            self.recent()
        (uri, options), = calls
        self.assertEqual(uri, self.path.as_uri() + '?mode=ro')
        self.assertTrue(options['uri'])
        self.assertLessEqual(options['timeout'], 0.1)
        self.assertNotIn('immutable', uri)

    def test_corrupt_source_has_no_sensitive_error_payload(self):
        bad = self.home / 'synthetic-corrupt.db'
        bad.write_bytes(b'private-synthetic-payload-not-sqlite')
        with self.assertRaises(atuin.AtuinReadError) as caught:
            self.recent(db_path=bad)
        self.assertNotIn('private', str(caught.exception))
        self.assertNotIn(str(bad), str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def test_no_main_database_or_journal_mutation(self):
        self.add()
        self.writer.commit()
        before = self.path.read_bytes()
        files = set(self.path.parent.iterdir())
        self.search('fixture')
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(set(self.path.parent.iterdir()), files)
        with atuin._snapshot(self.path) as conn:
            self.assertEqual(conn.execute('PRAGMA query_only').fetchone()[0], 1)
            self.assertEqual(conn.execute('PRAGMA trusted_schema').fetchone()[0], 0)
            self.assertEqual(conn.execute('PRAGMA temp_store').fetchone()[0], 2)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("UPDATE history SET command='changed'")
        self.assertEqual(self.path.read_bytes(), before)

    def test_live_wal_committed_only_no_checkpoint(self):
        self.writer.execute('PRAGMA journal_mode=WAL')
        self.writer.execute('PRAGMA wal_autocheckpoint=0')
        self.add(1)
        self.writer.commit()
        main_before = self.path.read_bytes()
        wal = Path(str(self.path) + '-wal')
        wal_before = wal.read_bytes()
        self.add(2)  # Uncommitted writer must neither block nor leak.
        self.assertEqual([r['id'] for r in self.recent()], [f'{1:032x}'])
        self.assertEqual(self.path.read_bytes(), main_before)
        self.assertEqual(wal.read_bytes(), wal_before)
        self.writer.commit()
        self.assertEqual(len(self.recent()), 2)

    def test_concurrent_writer_does_not_change_open_snapshot(self):
        self.writer.execute('PRAGMA journal_mode=WAL')
        self.add()
        self.writer.commit()
        failures = []

        def write():
            try:
                with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
                    conn.execute('INSERT INTO history SELECT ?,timestamp+1,duration,exit,'
                                 'command,cwd,session,hostname,deleted_at FROM history',
                                 (f'{2:032x}',))
            except Exception as exc:
                failures.append(type(exc).__name__)

        with atuin._snapshot(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM history').fetchone()[0], 1)
            thread = threading.Thread(target=write)
            thread.start()
            thread.join(timeout=0.2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(conn.execute('SELECT count(*) FROM history').fetchone()[0], 1)
        self.assertEqual(len(self.recent()), 2)

    def test_exclusive_lock_bounded_safe_failure(self):
        self.writer.execute('BEGIN EXCLUSIVE')
        started = time.monotonic()
        with self.assertRaises(atuin.AtuinReadError):
            self.recent()
        self.assertLess(time.monotonic() - started, 1.5)
        self.writer.rollback()

    def test_time_and_progress_budget_safe_failures(self):
        self.add()
        self.writer.commit()
        with patch.object(atuin, 'TIME_BUDGET', 0):
            with self.assertRaises(atuin.AtuinReadError):
                self.recent()
        with patch.object(atuin, 'PROGRESS_INTERVAL', 1), patch.object(atuin, 'MAX_VM_STEPS', 0):
            with self.assertRaises(atuin.AtuinReadError):
                self.recent(limit=1, offset=atuin.MAX_OFFSET)

    def test_no_import_of_archive_helpers_or_execution_interfaces(self):
        source = (ICHNA / 'atuin_read.py').read_text()
        self.assertNotIn('import query', source)
        self.assertNotIn('subprocess', source)
        self.assertNotIn('socket', source)
        self.assertNotIn('q.DB', source)
        self.assertNotIn('immutable=', source)
        self.assertNotIn('__main__', source)


if __name__ == '__main__':
    unittest.main()
