"""Offline recall protocol tests: synthetic local children only, no SSH or history."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ICHNA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ichna_testconfig  # noqa: F401  (fixture peer roster before runtime import)
sys.path.insert(0, str(ICHNA))
import recall_transport as transport
import sync


LOCAL = 'beta'
PEER = 'alpha'
PAYLOAD = {'op': 'fixture', 'token': 'synthetic-token'}
HELLO = {'protocol': transport.PROTOCOL, 'host': PEER}
OK = dict(HELLO, status='ok', data={'fixture': True})
ERROR = dict(HELLO, status='error', data=None)


def wire(value):
    return json.dumps(value).encode()


class RecallTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(
            dir='/tmp/opencode' if Path('/tmp/opencode').is_dir() else None)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.received = self.root / 'received'
        self.before_hello = self.root / 'before-hello'
        self.children = []
        self.argv = []
        self.addCleanup(self.reap)

    def reap(self):
        for proc in self.children:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=2)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()

    def factory(self, script):
        def start(argv, **kwargs):
            self.argv.append(argv)
            self.assertEqual(kwargs, dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, bufsize=0))
            # The supplied SSH argv is inspected only; it is NEVER executed.
            proc = subprocess.Popen([sys.executable, '-B', '-c', script], **kwargs)
            self.children.append(proc)
            return proc
        return start

    def child(self, hello=None, response=None, *, prefix='', after='', exit_code=0):
        hello = wire(HELLO) + b'\n' if hello is None else hello
        response = wire(OK) if response is None else response
        return self.factory(
            'import os,sys,time,select,pathlib\n' + prefix + '\n'
            # Test that not even the fixture token was written before hello.
            'ready=select.select([sys.stdin.buffer],[],[],0.03)[0]\n'
            'early=os.read(0,65536) if ready else b""\n'
            'pathlib.Path(' + repr(str(self.before_hello)) + ').write_bytes(early)\n'
            'sys.stdout.buffer.write(' + repr(hello) + ');sys.stdout.buffer.flush()\n'
            'data=sys.stdin.buffer.read()\n'
            'pathlib.Path(' + repr(str(self.received)) + ').write_bytes(early+data)\n'
            + after + '\n'
            'sys.stdout.buffer.write(' + repr(response) + ');sys.stdout.buffer.flush()\n'
            'sys.exit(' + repr(exit_code) + ')\n')

    def exchange(self, factory, **kwargs):
        return transport.exchange(PEER, LOCAL, PAYLOAD, popen_factory=factory,
                                  timeout=kwargs.pop('timeout', 3), **kwargs)

    def test_success_handshake_and_constant_ssh_command(self):
        self.assertEqual(self.exchange(self.child()), OK)
        self.assertEqual(self.before_hello.read_bytes(), b'')
        self.assertEqual(json.loads(self.received.read_bytes()),
                         {'protocol': transport.PROTOCOL, 'host': LOCAL, 'payload': PAYLOAD})
        argv, = self.argv
        self.assertEqual(argv[0:2], ['ssh', '-T'])
        for option in ('BatchMode=yes', 'StrictHostKeyChecking=yes',
                       'UpdateHostKeys=no', 'ForwardAgent=no', 'ClearAllForwardings=yes'):
            self.assertIn(option, argv)
        self.assertEqual(argv[-2:], [PEER, transport.REMOTE_COMMAND])
        self.assertNotIn('synthetic-token', ' '.join(argv))
        self.assertNotIn('sync.py', ' '.join(argv))
        self.assertTrue(all(proc.poll() is not None for proc in self.children))
        self.assertTrue(all(stream.closed for proc in self.children
                            for stream in (proc.stdin, proc.stdout, proc.stderr)))

    def test_aliases_and_overrides_follow_sync_identity_rules(self):
        for local, remote in ((LOCAL, PEER), (PEER, LOCAL)):
            for target, destination in ((remote, remote), ('user@192.0.2.1', 'user@192.0.2.1'),
                                        ('other@fixture.example', 'other@fixture.example'),
                                        ('user@[2001:db8::1]', 'user@2001:db8::1')):
                with self.subTest(local=local, target=target):
                    hello = {'protocol': transport.PROTOCOL, 'host': remote}
                    response = dict(hello, status='ok', data={})
                    factory = self.child(wire(hello) + b'\n', wire(response))
                    self.assertEqual(transport.exchange(target, local, {}, expected=remote,
                                                        popen_factory=factory, timeout=3), response)
                    self.assertEqual(self.argv[-1][-2], destination)

    def test_invalid_peers_fail_before_startup(self):
        for peer in ('beta', '-oProxyCommand=x', 'u@a;id', 'u@$(id)', 'u@a\n',
                     'u@a b', 'u@999.1.1.1', 'u@-bad', 'u@a..b', 'u@[bad::ip]',
                     'u@::1', 'u@a/b', 'u@a:22', 'u@a@b', '', None, []):
            factory = Mock()
            with self.subTest(peer=peer), self.assertRaises(transport.TransportError) as caught:
                transport.exchange(peer, LOCAL, {}, popen_factory=factory)
            self.assertEqual(caught.exception.code, 'peer')
            factory.assert_not_called()
        for kwargs in ({'local_host': 'unknown'}, {'expected': LOCAL}):
            factory = Mock()
            with self.assertRaises(transport.TransportError):
                transport.exchange(PEER, kwargs.pop('local_host', LOCAL), {},
                                   popen_factory=factory, **kwargs)
            factory.assert_not_called()

    def test_malformed_wrong_or_malicious_hello_sends_nothing(self):
        hellos = [wire(dict(HELLO, host=LOCAL)), wire(dict(HELLO, protocol=1)),
                  wire(dict(HELLO, protocol=True)), wire(dict(HELLO, extra='fixture')),
                  b'[]', b'null', b'not json', b'\xff',
                  b'{"protocol":"recall-v1","host":"alpha","host":"alpha"}',
                  wire(HELLO) + b'\n' + wire(OK)]
        for hello in hellos:
            self.received.unlink(missing_ok=True)
            factory = self.child(hello + b'\n')
            with self.subTest(hello=hello), patch.object(transport.os, 'write', wraps=transport.os.write) as write:
                with self.assertRaises(transport.TransportError):
                    self.exchange(factory)
                write.assert_not_called()  # no caller bytes at all, not just no full request
            self.assertEqual(self.before_hello.read_bytes(), b'')
            if self.received.exists():
                self.assertEqual(self.received.read_bytes(), b'')

    def test_missing_or_unterminated_hello(self):
        for script in ('pass', 'sys.stdout.write("{}");sys.stdout.flush()'):
            with self.assertRaises(transport.TransportError):
                self.exchange(self.factory('import sys\n' + script))
        with self.assertRaises(transport.TransportError) as caught:
            self.exchange(self.child(wire(HELLO)), hello_timeout=0.15)
        self.assertEqual(caught.exception.code, 'timeout')

    def test_hello_and_response_deadlines(self):
        for factory in (self.factory('import time;time.sleep(10)'),
                        self.child(after='time.sleep(10)')):
            with self.assertRaises(transport.TransportError) as caught:
                self.exchange(factory, timeout=0.25, hello_timeout=0.2)
            self.assertEqual(caught.exception.code, 'timeout')
            self.assertIsNotNone(self.children[-1].poll())
        # Closing both output pipes must not bypass the bounded process wait.
        factory = self.child(after='os.close(1);os.close(2);time.sleep(10)')
        with self.assertRaises(transport.TransportError) as caught:
            self.exchange(factory, timeout=0.25)
        self.assertEqual(caught.exception.code, 'timeout')

    def test_output_and_stderr_caps(self):
        cases = [('MAX_HELLO', 64, self.child(b'x' * 65)),
                 ('MAX_RESPONSE', 64, self.child(response=b'x' * 65)),
                 ('MAX_STDERR', 64, self.child(after='os.write(2,b"x"*65)'))]
        for name, cap, factory in cases:
            with self.subTest(cap=name), patch.object(transport, name, cap):
                with self.assertRaises(transport.TransportError) as caught:
                    self.exchange(factory)
                self.assertEqual(caught.exception.code, 'limit')

    def test_invalid_response_json_and_schema(self):
        values = [b'', b'not-json', b'\xff', wire([]), wire(dict(OK, host=LOCAL)),
                  wire(dict(OK, protocol=True)), wire(dict(OK, status='other')),
                  wire(dict(OK, data=[])), wire(dict(ERROR, data={})),
                  wire(dict(OK, extra=True)), wire(OK) + b'{}',
                  b'{"protocol":"recall-v1","host":"alpha","status":"ok",'
                  b'"data":{"x":NaN}}',
                  b'{"protocol":"recall-v1","host":"alpha","status":"ok",'
                  b'"data":{"x":1e999}}',
                  b'{"protocol":"recall-v1","host":"alpha","status":"ok",'
                  b'"data":{},"data":{}}']
        for response in values:
            with self.subTest(response=response), self.assertRaises(transport.TransportError):
                self.exchange(self.child(response=response))

    def test_request_json_validation_and_cap_before_startup(self):
        circular = {}
        circular['self'] = circular
        values = [None, [], {'bad': object()}, {'bad': float('nan')},
                  {'bad': float('inf')}, {1: 'integer-key'}, {'bad': (1, 2)}, circular]
        for value in values:
            factory = Mock()
            with self.subTest(value=type(value)), self.assertRaises(transport.TransportError):
                transport.exchange(PEER, LOCAL, value, popen_factory=factory)
            factory.assert_not_called()
        factory = Mock()
        with patch.object(transport, 'MAX_REQUEST', 16), self.assertRaises(transport.TransportError) as caught:
            transport.exchange(PEER, LOCAL, PAYLOAD, popen_factory=factory)
        self.assertEqual(caught.exception.code, 'limit')
        factory.assert_not_called()
        for timeout in (0, -1, float('inf'), float('nan'), True, '1', 10 ** 500):
            with self.assertRaises(transport.TransportError):
                transport.exchange(PEER, LOCAL, {}, timeout=timeout, popen_factory=factory)
        factory.assert_not_called()

    def test_errors_do_not_leak_diagnostics(self):
        private = 'synthetic-private-diagnostic'
        for factory in (Mock(side_effect=OSError(private)),
                        self.child(after='sys.stderr.write(' + repr(private) + ')', exit_code=2),
                        self.factory('import sys;sys.stderr.write(' + repr(private) + ');sys.exit(2)')):
            with patch('sys.stderr', new_callable=io.StringIO) as stderr:
                with self.assertRaises(transport.TransportError) as caught:
                    self.exchange(factory)
                self.assertNotIn(private, str(caught.exception))
                self.assertNotIn(private, repr(caught.exception))
                self.assertEqual(stderr.getvalue(), '')
        self.assertEqual(self.exchange(self.child(response=wire(ERROR))), ERROR)
        self.assertEqual(self.exchange(self.child(response=wire(ERROR), exit_code=1)), ERROR)
        with self.assertRaises(transport.TransportError):
            self.exchange(self.child(exit_code=1))

    def server(self, request, handler=None, host=PEER):
        stdin, stdout = io.BytesIO(request), io.BytesIO()
        handler = Mock(return_value={'fixture': True}) if handler is None else handler
        status = transport.serve(host, handler, stdin=stdin, stdout=stdout)
        hello, response = stdout.getvalue().split(b'\n', 1)
        return status, json.loads(hello), json.loads(response), handler

    def test_serve_flushes_hello_before_read_and_calls_handler_once(self):
        stdout = io.BytesIO()
        class Input(io.BytesIO):
            def read(inner, size=-1):
                self.assertTrue(stdout.getvalue().endswith(b'\n'))
                self.assertEqual(json.loads(stdout.getvalue()), HELLO)
                self.assertEqual(size, transport.MAX_REQUEST + 1)
                return super().read(size)
        request = dict(protocol=transport.PROTOCOL, host=LOCAL, payload=PAYLOAD)
        handler = Mock(return_value={'fixture': True})
        self.assertEqual(transport.serve(PEER, handler, stdin=Input(wire(request)), stdout=stdout), 0)
        handler.assert_called_once_with(PAYLOAD)
        self.assertEqual(json.loads(stdout.getvalue().split(b'\n', 1)[1]), OK)

    def test_serve_validates_requests_before_handler(self):
        request = dict(protocol=transport.PROTOCOL, host=LOCAL, payload=PAYLOAD)
        for raw in (b'bad', wire([]), wire(dict(request, protocol=1)),
                    wire(dict(request, host=PEER)), wire(dict(request, payload=[])),
                    wire(dict(request, action='sync')), wire(request) + b'{}',
                    b'x' * (transport.MAX_REQUEST + 1)):
            with self.subTest(request=raw[:80]):
                status, hello, response, handler = self.server(raw)
                self.assertEqual((status, hello, response), (1, HELLO, ERROR))
                handler.assert_not_called()

    def test_serve_generic_failure_schema_and_limits(self):
        request = wire(dict(protocol=transport.PROTOCOL, host=LOCAL, payload={}))
        for handler in (Mock(side_effect=RuntimeError('synthetic-private-diagnostic')),
                        Mock(return_value=[]), Mock(return_value={'bad': float('nan')}),
                        Mock(return_value={'large': 'x' * transport.MAX_RESPONSE})):
            with patch('sys.stderr', new_callable=io.StringIO) as stderr:
                status, hello, response, _ = self.server(request, handler)
                self.assertEqual((status, hello, response), (1, HELLO, ERROR))
                self.assertEqual(stderr.getvalue(), '')
        handler = Mock()
        with self.assertRaises(transport.TransportError):
            transport.serve('unknown', handler, stdin=io.BytesIO(), stdout=io.BytesIO())
        handler.assert_not_called()

    def test_full_synthetic_server_integration_no_sync_mutation(self):
        script = ('import sys\n'
                  'sys.path.insert(0,' + repr(str(ICHNA)) + ')\n'
                  'import recall_transport as t\n'
                  'sys.exit(t.serve("alpha", lambda payload: {"fixture": payload["op"]}))\n')
        with patch.object(sync, 'ssh_request', side_effect=AssertionError('must not sync')), \
                patch.object(sync, 'synchronize', side_effect=AssertionError('must not mutate')):
            self.assertEqual(self.exchange(self.factory(script)),
                             dict(HELLO, status='ok', data={'fixture': 'fixture'}))


if __name__ == '__main__':
    unittest.main()
