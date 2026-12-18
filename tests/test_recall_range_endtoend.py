"""Offline range recall against real SQLite databases and the peer wire handler.

Run: python3 -B -m unittest discover -s tests -p test_recall_range_endtoend.py -v
"""
from contextlib import closing, redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ICHNA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ichna_testconfig  # noqa: F401  (fixture peer roster before runtime import)
sys.path.insert(0, str(ICHNA))
import recall

LOCAL, PEER = 'beta', 'alpha'
DAY = datetime(2026, 4, 3, tzinfo=timezone.utc)
START = int(DAY.timestamp()) * 10**9
END = START + 86400 * 10**9
SCHEMA = '''CREATE TABLE history (
    id TEXT PRIMARY KEY, timestamp INTEGER, duration INTEGER, exit INTEGER,
    command TEXT, cwd TEXT, session TEXT, hostname TEXT, deleted_at INTEGER)'''


class RangeEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir='/tmp/opencode' if Path('/tmp/opencode').is_dir() else None)))
        self.host = LOCAL
        self.reads = []
        self.requests = []
        self.old_peer = False
        self.expected = []
        q = recall.chat.q
        for host in (LOCAL, PEER):
            (self.root / host / '.local/share/atuin').mkdir(parents=True)
            with closing(sqlite3.connect(self.archive(host))) as chat, chat, \
                 closing(sqlite3.connect(self.atuin(host))) as shell, shell:
                chat.executescript(q.SCHEMA)
                chat.execute(f'PRAGMA application_id={q.APPLICATION_ID}')
                chat.execute(f'PRAGMA user_version={q.SCHEMA_VERSION}')
                shell.execute(SCHEMA)
                # Interleaved sources, every third ID synced to both peers.
                times = [START - 1000, START, *[START + i * 10**9 for i in range(1, 341)],
                         END - 1000, END]
                for i, stamp in enumerate(times):
                    source = 'chat' if i % 2 == 0 else 'atuin'
                    hosts = (LOCAL, PEER) if i % 3 == 0 else ((LOCAL,) if i % 3 == 1 else (PEER,))
                    # Put both sources on both sides of the inclusive date window.
                    entries = [(source, i + 1, stamp)]
                    if i in (0, 1, len(times) - 2, len(times) - 1):
                        other = 'atuin' if source == 'chat' else 'chat'
                        # Atuin gets 1 ns before midnight; chat stores microseconds.
                        entries.append((other, i + 1000, stamp))
                        entries = [(s, n, t + 999 if s == 'atuin' and t in (START - 1000, END - 1000)
                                    else t) for s, n, t in entries]
                    for source, n, stamp in entries:
                        edge = ' edgeprobe' if len(entries) == 2 else ''
                        ident = (q.stable_id('synthetic-origin', 'opencode', str(n))
                                 if source == 'chat' else f'{n:032x}')
                        if host == hosts[0]:
                            self.expected.append((stamp, source, ident, sorted(hosts)))
                        if host not in hosts:
                            continue
                        if source == 'chat':
                            iso = (DAY + timedelta(microseconds=(stamp - START) // 1000))
                            q.put_record(chat, dict(id=ident, host='synthetic-origin', source='opencode',
                                source_id=str(n), session_id='ses_SyntheticFixture',
                                time=iso.isoformat(timespec='microseconds').replace('+00:00', 'Z'),
                                text='rangetest' + edge))
                        else:
                            shell.execute('INSERT INTO history VALUES (?,?,?,?,?,?,?,?,?)',
                                          (ident, stamp, 1, 0, 'echo rangetest' + edge,
                                           '/fixture', 'f' * 32, 'synthetic-origin', None))

        self.addCleanup(time.tzset)
        self.enterContext(patch.dict(os.environ, {'TZ': 'UTC', 'HOME': str(self.root / LOCAL),
                                                 'ICHNA_CONFIG': str(ichna_testconfig.FIXTURE),
                                                 'OPENAI_API_KEY': 'synthetic-only'}, clear=True))
        time.tzset()
        open_archive = recall.chat.open_archive
        atuin_source = recall.atuin_read._source

        def chat_db(db_path=None):
            self.reads.append((self.host, 'chat'))
            return open_archive(self.archive(self.host))

        def shell_db(db_path, home, env):
            self.reads.append((self.host, 'atuin'))
            return atuin_source(None, self.root / self.host, {})

        self.enterContext(patch.object(recall.chat, 'open_archive', side_effect=chat_db))
        self.enterContext(patch.object(recall.atuin_read, '_source', side_effect=shell_db))
        self.enterContext(patch.object(recall.socket, 'gethostname', side_effect=lambda: self.host))
        self.enterContext(patch.object(recall.transport, 'exchange', side_effect=self.exchange))
        # Tripwires, not a fake model: quick must never reach HTTP or real SSH.
        self.http = self.enterContext(patch.object(recall.inference.urllib.request, 'build_opener',
                                                   side_effect=AssertionError('HTTP forbidden')))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('network forbidden')))
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('subprocess forbidden')))
        self.addCleanup(self.http.assert_not_called)

    def archive(self, host):
        return self.root / host / 'chat.sqlite3'

    def atuin(self, host):
        return self.root / host / '.local/share/atuin/history.db'

    def exchange(self, peer, host, payload, **timeouts):
        self.assertEqual((peer, host), (PEER, LOCAL))
        self.requests.append(payload.copy())
        proto = recall.transport.PROTOCOL
        wire = io.BytesIO(json.dumps(dict(protocol=proto, host=host, payload=payload)).encode())
        output = io.BytesIO()

        def handler(request):
            if self.old_peer and request['op'] == recall.FILTER_OP:
                raise ValueError('unsupported old peer operation')
            return recall.handle_request(request, peer)

        self.host = peer
        try:
            recall.transport.serve(peer, handler, stdin=wire, stdout=output)
        finally:
            self.host = host
        hello, response = output.getvalue().split(b'\n', 1)
        self.assertEqual(json.loads(hello), dict(protocol=proto, host=peer))
        return json.loads(response)

    def cli(self, *args, query='rangetest', success=True):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = recall.main(['--search', query, '--quick', *args])
        self.assertEqual(code, 0 if success else 1, err.getvalue())
        if not success:
            self.assertEqual(out.getvalue(), '')
            return
        self.assertEqual(err.getvalue().splitlines(), [recall.STATUS_SEARCHING, recall.STATUS_FINISHED])
        result = json.loads(out.getvalue())
        self.assertNotIn('inference', result)
        self.assertEqual(result['stage'], recall.STAGE)
        return result

    @staticmethod
    def rows(report):
        return [(r['source'], r['id'], r['querying_hosts']) for r in report['results']]

    def expected_rows(self, *, newest=False, edge=False):
        return [(s, ident, hosts) for stamp, s, ident, hosts in sorted(
            self.expected, key=lambda r: (-r[0] if newest else r[0], r[1], r[2]))
            if START <= stamp < END and (not edge or stamp in (START, END - 1000, END - 1))]

    def test_head_and_tail_page_past_128_unique_matches(self):
        for flag in ('--head', '--tail'):
            with self.subTest(flag=flag):
                self.requests.clear()
                expected = self.expected_rows(newest=flag == '--tail')[:297]
                found = []
                for page in (1, 2, 3, 4):
                    result = self.cli(flag, '297', '--from', '2026-04-03', '--to', '2026-04-03',
                                      '--page', str(page))
                    self.assertEqual(result['page'], page)
                    self.assertEqual(result['truncated'], page < 3, result['coverage'])
                    self.assertLessEqual(len(result['results']), 128)
                    if page <= 3:
                        self.assertEqual({c['status'] for c in result['coverage']}, {'ok'})
                    found.extend(self.rows(result))
                self.assertEqual(found, expected)
                self.assertEqual(len({(s, ident) for s, ident, _ in found}), 297)
                self.assertTrue(any(r['page'] > 1 for r in self.requests))
                self.assertEqual({r['op'] for r in self.requests}, {recall.FILTER_OP})

    def test_date_edges_without_order_and_source_selection_on_both_hosts(self):
        for option, source in (('chat', 'chat'), ('command', 'atuin')):
            with self.subTest(source=source):
                self.reads.clear()
                self.requests.clear()
                result = self.cli('--source', option, '--from', '2026-04-03', '--to', '2026-04-03',
                                  query='edgeprobe')
                self.assertCountEqual(self.rows(result), [r for r in self.expected_rows(edge=True)
                                                         if r[0] == source])
                self.assertEqual(self.reads, [(LOCAL, source), (PEER, source)])
                self.assertEqual([r['source'] for r in self.requests], [option])
                self.assertEqual({(r['source'], r['status']) for r in result['coverage']},
                                 {(s, 'ok' if s == source else 'skipped') for s in ('chat', 'atuin')})
                self.assertFalse(result['truncated'])

    def test_invalid_bounds_do_not_read_or_contact_peer(self):
        for flags in (('--head', '0'), ('--tail', '10001'), ('--page', '10001'),
                      ('--head', '1', '--tail', '1'), ('--from', '2026-04-31'),
                      ('--from', '2026-04-04', '--to', '2026-04-03')):
            with self.subTest(flags=flags):
                self.cli(*flags, success=False)
        self.assertEqual(self.reads, [])
        self.assertEqual(self.requests, [])

    def test_old_peer_reports_incomplete_without_retrying_unfiltered(self):
        self.old_peer = True
        result = self.cli('--tail', '10000', '--to', '2026-04-03', query='edgeprobe')
        # Upper-only date allows the just-before-midnight fixtures as well.
        accepted = [r for r in self.expected if r[0] in
                    (START - 1000, START - 1, START, END - 1000, END - 1) and LOCAL in r[3]]
        self.assertEqual(self.rows(result), [(s, ident, [LOCAL]) for stamp, s, ident, _ in
                                             sorted(accepted, key=lambda r: (-r[0], r[1], r[2]))])
        self.assertTrue(result['truncated'])
        self.assertEqual({c['status'] for c in result['coverage'] if c['host'] == PEER}, {'invalid'})
        self.assertCountEqual([r['source'] for r in self.requests], ['chat', 'command'])
        self.assertEqual({r['op'] for r in self.requests}, {recall.FILTER_OP})
        self.assertTrue(all(host == LOCAL for host, _ in self.reads))
