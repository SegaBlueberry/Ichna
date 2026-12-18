"""Offline ichna CLI tests; synthetic helper children only."""
import contextlib
import copy
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "ichna"
LOADER = importlib.machinery.SourceFileLoader("ichna_cli_tested", str(CLI))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
cli = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(cli)
REAL_POPEN = subprocess.Popen
SECRET = "synthetic-private-diagnostic"


def report():
    return {
        "schema_version": 2,
        "operation": "recall",
        "results": [
            {
                "id": "1" * 64,
                "source": "chat",
                "recorded_hosts": ["archive.example"],
                "querying_hosts": ["beta"],
                "timestamp_ns": None,
                "session_id": "ses_AbCd1234567890",
                "snippet": "synthetic chat evidence",
                "client": "opencode",
                "time": "2026-02-03T12:34:56Z",
            },
            {
                "id": "2" * 32,
                "source": "atuin",
                "recorded_hosts": ["recorded.example"],
                "querying_hosts": ["alpha", "beta"],
                "timestamp_ns": 1730000000123456789,
                "session_id": None,
                "command": "git status",
                "exit": None,
                "cwd": "~/project",
            },
        ],
        "coverage": [
            {"host": "beta", "source": "chat", "status": "ok"},
            {"host": "beta", "source": "atuin", "status": "ok"},
            {"host": "alpha", "source": "chat", "status": "skipped"},
            {"host": "alpha", "source": "atuin", "status": "skipped"},
        ],
        "truncated": False,
        "warning": cli.WARNING,
        "privacy": cli.PRIVACY,
        "scope": cli.SCOPE,
        "stage": cli.STAGE,
        "inference": {"phase": "finished", "selected_model": "qwen3-14b"},
    }


def quick_report():
    data = report()
    data["operation"] = "search"
    data["stage"] = cli.STAGE_SEARCH
    del data["inference"]
    return data


class FakeHelper:
    """Replace only the fixed zsh child with a local synthetic Python child."""

    def __init__(self, payload=None, *, expected=b"widget", code=0,
                 stderr=b"Searching sources.\nRecall finished.\n", sleep=0, repeat=1):
        self.payload = json.dumps(payload if payload is not None else report(),
                                  ensure_ascii=True, separators=(",", ":")).encode() + b"\n"
        self.expected = expected
        self.code = code
        self.stderr = stderr
        self.sleep = sleep
        self.repeat = repeat
        self.calls = []
        self.process = None

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        script = (
            "import sys,time\n"
            f"data=sys.stdin.buffer.read()\n"
            f"assert data == {self.expected!r}, data\n"
            f"time.sleep({self.sleep!r})\n"
            f"sys.stderr.buffer.write({self.stderr!r});sys.stderr.flush()\n"
            f"sys.stdout.buffer.write({self.payload!r} * {self.repeat!r});sys.stdout.flush()\n"
            f"sys.exit({self.code!r})\n"
        )
        self.process = REAL_POPEN([sys.executable, "-B", "-c", script], **kwargs)
        return self.process


