"""Subprocess integration tests; all chats, homes, executables and peers are fixtures.

Run with: python3 -m unittest discover -s tests -p test_chat_sync_integration.py
No production modules are imported into the test runner. Only hostname discovery
is replaced in the CLI worker; refresh, SQLite, serialization and sync are real.
"""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest


ICHNA = Path(__file__).resolve().parents[1]
RELATIVE_CHECKOUT = Path('ichna-runtime')
DATABASE = Path('.local/share/ichna/archive.sqlite3')

# Written into each fixture home's XDG config. Peers come from configuration, so
# a fresh install without a file is local-only.
CONFIG = '''[[peers]]
name = "beta"
transport = "ssh"
address = "beta"

[[peers]]
name = "alpha"
transport = "ssh"
address = "alpha"
'''

# Executed by a fresh interpreter, after HOME has been replaced, before query's
# default database path or hostname can be evaluated. The audit hook is a second
# network guard in addition to the fake-only PATH.
WORKER = r'''
import os
from pathlib import Path
import runpy
import socket
import sys

def no_network(event, args):
    if event in ('socket.connect', 'socket.connect_ex', 'socket.getaddrinfo',
                 'socket.bind', 'socket.__new__'):
        raise RuntimeError('network forbidden in integration fixture')
sys.addaudithook(no_network)
socket.gethostname = lambda: os.environ['FIXTURE_HOST']
module = Path.home() / 'ichna-runtime/sync.py'
sys.path.insert(0, str(module.parent))
runpy.run_path(str(module), run_name='__main__')
'''

# This is the only ssh on PATH. In normal mode it execs a real --serve worker;
# fault modes still run that server and alter only its serialized response.
SSH = r'''
import json
import os
from pathlib import Path
import subprocess
import sys

with open(os.environ['FIXTURE_SSH_LOG'], 'a') as log:
    log.write(json.dumps(sys.argv[1:]) + '\n')
mode = os.environ.get('FIXTURE_MODE', 'normal')
if mode == 'offline':
    sys.stderr.write(os.environ['FIXTURE_SECRET'])
    sys.exit(255)
if mode == 'wrong-hello':
    capture = Path(os.environ['FIXTURE_CAPTURE'])
    capture.write_bytes(b'')
    print(json.dumps({'protocol': 1, 'host': 'beta'}), flush=True)
    while True:
        chunk = os.read(sys.stdin.fileno(), 65536)
        if not chunk:
            break
        with capture.open('ab', buffering=0) as stream:
            stream.write(chunk)
    sys.exit(0)
env = dict(os.environ)
env['HOME'] = env['FIXTURE_REMOTE_HOME']
env['FIXTURE_HOST'] = 'alpha'
for name, suffix in [('XDG_DATA_HOME', '.local/share'),
                     ('XDG_CONFIG_HOME', '.config'), ('XDG_CACHE_HOME', '.cache')]:
    env[name] = str(Path(env['HOME']) / suffix)
argv = [sys.executable, env['FIXTURE_WORKER'], '--serve']
if mode == 'normal':
    os.execve(sys.executable, argv, env)
with subprocess.Popen(argv, env=env, stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as server:
    hello = server.stdout.readline()
    sys.stdout.buffer.write(hello)
    sys.stdout.buffer.flush()
    payload = sys.stdin.buffer.read()
    response, errors = server.communicate(payload, timeout=15)
    if server.returncode:
        sys.stderr.buffer.write(errors)
        sys.exit(server.returncode)
# The peer has really merged at this point. Its response is not confirmation
# until the initiator has validated the whole response and process exit status.
if mode == 'truncated':
    response = b'{"records":' + os.environ['FIXTURE_SECRET'].encode()
else:
    data = json.loads(response)
    if mode == 'wrong-response-host':
        data['host'] = 'beta'
    elif mode == 'bad-record':
        data['records'][-1]['id'] = 'invalid-' + os.environ['FIXTURE_SECRET']
    elif mode == 'bad-status':
        data['merge']['changed'] = True
    response = json.dumps(data).encode()
sys.stdout.buffer.write(response)
sys.stdout.buffer.flush()
sys.stderr.write(os.environ['FIXTURE_SECRET'])
sys.exit(255 if mode == 'exit-after-merge' else 0)
'''


