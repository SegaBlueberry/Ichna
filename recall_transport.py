"""Read-only recall wire protocol; no database access, refresh, sync, or fan-out.

API:
    exchange(peer, local_host, payload, *, expected=None, popen_factory=None,
             timeout=30, hello_timeout=15) -> response envelope
    serve(host, handler, *, stdin=None, stdout=None) -> exit status (0 or 1)

``payload`` and successful ``data`` are opaque JSON objects, interpreted by
recall.py, not this transport. The server must enforce a separate strict
disclosure policy: no raw command history may leave the trusted local boundary.
A handler must perform local read-only work only. Exactly one
request is made per connection. Wire objects have these exact fields:
    hello:    {"protocol": "recall-v1", "host": <origin hostname>}
    request:  {"protocol": "recall-v1", "host": <caller>, "payload": <object>}
    response: {"protocol": "recall-v1", "host": <peer>,
               "status": "ok" | "error", "data": <object> | null}
``error`` always has null data and conveys no remote diagnostics. Transport
failures raise TransportError with a fixed, non-private ``code`` and message.
Hello is newline-terminated; request and response are EOF-terminated UTF-8 JSON.
Request/response limits are 64 KiB each (including envelopes); hello is 4 KiB.
Stderr is discarded and capped at 64 KiB, never returned or logged.
The caller sends NO stdin bytes before checking hello on the same SSH process.
``popen_factory(argv, **kwargs)`` may replace Popen with a local synthetic child
with real binary pipes; production never puts payload or IDs in argv.
"""
import json
import math
import os
import selectors
import subprocess
import sys
import time

import sync
import ichna_config

PROTOCOL = 'recall-v1'
REMOTE_COMMAND = 'python3 -B ' + ichna_config.remote_script('recall.py') + ' --serve'
MAX_HELLO = 4096
MAX_REQUEST = 64 * 1024
MAX_RESPONSE = 2 * 1024 * 1024  # Paged redacted reports; requests remain 64 KiB.
MAX_STDERR = 64 * 1024
ERROR_CODES = frozenset(('peer', 'request', 'protocol', 'limit', 'timeout', 'unavailable'))


class TransportError(RuntimeError):
    """Safe to display: contains neither payload, address, nor subprocess output."""

    def __init__(self, code):
        self.code = code if code in ERROR_CODES else 'unavailable'
        super().__init__('Recall transport failed: ' + self.code)


def _encode(value, limit):
    try:
        data = json.dumps(value, ensure_ascii=True, allow_nan=False,
                          separators=(',', ':'), sort_keys=True).encode('utf-8')
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise TransportError('request') from None
    if len(data) > limit:
        raise TransportError('limit')
    return data


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def _constant(value):
    raise ValueError('non-finite JSON')


def _finite_float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError('non-finite JSON')
    return result


def _decode(data):
    try:
        return json.loads(data.decode('utf-8'), object_pairs_hook=_pairs,
                          parse_constant=_constant, parse_float=_finite_float)
    except (UnicodeError, ValueError, TypeError, RecursionError, OverflowError):
        raise TransportError('protocol') from None


def _base(host):
    return {'protocol': PROTOCOL, 'host': host}


def _identity(value, host, fields):
    if (not isinstance(value, dict) or set(value) != fields or
            value.get('protocol') != PROTOCOL or value.get('host') != host):
        raise TransportError('protocol')


def _response(value, host):
    _identity(value, host, {'protocol', 'host', 'status', 'data'})
    if not ((value['status'] == 'ok' and isinstance(value['data'], dict)) or
            (value['status'] == 'error' and value['data'] is None)):
        raise TransportError('protocol')
    return value


def _cleanup(proc):
    # Never let cleanup replace a safe error with private subprocess diagnostics.
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=1)
    except (OSError, subprocess.SubprocessError):
        pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            stream.close()
        except OSError:
            pass


