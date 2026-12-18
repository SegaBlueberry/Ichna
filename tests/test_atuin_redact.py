"""Synthetic, offline tests for the Atuin presentation redactor."""
import json
from pathlib import Path
import shlex
import sys
import unittest
from unittest.mock import patch

ICHNA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ICHNA))
import atuin_redact as redact


class CommandTests(unittest.TestCase):
    def assert_hidden(self, command, *secrets):
        result = redact.redact_command(command)
        for secret in secrets:
            self.assertNotIn(secret, result)
        self.assertLessEqual(len(result.encode('utf-8')), redact.MAX_OUTPUT)
        return result

    def test_benign_commands_remain_recognizable(self):
        for command in ('git status --short', 'rg --hidden needle ./src',
                        'python3 -m unittest tests.test_example', 'ls /tmp/example'):
            with self.subTest(command=command):
                self.assertEqual(shlex.split(redact.redact_command(command)), shlex.split(command))

    def test_assignments_redact_all_values_not_just_secret_names(self):
        cases = [
            ('FOO=fake-value UNKNOWN_VAR=fixture env', ('fake-value', 'fixture')),
            ('export DB_PASSWORD=fake-pass', ('fake-pass',)),
            ('tool --verbose=yes --mystery=fake-value', ('yes', 'fake-value')),
            ("tool --config='fake secret with spaces'", ('fake secret', 'spaces')),
            ("tool arbitrary='fake=other'", ('fake=other',)),
            ('tool password:fake-colon', ('fake-colon',)),
            ('tool PASSWORD: fake-colon', ('fake-colon',)),
        ]
        for command, secrets in cases:
            with self.subTest(command=command):
                result = self.assert_hidden(command, *secrets)
                self.assertIn(redact.REDACTED, result)
                self.assertNotEqual(result, redact.WITHHELD)

    def test_sensitive_flags_equal_space_case_and_short_user(self):
        for flag in ('--password', '--token', '--secret', '--key', '--api-key',
                     '--api_key', '--apiKey', '--access-token', '--client-secret',
                     '--PASSWORD', '--user', '-u'):
            for separator in (' ', '='):
                command = 'tool ' + flag + separator + 'fake-credential --verbose /project'
                with self.subTest(command=command):
                    result = self.assert_hidden(command, 'fake-credential')
                    self.assertIn(flag, result)
                    self.assertIn('--verbose', result)
                    self.assertIn('/project', result)
                    self.assertIn(redact.REDACTED, result)

    def test_authorization_fields_and_bearer(self):
        for command in ('curl -H "Authorization: Bearer fake-bearer" https://example.test/',
                        'curl -H Authorization: Bearer fake-bearer',
                        'curl -H Authorization:Bearer fake-bearer',
                        'curl --header=Authorization: Bearer fake-bearer',
                        'curl -H "authorization: Basic fake-bearer"',
                        'tool Bearer fake-bearer'):
            with self.subTest(command=command):
                result = self.assert_hidden(command, 'fake-bearer')
                self.assertIn(redact.REDACTED, result)

    def test_urls_hide_all_query_and_fragment_and_userinfo(self):
        for url in ('https://fake-user:fake-pass@example.test/path?x=fake-q&y=2#fake-frag',
                    'https://fake-user@example.test/path?fake-q#fake-frag',
                    'https://example.test/path?x=fake-q#fake-frag',
                    'https://example.test/path#fake-frag',
                    'https://fake-user:fake-pass@[2001:db8::1]:8080/path'):
            # Quoting is input presentation; this is never executed.
            with self.subTest(url=url):
                result = self.assert_hidden('curl ' + shlex.quote(url),
                                            'fake-user', 'fake-pass', 'fake-q', 'fake-frag')
                self.assertIn('/path', result)
                self.assertIn(redact.REDACTED, result)
                self.assertNotEqual(result, redact.WITHHELD)

    def test_known_token_patterns_in_otherwise_positional_values(self):
        for secret in ('ghp_Fake123456', 'github_pat_Fake_123', 'glpat-fake123',
                       'sk-proj-fake123', 'xoxb-fake123-456', 'AKIA1234567890ABCDEF',
                       'npm_Fake123', 'pypi-Fake123', 'hf_Fake123', 'AIza1234567890fake'):
            with self.subTest(secret=secret):
                result = self.assert_hidden('tool prefix-' + secret + '-suffix', secret)
                self.assertIn(redact.REDACTED, result)
                self.assertIn('tool', result)

    def test_ambiguous_or_incomplete_input_is_withheld(self):
        cases = [None, 1, [], '', '  ', 'tool ""', 'tool --token',
                 'tool --password --verbose', 'tool --password = fake-secret',
                 'tool UNKNOWN=', 'tool --secret=',
                 'tool Authorization:', 'tool Authorization: Bearer', 'tool Bearer',
                 'tool Authorization : fake-secret',
                 'tool foo:', 'tool bad?=fake-secret', 'tool {"password":"fake-secret"}',
                 'curl https://example.test/path?', 'curl https://example.test/path#',
                 'curl https://example.test:bad/path?x=fake-secret',
                 'curl https://fake-secret@/path', 'tool prefix,https://u:p@example.test',
                 "tool 'unclosed", 'tool x\\', 'tool one\ntwo',
                 'tool <<EOF\nfake-secret\nEOF', 'tool <<<fake-secret',
                 'echo $(tool fake-secret)', 'echo `tool fake-secret`',
                 'echo ${UNKNOWN:-fake-secret}', 'echo <(tool fake-secret)',
                 'tool foo; echo fake-secret', 'tool foo | echo fake-secret',
                 'tool foo && echo fake-secret', "sh -c 'echo fake-secret'",
                 "env bash -c 'echo fake-secret'", 'eval fake-secret',
                 'set -x UNKNOWN fake-secret', 'env setenv UNKNOWN fake-secret',
                 'export UNKNOWN fake-secret', 'tool # fake-secret',
                 '-----BEGIN PRIVATE KEY----- fake-secret -----END PRIVATE KEY-----',
                 'tool -----BEGIN PRIVATE KEY-----\nfake-secret\n-----END PRIVATE KEY-----',
                 'tool "opaque fake-secret"']
        for command in cases:
            with self.subTest(command=command):
                self.assertEqual(redact.redact_command(command), redact.WITHHELD)

    def test_controls_and_json_safety(self):
        for control in ('\x00', '\x1b', '\x7f', '\x85', '\u2028', '\u2029',
                        '\u202e', '\u200b', '\ud800', '\n', '\r', '\t'):
            with self.subTest(control=repr(control)):
                result = redact.redact_command('tool fake' + control + 'secret')
                self.assertEqual(result, redact.WITHHELD)
                self.assertEqual(json.loads(json.dumps(result)), result)
        result = redact.redact_command('tool café benign')
        self.assertNotEqual(result, redact.WITHHELD)
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_hard_limits_and_determinism(self):
        self.assertNotEqual(redact.redact_command('a' * redact.MAX_INPUT), redact.WITHHELD)
        self.assertEqual(redact.redact_command('a' * (redact.MAX_INPUT + 1)), redact.WITHHELD)
        with patch.object(redact, 'MAX_OUTPUT', redact.MAX_INPUT + 2):
            self.assertNotEqual(redact.redact_command('é' * (redact.MAX_INPUT // 2)), redact.WITHHELD)
            self.assertEqual(redact.redact_command('é' * (redact.MAX_INPUT // 2 + 1)), redact.WITHHELD)
        self.assertNotEqual(redact.redact_command(' '.join(['x'] * redact.MAX_TOKENS)), redact.WITHHELD)
        self.assertEqual(redact.redact_command(' '.join(['x'] * (redact.MAX_TOKENS + 1))), redact.WITHHELD)
        with patch.object(redact, 'MAX_OUTPUT', 6):
            self.assertEqual(redact.redact_command('tool --key fake-value'), redact.WITHHELD)
        command = 'TOKEN=fake-value curl "https://example.test/?x=fixture"'
        self.assertEqual(redact.redact_command(command), redact.redact_command(command))


class MetadataTests(unittest.TestCase):
    def test_sanitizes_home_secret_components_and_host(self):
        value = redact.redact_metadata('/home/fake-user/project/SECRET=fake-value/ghp_Fake123',
                                       'fixture.example')
        self.assertEqual(value['cwd'], '~/project/[redacted]/[redacted]')
        self.assertEqual(value['host'], 'fixture.example')
        self.assertNotIn('fake-user', json.dumps(value))
        self.assertEqual(redact.redact_metadata('/Users/fake-user/project', '2001:db8::1'),
                         {'cwd': '~/project', 'host': '2001:db8::1'})
        self.assertEqual(redact.redact_metadata('/home/fake-user', 'host'),
                         {'cwd': '~', 'host': 'host'})
        self.assertEqual(redact.redact_metadata('/', 'host')['cwd'], '/')
        self.assertEqual(redact.redact_metadata('~/project', 'host')['cwd'], '~/project')
        self.assertNotIn('ghp_Fake123', redact.redact_metadata('/project', 'ghp_Fake123')['host'])

    def test_metadata_expansion_is_bounded(self):
        cwd = '/' + '/'.join(['x=y'] * 200)
        self.assertLess(len(cwd), redact.MAX_METADATA)
        self.assertEqual(redact.redact_metadata(cwd, 'host')['cwd'], redact.WITHHELD)

    def test_metadata_invalid_fields_fail_independently(self):
        bad_cwds = [None, [], '', 'relative/path', '/home//fake-value', '/home/u/../fake-value',
                    '/home/u/project/', '/project?fake-value', '/project\x1b',
                    '/project\nfake-value', '/' + 'x' * redact.MAX_METADATA]
        for cwd in bad_cwds:
            with self.subTest(cwd=repr(cwd)):
                value = redact.redact_metadata(cwd, 'fixture.example')
                self.assertEqual(value, {'cwd': redact.WITHHELD, 'host': 'fixture.example'})
        bad_hosts = [None, [], '', 'fake-user@example.test', 'example.test:22',
                     'example.test\nsecret', '-bad', 'a..b', 'fake host',
                     'bad/' + 'fake-secret', 'x' * (redact.MAX_METADATA + 1)]
        for host in bad_hosts:
            with self.subTest(host=repr(host)):
                value = redact.redact_metadata('/project', host)
                self.assertEqual(value, {'cwd': '/project', 'host': redact.WITHHELD})
                self.assertEqual(json.loads(json.dumps(value)), value)


if __name__ == '__main__':
    unittest.main()
