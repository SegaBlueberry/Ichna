"""Contract tests for Stele, the sink plugin host.

No real export target is reused between tests. The tests prove the manifest
contract, atomic private output, declared-destination enforcement and the
disable switch without opening a live archive.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ichna_config  # noqa: E402
import schema_validate as sv  # noqa: E402
import stele  # noqa: E402


def fake_module(manifest, name="fake.sink"):
    return type("FakeSink", (), {"__name__": name, "MANIFEST": manifest})


BASE = {
    "contract": "ichna.stele.plugin",
    "version": 1,
    "id": "fixture",
    "kind": "sink",
    "mode": "export",
    "redaction_profile": "prose",
    "description": "Synthetic sink.",
    "capabilities": ({"kind": "fs.write_jsonl", "path": "~/"},),
}


class ManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = sv.load_schema(ROOT / "schema/stele-plugin-v1.schema.json")

    def test_shipped_manifest_validates(self):
        for plugin in stele.registry():
            with self.subTest(plugin=plugin.MANIFEST["id"]):
                sv.validate(json.loads(json.dumps(plugin.MANIFEST)),
                            self.schema, self.schema)

    def test_wrong_kind_is_rejected(self):
        with self.assertRaises(AssertionError):
            stele._validate(fake_module(dict(BASE, kind="source")))

    def test_traversal_path_is_rejected(self):
        with self.assertRaises(AssertionError):
            stele._validate(fake_module(dict(
                BASE, capabilities=({"kind": "fs.write_jsonl", "path": "~/../etc"},))))

    def test_unknown_capability_is_rejected(self):
        with self.assertRaises(AssertionError):
            stele._validate(fake_module(dict(
                BASE, capabilities=({"kind": "fs.append", "path": "~/"},))))


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stele-test-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.destination = self.home / "exports/selection.jsonl"
        ichna_config.reset()
        self.addCleanup(ichna_config.reset)

    def records(self):
        return [
            {"id": "a", "text": "token sk-abcdefgh12345678", "host": "fixture",
             "time": "2026-01-01T00:00:00.000000Z", "memory_schema": 1},
            {"id": "b", "text": "benign evidence", "host": "fixture",
             "time": "2026-01-02T00:00:00.000000Z", "memory_schema": 1},
        ]

    def test_export_is_private_atomic_and_redacted(self):
        result = stele.export_records(self.records(), self.destination, home=self.home)
        self.assertEqual(result["records"], 2)
        self.assertEqual(self.destination.stat().st_mode & 0o077, 0)
        lines = self.destination.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        payload = "\n".join(lines)
        self.assertNotIn("sk-abcdefgh12345678", payload)
        self.assertIn("[REDACTED]", payload)

    def test_reexport_replaces_rather_than_appends(self):
        stele.export_records(self.records(), self.destination, home=self.home)
        stele.export_records(self.records()[:1], self.destination, home=self.home)
        self.assertEqual(len(self.destination.read_text().splitlines()), 1)

    def test_destination_outside_the_declared_root_is_refused(self):
        with self.assertRaises(stele.SteleError):
            stele.export_records(self.records(), Path("/tmp/outside.jsonl"),
                                 home=self.home)

    def test_disabled_sink_is_refused(self):
        config = self.home / "ichna.toml"
        config.write_text("[plugins.stele]\njsonl = false\n", encoding="utf-8")
        ichna_config.reset()
        with self.assertRaises(stele.SteleError):
            stele.export_records(self.records(), self.destination,
                                 home=self.home, path=config)

    def test_describe_reports_the_sink_and_switch(self):
        config = self.home / "ichna.toml"
        config.write_text("[plugins.stele]\njsonl = false\n", encoding="utf-8")
        ichna_config.reset()
        rows = {item["id"]: item for item in stele.describe(home=self.home, path=config)}
        self.assertFalse(rows["jsonl"]["enabled"])
        self.assertEqual(rows["jsonl"]["host"], "stele")
        self.assertEqual(rows["jsonl"]["redaction_profile"], "prose")


if __name__ == "__main__":
    unittest.main()
