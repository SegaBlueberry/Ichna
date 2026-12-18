#!/usr/bin/env python3
"""Bounded record exchange over SSH for configured peers.

Synchronization merges snapshots additively; it does not copy a live database or
import an application session. Peer identities come from Ichna configuration."""
import argparse
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import selectors
import socket
import time
import sqlite3
import subprocess
import sys
import uuid

import ichna_config
import query as q

# Identity is separate from the transport address. A configured name resolves to
# its configured destination; with no configured roster the runtime is local-only.
PEERS = ichna_config.peer_names()
USER_RE = r'[A-Za-z_][A-Za-z0-9_-]{0,31}'
DNS_RE = r'[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?'
PEER_RE = re.compile(rf'(?:({"|".join(re.escape(p) for p in PEERS)})'
                     rf'|({USER_RE})@({DNS_RE}|\[[0-9A-Fa-f:.]+\]))\Z')
# Constant remote shell expression: the peer runs its configured runtime layout.
REMOTE = ichna_config.remote_script('sync.py')
RETENTION_DAYS = 180
PROTOCOL = 1
MAX_WIRE = 256 * 1024 * 1024
MAX_STDERR = 64 * 1024
HELLO_TIMEOUT = 15


def cutoff():
    return q.timestamp(datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS))


def snapshot(conn):
    # One SELECT is a consistent SQLite read snapshot, including all revisions.
    return [dict(r) for r in conn.execute(
        "SELECT * FROM records WHERE time='' OR time>=? ORDER BY id", (cutoff(),))]


def validate_rows(rows):
    if not isinstance(rows, list):
        raise q.IchnaError("Invalid private exchange")
    seen = set()
    for r in rows:
        if not isinstance(r, dict) or set(r) != set(q.COLUMNS + ("ingested_at", "updated_at")):
            raise q.IchnaError("Invalid exchange record fields")
        if any(not isinstance(r[k], str) for k in r if k != "seq"):
            raise q.IchnaError("Invalid exchange record types")
        if r['seq'] is not None and type(r['seq']) is not int:
            raise q.IchnaError("Invalid sequence")
        if (not r['host'] or not r['source'] or not r['source_id'] or not r['ingested_at'] or
                r['id'] != q.stable_id(r['host'], r['source'], r['source_id']) or r['id'] in seen):
            raise q.IchnaError("Invalid/colliding record identity")
        if any(r[k] and q.timestamp(r[k]) != r[k] for k in ('time', 'updated_at', 'ingested_at')):
            raise q.IchnaError("Invalid record timestamp")
        if not isinstance(json.loads(r['metadata']), dict):
            raise q.IchnaError("Invalid record metadata")
        seen.add(r['id'])
    return rows


def merge(conn, rows, sender, local_host):
    """Additive, origin-owned revisions. Never let an echo overwrite its own host.

    Only a direct owner can update an existing row, using a newer revision stamp.
    A known sanitized local import can be repaired from a peer's authoritative copy.
    Other forwarded rows can only fill gaps. No deletion propagation.
    """
    validate_rows(rows)  # all-or-nothing even if the last record is malformed
    boundary = cutoff()  # receiver also filters: old peers cannot undo retention
    conn.execute('BEGIN IMMEDIATE')
    saved = None
    changed = 0
    try:
        eligible = []
        for r in rows:
            if r['time'] and r['time'] < boundary:
                continue
            old = conn.execute('SELECT * FROM records WHERE id=?', (r['id'],)).fetchone()
            if old is not None:
                if (old['host'], old['source'], old['source_id']) != (r['host'], r['source'], r['source_id']):
                    raise q.IchnaError('Record identity conflict; nothing merged')
                # The origin owns its private row; only a marked sanitized import
                # may be repaired from an authoritative copy it previously sent.
                if r['host'] == local_host and old['updated_at'] == '' and r['updated_at']:
                    pass
                elif (r['host'] == local_host or r['host'] != sender or r['updated_at'] <= old['updated_at']):
                    continue
            elif r['host'] == local_host:
                # Do not resurrect this host's pruned/deleted rows from an echo.
                continue
            eligible.append(r)
        if eligible:
            path = Path(conn.execute('PRAGMA database_list').fetchone()[2])
            saved = path.with_name(path.name + '.pre-sync-' + uuid.uuid4().hex + '.sqlite3')
            reader = q.readonly(path)
            try:
                q.backup(reader, saved)
            finally:
                reader.close()
            names = q.COLUMNS + ('ingested_at', 'updated_at')
            updates = ','.join(k + '=excluded.' + k for k in names if k not in ('id', 'ingested_at'))
            for r in eligible:
                conn.execute(f"INSERT INTO records({','.join(names)}) VALUES({','.join('?' for _ in names)}) "
                             f"ON CONFLICT(id) DO UPDATE SET {updates}", [r[k] for k in names])
                changed += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {'changed': changed, 'backup': str(saved) if saved else None}