class IchnaCliTests(unittest.TestCase):
    def setUp(self):
        # The CLI derives these from configuration; the synthetic reports here
        # use a fixed chain, so pin the allowlists for the test.
        self.enterContext(patch.object(cli, "MODELS", {"qwen3-14b", "gpt-oss-20b"}))
        self.enterContext(patch.object(cli, "STATUSES", {
            "Searching sources.",
            "Warming qwen3-14b before analysis.",
            "Analyzing with qwen3-14b.",
            "Switching to fallback gpt-oss-20b and rewarming it; this can take a minute.",
            "Analyzing with fallback gpt-oss-20b.",
            "Local inference failed.",
            "Recall finished.",
            "Recall failed.",
            "Recall gateway environment unavailable.",
        }))

    def invoke(self, args, fake):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(cli.subprocess, "Popen", side_effect=fake),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            code = cli.main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_allowlists_are_derived_from_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            configured = Path(temporary) / "ichna.toml"
            configured.write_text(
                '[recall]\nmode = "ranked"\n\n[inference]\n'
                'provider = "openai-compatible"\n'
                'endpoint = "http://127.0.0.1:4000/v1/chat/completions"\n'
                'model = ["qwen3-14b", "gpt-oss-20b"]\n'
                'thinking_models = ["qwen3-14b", "gpt-oss-20b"]\n'
                'api_key_env = "OPENAI_API_KEY"\n', encoding="utf-8")
            with patch.dict(os.environ, {"ICHNA_CONFIG": str(configured)}):
                self.assertEqual(cli._configured_models(), {"qwen3-14b", "gpt-oss-20b"})
                self.assertIn("Warming qwen3-14b before analysis.", cli._configured_statuses())
        with patch.dict(os.environ, {"ICHNA_CONFIG": "/nonexistent/ichna.toml"}, clear=True):
            # provider = none is a complete configuration: no model is accepted.
            self.assertEqual(cli._configured_models(), set())
            self.assertNotIn("Analyzing with qwen3-14b.", cli._configured_statuses())

    def test_executable_entrypoint_and_concise_help(self):
        self.assertEqual(CLI.read_text().splitlines()[0], "#!/usr/bin/env python3")
        self.assertTrue(CLI.stat().st_mode & 0o111)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), self.assertRaises(SystemExit) as exited:
            cli.main(["--help"])
        self.assertEqual(exited.exception.code, 0)
        help_text = stdout.getvalue()
        self.assertIn("ichna keyboard", help_text)
        self.assertIn('ichna "keyboard shortcut"', help_text)
        self.assertIn("1-8 literal terms", help_text)
        self.assertIn("200 characters", help_text)
        self.assertIn("skip peer search", help_text)
        self.assertIn("gateway", help_text)
        self.assertIn("--quick never uses", help_text)
        self.assertIn("no network", help_text)
        self.assertIn("total count (1-10000)", help_text)
        self.assertIn("pages of up to", help_text)
        self.assertIn("128; for example, 1000 results are spread across pages", help_text)
        self.assertIn("inclusive local calendar dates in the local timezone", help_text)
        self.assertIn("unknown", help_text)
        self.assertIn("filtering by date or ordering chronologically", help_text)
        self.assertLess(len(help_text), 1800)

    def test_default_human_output_has_evidence_metadata_and_unknown_exit(self):
        fake = FakeHelper()
        code, stdout, stderr = self.invoke(["widget"], fake)
        self.assertEqual(code, 0)
        argv, kwargs = fake.calls[0]
        self.assertEqual(argv[:2], ["zsh", "-f"])
        self.assertTrue(argv[2].endswith("/run-recall.zsh"))
        self.assertEqual(argv[3:], ["--search-stdin"])
        self.assertTrue(kwargs["start_new_session"])
        self.assertNotIn("env", kwargs)  # The launcher loads private config in its child only.
        self.assertIn(cli.WARNING, stdout)
        self.assertIn("Chat excerpt", stdout)
        self.assertIn("Snippet: synthetic chat evidence", stdout)
        self.assertIn("Time: 2026-02-03T12:34:56Z", stdout)
        self.assertIn("Client: opencode", stdout)
        self.assertIn("Shell command", stdout)
        self.assertIn("Command: git status", stdout)
        self.assertIn("Time: 2024-10-27T03:33:20.123456789Z", stdout)
        self.assertIn("Recorded hosts: recorded.example", stdout)
        self.assertIn("Querying hosts: alpha, beta", stdout)
        self.assertIn("Session ID: unknown", stdout)
        self.assertIn("Exit status: unknown", stdout)
        self.assertIn("Record ID: " + "2" * 32, stdout)
        self.assertIn("Working directory: ~/project", stdout)
        self.assertIn("Model: qwen3-14b", stdout)
        self.assertIn("Peer/source search skipped", stdout)
        self.assertEqual(stderr.splitlines(), ["Searching sources.", "Recall finished."])

    def test_multiple_words_and_quoted_spacing_are_exact_stdin_without_newline(self):
        for args, expected in ((["git", "status", "--local-only"], b"git status"),
                               (["widget  keyboard"], b"widget  keyboard")):
            with self.subTest(args=args):
                fake = FakeHelper(expected=expected)
                code, _stdout, _stderr = self.invoke(args, fake)
                self.assertEqual(code, 0)
                argv = fake.calls[0][0]
                self.assertNotIn(expected.decode(), argv)
                if "--local-only" in args:
                    self.assertEqual(argv[-1], "--local-only")

    def test_json_is_faithful_and_local_only_is_not_machine_only(self):
        expected = report()
        fake = FakeHelper(expected, expected=b"widget")
        code, stdout, _stderr = self.invoke(["widget", "--json", "--local-only"], fake)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout), expected)
        self.assertEqual(fake.calls[0][0][-1], "--local-only")
        self.assertLessEqual(len(stdout.encode()), 9000)

    def test_quick_json_uses_direct_python_without_credentials_or_ranking(self):
        expected = quick_report()
        fake = FakeHelper(expected, expected=b"widget")
        code, stdout, _stderr = self.invoke(["--quick", "--json", "widget"], fake)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout), expected)
        self.assertNotIn("inference", json.loads(stdout))
        argv, kwargs = fake.calls[0]
        self.assertEqual(argv[0], "python3")
        self.assertEqual(argv[1], "-B")
        self.assertTrue(argv[2].endswith("/recall.py"))
        self.assertEqual(argv[3:], ["--search-stdin", "--quick"])
        self.assertNotIn("zsh", argv)
        self.assertNotIn("run-recall.zsh", " ".join(argv))
        self.assertNotIn("env", kwargs)

    def test_quick_human_and_local_only_are_explicit_unranked_no_network(self):
        fake = FakeHelper(quick_report())
        code, stdout, _stderr = self.invoke(["widget", "--quick", "--local-only"], fake)
        self.assertEqual(code, 0)
        self.assertEqual(fake.calls[0][0][-2:], ["--quick", "--local-only"])
        self.assertIn("Quick search (no model)", stdout)
        self.assertIn("2 unranked results", stdout)
        self.assertIn("Model: none (quick search)", stdout)
        self.assertNotIn("selected result", stdout)

    def test_quick_accepts_more_than_five_per_source(self):
        data = quick_report()
        for template in list(data["results"]):
            source = template["source"]
            data["results"] = [dict(template, id=f'{i:0{64 if source == "chat" else 32}x}')
                               for i in range(8)]
            fake = FakeHelper(data)
            code, stdout, _ = self.invoke(["--quick", "--json", "widget"], fake)
            self.assertEqual(code, 0)
            self.assertEqual(len(json.loads(stdout)["results"]), 8)

    def test_ranked_accepts_more_than_five_from_requested_source(self):
        data = report()
        data['results'] = [dict(data['results'][0], id=f'{i:064x}') for i in range(8)]
        fake = FakeHelper(data)
        code, stdout, _ = self.invoke(['--source', 'chat', '--json', 'widget'], fake)
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(stdout)['results']), 8)
        self.assertEqual(fake.calls[0][0][-2:], ['--source', 'chat'])

    def test_page_option_is_forwarded_and_reported(self):
        data = quick_report()
        data['page'] = 2
        data['truncated'] = True
        fake = FakeHelper(data)
        code, stdout, _ = self.invoke(['--quick', '--source', 'chat', '--page', '2', 'widget'], fake)
        self.assertEqual(code, 0)
        self.assertEqual(fake.calls[0][0][-4:], ['--source', 'chat', '--page', '2'])
        self.assertIn('Page: 2', stdout)
        self.assertIn('--page 3', stdout)

    def test_chronology_options_forward_only_when_supplied(self):
        cases = [
            (["widget", "--head", "1"], report(), ["--head", "1"]),
            (["widget", "--tail", "10000", "--from", "2024-02-29"], report(),
             ["--tail", "10000", "--from", "2024-02-29"]),
            (["widget", "--quick", "--source", "command", "--page", "2",
              "--head", "1000", "--from", "2026-03-01", "--to", "2026-03-01",
              "--local-only"], quick_report(),
             ["--quick", "--source", "command", "--page", "2", "--head", "1000",
              "--from", "2026-03-01", "--to", "2026-03-01", "--local-only"]),
            (["widget", "--to", "2026-12-31"], report(), ["--to", "2026-12-31"]),
        ]
        for args, payload, expected in cases:
            with self.subTest(args=args):
                fake = FakeHelper(payload)
                code, _stdout, _stderr = self.invoke(args, fake)
                self.assertEqual(code, 0)
                self.assertEqual(fake.calls[0][0][4:], expected)
                self.assertNotIn("widget", fake.calls[0][0])

    def test_default_run_helper_call_remains_compatible_with_existing_mocks(self):
        stdout = io.StringIO()
        with (patch.object(cli, "run_helper", return_value=report()) as helper,
              contextlib.redirect_stdout(stdout)):
            self.assertEqual(cli.main(["widget", "--source", "all", "--page", "1"]), 0)
        helper.assert_called_once_with("widget", False, False)

    def test_invalid_chronology_arguments_do_not_spawn_or_echo(self):
        bad_args = [
            ["--head", "0"], ["--tail", "10001"], ["--head", "-1"],
            ["--head", "1.5"], ["--tail", "+1"], ["--head", SECRET],
            ["--tail", "9" * 5000], ["--head", "1", "--tail", "1"],
            ["--from", "2025-02-29"], ["--to", "2024-13-01"],
            ["--from", "2024-2-01"], ["--to", "0000-01-01"],
            ["--to", "10000-01-01"], ["--from", "２０２６-01-01"],
            ["--from", SECRET], ["--page", "0"], ["--page", "10001"],
            ["--page", "9" * 5000],
            ["--from", "2026-03-02", "--to", "2026-03-01"],
            ["--head"], ["--from"],
        ]
        for args in bad_args:
            with self.subTest(args=args[:1]):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (patch.object(cli.subprocess, "Popen") as popen,
                      contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
                    self.assertEqual(cli.main(["widget"] + args), 1)
                popen.assert_not_called()
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn("--help", stderr.getvalue())
                self.assertNotIn(SECRET, stderr.getvalue())
                self.assertNotIn("Traceback", stderr.getvalue())
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(cli.subprocess, "Popen") as popen,
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            self.assertEqual(cli.main(["--head", "1"]), 1)
        popen.assert_not_called()
        self.assertEqual(stdout.getvalue(), "")

    def test_direct_helper_rejects_invalid_selection_types_before_spawning(self):
        cases = [
            {"head": True}, {"tail": 1.0}, {"head": "1"}, {"tail": 0},
            {"head": 10**100}, {"head": 1, "tail": 1},
            {"from_date": 20260101}, {"to_date": False},
            {"from_date": "2026-01-02", "to_date": "2026-01-01"},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                fake = FakeHelper()
                with self.assertRaises(cli.RecallFailure):
                    cli.run_helper("widget", False, popen_factory=fake, **kwargs)
                self.assertEqual(fake.calls, [])

    def test_report_operation_must_match_requested_mode(self):
        for args, payload in ((['widget'], quick_report()),
                              (['--quick', 'widget'], report())):
            with self.subTest(args=args):
                fake = FakeHelper(payload)
                code, stdout, _stderr = self.invoke(args, fake)
                self.assertEqual((code, stdout), (1, ''))
                self.assertEqual(len(fake.calls), 1)

    def test_quick_failure_does_not_retry_ranked_or_mention_gateway(self):
        fake = FakeHelper(quick_report(), code=1)
        code, stdout, stderr = self.invoke(["widget", "--quick"], fake)
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(len(fake.calls), 1)
        self.assertIn("quick search is unavailable", stderr)
        self.assertNotIn("check the local gateway", stderr)

    def test_query_validation_happens_before_spawning_and_does_not_echo(self):
        bad = ["", " ", "x" * 201, "a b c d e f g h i", "git\nsecret",
               "git\x00", "git\u202e", ";;;", "\U00020000" * 201]
        for query in bad:
            with self.subTest(query=repr(query)):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (patch.object(cli.subprocess, "Popen") as popen,
                      contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
                    self.assertEqual(cli.main([query]), 1)
                popen.assert_not_called()
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn("1-8 literal terms", stderr.getvalue())
                self.assertIn("--help", stderr.getvalue())
                self.assertNotIn("Traceback", stderr.getvalue())
        fake = FakeHelper(expected=("\U00020000" * 200).encode())
        code, _stdout, _stderr = self.invoke(["\U00020000" * 200], fake)
        self.assertEqual(code, 0)

    def test_only_fixed_status_lines_are_streamed(self):
        secret = SECRET + "\x1b[31m"
        fake = FakeHelper(stderr=("Searching sources.\n" + secret +
                                  "\nAnalyzing with qwen3-14b.\nRecall finished.\n").encode())
        code, stdout, stderr = self.invoke(["widget"], fake)
        self.assertEqual(code, 0)
        self.assertNotIn(SECRET, stdout + stderr)
        self.assertNotIn("\x1b", stdout + stderr)
        self.assertEqual(stderr.splitlines(), ["Searching sources.",
                                               "Analyzing with qwen3-14b.", "Recall finished."])

    def test_no_match_empty_selection_partial_and_skipped_are_distinct(self):
        empty = report()
        empty["results"] = []
        empty["inference"] = {"phase": "skipped", "selected_model": None}
        text = cli.format_report(empty)
        self.assertIn("No matches found", text)
        self.assertIn("skipped", text)
        self.assertNotIn("incomplete", text)
        empty["inference"] = {"phase": "finished", "selected_model": "qwen3-14b"}
        self.assertIn("No matches selected by the model", cli.format_report(empty))
        empty["inference"] = {"phase": "skipped", "selected_model": None}
        empty["coverage"][0]["status"] = "unavailable"
        text = cli.format_report(empty)
        self.assertIn("No results returned", text)
        self.assertIn("not a confirmed no-match", text)
        self.assertIn("beta / chat: unavailable", text)

    def test_partial_results_truncation_and_model_fallback_are_visible(self):
        data = report()
        data["coverage"][0]["status"] = "error"
        data["truncated"] = True
        data["inference"]["selected_model"] = "gpt-oss-20b"
        text = cli.format_report(data)
        self.assertIn("coverage was incomplete", text)
        self.assertIn("--page 2", text)
        self.assertIn("Model: gpt-oss-20b", text)

    def test_display_escapes_all_controls_formats_and_bidi(self):
        data = report()
        data["results"][0]["snippet"] = "safe\x1b[31m\nline\u202eend\u200b"
        text = cli.format_report(data)
        for char in ("\x1b", "\nline", "\u202e", "\u200b"):
            self.assertNotIn(char, text)
        self.assertIn(r"safe\x1b[31m\x0aline\u202eend\u200b", text)

    def test_report_schema_rejects_malicious_or_unfaithful_output(self):
        mutations = [
            lambda data: data.update(operation="search"),
            lambda data: data.update(schema_version=True),
            lambda data: data.update(results=data["results"] * 3),
            lambda data: data.update(coverage=data["coverage"][:3]),
            lambda data: data["inference"].update(selected_model="untrusted"),
            lambda data: data["results"][0].update(snippet="bad\x1b" + SECRET),
            lambda data: data["results"][0].update(id=SECRET),
            lambda data: data["results"][1].update(exit=-1),
            lambda data: data.update(extra=SECRET),
        ]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                data = report()
                mutate(data)
                fake = FakeHelper(data)
                code, stdout, stderr = self.invoke(["widget", "--json"], fake)
                self.assertEqual((code, stdout), (1, ""))
                self.assertNotIn(SECRET, stdout + stderr)
                self.assertNotIn("Traceback", stderr)
                self.assertIn("--help", stderr)
        for payload in (b"not json\n", b"{\"schema_version\":2,\"schema_version\":2}\n",
                        b"{\"x\":NaN}\n", b"\xff\n"):
            with self.subTest(payload=payload):
                fake = FakeHelper()
                fake.payload = payload
                code, stdout, stderr = self.invoke(["widget"], fake)
                self.assertEqual((code, stdout), (1, ""))
                self.assertNotIn("Traceback", stderr)

    def test_helper_failure_is_generic_and_no_private_diagnostics_escape(self):
        fake = FakeHelper(code=1, stderr=(SECRET + "\nRecall failed.\n").encode())
        code, stdout, stderr = self.invoke(["widget"], fake)
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("recall is unavailable", stderr)
        self.assertIn("--local-only", stderr)
        self.assertIn("--help", stderr)
        self.assertNotIn(SECRET, stderr)
        self.assertEqual(stderr.splitlines()[0], "Recall failed.")

    def test_oversized_stdout_is_bounded_and_rejected(self):
        fake = FakeHelper()
        # Emit far more than the OS pipe buffer so the child is still blocked
        # in write() when the parent rejects the output and kills it; a payload
        # that fits the buffer can let a fast child exit 0 first and make the
        # returncode assertion race. The size is produced at run time so it
        # cannot exceed the argv limit.
        fake.repeat = 4096
        with patch.object(cli, 'MAX_OUTPUT_BYTES', 9000):
            code, stdout, stderr = self.invoke(["widget"], fake)
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("recall is unavailable", stderr)
        self.assertIsNotNone(fake.process.poll())
        self.assertNotEqual(fake.process.returncode, 0)

    def test_timeout_kills_owned_process_group_and_cleans_up(self):
        fake = FakeHelper(sleep=30)
        status = io.StringIO()
        started = time.monotonic()
        with self.assertRaises(cli.RecallTimeout):
            cli.run_helper("widget", False, popen_factory=fake,
                           timeout=0.1, status_stream=status)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIsNotNone(fake.process.poll())
        self.assertEqual(fake.process.returncode, -signal.SIGKILL)
        self.assertTrue(fake.calls[0][1]["start_new_session"])

    def test_keyboard_interrupt_kills_child_and_main_returns_130(self):
        fake = FakeHelper(sleep=30)
        with (patch.object(cli.selectors.DefaultSelector, "select", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            cli.run_helper("widget", False, popen_factory=fake, status_stream=io.StringIO())
        self.assertEqual(fake.process.returncode, -signal.SIGKILL)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(cli, "run_helper", side_effect=KeyboardInterrupt),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            self.assertEqual(cli.main(["widget"]), 130)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("cancelled", stderr.getvalue())

    def test_child_cancellation_and_bad_arguments_have_safe_status(self):
        fake = FakeHelper(code=130)
        code, stdout, stderr = self.invoke(["widget"], fake)
        self.assertEqual((code, stdout), (130, ""))
        self.assertIn("cancelled", stderr)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
              patch.object(cli.subprocess, "Popen") as popen):
            self.assertEqual(cli.main([]), 1)
        popen.assert_not_called()
        self.assertIn("--help", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())


class IchnaSyncCliTests(unittest.TestCase):
    def setUp(self):
        # Mock both entry points, and fail if either mode starts a real child.
        self.sync = self.enterContext(patch.object(cli, "run_sync", create=True))
        self.search = self.enterContext(patch.object(cli, "run_helper", return_value=report()))
        self.enterContext(patch.object(cli.subprocess, "Popen", side_effect=AssertionError(
            "frontend tests must not spawn a child")))

    def invoke(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_sync_without_terms_routes_to_sync_and_displays_success(self):
        self.sync.return_value = {
            "status": "complete",
            "peers": [{"peer": "alpha", "status": "complete"}],
        }
        code, stdout, stderr = self.invoke(["--sync"])
        self.assertEqual(code, 0)
        self.sync.assert_called_once()
        args, kwargs = self.sync.call_args
        self.assertFalse(args[0] if args else kwargs["peers"])
        self.search.assert_not_called()
        self.assertRegex((stdout + "\n" + stderr).lower(),
                         r"(?m)^(?=.*\balpha\b)(?=.*\bcomplete\b).+$")

    def test_repeatable_peer_is_forwarded_and_partial_sync_is_reported(self):
        peers = ["user@192.0.2.10", "user@192.0.2.20"]
        self.sync.return_value = {
            "status": "incomplete",
            "peers": [
                {"peer": "alpha", "status": "complete"},
                {"peer": "beta", "status": "incomplete"},
            ],
        }
        code, stdout, stderr = self.invoke([
            "--sync", "--peer", peers[0], "--peer", peers[1],
        ])
        self.assertIsInstance(code, int)
        self.assertNotEqual(code, 0)
        self.sync.assert_called_once()
        args, kwargs = self.sync.call_args
        self.assertEqual(list(args[0] if args else kwargs["peers"]), peers)
        self.search.assert_not_called()
        output = (stdout + "\n" + stderr).lower()
        self.assertRegex(output, r"(?m)^(?=.*\balpha\b)(?=.*\bcomplete\b).+$")
        self.assertRegex(output, r"(?m)^(?=.*\bbeta\b)(?=.*\bincomplete\b).+$")
        self.assertIn("refresh", output)
        self.assertIn("merge", output)

    def test_incompatible_arguments_are_rejected_before_dispatch(self):
        cases = [
            ["--sync", "widget"], ["widget", "--sync"],
            ["--sync", "--quick"], ["--sync", "--local-only"],
            ["--sync", "--json"], ["--sync", "--source", "chat"],
            ["--sync", "--source", "all"], ["--sync", "--page", "1"],
            ["--sync", "--head", "1"], ["--sync", "--tail", "1"],
            ["--sync", "--from", "2026-01-01"], ["--sync", "--to", "2026-01-01"],
            ["--peer", "alpha"], ["widget", "--peer", "alpha"],
        ]
        for args in cases:
            with self.subTest(args=args):
                code, stdout, _stderr = self.invoke(args)
                self.assertIsInstance(code, int)
                self.assertNotEqual(code, 0)
                self.assertEqual(stdout, "")
                self.sync.assert_not_called()
                self.search.assert_not_called()

    def test_sync_as_a_literal_search_term_never_dispatches_sync(self):
        for args, query in ((["sync"], "sync"), (["--", "--sync"], "--sync")):
            with self.subTest(args=args):
                self.search.reset_mock()
                code, stdout, _stderr = self.invoke(args)
                self.assertEqual(code, 0)
                self.assertIn("synthetic chat evidence", stdout)
                self.search.assert_called_once_with(query, False, False)
                self.sync.assert_not_called()

    def test_keyboard_interrupt_during_sync_returns_130_without_searching(self):
        self.sync.side_effect = KeyboardInterrupt
        code, stdout, stderr = self.invoke(["--sync"])
        self.assertEqual(code, 130)
        self.sync.assert_called_once()
        self.search.assert_not_called()
        self.assertNotIn("Traceback", stdout + stderr)


class SyncAdapterBoundaryTests(unittest.TestCase):
    """Exercise the actual subprocess boundary using only synthetic children."""

    def launch(self, payload, code=0, stderr=SECRET, sleep=0):
        processes = []
        calls = []

        def fake(argv, **kwargs):
            calls.append((argv, kwargs))
            script = ("import sys,time\n"
                      f"sys.stderr.write({stderr!r});sys.stderr.flush()\n"
                      f"sys.stdout.buffer.write({payload!r});sys.stdout.flush()\n"
                      f"time.sleep({sleep!r})\n"
                      f"sys.exit({code!r})\n")
            child = REAL_POPEN([sys.executable, "-B", "-c", script], **kwargs)
            processes.append(child)
            return child

        return fake, processes, calls

    def test_valid_complete_and_incomplete_reports(self):
        for status, code in (("complete", 0), ("incomplete", 1)):
            expected = {"status": status, "peers": [{"peer": "alpha", "status": status}]}
            fake, _processes, calls = self.launch(json.dumps(expected).encode(), code)
            with self.subTest(status=status), patch.object(cli.subprocess, "Popen", side_effect=fake):
                self.assertEqual(cli.run_sync(["user@192.0.2.1"]), expected)
            self.assertEqual(calls[0][0][-2:], ["--peer", "user@192.0.2.1"])
            self.assertTrue(calls[0][1]["start_new_session"])
            self.assertEqual(calls[0][1]["stdin"], subprocess.DEVNULL)

    def test_bad_or_private_reports_and_wrong_return_code_are_not_displayed(self):
        complete = {"status": "complete", "peers": [{"peer": "alpha", "status": "complete"}]}
        cases = [(b"not json", 0), (b" " * 40000, 0),
                 (json.dumps(complete).encode(), 1),
                 (json.dumps({**complete, "private": SECRET}).encode(), 0),
                 (json.dumps({"status": "complete", "peers": [{"peer": SECRET + "\\n", "status": "complete"}]}).encode(), 0)]
        for payload, code in cases:
            fake, processes, _ = self.launch(payload, code)
            stdout, stderr = io.StringIO(), io.StringIO()
            with (self.subTest(payload=payload[:30]),
                  patch.object(cli.subprocess, "Popen", side_effect=fake),
                  contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
                self.assertEqual(cli.main(["--sync"]), 1)
            self.assertNotIn(SECRET, stdout.getvalue() + stderr.getvalue())
            self.assertIn("NOT confirmed", stderr.getvalue())
            self.assertIsNotNone(processes[0].poll())

    def test_prevalidation_failure_is_distinct_and_never_echoes_diagnostics(self):
        fake, _processes, _ = self.launch(b"", 2)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(cli.subprocess, "Popen", side_effect=fake),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            self.assertEqual(cli.main(["--sync", "--peer", "invalid"]), 2)
        self.assertIn("no synchronization was attempted", stderr.getvalue())
        self.assertNotIn("retry is safe", stderr.getvalue())
        self.assertNotIn(SECRET, stdout.getvalue() + stderr.getvalue())

    def test_termination_kills_owned_writer_and_restores_signal_handlers(self):
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum):
                previous = signal.getsignal(signum)
                fake, processes, _ = self.launch(b"", sleep=30)
                stdout, stderr = io.StringIO(), io.StringIO()
                with (patch.object(cli.subprocess, "Popen", side_effect=fake),
                      patch.object(cli.selectors.DefaultSelector, "select",
                                   side_effect=lambda *_: os.kill(os.getpid(), signum)),
                      contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
                    self.assertEqual(cli.main(["--sync"]), 128 + signum)
                self.assertEqual(processes[0].returncode, -signal.SIGKILL)
                self.assertEqual(signal.getsignal(signum), previous)
                self.assertIn("merge may already", stderr.getvalue())

    def test_cancellation_and_timeout_are_incomplete(self):
        fake, _processes, _ = self.launch(b"", 130)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(cli.subprocess, "Popen", side_effect=fake),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            self.assertEqual(cli.main(["--sync"]), 130)
        self.assertIn("merge may already", stderr.getvalue())
        fake, processes, _ = self.launch(b"", sleep=30)
        with (patch.object(cli.subprocess, "Popen", side_effect=fake),
              patch.object(cli, "TIMEOUT_SECONDS", 0.1),
              self.assertRaises(cli.RecallTimeout)):
            cli.run_sync(["alpha"])
        self.assertEqual(processes[0].returncode, -signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
