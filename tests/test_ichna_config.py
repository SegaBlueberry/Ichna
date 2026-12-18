"""Configuration contract and read-only config check: synthetic files only.

Run: python3 -B -m unittest discover -s tests -p test_ichna_config.py -v
"""
from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
ICHNA = ROOT
SCHEMA = ICHNA / "schema/ichna-config.schema.json"
FIXTURES = ICHNA / "schema/fixtures/config"
with patch.object(sys, "path", [str(ICHNA), *sys.path]):
    spec = importlib.util.spec_from_file_location("config_check_tested",
                                                  ICHNA / "config_check.py")
    cc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cc)
sv = cc.sv


def loopback(overrides=None):
    inference = {"provider": "openai-compatible",
                 "endpoint": "http://127.0.0.1:4000/v1/chat/completions",
                 "model": "some-model", "api_key_env": "ICHNA_TEST_KEY",
                 "allow_remote": False, "timeout_seconds": 120}
    inference.update(overrides or {})
    return {"recall": {"mode": "ranked"}, "inference": inference}


class ConfigSchemaTests(unittest.TestCase):
    def setUp(self):
        self.schema = sv.load_schema(SCHEMA)

    def assertConfig(self, document, valid=True):
        with self.subTest(document=document):
            if valid:
                sv.validate(document, self.schema, self.schema)
            else:
                with self.assertRaises(sv.Invalid):
                    sv.validate(document, self.schema, self.schema)

    def test_schema_is_audited(self):
        self.assertEqual(self.schema["$schema"],
                         "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(self.schema["$id"], "urn:ichna:config:1")
        self.assertFalse(self.schema["additionalProperties"])
        self.assertEqual(set(self.schema["properties"]),
                         {"contract", "version", "archive", "recall", "peers", "plugins",
                          "remote", "inference"})

    def test_remote_runtime_schema_and_quoting(self):
        self.assertConfig({"remote": {"runtime": "~/ichna-runtime"}})
        self.assertConfig({"remote": {"runtime": "/opt/ichna"}})
        for bad in ("relative/path", "~/has space", '~/quote"x', "~/semi;colon"):
            self.assertConfig({"remote": {"runtime": bad}}, valid=False)
        self.assertEqual(
            cc.ec.remote_script("sync.py", environ={}, home=Path("/home/t")),
            '"$HOME/.local/share/ichna/sync.py"')

    def test_fixtures(self):
        for name in ("minimal", "full"):
            with self.subTest(fixture=name):
                document = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
                sv.validate(document, self.schema, self.schema)
        unknown = json.loads((FIXTURES / "unknown-key.json").read_text(encoding="utf-8"))
        with self.assertRaises(sv.Invalid):
            sv.validate(unknown, self.schema, self.schema)

    def test_unknown_and_wrong_values_are_rejected(self):
        self.assertConfig({})
        self.assertConfig({"recall": {"mode": "quick"}})
        self.assertConfig({"recall": {"mode": "quick", "threads": 4}}, valid=False)
        self.assertConfig({"recall": {"mode": "auto"}}, valid=False)
        self.assertConfig({"recall": {"max_results": 33}}, valid=False)
        self.assertConfig({"archive": {"mode": "0644"}}, valid=False)
        self.assertConfig({"archive": {"path": "relative/path.sqlite3"}}, valid=False)
        self.assertConfig({"version": 2}, valid=False)
        self.assertConfig({"contract": "ichna.recall"}, valid=False)
        self.assertConfig({"peers": [{"name": "Laptop", "transport": "ssh",
                                      "address": "laptop.lan"}]}, valid=False)
        self.assertConfig({"peers": [{"name": "laptop", "address": "laptop.lan"}]},
                          valid=False)
        self.assertConfig({"peers": [{"name": "laptop", "transport": "smb",
                                      "address": "laptop.lan"}]}, valid=False)
        self.assertConfig({"inference": {"provider": "openai"}}, valid=False)
        self.assertConfig({"inference": {"provider": "openai-compatible"}}, valid=False)
        self.assertConfig({"inference": {"provider": "openai-compatible",
                                         "endpoint": "http://127.0.0.1/",
                                         "model": "m", "api_key_env": "lowercase"}},
                          valid=False)
        self.assertConfig({"inference": {"provider": "none", "api_key": "sk-real-key"}},
                          valid=False)


class ConfigCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(
            prefix="ichna-config-",
            dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None,
        )
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def write(self, text, name="ichna.toml"):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_defaults_are_complete_and_valid(self):
        report = cc.check({}, environ={}, archive_exists=None)
        self.assertTrue(report["valid"])
        self.assertEqual(report["contract"], "ichna.config")
        self.assertEqual(report["version"], 1)
        self.assertEqual(report["effective"]["recall"],
                         {"mode": "quick", "max_results": 32,
                          "deadline_seconds": 45, "local_only": False})
        self.assertEqual(report["effective"]["inference"]["provider"], "none")
        self.assertEqual(report["effective"]["peers"], [])
        self.assertEqual(report["sources"]["recall.mode"], "default")
        self.assertFalse(report["api_key_present"])

    def test_file_values_override_defaults_and_keep_provenance(self):
        report = cc.check({"recall": {"max_results": 5}}, environ={})
        self.assertEqual(report["effective"]["recall"]["max_results"], 5)
        self.assertEqual(report["effective"]["recall"]["mode"], "quick")
        self.assertEqual(report["sources"]["recall.max_results"], "file")
        self.assertEqual(report["sources"]["recall.mode"], "default")

    def test_duplicate_peers_are_rejected(self):
        peers = [{"name": "laptop", "transport": "ssh", "address": "a.lan"},
                 {"name": "laptop", "transport": "ssh", "address": "b.lan"}]
        report = cc.check({"peers": peers}, environ={})
        self.assertFalse(report["valid"])
        self.assertIn("duplicate_peer", [item["code"] for item in report["errors"]])

        same = [{"name": "one", "transport": "ssh", "address": "a.lan"},
                {"name": "two", "transport": "ssh", "address": "A.LAN"}]
        report = cc.check({"peers": same}, environ={})
        self.assertFalse(report["valid"])
        self.assertIn("duplicate_address", [item["code"] for item in report["errors"]])

    def test_peer_matching_local_hostname_warns(self):
        report = cc.check({"peers": [{"name": "laptop", "transport": "ssh",
                                      "address": "laptop.lan"}]},
                          environ={}, local_host="laptop")
        self.assertTrue(report["valid"])
        self.assertIn("peer_is_local", [item["code"] for item in report["warnings"]])

    def test_ranked_without_a_provider_is_invalid(self):
        report = cc.check({"recall": {"mode": "ranked"}}, environ={})
        self.assertFalse(report["valid"])
        self.assertEqual([item["code"] for item in report["errors"]],
                         ["ranked_without_provider"])

    def test_local_only_with_peers_warns(self):
        report = cc.check({"recall": {"local_only": True},
                           "peers": [{"name": "laptop", "transport": "ssh",
                                      "address": "laptop.lan"}]}, environ={})
        self.assertTrue(report["valid"])
        self.assertIn("unused_peers", [item["code"] for item in report["warnings"]])

    def test_endpoint_scope_never_resolves_names(self):
        cases = {
            "http://127.0.0.1:4000/v1": "loopback",
            "http://localhost:4000/v1": "loopback",
            "http://[::1]:4000/v1": "loopback",
            "http://10.1.2.3:4000/v1": "private",
            "http://198.51.100.5:4000/v1": "private",
            "http://169.254.10.10:4000/v1": "private",
            "https://api.example.com/v1": "named",
            "https://8.8.8.8/v1": "public",
            "https://api.internal.lan/v1": "named",
            "not a url": "invalid",
            "": "invalid",
        }
        for endpoint, scope in cases.items():
            with self.subTest(endpoint=endpoint):
                self.assertEqual(cc.endpoint_scope(endpoint), scope)

    def test_remote_endpoint_requires_opt_in(self):
        for endpoint in ("https://api.example.com/v1", "https://8.8.8.8/v1"):
            with self.subTest(endpoint=endpoint):
                report = cc.check(loopback({"endpoint": endpoint,
                                            "allow_remote": False}), environ={})
                self.assertFalse(report["valid"])
                self.assertIn("remote_endpoint_requires_opt_in",
                              [item["code"] for item in report["errors"]])
                allowed = cc.check(loopback({"endpoint": endpoint,
                                             "allow_remote": True}), environ={})
                self.assertTrue(allowed["valid"])

    def test_private_endpoint_needs_no_opt_in(self):
        report = cc.check(loopback({"endpoint": "https://10.0.0.5/v1"}), environ={})
        self.assertTrue(report["valid"])

    def test_plaintext_and_credential_warnings(self):
        report = cc.check(loopback({"endpoint": "http://10.0.0.5:4000/v1"}), environ={})
        codes = [item["code"] for item in report["warnings"]]
        self.assertIn("plaintext_endpoint", codes)
        self.assertIn("missing_credential", codes)
        present = cc.check(loopback({"endpoint": "http://10.0.0.5:4000/v1"}),
                           environ={"ICHNA_TEST_KEY": "sk-test-secret"})
        codes = [item["code"] for item in present["warnings"]]
        self.assertNotIn("missing_credential", codes)
        self.assertTrue(present["api_key_present"])
        self.assertNotIn("sk-test-secret", json.dumps(present))

    def test_unused_inference_settings_warn(self):
        report = cc.check({"inference": {"provider": "none",
                                         "model": "leftover"}}, environ={})
        self.assertTrue(report["valid"])
        self.assertIn("inference_disabled", [item["code"] for item in report["warnings"]])

    def test_missing_archive_warns_but_does_not_fail(self):
        report = cc.check({}, environ={}, archive_exists=False)
        self.assertTrue(report["valid"])
        self.assertIn("archive_missing", [item["code"] for item in report["warnings"]])

    def test_path_precedence(self):
        with patch.dict(os.environ, {"HOME": "/home/t"}, clear=True):
            self.assertEqual(cc.config_path(),
                             Path("/home/t/.config/ichna/ichna.toml"))
        with patch.dict(os.environ, {"HOME": "/home/t", "XDG_CONFIG_HOME": "/x"},
                        clear=True):
            self.assertEqual(cc.config_path(), Path("/x/ichna/ichna.toml"))
        with patch.dict(os.environ, {"HOME": "/home/t", "XDG_CONFIG_HOME": "/x",
                                     "ICHNA_CONFIG": "/e/c.toml"}, clear=True):
            self.assertEqual(cc.config_path(), Path("/e/c.toml"))
            self.assertEqual(cc.config_path("/explicit.toml"), Path("/explicit.toml"))


class ConfigCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(
            prefix="ichna-cli-",
            dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None,
        )
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.environ = {"HOME": str(self.home), "USER": "tester"}

    def run_cli(self, arguments):
        buffer = io.StringIO()
        with patch.dict(os.environ, self.environ, clear=True), redirect_stdout(buffer):
            code = cc.main(arguments)
        return code, buffer.getvalue()

    def test_missing_file_uses_defaults(self):
        code, output = self.run_cli(["--json", "--path", str(self.root / "absent.toml")])
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertTrue(report["valid"])
        self.assertFalse(report["config_present"])
        self.assertEqual(report["effective"]["inference"]["provider"], "none")
        self.assertIn("archive_missing", [item["code"] for item in report["warnings"]])

    def test_valid_file_renders_effective_values(self):
        path = self.root / "ichna.toml"
        path.write_text('[recall]\nmax_results = 5\n', encoding="utf-8")
        code, output = self.run_cli(["--path", str(path)])
        self.assertEqual(code, 0)
        self.assertIn("recall.max_results = 5 (file)", output)
        self.assertIn("recall.mode = 'quick' (default)", output)
        self.assertIn("Valid configuration.", output)

    def test_invalid_file_exits_two_and_names_the_path(self):
        path = self.root / "ichna.toml"
        path.write_text('[recall]\nmode = "ranked"\n', encoding="utf-8")
        code, output = self.run_cli(["--json", "--path", str(path)])
        self.assertEqual(code, 2)
        report = json.loads(output)
        self.assertFalse(report["valid"])
        self.assertEqual(report["errors"][0]["code"], "ranked_without_provider")

    def test_toml_error_reports_position_without_echoing_content(self):
        path = self.root / "broken.toml"
        path.write_text('[recall\nmode = "sk-supersecret-value"\n', encoding="utf-8")
        code, output = self.run_cli(["--json", "--path", str(path)])
        self.assertEqual(code, 2)
        report = json.loads(output)
        self.assertEqual(report["errors"][0]["code"], "parse_error")
        self.assertIn("line", report["errors"][0]["text"])
        self.assertNotIn("sk-supersecret-value", output)

    def test_credential_value_never_reaches_output(self):
        self.environ["ICHNA_TEST_KEY"] = "sk-do-not-print-me"
        path = self.root / "ichna.toml"
        path.write_text('[recall]\nmode = "ranked"\n\n[inference]\n'
                        'provider = "openai-compatible"\n'
                        'endpoint = "https://10.0.0.5/v1/chat/completions"\n'
                        'model = "some-model"\napi_key_env = "ICHNA_TEST_KEY"\n',
                        encoding="utf-8")
        code, output = self.run_cli(["--json", "--path", str(path)])
        self.assertEqual(code, 0)
        self.assertNotIn("sk-do-not-print-me", output)
        self.assertTrue(json.loads(output)["api_key_present"])

    def test_credential_key_in_the_file_is_rejected_and_never_echoed(self):
        path = self.root / "ichna.toml"
        path.write_text('[inference]\nprovider = "none"\n'
                        'api_key = "sk-literal-secret"\n', encoding="utf-8")
        code, output = self.run_cli(["--path", str(path)])
        self.assertEqual(code, 2)
        self.assertNotIn("sk-literal-secret", output)
        self.assertIn("unexpected properties", output)

    def test_check_touches_no_archive_network_or_process(self):
        path = self.root / "ichna.toml"
        path.write_text('[recall]\nmode = "quick"\n', encoding="utf-8")
        before = self.snapshot()
        with patch("socket.socket", side_effect=AssertionError("network")), \
                patch.object(sqlite3, "connect", side_effect=AssertionError("archive")), \
                patch.object(subprocess, "Popen", side_effect=AssertionError("process")):
            code, _ = self.run_cli(["--json", "--path", str(path)])
        self.assertEqual(code, 0)
        self.assertEqual(before, self.snapshot())

    def snapshot(self):
        return {str(item.relative_to(self.root)):
                (hashlib.sha256(item.read_bytes()).hexdigest(), item.stat().st_mtime_ns)
                for item in self.root.rglob("*") if item.is_file()}


if __name__ == "__main__":
    unittest.main()