def _peer_roster():
    """Map allowlisted identities to normalized transport entries.

    A name present in ``PEERS`` without a configured entry uses itself as the
    address.
    """
    try:
        configured = {entry["name"]: entry for entry in ichna_config.roster()
                      if entry.get("name")}
    except Exception:
        configured = {}
    entries = {}
    for name in PEERS:
        entries[name] = configured.get(name) or dict(
            name=name, transport="ssh", address=name, user=None)
    return entries


def _validate_address(address):
    if address.startswith('['):
        try:
            ipaddress.IPv6Address(address[1:-1])
        except ValueError:
            raise q.IchnaError('Invalid IPv6 address') from None
    elif re.fullmatch(r'[0-9.]+', address):
        try:
            ipaddress.IPv4Address(address)
        except ValueError:
            raise q.IchnaError('Invalid IPv4 address') from None
    elif any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label)
             for label in address.split('.')):
        raise q.IchnaError('Invalid DNS address')


def _address_matches(entry, user, address):
    if str(entry.get("address") or "").lower() != address.lower():
        return False
    configured_user = entry.get("user")
    return configured_user is None or configured_user == user


def resolve_peer(peer, local_host, expected=None):
    """Map a peer selection to (identity, ssh target) without guessing identity.

    A configured name selects that identity and uses its configured destination.
    A literal ``user@address`` is accepted when it names exactly one configured
    peer. With a single remote peer it may name an alternate gateway for that
    peer.
    """
    if type(peer) is not str or local_host not in PEERS:
        raise q.IchnaError('Local hostname is not allowlisted')
    others = [name for name in PEERS if name != local_host]
    if not others:
        raise q.IchnaError('No peer is configured for this host')
    if expected is not None and expected not in others:
        raise q.IchnaError('Expected peer must be a configured origin host')
    roster = _peer_roster()
    if peer in others:
        identity, target = peer, ichna_config.peer_target(roster[peer])
    elif peer in PEERS:
        raise q.IchnaError('Choose another origin host')
    else:
        match = PEER_RE.fullmatch(peer)
        if match is None:
            raise q.IchnaError('Use a peer alias or username@IPv4/DNS/[IPv6]')
        user, address = match.group(2), match.group(3)
        _validate_address(address)
        matches = [name for name in others
                   if _address_matches(roster[name], user, address)]
        if len(matches) == 1:
            identity = matches[0]
        elif not matches and len(others) == 1:
            identity = others[0]  # one peer, so an alternate gateway is unambiguous
        else:
            raise q.IchnaError('Choose a configured peer')
        target = peer
    if expected is not None and identity != expected:
        raise q.IchnaError('Expected peer must match the selected origin host')
    return identity, target


def validate_response(response, expected, action):
    fields = {'protocol', 'host'}
    fields |= {'records', 'refreshed', 'merge'} if action == 'sync' else {'transcript'} if action == 'export-session' else set()
    if (not isinstance(response, dict) or set(response) != fields or
            type(response.get('protocol')) is not int or response['protocol'] != PROTOCOL or
            response.get('host') != expected):
        raise q.IchnaError('Peer/protocol mismatch; operation NOT confirmed')
    if action == 'sync':
        status = response['merge']
        if (not isinstance(status, dict) or set(status) != {'changed', 'backup'} or
                type(status['changed']) is not int or status['changed'] < 0 or
                not (status['backup'] is None or isinstance(status['backup'], str)) or
                type(response['refreshed']) is not int or response['refreshed'] < 0):
            raise q.IchnaError('Invalid peer status; operation NOT confirmed')
        validate_rows(response['records'])
    elif action == 'export-session':
        data = response['transcript']
        if (not isinstance(data, dict) or not isinstance(data.get('info'), dict) or
                not isinstance(data.get('messages'), list)):
            raise q.IchnaError('Invalid peer transcript')
    return response


