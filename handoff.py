#!/usr/bin/env python3
"""Explicit one-time OpenCode session export, fetch and import helpers.

Handoff operations are separate from search and sync; they do not access
project files or modify the source application store."""
import argparse
import hashlib
import json
import stat
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import uuid

import query as q
import sync


def export_session(session_id):
    if not isinstance(session_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,199}', session_id):
        raise q.IchnaError('Invalid session ID')
    result = subprocess.run(['opencode', 'session', 'export', session_id],
                            capture_output=True, timeout=120)
    if result.returncode:
        raise q.IchnaError('OpenCode export failed; no import attempted')
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not isinstance(data.get('info'), dict) or not isinstance(data.get('messages'), list):
        raise q.IchnaError('Unsupported OpenCode export format')
    if data['info'].get('id') != session_id:
        raise q.IchnaError('Export identity mismatch')
    return data


def private_file(path, data):
    q.private_parent(path)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as out:
        out.write(q.canonical(data) + '\n')
        out.flush()
        os.fsync(out.fileno())


def transcript_bytes(data):
    return (q.canonical(data) + '\n').encode()


def validate_transcript(data, session_id):
    if (not isinstance(session_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,199}', session_id) or
            not isinstance(data, dict) or not isinstance(data.get('info'), dict) or
            data['info'].get('id') != session_id or not isinstance(data.get('messages'), list)):
        raise q.IchnaError('Export identity/format mismatch')


def fetch_record(conn, identifier, peer=None):
    row = conn.execute('SELECT * FROM records WHERE id=?', (identifier,)).fetchone()
    if row is None or row['source'] != 'opencode' or not row['session_id']:
        raise q.IchnaError('Choose an OpenCode record with a session ID')
    host = socket.gethostname()
    if row['host'] == host:
        if peer is not None:
            raise q.IchnaError('--peer is only for a remote record')
        data = export_session(row['session_id'])
    else:
        target = peer if peer is not None else row['host']
        sync.resolve_peer(target, host, row['host'])
        request = dict(sync.request_base(host), action='export-session', session_id=row['session_id'])
        data = sync.ssh_request(target, request, expected=row['host'])['transcript']
    validate_transcript(data, row['session_id'])
    target = Path.home() / '.local/share/ichna/handoffs' / (uuid.uuid4().hex + '.json')
    sidecar = Path(str(target) + '.origin.json')
    origin = {k: row[k] for k in ('id', 'host', 'source', 'session_id', 'directory')}
    origin['sha256'] = hashlib.sha256(transcript_bytes(data)).hexdigest()
    private_file(sidecar, origin)
    try:
        private_file(target, data)
    except Exception:
        sidecar.unlink(missing_ok=True)
        raise
    return target


def read_private(path):
    # O_NOFOLLOW plus fstat also covers a symlink swap between check and open.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as src:
        info = os.fstat(src.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise q.IchnaError('Handoff and origin must be private owned regular files')
        data = src.read(sync.MAX_WIRE + 1)
        if len(data) > sync.MAX_WIRE:
            raise q.IchnaError('Handoff exceeds safety limit')
        return data


def import_file(path, directory):
    # No URLs, no repo exports, no implicit destination mapping, no repeat imports.
    root = (Path.home() / '.local/share/ichna/handoffs').resolve()
    if path.is_symlink() or path.resolve().parent != root or not path.is_file():
        raise q.IchnaError('Import only a privately fetched handoff file')
    raw = read_private(path)
    origin = json.loads(read_private(Path(str(path) + '.origin.json')))
    fields = {'id', 'host', 'source', 'session_id', 'directory', 'sha256'}
    if (not isinstance(origin, dict) or set(origin) != fields or
            any(not isinstance(v, str) for v in origin.values()) or
            origin['host'] not in sync.PEERS or origin['source'] != 'opencode' or
            not origin['session_id'] or hashlib.sha256(raw).hexdigest() != origin['sha256']):
        raise q.IchnaError('Invalid handoff origin or digest')
    data = json.loads(raw)
    validate_transcript(data, origin['session_id'])
    if raw != transcript_bytes(data):
        raise q.IchnaError('Handoff is not canonical')
    if not directory.is_absolute() or not directory.is_dir():
        raise q.IchnaError('--directory must explicitly name an existing absolute local project directory')
    receipt = Path(str(path) + '.import-attempt.json')
    private_file(receipt, {'directory': str(directory), 'status': 'attempted; do not repeat blindly'})
    result = subprocess.run(['opencode', 'session', 'import', str(path), '--directory', str(directory)],
                            capture_output=True, timeout=120)
    if result.returncode:
        raise q.IchnaError('Import failed/uncertain; attempt receipt retained. Inspect OpenCode before retrying')
    # stdout is not an identity contract. Return provenance, not a resume claim.
    return origin['session_id']


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument('--fetch-record', metavar='ID', help='explicitly export/fetch the originating live session privately')
    group.add_argument('--import-file', type=Path, help='explicit one-time application import, separate from fetch')
    ap.add_argument('--directory', type=Path, help='required explicit destination project mapping for import')
    ap.add_argument('--peer', help='optional remote alias or username@address for --fetch-record')
    args = ap.parse_args(argv)
    if args.peer is not None and not args.fetch_record:
        ap.error('--peer requires --fetch-record')
    if bool(args.import_file) != bool(args.directory):
        ap.error('--directory is required only with --import-file')
    os.umask(0o077)
    try:
        if args.fetch_record:
            conn = q.connect_db()
            try:
                path = fetch_record(conn, args.fetch_record, args.peer)
            finally:
                conn.close()
            print('Private handoff saved (NOT imported):', path)
        else:
            sid = import_file(args.import_file.expanduser(), args.directory.expanduser())
            print('Import completed. This is a one-time branch, not session synchronization.')
            print('Expected source session ID:', sid)
            print('Verify the imported session ID via opencode session list in the destination directory before resuming.')
    except (q.IchnaError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        print('error:', str(exc) if isinstance(exc, q.IchnaError) else 'Handoff failed/uncertain; inspect locally before retrying', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
