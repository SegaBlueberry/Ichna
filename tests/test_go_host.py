"""Cross-host contract tests for the Go/Wazero runner.

The Go test suite executes the guest. These tests run everywhere, without a Go
toolchain, and pin the parts that must not drift: the embedded manifests, the
schema copies and the differential golden the Go host checks against.
"""
import gzip
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cull  # noqa: E402

GO = ROOT / "go"
HOST = GO / "host"


def canonical(value):
    return json.loads(json.dumps(value))


class ManifestParityTests(unittest.TestCase):
    def test_go_manifest_matches_the_python_plugin(self):
        manifests = sorted((HOST / "plugins").glob("*/*.json"))
        self.assertTrue(manifests, "the Go host ships at least one manifest")
        for path in manifests:
            with self.subTest(manifest=str(path.relative_to(ROOT))):
                host = path.parent.name
                plugin_id = path.stem
                self.assertEqual(host, "cull")
                manifest = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(canonical(manifest),
                                 canonical(cull.get(plugin_id).MANIFEST))


class SchemaParityTests(unittest.TestCase):
    def test_embedded_schemas_match_the_published_contracts(self):
        for name in ("cull", "stele", "mnemai"):
            with self.subTest(schema=name):
                published = json.loads(
                    (ROOT / f"schema/{name}-plugin-v1.schema.json").read_text())
                embedded = json.loads(
                    (HOST / f"schemas/{name}-plugin-v1.schema.json").read_text())
                self.assertEqual(embedded, published)


class DifferentialTests(unittest.TestCase):
    def test_go_golden_matches_the_python_policy(self):
        records = json.loads(
            (HOST / "testdata/age-records.json").read_text(encoding="utf-8"))
        metadata = [{key: record[key] for key in cull.FIELDS} for record in records]
        expected = cull.decide("age", metadata, {
            "retention_days": 180, "now": "2026-06-01T00:00:00.000000Z"})
        golden = json.loads(
            (HOST / "testdata/age-decisions.json").read_text(encoding="utf-8"))
        self.assertEqual(golden, canonical(expected))

    def test_shipped_guest_is_a_bounded_wasm_module(self):
        archive = HOST / "plugins/cull/age.wasm.gz"
        self.assertTrue(archive.is_file(), "build the guest before committing")
        data = gzip.decompress(archive.read_bytes())
        self.assertEqual(data[:4], b"\x00asm")
        self.assertLess(len(data), 16 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