class ChatSyncIntegrationTests(unittest.TestCase):
    def setUp(self):
        preferred = Path('/tmp/opencode')
        try:
            self.tmp = tempfile.TemporaryDirectory(
                prefix='chat-sync-integration-',
                dir=str(preferred) if preferred.is_dir() else None)
        except OSError:
            self.tmp = tempfile.TemporaryDirectory(prefix='chat-sync-integration-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.homes = {host: self.root / host for host in ('beta', 'alpha')}
        self.worker = self.root / 'worker.py'
        self.worker.write_text(WORKER)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.ssh_log = self.root / 'ssh-argv.jsonl'
        self.capture = self.root / 'unverified-payload'
        self.secret = 'PRIVATE-CHAT-FIXTURE-7e4b6d'
        self.markers = {host: self.secret + '-' + host for host in self.homes}
        self.timestamp = datetime.now(timezone.utc).isoformat()
        self.original_files = {}
        for host, home in self.homes.items():
            checkout = home / RELATIVE_CHECKOUT
            checkout.mkdir(parents=True)
            for name in ('sync.py', 'sync_cli.py', 'query.py', 'handoff.py',
                         'ichna_config.py', 'schema_validate.py', 'redact.py',
                         'atuin_redact.py', 'atuin_read.py', 'mnemai.py'):
                shutil.copyfile(ICHNA / name, checkout / name)
            # The source host discovers its shipped plugins by package path.
            shutil.copytree(ICHNA / 'plugins', checkout / 'plugins')
            # The configuration is schema-validated, so the checkout needs the
            # contract alongside the copied module.
            shutil.copytree(ICHNA / 'schema', checkout / 'schema')
            # A sync must not rewrite a Git snapshot or emit an explicit handoff.
            (checkout / 'ichna.jsonl').write_text('fixture export: leave untouched\n')
            # The peer roster is configuration, never a hardcoded default. Each
            # fixture home declares the two hosts so sync can allowlist them.
            config = home / '.config/ichna/ichna.toml'
            config.parent.mkdir(parents=True)
            config.write_text(CONFIG)
            self.make_sources(home, host)
            for path in home.rglob('*'):
                if path.is_file():
                    self.original_files[path] = path.read_bytes()
        self.executable('ssh', SSH)
        trap = "import sys\nraise SystemExit('unexpected application/git invocation')\n"
        for name in ('opencode', 'claude', 'git', 'scp', 'rsync'):
            self.executable(name, trap)

    def executable(self, name, body):
        path = self.bin / name
        path.write_text('#!' + sys.executable + '\n' + body)
        path.chmod(0o700)

    def make_sources(self, home, host):
        path = home / '.local/share/opencode/opencode.db'
        path.parent.mkdir(parents=True)
        conn = sqlite3.connect(path)
        try:
            conn.executescript('''
                CREATE TABLE session_v2 (id TEXT, title TEXT, directory TEXT, project_id TEXT);
                CREATE TABLE session_message (id TEXT, session_id TEXT, role TEXT,
                                              content TEXT, time_created TEXT, seq INTEGER);
            ''')
            conn.execute('INSERT INTO session_v2 VALUES (?,?,?,?)',
                         ('same-session', self.markers[host] + '-title', '/fixture', 'project'))
            # Larger than a pipe buffer: exercise concurrent wire reads/writes.
            text = self.markers[host] + '\n' + ('synthetic text only \u2603 ' * 5000)
            content = json.dumps([{'type': 'text', 'text': text},
                                  {'type': 'reasoning', 'text': 'EXCLUDED-REASONING'},
                                  {'type': 'tool_result', 'text': 'EXCLUDED-TOOL'}])
            conn.execute('INSERT INTO session_message VALUES (?,?,?,?,?,?)',
                         ('same-message', 'same-session', 'assistant', content, self.timestamp, 1))
            conn.commit()
        finally:
            conn.close()
        transcript = home / '.claude/projects/fixture/same-session.jsonl'
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({
            'type': 'user', 'uuid': 'same-message', 'sessionId': 'same-session',
            'timestamp': self.timestamp, 'cwd': '/fixture',
            'message': {'role': 'user', 'content': self.markers[host] + '-claude'},
        }) + '\n')

    def environment(self, host='beta', mode='normal'):
        home = self.homes[host]
        # Do not inherit application configuration, Python paths or the real HOME.
        return {
            'HOME': str(home), 'PATH': str(self.bin), 'LANG': 'C.UTF-8',
            'TMPDIR': str(self.root), 'PYTHONDONTWRITEBYTECODE': '1',
            'PYTHONNOUSERSITE': '1', 'PYTHONUTF8': '1',
            'XDG_DATA_HOME': str(home / '.local/share'),
            'XDG_CONFIG_HOME': str(home / '.config'),
            'XDG_CACHE_HOME': str(home / '.cache'),
            'FIXTURE_HOST': host, 'FIXTURE_MODE': mode,
            'FIXTURE_WORKER': str(self.worker),
            'FIXTURE_REMOTE_HOME': str(self.homes['alpha']),
            'FIXTURE_SSH_LOG': str(self.ssh_log),
            'FIXTURE_CAPTURE': str(self.capture), 'FIXTURE_SECRET': self.secret,
        }

    def cli(self, mode='normal', peer='alpha'):
        result = subprocess.run(
            [sys.executable, str(self.worker), '--peer', peer],
            cwd=self.homes['beta'], env=self.environment(mode=mode),
            capture_output=True, timeout=25)
        self.assert_public_output(result)
        return result

    def assert_public_output(self, result):
        for marker in (self.secret, 'EXCLUDED-REASONING', 'EXCLUDED-TOOL',
                       'synthetic text only'):
            self.assertNotIn(marker.encode(), result.stdout + result.stderr)
        self.assertNotIn(b'Traceback', result.stdout + result.stderr)

    def rows(self, host):
        path = self.homes[host] / DATABASE
        if not path.exists():
            return []
        conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute('SELECT * FROM records ORDER BY id')]
        finally:
            conn.close()

    def backups(self):
        return sorted(self.root.glob('*/.local/share/ichna/*.pre-sync-*.sqlite3'))

    def assert_no_exports_or_source_changes(self):
        for path, original in self.original_files.items():
            self.assertEqual(path.read_bytes(), original, str(path))
        for home in self.homes.values():
            # Every new persistent home file must be our database or its backup.
            for path in home.rglob('*'):
                if path.is_file() and path not in self.original_files:
                    self.assertEqual(path.parent, (home / DATABASE).parent, str(path))
                    self.assertTrue(path.name == 'archive.sqlite3' or
                                    path.name.startswith('archive.sqlite3.pre-sync-'), str(path))

    def frontend_cli(self, mode='normal'):
        # The child adapter discovers the synthetic host just like the --serve
        # fixture worker. The only ssh on PATH is the fake transport above.
        site = self.root / 'site'
        site.mkdir(exist_ok=True)
        (site / 'sitecustomize.py').write_text(
            "import os, socket, sys\n"
            "socket.gethostname = lambda: os.environ['FIXTURE_HOST']\n"
            "def no_network(event, args):\n"
            "    if event in ('socket.connect', 'socket.connect_ex', 'socket.getaddrinfo', 'socket.bind', 'socket.__new__'):\n"
            "        raise RuntimeError('network forbidden in integration fixture')\n"
            "sys.addaudithook(no_network)\n")
        env = self.environment(mode=mode)
        env['PYTHONPATH'] = str(site)
        frontend = ICHNA / 'ichna'
        result = subprocess.run([sys.executable, '-B', str(frontend), '--sync'],
                                cwd=self.homes['beta'], env=env,
                                capture_output=True, timeout=25)
        self.assert_public_output(result)
        return result

    def test_frontend_sync_full_fixture_and_retry_after_partial_failure(self):
        failed = self.frontend_cli(mode='truncated')
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn(b'alpha: incomplete', failed.stdout)
        self.assertIn(b'remote merge may already have completed', failed.stderr)
        self.assertEqual(len(self.rows('beta')), 2)
        self.assertEqual(len(self.rows('alpha')), 4)
        retry = self.frontend_cli()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn(b'alpha: complete', retry.stdout)
        self.assertEqual(self.rows('beta'), self.rows('alpha'))
        self.assertEqual(len(self.backups()), 2)
        self.assert_no_exports_or_source_changes()

    def test_two_way_cli_large_payload_idempotence_and_no_exports(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertEqual(status['status'], 'complete')
        self.assertEqual(status['local_merge']['changed'], 2)
        self.assertEqual(status['remote_merge']['changed'], 2)
        combined = self.rows('beta')
        self.assertEqual(combined, self.rows('alpha'))
        self.assertEqual(len(combined), 4)
        self.assertEqual({(row['host'], row['source']) for row in combined},
                         {(host, source) for host in self.homes for source in ('opencode', 'claude')})
        self.assertEqual(len({row['id'] for row in combined}), 4)
        for row in combined:
            self.assertIn(self.markers[row['host']], row['text'])
            self.assertEqual(row['session_id'], 'same-session')
            self.assertNotIn('EXCLUDED-', row['text'])
        backups = self.backups()
        self.assertEqual(len(backups), 2)
        for backup in backups:
            self.assertEqual(backup.stat().st_mode & 0o077, 0)
            with closing(sqlite3.connect(backup)) as conn:
                self.assertEqual(conn.execute('SELECT count(*) FROM records').fetchone()[0], 2)
        repeated = self.cli()
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        status = json.loads(repeated.stdout)
        for side in ('local_merge', 'remote_merge'):
            self.assertEqual(status[side], {'changed': 0, 'backup': None})
        self.assertEqual(self.rows('beta'), combined)
        self.assertEqual(self.rows('alpha'), combined)
        self.assertEqual(self.backups(), backups)
        self.assert_no_exports_or_source_changes()

    def test_documented_transport_overrides_still_verify_other_origin(self):
        for peer in ('alpha', 'fixture@192.0.2.10',
                     'fixture@desktop.example.invalid', 'fixture@[2001:db8::1]'):
            with self.subTest(peer=peer):
                result = self.cli(peer=peer)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)['peer'], 'alpha')
                argv = json.loads(self.ssh_log.read_text().splitlines()[-1])
                self.assertIn('BatchMode=yes', argv)
                self.assertIn('StrictHostKeyChecking=yes', argv)
                self.assertNotIn('StrictHostKeyChecking=no', argv)
                target = peer.replace('@[', '@').removesuffix(']') if '@[' in peer else peer
                self.assertIn(target, argv)
                self.assertIn('--serve', argv[-1])
        self.assert_no_exports_or_source_changes()

    def test_invalid_destination_never_launches_transport(self):
        for peer in ('beta', 'alpha; touch /bad', '-oProxyCommand=bad',
                     'fixture@host/path', 'fixture@999.999.999.999'):
            with self.subTest(peer=peer):
                result = self.cli(peer=peer)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.ssh_log.exists())
        self.assert_no_exports_or_source_changes()

    def test_offline_is_not_success_and_does_not_echo_remote_stderr(self):
        result = self.cli(mode='offline')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'')
        self.assertIn(b'NOT complete', result.stderr)
        self.assertEqual(len(self.rows('beta')), 2)  # refresh is additive
        self.assertEqual(self.rows('alpha'), [])
        self.assertEqual(self.backups(), [])
        self.assert_no_exports_or_source_changes()

    def test_wrong_hello_sends_no_private_request(self):
        result = self.cli(mode='wrong-hello', peer='fixture@192.0.2.10')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'')
        self.assertEqual(self.capture.read_bytes(), b'')
        self.assertEqual(len(self.rows('beta')), 2)
        self.assertEqual(self.rows('alpha'), [])
        self.assertEqual(self.backups(), [])
        self.assert_no_exports_or_source_changes()

    def failed_response_then_retry(self, mode):
        failed = self.cli(mode=mode)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(failed.stdout, b'')
        self.assertIn(b'NOT complete', failed.stderr)
        # Remote merge really happened, but no unconfirmed data reached local DB.
        self.assertEqual(len(self.rows('beta')), 2)
        self.assertEqual(len(self.rows('alpha')), 4)
        self.assertEqual(len(self.backups()), 1)
        retry = self.cli()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        status = json.loads(retry.stdout)
        self.assertEqual(status['local_merge']['changed'], 2)
        self.assertEqual(status['remote_merge'], {'changed': 0, 'backup': None})
        self.assertEqual(self.rows('beta'), self.rows('alpha'))
        self.assertEqual(len(self.backups()), 2)
        self.assert_no_exports_or_source_changes()

    def test_truncated_reply_after_remote_merge_is_retryable(self):
        self.failed_response_then_retry('truncated')

    def test_process_failure_after_remote_merge_is_retryable(self):
        self.failed_response_then_retry('exit-after-merge')

    def test_wrong_response_identity_is_not_confirmation(self):
        self.failed_response_then_retry('wrong-response-host')

    def test_malformed_last_record_cannot_partially_merge(self):
        self.failed_response_then_retry('bad-record')

    def test_boolean_merge_count_is_not_valid_status(self):
        self.failed_response_then_retry('bad-status')

    def test_server_rejects_whole_malformed_request_before_refresh(self):
        # Obtain a real wire row through the CLI's local refresh, not internals.
        self.assertNotEqual(self.cli(mode='offline').returncode, 0)
        valid = self.rows('beta')
        request = {'protocol': 1, 'host': 'beta', 'action': 'sync',
                   'records': valid + [dict(valid[-1], id='invalid-' + self.secret)]}
        result = subprocess.run(
            [sys.executable, str(self.worker), '--serve'],
            input=json.dumps(request).encode(), capture_output=True, timeout=20,
            cwd=self.homes['alpha'], env=self.environment('alpha'))
        self.assertNotEqual(result.returncode, 0)
        self.assert_public_output(result)
        self.assertEqual(json.loads(result.stdout), {'protocol': 1, 'host': 'alpha'})
        self.assertEqual(self.rows('alpha'), [])
        self.assertEqual(self.backups(), [])
        self.assert_no_exports_or_source_changes()


if __name__ == '__main__':
    unittest.main()