def ssh_request(peer, request, expected=None):
    expected, target = resolve_peer(peer, request.get('host'), expected)
    if target.endswith(']'):
        # CLI IPv6 brackets are validation syntax, not part of ssh's hostname.
        username, address = target.split('@', 1)
        target = f'{username}@{address[1:-1]}'
    action = request.get('action')
    if action not in ('sync', 'export-session'):
        raise q.IchnaError('Unknown exchange action')
    payload = q.canonical(request).encode()
    if len(payload) > MAX_WIRE:
        raise q.IchnaError('Exchange exceeds safety limit')
    # One verified SSH connection: receive a non-private hostname hello BEFORE
    # writing even a session ID, then send the payload over that same connection.
    # Concurrent bounded reads/writes avoid pipe deadlocks and unbounded capture.
    argv = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
            '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no',
            target, 'python3 ' + REMOTE + ' --serve']
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    output, hello = bytearray(), bytearray()
    verified, sent, errors = False, 0, 0
    started = time.monotonic()
    try:
        with selectors.DefaultSelector() as selector:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                os.set_blocking(stream.fileno(), False)
            selector.register(proc.stdout, selectors.EVENT_READ)
            selector.register(proc.stderr, selectors.EVENT_READ)
            while selector.get_map():
                remaining = (120 if verified else HELLO_TIMEOUT) - (time.monotonic() - started)
                if remaining <= 0:
                    raise q.IchnaError('Peer exchange timed out; operation NOT confirmed')
                for key, _ in selector.select(min(remaining, 1)):
                    stream = key.fileobj
                    if stream is proc.stdin:
                        count = os.write(stream.fileno(), payload[sent:sent + 65536])
                        sent += count
                        if sent == len(payload):
                            selector.unregister(stream)
                            stream.close()
                        continue
                    chunk = os.read(stream.fileno(), 65536)
                    if not chunk:
                        selector.unregister(stream)
                        if stream is proc.stdout and not verified:
                            raise q.IchnaError('Peer did not verify its hostname')
                        continue
                    if stream is proc.stderr:
                        errors += len(chunk)
                        if errors > MAX_STDERR:
                            raise q.IchnaError('Peer error output exceeds safety limit')
                        continue
                    if not verified:
                        hello.extend(chunk)
                        if len(hello) > 4096:
                            raise q.IchnaError('Invalid peer handshake')
                        if b'\n' not in hello:
                            continue
                        line, rest = hello.split(b'\n', 1)
                        validate_response(json.loads(line), expected, 'hello')
                        if rest:
                            raise q.IchnaError('Unexpected data before request')
                        verified = True
                        selector.register(proc.stdin, selectors.EVENT_WRITE)
                    else:
                        if len(output) + len(chunk) > MAX_WIRE:
                            raise q.IchnaError('Peer output exceeds safety limit')
                        output.extend(chunk)
        if proc.wait(timeout=max(0.001, 120 - (time.monotonic() - started))) or sent != len(payload):
            raise q.IchnaError('Peer unavailable; operation NOT confirmed (remote may have merged)')
        return validate_response(json.loads(output), expected, action)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()


def request_base(host):
    return {'protocol': PROTOCOL, 'host': host}


def serve(conn, home, host, request):
    if (not isinstance(request, dict) or request.get('protocol') != PROTOCOL or
            request.get('host') not in PEERS or request.get('host') == host):
        raise q.IchnaError('Peer/protocol mismatch')
    action = request.get('action')
    if action == 'export-session':
        # Explicit handoff only. No OpenCode subprocess is reachable via sync/search.
        import handoff
        return dict(request_base(host), transcript=handoff.export_session(request.get('session_id')))
    if action != 'sync':
        raise q.IchnaError('Unknown exchange action')
    validate_rows(request.get('records'))
    with conn:
        refreshed = q.refresh(conn, home, host)
    merged = merge(conn, request['records'], request['host'], host)
    return dict(request_base(host), records=snapshot(conn), refreshed=refreshed, merge=merged)


def synchronize(conn, home, host, peer):
    expected, peer = resolve_peer(peer, host)
    with conn:
        refreshed = q.refresh(conn, home, host)
    request = dict(request_base(host), action='sync', records=snapshot(conn))
    response = ssh_request(peer, request)
    validate_response(response, expected, 'sync')
    merged = merge(conn, response['records'], expected, host)
    return {'status': 'complete', 'peer': expected, 'local_refreshed': refreshed,
            'local_merge': merged, 'remote_merge': response['merge'],
            'remote_refreshed': response['refreshed'], 'retention_days': RETENTION_DAYS}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--peer', help='configured peer name or username@IPv4/DNS/[IPv6]')
    ap.add_argument('--serve', action='store_true', help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.serve == bool(args.peer):
        ap.error('choose --peer (internal --serve is SSH protocol only)')
    os.umask(0o077)
    host = socket.gethostname()
    try:
        if host not in PEERS:
            raise q.IchnaError('Local hostname is not allowlisted')
        if args.serve and sys.stdin.isatty():
            raise q.IchnaError('Internal protocol requires a private pipe')
        conn = q.connect_db()
        try:
            if args.serve:
                sys.stdout.write(q.canonical(request_base(host)) + '\n')
                sys.stdout.flush()  # no private response until caller verifies identity
                data = sys.stdin.buffer.read(MAX_WIRE + 1)
                if len(data) > MAX_WIRE:
                    raise q.IchnaError('Exchange exceeds safety limit')
                result = serve(conn, Path.home(), host, json.loads(data))
                sys.stdout.write(q.canonical(result))  # captured by SSH caller, never display
            else:
                print(json.dumps(synchronize(conn, Path.home(), host, args.peer), indent=2))
        finally:
            conn.close()
    except (q.IchnaError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        # Never echo SSH/CLI/parser errors: they can contain private transcripts.
        print('error: exchange NOT complete; peer offline, invalid response, or local failure. '
              'Local refresh/remote merge may have completed; retry is safe. No sessions imported.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
