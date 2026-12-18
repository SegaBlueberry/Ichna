"""Offline child-environment launcher fixtures; no history or gateway access."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / 'run-recall.zsh'
ZSH = shutil.which('zsh')


@unittest.skipUnless(ZSH, 'zsh required for launcher fixtures')
class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.config = self.home / '.config'
        self.private = self.config / 'litellm/env.zsh'
        self.private.parent.mkdir(parents=True)
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        fake = self.bin / 'python3'
        fake.write_text('#!/usr/bin/python3\n'
                        'import json, os, sys\n'
                        'print(json.dumps({"args":sys.argv[1:], '
                        '"loaded":os.environ.get("OPENAI_API_KEY")=="fixture-private", '
                        '"inherited":os.environ.get("OPENAI_API_KEY")=="fixture-inherited"}))\n')
        fake.chmod(0o700)
        self.env = {'HOME': str(self.home), 'XDG_CONFIG_HOME': str(self.config),
                    'PATH': str(self.bin) + ':/usr/bin:/bin'}

    def run_launcher(self):
        return subprocess.run([ZSH, '-f', str(LAUNCHER), '--search-stdin'],
                              input='synthetic query', capture_output=True, text=True,
                              env=self.env, timeout=5)

    def test_loads_private_env_only_in_child_suppresses_source_output(self):
        self.private.write_text('export OPENAI_API_KEY=fixture-private\n'
                                'print "private output must not escape"\n'
                                'print -u2 "private diagnostics must not escape"\n')
        before = os.environ.get('OPENAI_API_KEY')
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, '')
        data = json.loads(result.stdout)
        self.assertTrue(data['loaded'])
        self.assertEqual(data['args'], ['-B', str(LAUNCHER.parent / 'recall.py'),
                                        '--search-stdin'])
        self.assertEqual(os.environ.get('OPENAI_API_KEY'), before)

    def test_existing_environment_wins_and_source_is_not_run(self):
        self.env['OPENAI_API_KEY'] = 'fixture-inherited'
        self.private.write_text('return 1\n')
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0)
        self.assertTrue(json.loads(result.stdout)['inherited'])
        self.assertEqual(result.stderr, '')

    def test_bad_source_fails_without_private_diagnostics(self):
        self.private.write_text('print -u2 "private diagnostics"\nreturn 1\n')
        result = self.run_launcher()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, '')
        self.assertEqual(result.stderr, 'Recall gateway environment unavailable.\n')

    def test_missing_or_symlink_private_file_not_sourced(self):
        for symlink in (False, True):
            with self.subTest(symlink=symlink):
                if symlink:
                    target = self.home / 'other-env'
                    target.write_text('export OPENAI_API_KEY=fixture-private\n')
                    self.private.symlink_to(target)
                result = self.run_launcher()
                self.assertEqual(result.returncode, 0)
                self.assertFalse(json.loads(result.stdout)['loaded'])

    def test_ichna_env_file_is_preferred_then_legacy_litellm(self):
        ichna_private = self.config / 'ichna/env.zsh'
        ichna_private.parent.mkdir(parents=True)
        ichna_private.write_text('export OPENAI_API_KEY=fixture-private\n')
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0)
        self.assertTrue(json.loads(result.stdout)['loaded'])
        ichna_private.unlink()
        self.private.write_text('export OPENAI_API_KEY=fixture-private\n')
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0)
        self.assertTrue(json.loads(result.stdout)['loaded'])

    def test_explicit_env_file_override_and_symlink_check(self):
        explicit = self.home / 'explicit-env'
        explicit.write_text('export OPENAI_API_KEY=fixture-private\n')
        self.env['ICHNA_ENV_FILE'] = str(explicit)
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0)
        self.assertTrue(json.loads(result.stdout)['loaded'])
        target = self.home / 'other-env'
        target.write_text('export OPENAI_API_KEY=fixture-private\n')
        explicit.unlink()
        explicit.symlink_to(target)
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)['loaded'])


if __name__ == '__main__':
    unittest.main()
