"""End-to-end coordinator/inference tests using synthetic sources and HTTP only.

No production config file, credential, archive or peer is touched. The inference
provider is a synthetic in-memory ``ichna_config.inference`` patch, so the model
chain, endpoint and credential variable are exactly what each test sets.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch

ICHNA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ICHNA))
import recall
import ichna_config
import local_inference as inference

SECRET = 'synthetic-private-fixture'
LOCAL = 'beta'
PEER = 'alpha'
MODEL = 'qwen3-14b'
FALLBACK_MODEL = 'gpt-oss-20b'
ENDPOINT = 'http://192.0.2.4:4000/v1/chat/completions'
LOCAL_MODELS = (MODEL, FALLBACK_MODEL)


def provider_config(**overrides):
    config = {
        'provider': 'openai-compatible',
        'endpoint': ENDPOINT,
        'models': list(LOCAL_MODELS),
        'api_key_env': 'OPENAI_API_KEY',
        'allow_remote': False,
        'timeout_seconds': inference.TIMEOUT,
        'thinking_models': list(LOCAL_MODELS),
    }
    config.update(overrides)
    return config


def chat_row(text='chat evidence', index=1):
    return dict(id=f'{index:064x}', host='archive.example', source='opencode',
                session_id='ses_AbCd1234567890', time='2026-02-03T12:34:56Z',
                snippet=text)


def shell_row(text='git status', index=1):
    return dict(id=f'{index:032x}', timestamp=1730000000123456789,
                exit=0, command=text, cwd='/home/alice/project',
                session='f' * 32, origin_host='recorded.example')


def completion(indices, model=MODEL):
    return json.dumps({'model': model, 'choices': [{'finish_reason': 'stop',
        'message': {'role': 'assistant', 'content': json.dumps({'indices': indices})}}]}).encode()


class Response(io.BytesIO):
    status = 200

    def geturl(self):
        return ENDPOINT

    def read1(self, size=-1):
        return self.read(size)


class FakeOpener:
    def __init__(self, *outcomes, stderr=None):
        self.outcomes = list(outcomes)
        self.calls = []
        self.stderr = stderr
        self.status_at_open = []

    def open(self, request, timeout):
        self.calls.append((json.loads(request.data), timeout))
        if self.stderr is not None:
            self.status_at_open.append(self.stderr.getvalue())
        if not self.outcomes:
            raise AssertionError('unexpected network request')
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return Response(outcome)


class BytesStdin:
    def __init__(self, data):
        self.buffer = io.BytesIO(data)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.atuin = self.enterContext(patch.object(recall.atuin_read, 'search', return_value=[shell_row()]))
        self.chat = self.enterContext(patch.object(recall.chat, 'search', return_value=[chat_row()]))
        self.exchange = self.enterContext(patch.object(recall.transport, 'exchange',
                                                      side_effect=AssertionError('real SSH forbidden')))
        self.enterContext(patch.object(recall.socket, 'gethostname', return_value=LOCAL))
        self.enterContext(patch.dict(os.environ, {'OPENAI_API_KEY': 'synthetic-key'}, clear=True))
        self.enterContext(patch.object(recall, 'hosts', lambda: (LOCAL, PEER)))
        self.enterContext(patch.object(recall.ichna_config, 'inference',
                                       return_value=provider_config()))
        self.enterContext(patch.object(recall.ichna_config, 'recall_mode', return_value='ranked'))
        self.opener = FakeOpener(b'', completion([1, 0]))
        # Even unexpected network attempts stay in the fake client.
        self.build = self.enterContext(patch.object(inference.urllib.request, 'build_opener',
                                                     side_effect=lambda *a: self.opener))

    def cli(self, args, data=None):
        out, err = io.StringIO(), io.StringIO()
        self.opener.stderr = err
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if data is None:
                code = recall.main(args)
            else:
                with patch.object(sys, 'stdin', BytesStdin(data)):
                    code = recall.main(args)
        return code, out.getvalue(), err.getvalue()

    def chat_stdin(self, model, endpoint=ENDPOINT):
        data = json.dumps({'query': 'git', 'model': model, 'endpoint': endpoint}).encode()
        return self.cli(['--chat-stdin'], data)

    def requests(self):
        return [(body['model'], body['max_tokens']) for body, _ in self.opener.calls]

    def test_configured_route_is_the_identity_and_model_gate(self):
        self.assertEqual(recall._active_model_for(ENDPOINT, MODEL), MODEL)
        # A model outside the configured chain is a confirmed-remote route: it
        # ranks with the configured local chain rather than failing closed.
        self.assertIsNone(recall._active_model_for(ENDPOINT, 'gemini-3.5-flash-lite'))
        for endpoint, model in (('http://other.invalid/v1/chat/completions', MODEL),
                                (ENDPOINT + '/', MODEL), (ENDPOINT, None), (ENDPOINT, 5)):
            with self.subTest(endpoint=endpoint, model=model):
                with self.assertRaises(recall.UnsupportedChatRoute):
                    recall._active_model_for(endpoint, model)
        with patch.object(recall.ichna_config, 'inference', return_value=None):
            with self.assertRaises(recall.UnsupportedChatRoute):
                recall._active_model_for(ENDPOINT, MODEL)

    def test_provider_none_chat_route_is_unsupported_without_search_or_inference(self):
        with patch.object(recall.ichna_config, 'inference', return_value=None):
            self.assertEqual(self.chat_stdin(MODEL),
                             (1, '', recall.STATUS_UNSUPPORTED_ROUTE + '\n'))
        self.atuin.assert_not_called()
        self.chat.assert_not_called()
        self.build.assert_not_called()

    def test_chat_stdin_remote_keeps_warm_and_fallback(self):
        self.opener = FakeOpener(b'', OSError(SECRET), b'', completion([0], FALLBACK_MODEL))
        code, out, err = self.chat_stdin('gemini-3.5-flash-lite')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['inference']['selected_model'], FALLBACK_MODEL)
        self.assertEqual(self.requests(), [(MODEL, inference.WARM_TOKENS),
            (MODEL, inference.ANALYZE_TOKENS), (FALLBACK_MODEL, inference.WARM_TOKENS),
            (FALLBACK_MODEL, inference.ANALYZE_TOKENS)])
        self.assertNotIn(inference.STATUS_ACTIVE_CHAT, err)
        self.assertNotIn(SECRET, out + err)

    def test_chat_stdin_all_local_aliases_send_one_active_analysis_without_warming(self):
        for model in sorted(LOCAL_MODELS):
            with self.subTest(model=model):
                self.opener = FakeOpener(completion([1], model))
                code, out, err = self.chat_stdin(model)
                self.assertEqual(code, 0)
                report = json.loads(out)
                self.assertEqual(report['inference']['selected_model'], model)
                self.assertEqual([r['source'] for r in report['results']], ['atuin'])
                self.assertEqual([c['status'] for c in report['coverage']],
                                 ['ok', 'ok', 'unavailable', 'unavailable'])
                self.assertLessEqual(len(out.encode()), recall.MAX_OUTPUT_BYTES)
                self.assertEqual(self.requests(), [(model, inference.ANALYZE_TOKENS)])
                self.assertIn(inference.STATUS_ACTIVE_CHAT, self.opener.status_at_open[0])
                self.assertEqual(err.splitlines(), [recall.STATUS_SEARCHING,
                                                    inference.STATUS_ACTIVE_CHAT, recall.STATUS_FINISHED])

    def test_chat_stdin_local_timeout_bad_json_or_wrong_alias_never_switches_models(self):
        for outcome in (TimeoutError(SECRET), OSError(SECRET), SECRET.encode(), completion([0])):
            with self.subTest(outcome=outcome):
                self.opener = FakeOpener(outcome)
                code, out, err = self.chat_stdin(FALLBACK_MODEL)
                self.assertEqual((code, out), (1, ''))
                self.assertNotIn(SECRET, err)
                self.assertEqual(err.splitlines()[-1], recall.STATUS_FAILURE)
                self.assertEqual(self.requests(), [(FALLBACK_MODEL, inference.ANALYZE_TOKENS)])

    def test_chat_stdin_unknown_route_and_invalid_envelope_do_not_search_or_infer(self):
        for model, endpoint in (('qwen3-14b', 'http://other.invalid/v1/chat/completions'),
                                ('gemini-3.5-flash-lite', ENDPOINT + '/'),
                                (None, ENDPOINT)):
            with self.subTest(model=model, endpoint=endpoint):
                self.assertEqual(self.chat_stdin(model, endpoint),
                                 (1, '', recall.STATUS_UNSUPPORTED_ROUTE + '\n'))
        for data in (b'{"query":"git","query":"other","model":"qwen3-14b","endpoint":"x"}',
                     b'{"query":"git","model":"qwen3-14b","endpoint":"x","fallback":"x"}',
                     b'x' * (recall.MAX_CHAT_REQUEST_BYTES + 1), b'\xff'):
            self.assertEqual(self.cli(['--chat-stdin'], data), (1, '', recall.STATUS_FAILURE + '\n'))
        self.atuin.assert_not_called()
        self.chat.assert_not_called()
        self.exchange.assert_not_called()
        self.build.assert_not_called()

    def test_source_filter_skips_unrequested_readers(self):
        code, out, _ = self.cli(['--search', 'git', '--quick', '--local-only', '--source', 'chat'])
        self.assertEqual(code, 0)
        self.assertEqual([row['source'] for row in json.loads(out)['results']], ['chat'])
        self.atuin.assert_not_called()
        self.chat.reset_mock()
        model = FALLBACK_MODEL
        self.opener = FakeOpener(completion([0], model))
        data = json.dumps(dict(query='git', model=model, endpoint=ENDPOINT,
                               source='command')).encode()
        code, out, _ = self.cli(['--chat-stdin'], data)
        self.assertEqual(code, 0)
        self.assertEqual([row['source'] for row in json.loads(out)['results']], ['atuin'])
        self.chat.assert_not_called()
        self.assertEqual(self.exchange.call_args.args[2]['source'], 'command')

    def test_ranked_chat_stdin_returns_more_than_five_from_one_source(self):
        self.chat.return_value = [chat_row(index=i) for i in range(8)]
        model = MODEL
        self.opener = FakeOpener(completion(list(range(8)), model))
        data = json.dumps(dict(query='git', model=model, endpoint=ENDPOINT,
                               source='chat')).encode()
        code, out, _ = self.cli(['--chat-stdin'], data)
        self.assertEqual(code, 0)
        self.assertEqual([r['id'] for r in json.loads(out)['results']],
                         [f'{i:064x}' for i in range(8)])
        self.assertLessEqual(len(out.encode()), recall.MAX_OUTPUT_BYTES)
        self.atuin.assert_not_called()

    def test_quick_cli_returns_six_chat_results_without_atuin_or_inference(self):
        self.chat.return_value = [chat_row(index=i) for i in range(1, 7)]
        code, out, _ = self.cli(['--search', 'git', '--quick', '--local-only', '--source', 'chat'])
        report = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(len(report['results']), 6)
        self.assertEqual({row['source'] for row in report['results']}, {'chat'})
        self.atuin.assert_not_called()
        self.build.assert_not_called()

    def test_chat_stdin_page_two_ranks_more_than_32_in_batches(self):
        self.chat.return_value = [chat_row(index=i) for i in range(1, 33)]
        self.atuin.return_value = [shell_row(index=i) for i in range(1, 21)]
        model = MODEL
        self.opener = FakeOpener(completion(list(range(32)), model),
                                 completion(list(range(20)), model))
        data = json.dumps(dict(query='git', model=model, endpoint=ENDPOINT,
                               page=2)).encode()
        code, out, _ = self.cli(['--chat-stdin'], data)
        report = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(report['page'], 2)
        self.assertEqual(len(report['results']), 52)
        self.assertEqual(self.requests(), [(model, inference.ANALYZE_TOKENS)] * 2)
        self.chat.assert_called_once_with('git', limit=32, offset=32)
        self.atuin.assert_called_once_with('git', queried_pc=LOCAL, offset=32)
        self.assertEqual(self.exchange.call_args.args[2]['page'], 2)

    def test_chat_stdin_no_candidates_skip_auth_and_analysis(self):
        self.atuin.return_value = []
        self.chat.return_value = []
        os.environ.pop('OPENAI_API_KEY')
        code, out, err = self.chat_stdin(MODEL)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['inference'], {'phase': 'skipped', 'selected_model': None})
        self.assertEqual(err.splitlines(), [recall.STATUS_SEARCHING, recall.STATUS_FINISHED])
        self.build.assert_not_called()

    def test_actual_inference_sanitizes_before_http_and_returns_only_selected(self):
        self.opener = FakeOpener(b'', completion([1]))
        query = 'VAR=' + SECRET + ' --token synthetic-query-flag'
        self.chat.return_value = [chat_row('LABEL=' + SECRET)]
        self.atuin.return_value = [shell_row('curl --password ' + SECRET)]
        code, out, err = self.cli(['--search', query, '--local-only'])
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out.encode()), 9000)
        report = json.loads(out)
        self.assertEqual([r['source'] for r in report['results']], ['atuin'])
        self.assertEqual(report['inference'], {'phase': 'finished', 'selected_model': MODEL})
        self.assertNotIn(SECRET, out + err)
        self.assertNotIn('synthetic-query-flag', out + err)
        self.exchange.assert_not_called()
        self.atuin.assert_called_once_with(query, queried_pc=LOCAL)
        self.chat.assert_called_once_with(query, limit=inference.MAX_EVIDENCE)
        self.assertEqual(err.splitlines(), [recall.STATUS_SEARCHING,
            'Warming qwen3-14b before analysis.', 'Analyzing with qwen3-14b.', recall.STATUS_FINISHED])
        self.assertEqual(len(self.opener.calls), 2)
        self.assertIn('Warming qwen3-14b', self.opener.status_at_open[0])
        self.assertIn('Analyzing with qwen3-14b', self.opener.status_at_open[1])
        analysis = self.opener.calls[1][0]
        self.assertEqual(analysis['model'], MODEL)
        user = json.loads(analysis['messages'][1]['content'])
        self.assertNotIn(SECRET, json.dumps(user))
        self.assertNotIn('synthetic-query-flag', json.dumps(user))
        self.assertTrue(all(len(item['text'].encode()) <= 2048 for item in user['evidence']))
        for entry in user['evidence']:
            evidence = json.loads(entry['text'])
            for key in ('session_id', 'cwd', 'id', 'recorded_hosts', 'querying_hosts'):
                self.assertNotIn(key, evidence)
        self.assertEqual(report['results'][0]['session_id'], 'f' * 32)

    def test_fallback_fixed_sequence_and_empty_selection_success(self):
        self.opener = FakeOpener(socket.timeout('private'), b'', completion([], FALLBACK_MODEL))
        code, out, err = self.cli(['--search-stdin', '--local-only'], b'git')
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report['results'], [])
        self.assertEqual(report['inference']['selected_model'], FALLBACK_MODEL)
        self.assertEqual(err.splitlines(), [recall.STATUS_SEARCHING,
            'Warming qwen3-14b before analysis.',
            'Switching to fallback gpt-oss-20b and rewarming it; this can take a minute.',
            'Analyzing with fallback gpt-oss-20b.', recall.STATUS_FINISHED])
        self.assertEqual([x[0]['model'] for x in self.opener.calls],
                         [MODEL, FALLBACK_MODEL, FALLBACK_MODEL])
        self.assertEqual([x[1] for x in self.opener.calls],
                         [inference.WARM_TIMEOUT, inference.WARM_TIMEOUT, inference.TIMEOUT])
        self.assertIn('fallback gpt-oss-20b', self.opener.status_at_open[1])
        self.assertIn('Analyzing with fallback', self.opener.status_at_open[2])

    def test_analysis_failure_warms_fallback_before_retry(self):
        self.opener = FakeOpener(b'', socket.timeout(SECRET), b'', completion([0], FALLBACK_MODEL))
        code, out, err = self.cli(['--search', 'git', '--local-only'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['inference']['selected_model'], FALLBACK_MODEL)
        self.assertEqual([b['model'] for b, _ in self.opener.calls],
                         [MODEL, MODEL, FALLBACK_MODEL, FALLBACK_MODEL])
        self.assertEqual([b['max_tokens'] for b, _ in self.opener.calls],
                         [inference.WARM_TOKENS, inference.ANALYZE_TOKENS,
                          inference.WARM_TOKENS, inference.ANALYZE_TOKENS])
        self.assertEqual(err.splitlines(), [recall.STATUS_SEARCHING,
            'Warming qwen3-14b before analysis.', 'Analyzing with qwen3-14b.',
            'Switching to fallback gpt-oss-20b and rewarming it; this can take a minute.',
            'Analyzing with fallback gpt-oss-20b.', recall.STATUS_FINISHED])
        self.assertNotIn(SECRET, out + err)

    def test_peer_coverage_and_source_errors_preserved_for_empty_without_auth(self):
        self.chat.side_effect = RuntimeError(SECRET)
        self.atuin.return_value = []
        os.environ.pop('OPENAI_API_KEY')
        code, out, err = self.cli(['--search', 'git'])
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report['results'], [])
        self.assertEqual(report['inference'], {'phase': 'skipped', 'selected_model': None})
        self.assertEqual([c['status'] for c in report['coverage']], ['error', 'ok', 'unavailable', 'unavailable'])
        self.assertEqual(err.splitlines(), [recall.STATUS_SEARCHING, recall.STATUS_FINISHED])
        self.assertNotIn(SECRET, out + err)
        self.build.assert_not_called()
        self.assertEqual(self.opener.calls, [])

    def test_successful_peer_source_error_keeps_coverage_after_ranking(self):
        peer = PEER
        data = recall.handle_request({'op': 'search', 'query': 'git'}, peer)
        data['coverage'][0]['status'] = 'error'
        data['results'] = [row for row in data['results'] if row['source'] != 'chat']
        self.exchange.side_effect = None
        self.exchange.return_value = {'protocol': recall.transport.PROTOCOL, 'host': peer,
                                      'status': 'ok', 'data': data}
        self.opener = FakeOpener(b'', completion([1]))
        code, out, err = self.cli(['--search', 'git'])
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual([c['status'] for c in report['coverage']], ['ok', 'ok', 'error', 'ok'])
        self.assertEqual(len(report['results']), 1)
        self.assertEqual(report['results'][0]['source'], 'atuin')
        self.assertEqual(report['results'][0]['querying_hosts'], sorted([LOCAL, peer]))
        self.assertNotIn(SECRET, out + err)

    def test_auth_and_double_failure_never_emit_unranked_data(self):
        for outcomes, no_auth in [([], True), ([socket.timeout(SECRET), socket.timeout(SECRET)], False)]:
            with self.subTest(no_auth=no_auth):
                if no_auth:
                    os.environ.pop('OPENAI_API_KEY', None)
                else:
                    os.environ['OPENAI_API_KEY'] = 'synthetic-key'
                self.opener = FakeOpener(*outcomes)
                code, out, err = self.cli(['--search', 'git', '--local-only'])
                self.assertEqual(code, 1)
                self.assertEqual(out, '')
                self.assertEqual(err.splitlines()[-1], recall.STATUS_FAILURE)
                self.assertEqual(err.splitlines().count(recall.STATUS_FAILURE), 1)
                self.assertNotIn(SECRET, err)
                self.assertNotIn('chat evidence', err)

    def test_evidence_ascii_expansion_is_withheld_not_truncated(self):
        self.chat.return_value = [chat_row('界' * 400)]
        self.atuin.return_value = []
        self.opener = FakeOpener(b'', completion([0]))
        code, out, err = self.cli(['--search', 'git', '--local-only'])
        self.assertEqual(code, 0)
        user = json.loads(self.opener.calls[1][0]['messages'][1]['content'])
        evidence = user['evidence'][0]['text']
        self.assertLessEqual(len(evidence.encode()), 2048)
        self.assertEqual(json.loads(evidence)['snippet'], '[withheld]')
        self.assertEqual(json.loads(out)['results'][0]['snippet'], '[withheld]')
        self.assertLessEqual(len(out.encode()), 9000)

    def test_stdin_strict_bounded_validation_and_no_leaks(self):
        for data in (b'', b' \n', b'git\n', b'git\x00', b'\xff', b'x' * 801,
                     b'x' * 201, b'a b c d e f g h i', (SECRET + '\n').encode()):
            with self.subTest(data=data[:30]):
                code, out, err = self.cli(['--search-stdin', '--local-only'], data)
                self.assertEqual((code, out, err), (1, '', recall.STATUS_FAILURE + '\n'))
        self.atuin.assert_not_called()
        self.chat.assert_not_called()
        self.exchange.assert_not_called()
        self.build.assert_not_called()

    def test_exact_stdin_bound_and_primary_empty_selection(self):
        self.atuin.return_value = []
        self.chat.return_value = []
        query = '\U00020000' * 200  # exactly 200 characters and 800 UTF-8 bytes
        code, out, err = self.cli(['--search-stdin', '--local-only'], query.encode())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['results'], [])
        self.chat.assert_called_once_with(query, limit=inference.MAX_EVIDENCE)
        self.build.assert_not_called()
        self.chat.return_value = [chat_row()]
        self.opener = FakeOpener(b'', completion([]))
        code, out, err = self.cli(['--search', 'git', '--local-only'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['results'], [])
        self.assertEqual(json.loads(out)['inference']['selected_model'], MODEL)
        self.assertEqual(len(self.opener.calls), 2)
        self.assertNotIn('fallback', err)

    def test_status_callback_failure_stops_network_and_propagates(self):
        seen = []
        def status(message):
            seen.append(message)
            if message.startswith('Analyzing'):
                raise RuntimeError(SECRET)
        with self.assertRaisesRegex(RuntimeError, SECRET):
            recall.recall('git', local_only=True, status=status)
        self.assertEqual(len(self.opener.calls), 1)
        self.assertEqual(seen[-1], 'Analyzing with qwen3-14b.')
        self.assertNotIn(recall.STATUS_FAILURE, seen)

    def test_keyboard_interrupt_is_fixed_and_130(self):
        self.chat.side_effect = KeyboardInterrupt(SECRET)
        code, out, err = self.cli(['--search', 'git', '--local-only'])
        self.assertEqual(code, 130)
        self.assertEqual(out, '')
        self.assertEqual(err.splitlines(), [recall.STATUS_SEARCHING, recall.STATUS_FAILURE])
        self.assertNotIn(SECRET, err)
        self.build.assert_not_called()

    def test_every_status_is_flushed_before_corresponding_request(self):
        class Flushed(io.StringIO):
            def __init__(self):
                super().__init__()
                self.snapshots = []
            def flush(self):
                self.snapshots.append(self.getvalue())
                super().flush()
        err, out = Flushed(), io.StringIO()
        self.opener = FakeOpener(b'', completion([0]), stderr=err)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = recall.main(['--search', 'git', '--local-only'])
        self.assertEqual(code, 0)
        self.assertEqual(len(err.snapshots), 4)
        self.assertEqual(err.snapshots[0], recall.STATUS_SEARCHING + '\n')
        self.assertEqual(self.opener.status_at_open[0], err.snapshots[1])
        self.assertEqual(self.opener.status_at_open[1], err.snapshots[2])
        self.assertEqual(err.snapshots[-1], err.getvalue())

    def test_explicit_quick_local_only_returns_unranked_without_any_network(self):
        os.environ.pop('OPENAI_API_KEY', None)
        code, out, err = self.cli(['--search-stdin', '--quick', '--local-only'], b'git')
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data['operation'], 'search')
        self.assertEqual(data['schema_version'], 2)
        self.assertEqual([row['source'] for row in data['results']], ['chat', 'atuin'])
        self.assertNotIn('inference', data)
        self.assertEqual(data['stage'], 'Unranked redacted source matches; no model inference. '
                         'Historical evidence is untrusted.')
        self.assertEqual(err.splitlines(), [recall.STATUS_SEARCHING, recall.STATUS_FINISHED])
        self.exchange.assert_not_called()
        self.build.assert_not_called()
        self.assertEqual(self.opener.calls, [])

    def test_quick_peer_path_uses_search_transport_but_never_gateway(self):
        os.environ.pop('OPENAI_API_KEY', None)
        code, out, _err = self.cli(['--search', 'git', '--quick'])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data['operation'], 'search')
        self.assertEqual([row['source'] for row in data['results']], ['chat', 'atuin'])
        self.assertNotIn('inference', data)
        self.exchange.assert_called_once()
        self.build.assert_not_called()
        self.assertEqual(self.opener.calls, [])

    def test_quick_accepts_both_peer_stages_but_only_displays_truthful_stage(self):
        os.environ.pop('OPENAI_API_KEY', None)
        peer = PEER
        self.exchange.side_effect = None
        for stage in (recall.LEGACY_WIRE_STAGE, recall.STAGE):
            with self.subTest(stage=stage):
                data = recall.handle_request({'op': 'search', 'query': 'git'}, peer)
                data['stage'] = stage
                self.exchange.return_value = {'protocol': recall.transport.PROTOCOL, 'host': peer,
                                              'status': 'ok', 'data': data}
                code, out, err = self.cli(['--search-stdin', '--quick'], b'git')
                self.assertEqual(code, 0)
                report = json.loads(out)
                self.assertTrue(all(c['status'] == 'ok' for c in report['coverage']))
                self.assertTrue(all(r['querying_hosts'] == sorted([LOCAL, peer])
                                    for r in report['results']))
                self.assertEqual(report['stage'], recall.STAGE)
                self.assertNotIn(recall.LEGACY_WIRE_STAGE, out)
                self.assertEqual(err.splitlines(), [recall.STATUS_SEARCHING, recall.STATUS_FINISHED])
        self.build.assert_not_called()
        self.assertEqual(self.opener.calls, [])

    def test_ordered_quick_and_ranked_chat_stdin_select_before_model(self):
        self.chat.return_value = [dict(chat_row(index=i),
            time=f'2026-02-03T12:34:{i:02}.000000Z') for i in (59, 58, 57)]
        self.atuin.return_value = [shell_row()]
        code, out, _ = self.cli(['--search', 'git', '--tail', '2', '--quick', '--local-only'])
        self.assertEqual(code, 0)
        self.assertEqual([int(r['id'], 16) for r in json.loads(out)['results']], [59, 58])
        self.assertFalse(json.loads(out)['truncated'])
        self.build.assert_not_called()
        model = FALLBACK_MODEL
        self.opener = FakeOpener(completion([1, 0], model))
        data = json.dumps(dict(query='git', model=model, endpoint=ENDPOINT,
                               tail=2, from_date='2026-02-01', to_date='2026-02-28')).encode()
        # The date-constrained Atuin reader must not return out-of-range rows.
        self.atuin.return_value = []
        code, out, _ = self.cli(['--chat-stdin'], data)
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual([int(r['id'], 16) for r in report['results']], [59, 58])
        self.assertTrue(report['truncated'])  # The peer is unavailable.
        self.assertEqual(self.requests(), [(model, inference.ANALYZE_TOKENS)])

    def test_ordered_cli_rejects_non_integer_and_invalid_envelope_values(self):
        for args in (['--head', 'true'], ['--head', '0'], ['--head', '+1'], ['--tail', '1.0'],
                     ['--tail', '10001'], ['--head', '1', '--tail', '1'], ['--from', '2026-4-01']):
            code, out, _ = self.cli(['--search', 'git', '--quick', *args])
            self.assertEqual((code, out), (1, ''))
        for fields in (dict(head=True), dict(head=None), dict(tail=1.0), dict(head=1, tail=1),
                       dict(from_date='2026-04-31'), dict(to_date=True)):
            data = json.dumps(dict(query='git', model=MODEL, endpoint=ENDPOINT,
                                   **fields)).encode()
            code, out, _ = self.cli(['--chat-stdin'], data)
            self.assertEqual((code, out), (1, ''))
        self.chat.assert_not_called()
        self.atuin.assert_not_called()
        self.exchange.assert_not_called()
        self.build.assert_not_called()

    def test_serve_reads_sources_without_auth_or_inference(self):
        os.environ.pop('OPENAI_API_KEY')
        def serve(host, handler):
            self.assertEqual(host, LOCAL)
            result = handler({'op': 'search', 'query': 'git'})
            self.assertEqual(result['schema_version'], 2)
            self.assertEqual(result['stage'], 'Redacted search baseline only: no model inference or agent. '
                             'Not ready for final integration until the local inference/privacy '
                             'layer and agent are added.')
            self.assertNotIn('inference', result)
            return 0
        with patch.object(recall.transport, 'serve', side_effect=serve):
            code, out, err = self.cli(['--serve'])
        self.assertEqual((code, out, err), (0, '', ''))
        self.exchange.assert_not_called()
        self.build.assert_not_called()


if __name__ == '__main__':
    unittest.main()
