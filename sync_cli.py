#!/usr/bin/env python3
"""Bounded multi-peer CLI adapter for the SSH sync backend.

Without --peer, every other configured peer is selected. Repeated --peer options
select explicit destinations. The roster comes from Ichna configuration, and
sync.resolve_peer maps a name or unambiguous address to one identity.

Only peer identities and completion states appear in public output. Transport
addresses, exceptions, records and backup paths are not included."""
import argparse
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys

import query as q
import sync


SAFE_EXCEPTIONS = (q.IchnaError, OSError, sqlite3.Error, ValueError, TypeError,
                   KeyError, subprocess.SubprocessError)
PREVALIDATION_ERROR = 'error: invalid peer selection; no synchronization was attempted.'
INTERRUPTED = ('error: synchronization cancelled; local refresh/remote merge may already '
               'have occurred; retry is safe.')


class SelectionParser(argparse.ArgumentParser):
    """Do not let argparse echo destinations or other private arguments."""

    def error(self, message):
        raise q.IchnaError('Invalid command line')


def resolve_destinations(destinations, local_host):
    """Resolve and validate the complete selection without performing any I/O."""
    selected = destinations or [peer for peer in sync.PEERS if peer != local_host]
    if not 1 <= len(selected) <= 32:
        raise q.IchnaError('Invalid peer count')
    resolved = []
    identities = set()
    for destination in selected:
        expected, transport = sync.resolve_peer(destination, local_host)
        # resolve_peer owns identity verification. These checks keep this adapter's
        # public output allowlisted if the backend is extended in the future.
        if (not isinstance(expected, str) or expected == local_host or
                re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,127}', expected) is None or
                expected not in sync.PEERS or expected in identities):
            raise q.IchnaError('Duplicate or invalid peer identity')
        identities.add(expected)
        resolved.append((expected, transport))
    return resolved


def public_report(resolved):
    return {'status': 'incomplete',
            'peers': [{'peer': expected, 'status': 'incomplete'}
                      for expected, _ in resolved]}


def synchronize_all(conn, home, local_host, resolved, report):
    """Synchronize sequentially; one safe peer failure does not stop the rest."""
    for item, (expected, transport) in zip(report['peers'], resolved):
        try:
            result = sync.synchronize(conn, home, local_host, transport)
            if (not isinstance(result, dict) or result.get('status') != 'complete' or
                    result.get('peer') != expected):
                continue
        except SAFE_EXCEPTIONS:
            continue
        item['status'] = 'complete'


def interrupted():
    print(INTERRUPTED, file=sys.stderr)
    return 130


def main(argv=None):
    parser = SelectionParser(description=__doc__)
    parser.add_argument('--peer', dest='peers', action='append',
                        help='peer alias or username@IPv4/DNS/[IPv6]; repeatable')
    try:
        args = parser.parse_args(argv)
        os.umask(0o077)
        local_host = socket.gethostname()
        resolved = resolve_destinations(args.peers, local_host)
    except KeyboardInterrupt:
        return interrupted()
    except SAFE_EXCEPTIONS:
        # Selection and parser errors can contain user input: never print them.
        print(PREVALIDATION_ERROR, file=sys.stderr)
        return 2

    report = public_report(resolved)
    operational_failure = False
    try:
        conn = q.connect_db()
        try:
            synchronize_all(conn, Path.home(), local_host, resolved, report)
        finally:
            conn.close()
    except KeyboardInterrupt:
        return interrupted()
    except SAFE_EXCEPTIONS:
        # Includes connection/setup/close failures. Per-peer failures have already
        # been isolated by synchronize_all; no internal diagnostics are exposed.
        operational_failure = True

    if (not operational_failure and
            all(item['status'] == 'complete' for item in report['peers'])):
        report['status'] = 'complete'
    print(json.dumps(report, sort_keys=True, separators=(',', ':')))
    return 0 if report['status'] == 'complete' else 1


if __name__ == '__main__':
    sys.exit(main())
