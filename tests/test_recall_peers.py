"""Configured peer roster and N-peer fan-out: synthetic readers and peers only.

Run: python3 -B -m unittest discover -s tests -p test_recall_peers.py -v
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ICHNA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ICHNA))
import ichna_config
import recall
import sync


LOCAL = 'node-a'
PEERS = ('node-b', 'node-c', 'node-d')
HOSTS = (LOCAL, *PEERS)
SECRET = 'synthetic-private-value'


def local_chat(identifier):
    return dict(id=f'{identifier:064x}', host='archive.example', source='opencode',
                snippet='local evidence', session_id=None,
                time='2026-01-01T00:00:00.000000Z', kind='assistant')


def peer_chat(identifier, host, *, time='2026-01-01T00:00:00.000000Z'):
    return dict(id=f'{identifier:064x}', source='chat', recorded_hosts=['archive.example'],
                querying_hosts=[host], timestamp_ns=None, session_id=None,
                snippet='peer evidence', client='opencode', time=time)


def peer_report(host, results, *, statuses=None):
    statuses = statuses or {source: 'ok' for source in recall.SOURCES}
    return dict(schema_version=2, operation='search', results=results,
                coverage=[dict(host=host, source=source, status=statuses[source])
                          for source in recall.SOURCES],
                truncated=False, **recall.MESSAGES)


def envelope(host, data):
    return dict(protocol=recall.transport.PROTOCOL, host=host, status='ok', data=data)


def error_envelope(host):
    return dict(protocol=recall.transport.PROTOCOL, host=host, status='error', data=None)


class FanOutTests(unittest.TestCase):
    def setUp(self):
        self.hosts = self.enterContext(patch.object(recall, 'hosts', lambda: HOSTS))
        self.chat = self.enterContext(patch.object(recall.chat, 'search', return_value=[]))
        self.atuin = self.enterContext(patch.object(recall.atuin_read, 'search', return_value=[]))
        self.exchange = self.enterContext(patch.object(recall.transport, 'exchange'))

    def statuses(self, report):
        return {(e['host'], e['source']): e['status'] for e in report['coverage']}

    def test_every_configured_peer_is_searched_with_per_host_coverage(self):
        seen = []

        def exchange(peer, local, payload, **kwargs):
            seen.append(peer)
            return envelope(peer, peer_report(peer, [peer_chat(ord(peer[-1]), peer)]))

        self.exchange.side_effect = exchange
        self.chat.return_value = [local_chat(0xaa)]
        report = recall.search('git', host=LOCAL)
        self.assertEqual(sorted(seen), list(PEERS))
        self.assertEqual(len(report['coverage']), len(HOSTS) * len(recall.SOURCES))
        self.assertTrue(all(status == 'ok' for status in self.statuses(report).values()))
        provenance = {tuple(row['querying_hosts']) for row in report['results']}
        self.assertEqual(provenance, {(LOCAL,), *{(peer,) for peer in PEERS}})

    def test_one_failing_peer_does_not_lose_the_others(self):
        def exchange(peer, local, payload, **kwargs):
            if peer == 'node-c':
                raise RuntimeError(SECRET)
            return envelope(peer, peer_report(peer, [peer_chat(ord(peer[-1]), peer)]))

        self.exchange.side_effect = exchange
        report = recall.search('git', host=LOCAL)
        statuses = self.statuses(report)
        self.assertEqual(statuses['node-c', 'chat'], 'unavailable')
        self.assertEqual(statuses['node-c', 'atuin'], 'unavailable')
        for host in (LOCAL, 'node-b', 'node-d'):
            self.assertEqual(statuses[host, 'chat'], 'ok')
        # Non-filtered search signals incompleteness through coverage, not the
        # truncated flag; the surviving peers' results are all present.
        self.assertFalse(report['truncated'])
        self.assertNotIn(SECRET, recall._encode(report))

    def test_invalid_peer_report_is_isolated(self):
        def exchange(peer, local, payload, **kwargs):
            if peer == 'node-b':
                return envelope(peer, dict(peer_report(peer, []), schema_version=1))
            return envelope(peer, peer_report(peer, [peer_chat(ord(peer[-1]), peer)]))

        self.exchange.side_effect = exchange
        statuses = self.statuses(recall.search('git', host=LOCAL))
        self.assertEqual(statuses['node-b', 'chat'], 'invalid')
        self.assertEqual(statuses['node-c', 'chat'], 'ok')
        self.assertEqual(statuses['node-d', 'chat'], 'ok')

    def test_one_global_deadline_bounds_concurrent_peers(self):
        def exchange(peer, local, payload, **kwargs):
            time.sleep(kwargs.get('timeout', 1))
            raise TimeoutError

        self.exchange.side_effect = exchange
        with patch.object(ichna_config, 'deadline_seconds', return_value=1):
            started = time.monotonic()
            report = recall.search('git', host=LOCAL)
            elapsed = time.monotonic() - started
        # Concurrent fan-out: three peers share one ~1s budget, not three.
        self.assertLess(elapsed, 2.5)
        self.assertTrue(all(e['status'] == 'unavailable' for e in report['coverage']
                            if e['host'] != LOCAL))

    def test_duplicate_across_peers_merges_provenance(self):
        def exchange(peer, local, payload, **kwargs):
            if peer == 'node-b':
                return envelope(peer, peer_report(peer, [peer_chat(1, peer)]))
            if peer == 'node-c':
                return envelope(peer, peer_report(peer, [peer_chat(1, peer)]))
            return envelope(peer, peer_report(peer, []))

        self.exchange.side_effect = exchange
        report = recall.search('git', host=LOCAL)
        self.assertEqual(len(report['results']), 1)
        self.assertEqual(report['results'][0]['querying_hosts'], ['node-b', 'node-c'])


class FilteredConflictTests(unittest.TestCase):
    def setUp(self):
        self.hosts = self.enterContext(patch.object(recall, 'hosts', lambda: HOSTS))
        self.chat = self.enterContext(patch.object(recall.chat, 'search'))
        self.atuin = self.enterContext(patch.object(recall.atuin_read, 'search', return_value=[]))
        self.exchange = self.enterContext(patch.object(recall.transport, 'exchange'))
        self.state = {'host': LOCAL}

    def statuses(self, report):
        return {(e['host'], e['source']): e['status'] for e in report['coverage']}

    def install(self, datasets):
        def rows(host, source, offset, order, since, until):
            window = recall._window(order, None, None)
            pairs = []
            for raw in datasets.get((host, source), []):
                stamp = raw.get('time') if source == 'chat' else raw['timestamp']
                if source == 'chat' and (not stamp or len(stamp) != 27):
                    continue
                if (since is not None and stamp < since) or (until is not None and stamp >= until):
                    continue
                cooked = dict(raw, source=source, timestamp_ns=stamp)
                pairs.append((recall._time_key(cooked, window), raw))
            if order != 'relevance':
                pairs.sort(key=lambda pair: pair[0])
            selected = []
            for _, row in pairs[offset:offset + recall.PAGE_SIZE]:
                # The local reader path (chat.search -> _chat_items) reads
                # row['host']; the wire path reads recorded_hosts instead.
                selected.append(dict(row, host=row['recorded_hosts'][0])
                                if source == 'chat' else row)
            return selected

        self.atuin.side_effect = lambda q, queried_pc, order, since_ns, until_ns, offset=0: rows(
            queried_pc, 'atuin', offset, order, since_ns, until_ns)

        def search_chat(q, limit, order, since, until, offset=0):
            return rows(self.state['host'], 'chat', offset, order, since, until)

        self.chat.side_effect = search_chat

        def exchange(peer, local, payload, **kwargs):
            self.state['host'] = peer
            try:
                return envelope(peer, recall.handle_request(payload, peer))
            finally:
                self.state['host'] = LOCAL

        self.exchange.side_effect = exchange

    def test_conflicting_peer_is_excluded_without_losing_other_peers(self):
        self.install({
            (LOCAL, 'chat'): [peer_chat(1, LOCAL, time='2026-01-01T00:00:00.000001Z')],
            ('node-b', 'chat'): [peer_chat(1, 'node-b', time='2026-01-01T00:00:00.000009Z')],
            ('node-c', 'chat'): [peer_chat(2, 'node-c', time='2026-01-01T00:00:00.000002Z')],
        })
        report = recall.search('git', source='chat', head=2, host=LOCAL)
        statuses = self.statuses(report)
        self.assertEqual(statuses[LOCAL, 'chat'], 'ok')
        self.assertEqual(statuses['node-b', 'chat'], 'invalid')
        self.assertEqual(statuses['node-c', 'chat'], 'ok')
        self.assertEqual([(row['source'], int(row['id'], 16)) for row in report['results']],
                         [('chat', 1), ('chat', 2)])
        self.assertTrue(report['truncated'])


class ConfiguredRosterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(
            prefix='ichna-peers-',
            dir='/tmp/opencode' if Path('/tmp/opencode').is_dir() else None,
        )
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.addCleanup(ichna_config.reset)

    def configure(self, text):
        path = self.root / 'ichna.toml'
        path.write_text(text, encoding='utf-8')
        self.enterContext(patch.dict(os.environ, {'ICHNA_CONFIG': str(path)}))
        ichna_config.reset()
        return path

    def test_configured_names_addresses_and_deadline_reach_runtime_helpers(self):
        self.configure(
            '[[peers]]\nname = "node-a"\ntransport = "ssh"\naddress = "192.0.2.10"\n'
            '[[peers]]\nname = "node-b"\ntransport = "ssh"\naddress = "192.0.2.11"\n'
            'user = "alice"\n'
            '[[peers]]\nname = "node-c"\ntransport = "ssh"\naddress = "node-c.lan"\n'
            '[recall]\ndeadline_seconds = 7\n')
        self.assertEqual(ichna_config.peer_names(), ('node-a', 'node-b', 'node-c'))
        self.assertEqual(ichna_config.deadline_seconds(), 7)
        self.assertEqual(recall.hosts(), ('node-a', 'node-b', 'node-c'))
        self.assertEqual(recall.max_results(), 3 * recall.PAGE_SIZE * 2)
        roster = {peer['name']: peer for peer in ichna_config.roster()}
        self.assertEqual(ichna_config.peer_target(roster['node-b']), 'alice@192.0.2.11')
        self.assertEqual(ichna_config.peer_target(roster['node-a']), '192.0.2.10')

    def test_resolve_peer_maps_name_and_unambiguous_address_to_identity(self):
        self.configure(
            '[[peers]]\nname = "node-a"\ntransport = "ssh"\naddress = "192.0.2.10"\n'
            '[[peers]]\nname = "node-b"\ntransport = "ssh"\naddress = "192.0.2.11"\n'
            'user = "alice"\n'
            '[[peers]]\nname = "node-c"\ntransport = "ssh"\naddress = "node-c.lan"\n')
        with patch.object(sync, 'PEERS', ('node-a', 'node-b', 'node-c')):
            self.assertEqual(sync.resolve_peer('node-b', 'node-a'),
                             ('node-b', 'alice@192.0.2.11'))
            self.assertEqual(sync.resolve_peer('node-c', 'node-a'), ('node-c', 'node-c.lan'))
            self.assertEqual(sync.resolve_peer('alice@192.0.2.11', 'node-a'),
                             ('node-b', 'alice@192.0.2.11'))
            # An unambiguous literal address names one identity, but the raw
            # selected target is preserved as the ssh destination.
            self.assertEqual(sync.resolve_peer('bob@192.0.2.10', 'node-b'),
                             ('node-a', 'bob@192.0.2.10'))
            with self.assertRaises(sync.q.IchnaError):
                sync.resolve_peer('node-a', 'node-a')
            with self.assertRaises(sync.q.IchnaError):
                sync.resolve_peer('alice@198.51.100.9', 'node-a')

    def test_invalid_config_fails_closed(self):
        self.configure('[recall]\nmode = "auto"\n')
        with self.assertRaises(ichna_config.ConfigError):
            ichna_config.effective()


if __name__ == '__main__':
    unittest.main()
