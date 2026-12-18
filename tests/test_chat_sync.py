"""Isolated stdlib tests: no network SSH, source history, or OpenCode imports."""
import hashlib
import subprocess
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ICHNA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ichna_testconfig  # noqa: F401  (fixture peer roster before runtime import)
sys.path.insert(0, str(ICHNA))
import query as q
import sync
import handoff


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(
            dir='/tmp/opencode' if Path('/tmp/opencode').is_dir() else None)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.a = q.connect_db(self.root / 'a.sqlite3')
        self.b = q.connect_db(self.root / 'b.sqlite3')
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)

    def put(self, conn, host, text='fixture', time=None):
        with conn:
            q.put_record(conn, dict(host=host, source='opencode', source_id='same-session:same-message',
                                   session_id='same-session', kind='user', text=text, time=time or q.now()))
        return sync.snapshot(conn)

    def test_two_way_idempotency_origin_and_backups(self):
        self.put(self.a, 'beta', 'laptop marker')
        self.put(self.b, 'alpha', 'desktop marker')
        def transport(peer, request):
            return sync.serve(self.b, self.root, peer, request)
        with patch.object(sync, 'ssh_request', side_effect=transport), patch.object(q, 'refresh', return_value=0) as refresh:
            first = sync.synchronize(self.a, self.root, 'beta', 'alpha')
            self.assertEqual(refresh.call_count, 2)
            second = sync.synchronize(self.a, self.root, 'beta', 'alpha')
        self.assertEqual(first['status'], 'complete')
        self.assertEqual(first['local_merge']['changed'], 1)
        self.assertEqual(second['local_merge']['changed'], 0)
        self.assertEqual(second['remote_merge']['changed'], 0)
        self.assertEqual({r['host'] for r in sync.snapshot(self.a)}, {'beta', 'alpha'})
        self.assertEqual(sync.snapshot(self.a), sync.snapshot(self.b))
        for side in ('local_merge', 'remote_merge'):
            path = Path(first[side]['backup'])
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            conn = sqlite3.connect(path)
            try:
                self.assertEqual(conn.execute('SELECT count(*) FROM records').fetchone()[0], 1)
            finally:
                conn.close()

    def test_two_way_override_keeps_origin_identity(self):
        for local, remote in [('beta', 'alpha'), ('alpha', 'beta')]:
            self.put(self.a, local, 'local')
            self.put(self.b, remote, 'remote')
            def transport(target, request):
                self.assertEqual(target, 'other@192.0.2.8')
                return sync.serve(self.b, self.root, remote, request)
            with patch.object(sync, 'ssh_request', side_effect=transport), patch.object(q, 'refresh', return_value=0):
                result = sync.synchronize(self.a, self.root, local, 'other@192.0.2.8')
                self.assertEqual(result['peer'], remote)
                self.assertEqual(sync.snapshot(self.a), sync.snapshot(self.b))
            with self.a, self.b:
                self.a.execute('DELETE FROM records')
                self.b.execute('DELETE FROM records')

    def test_owner_updates_stale_echo_and_forwarding(self):
        initial = self.put(self.a, 'beta')
        sync.merge(self.b, initial, 'beta', 'alpha')
        updated = self.put(self.a, 'beta', 'new content')
        sync.merge(self.b, updated, 'beta', 'alpha')
        self.assertEqual(sync.merge(self.b, initial, 'beta', 'alpha')['changed'], 0)
        self.assertEqual(sync.merge(self.a, initial, 'alpha', 'beta')['changed'], 0)
        forwarded = [dict(updated[0], text='untrusted forward', updated_at='2099-01-01T00:00:00.000000Z')]
        self.assertEqual(sync.merge(self.b, forwarded, 'other', 'alpha')['changed'], 0)
        self.assertEqual(sync.snapshot(self.b)[0]['text'], 'new content')

    def test_retention_unknown_and_no_echo_resurrection(self):
        old = self.put(self.a, 'beta', time='2000-01-01')
        self.assertEqual(old, [])
        with self.a:
            self.a.execute("UPDATE records SET time='' WHERE host='beta'")
        unknown = sync.snapshot(self.a)
        self.assertEqual(len(unknown), 1)
        self.assertEqual(sync.merge(self.b, unknown, 'beta', 'alpha')['changed'], 1)
        expired = [dict(unknown[0], time='2000-01-01T00:00:00.000000Z')]
        self.assertEqual(sync.merge(self.b, expired, 'beta', 'alpha')['changed'], 0)
        with self.a:
            self.a.execute('DELETE FROM records')
        self.assertEqual(sync.merge(self.a, unknown, 'alpha', 'beta')['changed'], 0)

    def test_malformed_atomic_no_backup_and_identity_collision(self):
        rows = self.put(self.a, 'beta')
        bad = [rows[0], dict(rows[0], id='wrong')]
        with self.assertRaises(q.IchnaError):
            sync.merge(self.b, bad, 'beta', 'alpha')
        self.assertEqual(sync.snapshot(self.b), [])
        self.assertEqual(list(self.root.glob('*pre-sync*')), [])

    def fake_ssh(self, hello, response=None, extra=''):
        real_popen = subprocess.Popen
        marker = self.root / 'sent'
        script = ('import sys,pathlib\n'
                  'sys.stdout.write(' + repr(json.dumps(hello) + '\n') + '); sys.stdout.flush()\n'
                  + extra + '\n'
                  'data=sys.stdin.buffer.read()\n'
                  'pathlib.Path(' + repr(str(marker)) + ').write_bytes(data)\n'
                  'sys.stdout.write(' + repr(json.dumps(response)) + ')\n')
        def launch(argv, **kwargs):
            self.assertIn('StrictHostKeyChecking=yes', argv)
            self.assertIn('UpdateHostKeys=no', argv)
            self.assertEqual(argv[-1], 'python3 ' + sync.REMOTE + ' --serve')
            return real_popen([sys.executable, '-c', script], **kwargs)
        return marker, patch.object(sync.subprocess, 'Popen', side_effect=launch)

    def test_aliases_overrides_handshake_and_bounded_output(self):
        for host, peer in [('beta', 'alpha'), ('alpha', 'beta')]:
            for target, destination in ((peer, peer), ('alice@192.0.2.8', 'alice@192.0.2.8'),
                                        ('other@gateway.example', 'other@gateway.example'),
                                        ('user@[2001:db8::1]', 'user@2001:db8::1'),
                                        ('alice@[::1]', 'alice@::1')):
                request = dict(sync.request_base(host), action='sync', records=[])
                response = dict(sync.request_base(peer), records=[], refreshed=0, merge={'changed': 0, 'backup': None})
                marker, transport = self.fake_ssh(sync.request_base(peer), response)
                with transport as launch:
                    self.assertEqual(sync.ssh_request(target, request), response)
                    self.assertEqual(launch.call_args.args[0][-2], destination)
                self.assertEqual(json.loads(marker.read_bytes()), request)
        request = dict(sync.request_base('beta'), action='sync', records=[{'private': 'secret'}])
        for hello in ([], dict(sync.request_base('beta')), {'protocol': True, 'host': 'alpha'}):
            marker = self.root / 'sent'
            marker.unlink(missing_ok=True)
            _, transport = self.fake_ssh(hello)
            with transport, self.assertRaises((q.IchnaError, ValueError)):
                sync.ssh_request('alpha', request)
            self.assertFalse(marker.exists())
        for extra in ("sys.stdout.write('x'*8192);sys.stdout.flush()", "sys.stderr.write('x'*8192);sys.stderr.flush()"):
            _, transport = self.fake_ssh(sync.request_base('alpha'), extra=extra)
            with transport, patch.object(sync, 'MAX_WIRE', 1024), patch.object(sync, 'MAX_STDERR', 1024):
                with self.assertRaises(q.IchnaError):
                    sync.ssh_request('alpha', request)

    @unittest.skipUnless(shutil.which('ssh'), 'ssh is not installed')
    def test_ipv6_destination_with_ssh_config_dump(self):
        request = dict(sync.request_base('beta'), action='sync', records=[])
        response = dict(sync.request_base('alpha'), records=[], refreshed=0, merge={'changed': 0, 'backup': None})
        _, transport = self.fake_ssh(sync.request_base('alpha'), response)
        with transport as launch:
            self.assertEqual(sync.ssh_request('alice@[::1]', request), response)
            destination = launch.call_args.args[0][-2]
        # -G only prints configuration; -F excludes user/system config and hooks.
        result = subprocess.run(['ssh', '-G', '-F', os.devnull, destination],
                                check=True, capture_output=True, text=True, timeout=5)
        self.assertIn('hostname ::1', result.stdout.splitlines())
        self.assertIn('user alice', result.stdout.splitlines())

    def test_offline_and_injection(self):
        for peer in ('alpha; touch /bad', '-oProxyCommand=x', 'u@a;id', 'u@a b',
                     'u@$(id)', 'u@a\n', 'u@999.1.1.1', 'u@-bad', 'u@a..b',
                     'u@[bad::ip]', 'u@::1', 'u@a/b', 'u@a:22', 'beta', 'u@a@b'):
            with patch.object(sync.subprocess, 'Popen') as launch, self.assertRaises(q.IchnaError):
                sync.ssh_request(peer, dict(sync.request_base('beta'), action='sync'))
            launch.assert_not_called()
        with patch.object(sync, 'ssh_request', side_effect=q.IchnaError('offline')), patch.object(q, 'refresh', return_value=0):
            with self.assertRaises(q.IchnaError):
                sync.synchronize(self.a, self.root, 'beta', 'alpha')

    def test_same_content_new_revision_blocks_stale_owner_and_repairs_sanitized(self):
        rows = self.put(self.a, 'beta', 'A')
        t1 = [dict(rows[0], updated_at='2090-01-01T00:00:00.000000Z')]
        t3 = [dict(t1[0], updated_at='2090-01-03T00:00:00.000000Z')]
        t2 = [dict(t1[0], text='B', updated_at='2090-01-02T00:00:00.000000Z')]
        sync.merge(self.b, t1, 'beta', 'alpha')
        result = sync.merge(self.b, t3, 'beta', 'alpha')
        self.assertEqual(result['changed'], 1)
        self.assertTrue(Path(result['backup']).exists())
        self.assertEqual(sync.merge(self.b, t2, 'beta', 'alpha')['changed'], 0)
        self.assertEqual(sync.snapshot(self.b)[0]['text'], 'A')
        with self.a:
            self.a.execute("UPDATE records SET updated_at=''")
        self.assertEqual(sync.merge(self.a, t3, 'alpha', 'beta')['changed'], 1)
        self.assertEqual(sync.snapshot(self.a)[0]['updated_at'], t3[0]['updated_at'])

    def test_remote_merge_failure_is_atomic_and_invalid_status_is_not_success(self):
        rows = self.put(self.a, 'beta')
        with patch.object(q, 'backup', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                sync.merge(self.b, rows, 'beta', 'alpha')
        self.assertEqual(sync.snapshot(self.b), [])
        with patch.object(q, 'refresh', return_value=0), patch.object(sync, 'ssh_request', return_value={'records': rows}):
            with self.assertRaises(q.IchnaError):
                sync.synchronize(self.a, self.root, 'beta', 'alpha')

    def test_sanitized_import_does_not_block_owner_revision(self):
        rows = self.put(self.a, 'beta', 'private original')
        obj = {k: rows[0][k] for k in q.COLUMNS}
        obj['text'] = '[REDACTED]'
        obj['metadata'] = json.loads(obj['metadata'])
        obj['memory_schema'] = q.SCHEMA_VERSION
        path = self.root / 'sanitized.jsonl'
        path.write_text(q.canonical(obj) + '\n')
        with self.b:
            q.import_jsonl(self.b, path)
        self.assertEqual(sync.snapshot(self.b)[0]['updated_at'], '')
        sync.merge(self.b, rows, 'beta', 'alpha')
        self.assertEqual(sync.snapshot(self.b)[0]['text'], 'private original')
        with self.a:
            self.a.execute('DELETE FROM records')
            q.import_jsonl(self.a, path)
        sync.merge(self.a, sync.snapshot(self.b), 'alpha', 'beta')
        self.assertEqual(sync.snapshot(self.a)[0]['text'], 'private original')

    def test_sync_never_imports_app_session(self):
        self.put(self.a, 'beta')
        with patch.object(q, 'refresh', return_value=0), patch.object(handoff, 'export_session') as export, patch.object(handoff, 'import_file') as imp:
            sync.serve(self.b, self.root, 'alpha', dict(sync.request_base('beta'), action='sync', records=sync.snapshot(self.a)))
            export.assert_not_called()
            imp.assert_not_called()

    def test_search_show_and_session_provenance_no_app_import(self):
        self.put(self.a, 'beta', 'laptop unique marker')
        rows = self.put(self.b, 'alpha', 'desktop unique marker')
        sync.merge(self.a, rows, 'alpha', 'beta')
        identifier = rows[0]['id']
        for options in (['--search', 'desktop unique'], ['--show', identifier],
                        ['--provenance', identifier], ['--session-from', identifier]):
            output = io.StringIO()
            with patch('sys.stdout', output), patch.object(handoff, 'import_file') as imp:
                self.assertEqual(q.main(['--db', str(self.root / 'a.sqlite3'), '--home', str(self.root), *options]), 0)
                imp.assert_not_called()
            self.assertIn('alpha', output.getvalue())
            self.assertIn('same-session', output.getvalue())
            if '--provenance' in options:
                self.assertNotIn('desktop unique marker', output.getvalue())
            if '--session-from' in options:
                self.assertNotIn('laptop unique marker', output.getvalue())

    def test_handoff_override_validation_and_failures(self):
        rows = self.put(self.a, 'alpha')
        transcript = {'info': {'id': 'same-session'}, 'messages': []}
        with patch.object(Path, 'home', return_value=self.root), patch.object(handoff.socket, 'gethostname', return_value='beta'):
            request = dict(sync.request_base('beta'), action='export-session', session_id='same-session')
            response = dict(sync.request_base('alpha'), transcript=transcript)
            _, transport = self.fake_ssh(sync.request_base('alpha'), response)
            marker, mismatch = self.fake_ssh(sync.request_base('beta'), response)
            marker.unlink(missing_ok=True)
            with mismatch, self.assertRaises(q.IchnaError):
                handoff.fetch_record(self.a, rows[0]['id'], 'other@192.0.2.8')
            self.assertFalse(marker.exists())
            with transport:
                path = handoff.fetch_record(self.a, rows[0]['id'], 'other@192.0.2.8')
            origin_path = Path(str(path) + '.origin.json')
            original = origin_path.read_bytes()
            raw = path.read_bytes()
            directory = self.root / 'project'
            directory.mkdir()
            for mode in ('missing', 'tampered', 'identity', 'symlink', 'permissions'):
                origin_path.write_bytes(original)
                origin_path.chmod(0o600)
                path.write_bytes(raw)
                if mode == 'missing':
                    origin_path.unlink()
                elif mode == 'tampered':
                    path.write_bytes(raw + b' ')
                elif mode == 'identity':
                    origin = json.loads(original)
                    origin['session_id'] = 'wrong'
                    origin_path.write_text(json.dumps(origin))
                elif mode == 'symlink':
                    origin_path.unlink()
                    origin_path.symlink_to(path)
                else:
                    origin_path.chmod(0o644)
                with patch.object(handoff.subprocess, 'run') as run:
                    with self.assertRaises((q.IchnaError, OSError)):
                        handoff.import_file(path, directory)
                    run.assert_not_called()
                if origin_path.is_symlink():
                    origin_path.unlink()
            origin_path.write_bytes(original)
            origin_path.chmod(0o600)
            path.write_bytes(raw)
            for failure in ('nonzero', 'timeout'):
                receipt = Path(str(path) + '.import-attempt.json')
                receipt.unlink(missing_ok=True)
                with patch.object(handoff.subprocess, 'run') as run:
                    if failure == 'timeout':
                        run.side_effect = subprocess.TimeoutExpired('opencode', 120)
                    else:
                        run.return_value.returncode = 1
                    with self.assertRaises((q.IchnaError, subprocess.TimeoutExpired)):
                        handoff.import_file(path, directory)
                self.assertTrue(receipt.exists())
                self.assertEqual(receipt.stat().st_mode & 0o077, 0)
            with patch.object(sync.subprocess, 'Popen') as launch:
                with self.assertRaises(q.IchnaError):
                    handoff.fetch_record(self.a, rows[0]['id'], 'beta')
                launch.assert_not_called()

    def test_handoff_explicit_private_mapping_and_receipt(self):
        home = self.root / 'home'
        with patch.object(Path, 'home', return_value=home):
            path = home / '.local/share/ichna/handoffs/fixture.json'
            data = {'info': {'id': 'ses_fixture'}, 'messages': []}
            handoff.private_file(path, data)
            handoff.private_file(Path(str(path) + '.origin.json'), {
                'id': 'fixture', 'host': 'alpha', 'source': 'opencode',
                'session_id': 'ses_fixture', 'directory': '/fixture',
                'sha256': hashlib.sha256(handoff.transcript_bytes(data)).hexdigest()})
            directory = self.root / 'project'
            directory.mkdir()
            with patch.object(handoff.subprocess, 'run') as run:
                run.return_value.returncode = 0
                run.return_value.stdout = b'Imported ses_newfixture'
                self.assertEqual(handoff.import_file(path, directory), 'ses_fixture')
                self.assertEqual(run.call_args.args[0][-2:], ['--directory', str(directory)])
                with self.assertRaises(FileExistsError):
                    handoff.import_file(path, directory)
                self.assertEqual(run.call_count, 1)
        with self.assertRaises(q.IchnaError):
            handoff.export_session('bad; command')


if __name__ == '__main__':
    unittest.main()
