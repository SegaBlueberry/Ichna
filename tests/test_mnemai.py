"""Contract tests for Mnemai, the source plugin host.

No live archive or source store is opened. The tests prove that shipped
manifests validate against the published contract, that configuration can
disable a plugin without weakening redaction, and that a plugin cannot read a
path it did not declare.
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ichna_config  # noqa: E402
import mnemai  # noqa: E402
import query  # noqa: E402
import redact  # noqa: E402
import schema_validate as sv  # noqa: E402


def fake_module(manifest, name="fake.plugin"):
    return type("FakePlugin", (), {"__name__": name, "MANIFEST": manifest})


BASE = {
    "contract": "ichna.mnemai.plugin",
    "version": 1,
    "id": "fixture",
    "kind": "chat",
    "mode": "ingest",
    "redaction_profile": "prose",
    "description": "Synthetic plugin.",
    "capabilities": ({"kind": "fs.read_jsonl", "path": "~/.fixture"},),
}


class ManifestSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = sv.load_schema(ROOT / "schema/mnemai-plugin-v1.schema.json")

    def test_every_shipped_manifest_validates(self):
        for plugin in mnemai.registry():
            with self.subTest(plugin=plugin.MANIFEST["id"]):
                document = json.loads(json.dumps(plugin.MANIFEST))
                sv.validate(document, self.schema, self.schema)

    def test_manifest_requires_the_published_contract(self):
        broken = dict(BASE)
        broken.pop("contract")
        with self.assertRaises(AssertionError):
            mnemai._validate(fake_module(broken))

    def test_manifest_rejects_traversal_and_absolute_paths(self):
        for path in ("~/../etc/passwd", "/etc/passwd", "~/"):
            with self.subTest(path=path):
                broken = dict(BASE, capabilities=({"kind": "fs.read_jsonl", "path": path},))
                with self.assertRaises(AssertionError):
                    mnemai._validate(fake_module(broken))

    def test_only_chat_plugins_may_declare_a_client(self):
        broken = dict(BASE, kind="command", mode="live", client="shell")
        with self.assertRaises(AssertionError):
            mnemai._validate(fake_module(broken))

    def test_unknown_capability_is_rejected(self):
        broken = dict(BASE, capabilities=({"kind": "shell.exec", "path": "~/.fixture"},))
        with self.assertRaises(AssertionError):
            mnemai._validate(fake_module(broken))


class RegistryTests(unittest.TestCase):
    def test_registry_is_the_expected_first_party_set(self):
        self.assertEqual([plugin.MANIFEST["id"] for plugin in mnemai.registry()],
                         ["opencode", "claude", "atuin"])

    def test_modes_match_the_record_class(self):
        self.assertEqual(mnemai.get("opencode").MANIFEST["mode"], "ingest")
        self.assertEqual(mnemai.get("claude").MANIFEST["mode"], "ingest")
        self.assertEqual(mnemai.get("atuin").MANIFEST["mode"], "live")
        self.assertEqual(mnemai.get("atuin").MANIFEST["redaction_profile"], "shell")
        self.assertEqual(mnemai.get("opencode").MANIFEST["redaction_profile"], "prose")

    def test_client_names_come_from_chat_manifests(self):
        names = mnemai.client_names()
        self.assertIn("opencode", names)
        self.assertIn("claude", names)
        self.assertIn("claude_code", names)
        self.assertNotIn("atuin", names)

    def test_unknown_plugin_fails_closed(self):
        with self.assertRaises(mnemai.PluginError):
            mnemai.get("not-a-plugin")

    def test_ingest_only_accepts_ingest_plugins(self):
        with self.assertRaises(mnemai.PluginError):
            mnemai.ingest_one("atuin", None)


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mnemai-test-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.config = self.home / "ichna.toml"
        ichna_config.reset()
        self.addCleanup(ichna_config.reset)

    def test_absent_configuration_means_enabled(self):
        self.assertTrue(mnemai.enabled("atuin", path=self.config))
        self.assertTrue(mnemai.enabled("opencode", path=self.config))

    def test_explicit_false_disables_only_that_plugin(self):
        self.config.write_text("[plugins.mnemai]\natuin = false\n", encoding="utf-8")
        ichna_config.reset()
        self.assertFalse(mnemai.enabled("atuin", path=self.config))
        self.assertTrue(mnemai.enabled("opencode", path=self.config))

    def test_unknown_plugin_key_is_rejected_not_ignored(self):
        self.config.write_text("[plugins.mnemai]\nnope = false\n", encoding="utf-8")
        ichna_config.reset()
        with self.assertRaises(ichna_config.ConfigError):
            mnemai.enabled("atuin", path=self.config)

    def test_describe_reports_configuration_and_availability(self):
        self.config.write_text("[plugins.mnemai]\natuin = false\n", encoding="utf-8")
        ichna_config.reset()
        rows = {item["id"]: item for item in mnemai.describe(home=self.home, path=self.config)}
        self.assertFalse(rows["atuin"]["enabled"])
        self.assertFalse(rows["atuin"]["available"])
        self.assertEqual(rows["atuin"]["redaction_profile"], "shell")
        self.assertEqual(rows["atuin"]["mode"], "live")
        self.assertTrue(rows["opencode"]["enabled"])

    def test_inspect_unknown_plugin_fails_closed(self):
        with self.assertRaises(mnemai.PluginError):
            mnemai.inspect("nope", home=self.home, path=self.config)


class HostCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mnemai-host-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.ctx = mnemai.HostContext(
            None, self.home, "fixture-host", mnemai.get("atuin").MANIFEST)

    def test_declared_path_is_allowed(self):
        target = self.home / ".local/share/atuin/history.db"
        self.assertEqual(self.ctx.guard("sqlite.read", target), target.resolve())

    def test_undeclared_path_is_refused(self):
        for path in (self.home / ".ssh/id_rsa", Path("/etc/passwd")):
            with self.subTest(path=path):
                with self.assertRaises(query.IchnaError):
                    self.ctx.guard("sqlite.read", path)

    def test_capability_kind_must_match(self):
        target = self.home / ".local/share/atuin/history.db"
        with self.assertRaises(query.IchnaError):
            self.ctx.guard("fs.read_jsonl", target)

    def test_live_dispatch_uses_the_plugin_module(self):
        plugin = mnemai.get("atuin")
        with patch.object(plugin, "search", return_value=[{"id": "x"}]) as search:
            result = mnemai.live_search("atuin", "git", "host-a", offset=2)
        self.assertEqual(result, [{"id": "x"}])
        search.assert_called_once_with("git", queried_pc="host-a", offset=2)

    def test_live_dispatch_rejects_ingest_plugins(self):
        with self.assertRaises(mnemai.PluginError):
            mnemai.live_search("opencode", "text", "host-a")

    def test_host_applies_the_declared_profile_not_the_plugin(self):
        self.assertEqual(mnemai.profile_for("atuin"), "shell")
        record = self.ctx.redact({"command": "tool fake\x01secret",
                                  "cwd": "/home/alice/private"})
        self.assertEqual(record["command"], redact.WITHHELD)
        self.assertNotIn("alice", record["cwd"])


class PluginCliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "ichna"), *args],
            capture_output=True, text=True, timeout=30)

    def test_plugin_list_is_the_discovery_root(self):
        result = self.run_cli("plugin", "list")
        self.assertEqual(result.returncode, 0, result.stderr)
        for host in ("mnemai", "stele", "cull"):
            self.assertIn(host, result.stdout)
        for plugin_id in ("opencode", "claude", "atuin", "jsonl", "age"):
            self.assertIn(plugin_id, result.stdout)

    def test_inspect_reports_non_sensitive_manifest_fields(self):
        result = self.run_cli("plugin", "mnemai", "inspect", "atuin")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["id"], "atuin")
        self.assertEqual(report["redaction_profile"], "shell")
        self.assertEqual(report["mode"], "live")

    def test_unknown_plugin_command_is_rejected(self):
        result = self.run_cli("plugin", "stele")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
