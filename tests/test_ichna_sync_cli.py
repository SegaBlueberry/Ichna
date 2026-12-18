"""Isolated tests for the bounded sync CLI adapter; never invoke real SSH."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch

ICHNA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ichna_testconfig  # noqa: F401  (fixture peer roster before runtime import)
sys.path.insert(0, str(ICHNA))
import query as q
import sync
import sync_cli


SECRET = 'PRIVATE-SYNC-CLI-FIXTURE-8f503c'


class SyncCliTests(unittest.TestCase):
    def setUp(self):
        self.home = Path('/fixture-home')
        self.conn = unittest.mock.MagicMock(name='connection')

    def invoke(self, argv, *, host='beta', peers=None, resolver=None,
               synchronizer=None, connect=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        patches = [
            patch.object(sync_cli.socket, 'gethostname', return_value=host),
            patch.object(sync_cli.q, 'connect_db',
                         side_effect=connect, return_value=self.conn) if connect else
            patch.object(sync_cli.q, 'connect_db', return_value=self.conn),
            patch.object(sync_cli.Path, 'home', return_value=self.home),
            patch.object(sync_cli.os, 'umask', return_value=0o022),
            patch.object(sync_cli.sync, 'synchronize',
                         side_effect=synchronizer, return_value={'status': 'complete', 'peer': 'alpha'}),
        ]
        if peers is not None:
            patches.append(patch.object(sync_cli.sync, 'PEERS', peers))
        if resolver is not None:
            patches.append(patch.object(sync_cli.sync, 'resolve_peer', side_effect=resolver))
        with contextlib.ExitStack() as stack:
            mocked = [stack.enter_context(item) for item in patches]
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = sync_cli.main(argv)
        connect_db, umask, synchronize = mocked[1], mocked[3], mocked[4]
        return code, stdout.getvalue(), stderr.getvalue(), connect_db, synchronize, umask

    def assert_prevalidation_failure(self, argv, **kwargs):
        result = self.invoke(argv, **kwargs)
        code, stdout, stderr, connect_db, synchronize, _ = result
        self.assertEqual(code, 2)
        self.assertEqual(stdout, '')
        self.assertEqual(stderr, sync_cli.PREVALIDATION_ERROR + '\n')
        connect_db.assert_not_called()
        synchronize.assert_not_called()
        self.conn.close.assert_not_called()
        self.assertNotIn(SECRET, stderr)
        self.assertNotIn('Traceback', stderr)

    def test_default_selects_other_allowlisted_host_and_opens_after_validation(self):
        code, stdout, stderr, connect_db, synchronize, umask = self.invoke([])
        self.assertEqual((code, stderr), (0, ''))
        self.assertEqual(json.loads(stdout), {
            'status': 'complete',
            'peers': [{'peer': 'alpha', 'status': 'complete'}],
        })
        self.assertEqual(set(json.loads(stdout)), {'status', 'peers'})
        umask.assert_called_once_with(0o077)
        connect_db.assert_called_once_with()
        synchronize.assert_called_once_with(
            self.conn, self.home, 'beta', 'alpha')
        self.conn.close.assert_called_once_with()

    def test_explicit_alias_and_override_emit_identity_not_destination(self):
        for destination in ('alpha', 'alice@192.0.2.44', 'other@gateway.example'):
            with self.subTest(destination=destination):
                code, stdout, stderr, _, synchronize, _ = self.invoke(['--peer', destination])
                self.assertEqual((code, stderr), (0, ''))
                self.assertEqual(json.loads(stdout)['peers'],
                                 [{'peer': 'alpha', 'status': 'complete'}])
                self.assertNotIn(destination if '@' in destination else SECRET, stdout)
                synchronize.assert_called_once_with(
                    self.conn, self.home, 'beta', destination)

    def test_more_than_two_aggregates_sequentially_and_continues_after_failure(self):
        peers = ('one', 'two', 'three', 'four')
        destinations = {'two': 'two@192.0.2.2', 'three': 'three', 'four': 'four'}
        events = []

        def resolve(destination, local_host):
            self.assertEqual(local_host, 'one')
            expected = destination.split('@', 1)[0]
            return expected, destinations[expected]

        def synchronize(conn, home, host, destination):
            events.append(destination)
            if destination == 'three':
                raise q.IchnaError(SECRET)
            return {'status': 'complete', 'peer': destination.split('@', 1)[0], 'private': SECRET}

        code, stdout, stderr, _, synchronize_mock, _ = self.invoke(
            [], host='one', peers=peers, resolver=resolve, synchronizer=synchronize)
        self.assertEqual((code, stderr), (1, ''))
        self.assertEqual(events, ['two@192.0.2.2', 'three', 'four'])
        self.assertEqual(synchronize_mock.call_count, 3)
        self.assertEqual(json.loads(stdout), {
            'status': 'incomplete',
            'peers': [
                {'peer': 'two', 'status': 'complete'},
                {'peer': 'three', 'status': 'incomplete'},
                {'peer': 'four', 'status': 'complete'},
            ],
        })
        self.assertLess(len(stdout), 1000)
        self.assertNotIn(SECRET, stdout)
        self.assertNotIn('two@192.0.2.2', stdout)

    def test_repeated_peer_order_and_partial_failure_are_preserved(self):
        peers = ('one', 'two', 'three')

        def resolve(destination, local_host):
            return destination, destination

        code, stdout, stderr, _, synchronize, _ = self.invoke(
            ['--peer', 'three', '--peer', 'two'], host='one', peers=peers,
            resolver=resolve, synchronizer=[OSError(SECRET), {'status': 'complete', 'peer': 'two'}])
        self.assertEqual((code, stderr), (1, ''))
        self.assertEqual([c.args[3] for c in synchronize.call_args_list], ['three', 'two'])
        self.assertEqual(json.loads(stdout), {
            'status': 'incomplete',
            'peers': [
                {'peer': 'three', 'status': 'incomplete'},
                {'peer': 'two', 'status': 'complete'},
            ],
        })
        self.assertNotIn(SECRET, stdout + stderr)

    def test_all_safe_peer_exceptions_are_isolated(self):
        failures = (q.IchnaError(SECRET), OSError(SECRET), sqlite3.Error(SECRET),
                    ValueError(SECRET), TypeError(SECRET), KeyError(SECRET),
                    subprocess.SubprocessError(SECRET))
        peers = tuple(['local'] + [f'peer{index}' for index in range(len(failures))])
        calls = []

        def resolve(destination, local_host):
            return destination, destination

        def synchronize(conn, home, host, destination):
            calls.append(destination)
            raise failures[len(calls) - 1]

        code, stdout, stderr, _, _, _ = self.invoke(
            [], host='local', peers=peers, resolver=resolve, synchronizer=synchronize)
        self.assertEqual((code, stderr), (1, ''))
        self.assertEqual(calls, list(peers[1:]))
        report = json.loads(stdout)
        self.assertEqual(report['status'], 'incomplete')
        self.assertTrue(all(p['status'] == 'incomplete' for p in report['peers']))
        self.assertNotIn(SECRET, stdout)

    def test_duplicate_resolved_identities_fail_before_any_write(self):
        self.assert_prevalidation_failure(
            ['--peer', 'alpha', '--peer', 'alice@192.0.2.44'])
        self.assert_prevalidation_failure(
            ['--peer', 'alpha', '--peer', 'alpha'])

    def test_invalid_later_selection_prevents_earlier_valid_sync(self):
        self.assert_prevalidation_failure(
            ['--peer', 'alpha', '--peer', 'user@bad;-' + SECRET])

    def test_local_unsupported_empty_and_malformed_selections(self):
        cases = [
            (['--peer', 'beta'], {}),
            ([], {'host': 'unsupported-' + SECRET}),
            ([], {'peers': ()}),
            ([], {'peers': ('beta',)}),
            (['--peer', 'user@999.1.1.1'], {}),
            (['--peer'], {}),
            (['--unknown', SECRET], {}),
        ]
        for argv, kwargs in cases:
            with self.subTest(argv=argv, kwargs=kwargs):
                self.assert_prevalidation_failure(argv, **kwargs)

    def test_default_rejects_duplicate_allowlist_identities_before_connect(self):
        self.assert_prevalidation_failure(
            [], peers=('beta', 'alpha', 'alpha'))

    def test_connection_and_setup_failures_have_bounded_json_and_close(self):
        code, stdout, stderr, _, synchronize, _ = self.invoke(
            [], connect=OSError(SECRET))
        self.assertEqual((code, stderr), (1, ''))
        self.assertEqual(json.loads(stdout), {
            'status': 'incomplete',
            'peers': [{'peer': 'alpha', 'status': 'incomplete'}],
        })
        synchronize.assert_not_called()
        self.assertNotIn(SECRET, stdout + stderr)

        with patch.object(sync_cli.Path, 'home', side_effect=OSError(SECRET)):
            # invoke's own Path.home patch is bypassed here.
            stdout, stderr = io.StringIO(), io.StringIO()
            with (patch.object(sync_cli.socket, 'gethostname', return_value='beta'),
                  patch.object(sync_cli.q, 'connect_db', return_value=self.conn),
                  patch.object(sync_cli.os, 'umask'),
                  patch.object(sync_cli.sync, 'synchronize') as synchronize,
                  contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
                code = sync_cli.main([])
        self.assertEqual((code, stderr.getvalue()), (1, ''))
        self.assertEqual(json.loads(stdout.getvalue())['status'], 'incomplete')
        synchronize.assert_not_called()
        self.conn.close.assert_called_once_with()

    def test_keyboard_interrupt_closes_db_and_returns_130_without_report(self):
        code, stdout, stderr, _, synchronize, _ = self.invoke(
            [], synchronizer=KeyboardInterrupt(SECRET))
        self.assertEqual(code, 130)
        self.assertEqual(stdout, '')
        self.assertEqual(stderr, sync_cli.INTERRUPTED + '\n')
        self.assertIn('local refresh/remote merge may already have occurred', stderr)
        self.assertNotIn(SECRET, stderr)
        synchronize.assert_called_once()
        self.conn.close.assert_called_once_with()

    def test_unconfirmed_or_mismatched_result_is_incomplete(self):
        for result in ({}, {'status': 'incomplete', 'peer': 'alpha'},
                       {'status': 'complete', 'peer': 'beta'}, None):
            with self.subTest(result=result):
                code, stdout, stderr, _, _, _ = self.invoke([], synchronizer=[result])
                self.assertEqual((code, stderr), (1, ''))
                self.assertEqual(json.loads(stdout)['peers'][0]['status'], 'incomplete')

    def test_private_sync_result_is_never_forwarded(self):
        private_result = {
            'status': 'complete', 'peer': 'alpha',
            'local_merge': {'backup': '/private/' + SECRET},
            'records': [{'text': SECRET}],
        }
        code, stdout, stderr, _, _, _ = self.invoke([], synchronizer=[private_result])
        self.assertEqual((code, stderr), (0, ''))
        self.assertNotIn(SECRET, stdout)
        self.assertNotIn('backup', stdout)
        self.assertNotIn('records', stdout)
        self.assertLess(len(stdout), 300)


class SyncCliDirectIntegrationTests(unittest.TestCase):
    """Run the real synchronize/merge path with only SSH transport replaced."""

    def test_cli_calls_real_sync_and_merges_remote_record(self):
        previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, previous_umask)
        with tempfile.TemporaryDirectory(
            dir='/tmp/opencode' if Path('/tmp/opencode').is_dir() else None
        ) as temporary:
            root = Path(temporary)
            local_path = root / 'local.sqlite3'
            local = q.connect_db(local_path)
            remote = q.connect_db(root / 'remote.sqlite3')
            self.addCleanup(remote.close)
            with remote:
                q.put_record(remote, dict(
                    host='alpha', source='opencode',
                    source_id='session:message', session_id='session', kind='user',
                    text='synthetic remote fixture', time=q.now()))

            def transport(peer, request):
                self.assertEqual(peer, 'alpha')
                return sync.serve(remote, root, peer, request)

            stdout, stderr = io.StringIO(), io.StringIO()
            with (patch.object(sync_cli.socket, 'gethostname', return_value='beta'),
                  patch.object(sync_cli.q, 'connect_db', return_value=local),
                  patch.object(sync_cli.Path, 'home', return_value=root),
                  patch.object(sync_cli.sync, 'ssh_request', side_effect=transport) as ssh,
                  patch.object(sync_cli.q, 'refresh', return_value=0),
                  contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
                code = sync_cli.main([])
            self.assertEqual((code, stderr.getvalue()), (0, ''))
            self.assertEqual(json.loads(stdout.getvalue()), {
                'status': 'complete',
                'peers': [{'peer': 'alpha', 'status': 'complete'}],
            })
            ssh.assert_called_once()
            # main owns and closes the injected local connection.
            check = sqlite3.connect(local_path)
            try:
                hosts = [row[0] for row in check.execute('SELECT host FROM records')]
            finally:
                check.close()
            self.assertEqual(hosts, ['alpha'])


if __name__ == '__main__':
    unittest.main()