def exchange(peer, local_host, payload, *, expected=None, popen_factory=None,
             timeout=30, hello_timeout=15):
    """Send one object to the other allowlisted origin, never sync --serve.

    Peer/override syntax and expected identity follow sync.resolve_peer exactly.
    Both timeouts must be positive finite seconds, at most one day; timeout
    covers the entire child lifetime, including hello, upload, response and exit. Remote ``error``
    is a valid response envelope; local/transport failures raise TransportError.
    """
    try:
        expected, target = sync.resolve_peer(peer, local_host, expected)
    except (sync.q.IchnaError, ValueError, TypeError):
        raise TransportError('peer') from None
    try:
        valid_timeouts = all(type(t) in (int, float) and math.isfinite(t) and
                             0 < t <= 86400 for t in (timeout, hello_timeout))
    except OverflowError:
        valid_timeouts = False
    if not isinstance(payload, dict) or not valid_timeouts:
        raise TransportError('request')
    # Roundtrip also rejects non-string keys / duplicate keys after JSON coercion.
    wire = _encode(dict(_base(local_host), payload=payload), MAX_REQUEST)
    if _decode(wire)['payload'] != payload:
        raise TransportError('request')
    if target.endswith(']'):
        username, address = target.split('@', 1)
        target = username + '@' + address[1:-1]
    argv = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
            '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no',
            '-o', 'ForwardAgent=no', '-o', 'ClearAllForwardings=yes',
            target, REMOTE_COMMAND]
    factory = subprocess.Popen if popen_factory is None else popen_factory
    proc = None
    try:
        started = time.monotonic()
        proc = factory(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, bufsize=0)
        deadline = started + timeout
        hello_deadline = min(deadline, started + hello_timeout)
        hello, output = bytearray(), bytearray()
        verified, sent, errors = False, 0, 0
        with selectors.DefaultSelector() as selector:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                os.set_blocking(stream.fileno(), False)
            selector.register(proc.stdout, selectors.EVENT_READ)
            selector.register(proc.stderr, selectors.EVENT_READ)
            while selector.get_map():
                remaining = (deadline if verified else hello_deadline) - time.monotonic()
                if remaining <= 0:
                    raise TransportError('timeout')
                for key, _ in selector.select(remaining):
                    stream = key.fileobj
                    if stream is proc.stdin:
                        try:
                            count = os.write(stream.fileno(), wire[sent:sent + 65536])
                        except BlockingIOError:
                            continue
                        sent += count
                        if sent == len(wire):
                            selector.unregister(stream)
                            stream.close()
                        continue
                    try:
                        chunk = os.read(stream.fileno(), 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(stream)
                        if stream is proc.stdout and not verified:
                            raise TransportError('protocol')
                        continue
                    if stream is proc.stderr:
                        errors += len(chunk)
                        if errors > MAX_STDERR:
                            raise TransportError('limit')
                        continue
                    if not verified:
                        hello.extend(chunk)
                        if len(hello) > MAX_HELLO:
                            raise TransportError('limit')
                        if b'\n' not in hello:
                            continue
                        line, rest = hello.split(b'\n', 1)
                        _identity(_decode(line), expected, {'protocol', 'host'})
                        if rest:
                            raise TransportError('protocol')
                        verified = True
                        selector.register(proc.stdin, selectors.EVENT_WRITE)
                    else:
                        if len(output) + len(chunk) > MAX_RESPONSE:
                            raise TransportError('limit')
                        output.extend(chunk)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransportError('timeout')
        returncode = proc.wait(timeout=remaining)
        if returncode not in (0, 1) or sent != len(wire):
            raise TransportError('unavailable')
        response = _response(_decode(output), expected)
        # serve() reports handler/protocol failure with exit 1 and a fixed error
        # envelope. Never accept success data from an unsuccessful process.
        if returncode != 0 and response['status'] != 'error':
            raise TransportError('unavailable')
        return response
    except subprocess.TimeoutExpired:
        raise TransportError('timeout') from None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        raise TransportError('unavailable') from None
    finally:
        if proc is not None:
            _cleanup(proc)


def serve(host, handler, *, stdin=None, stdout=None):
    """Serve one read-only handler on binary pipes; never opens a DB or fans out.

    Flush hello before reading stdin. Validate the other origin and bounded JSON
    before calling handler(payload). Return 0 on success, 1 on any failure; send
    only a fixed error envelope on failure (no exception messages or stderr).
    The embedding CLI must use this only for explicit --serve, not ordinary
    local queries. The handler is responsible for read-only query semantics.
    """
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout.buffer if stdout is None else stdout
    if host not in sync.PEERS or stdin.isatty() or stdout.isatty():
        raise TransportError('peer')
    try:
        stdout.write(_encode(_base(host), MAX_HELLO) + b'\n')
        stdout.flush()
        data = stdin.read(MAX_REQUEST + 1)
        if len(data) > MAX_REQUEST:
            raise TransportError('limit')
        request = _decode(data)
        others = {peer for peer in sync.PEERS if peer != host}
        if (not isinstance(request, dict) or
                set(request) != {'protocol', 'host', 'payload'} or
                request.get('protocol') != PROTOCOL or request.get('host') not in others):
            raise TransportError('protocol')
        if not isinstance(request['payload'], dict):
            raise TransportError('protocol')
        result = handler(request['payload'])
        if not isinstance(result, dict):
            raise TransportError('protocol')
        response = _encode(dict(_base(host), status='ok', data=result), MAX_RESPONSE)
        status = 0
    except Exception:
        # The caller gets no query, handler exception, path, or SQL diagnostics.
        response = _encode(dict(_base(host), status='error', data=None), MAX_RESPONSE)
        status = 1
    try:
        stdout.write(response)
        stdout.flush()
    except OSError:
        return 1
    return status
