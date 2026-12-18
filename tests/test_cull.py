"""Contract tests for Cull, the pruning-policy host, and its age policy.

The tests use a temporary archive. They prove that a policy sees metadata only,
that malformed or failed decisions keep records, and that the core still owns
the backup and deletion.
"""
import json
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cull  # noqa: E402
import ichna_config  # noqa: E402
import query  # noqa: E402
import schema_validate as sv  # noqa: E402


def record(identifier, time):
    return {"id": identifier, "time": time, "source": "chat", "kind": "user",
            "host": "fixture", "session_id": "s", "text": "must not reach a policy"}


NOW = "2026-06-01T00:00:00.000000Z"
OLD = "2025-01-01T00:00:00.000000Z"
NEW = "2026-05-01T00:00:00.000000Z"


class ManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = sv.load_schema(ROOT / "schema/cull-plugin-v1.schema.json")

    def test_shipped_manifest_validates(self):
        for plugin in cull.registry():
            with self.subTest(plugin=plugin.MANIFEST["id"]):
                sv.validate(json.loads(json.dumps(plugin.MANIFEST)),
                            self.schema, self.schema)

    def test_capabilities_are_forbidden_for_a_policy(self):
        manifest = dict(cull.get("age").MANIFEST,
                        capabilities=({"kind": "sqlite.read", "path": "~/x"},))
        module = type("FakePolicy", (), {"__name__": "fake", "MANIFEST": manifest})
        with self.assertRaises(AssertionError):
            cull._validate(module)


class AgePolicyTests(unittest.TestCase):
    def test_old_drops_new_and_unknown_keep(self):
        records = [record("old", OLD), record("new", NEW), record("unknown", "")]
        result = cull.decide("age", records,
                             {"retention_days": 180, "now": NOW})
        by_id = {item["id"]: item for item in result["decisions"]}
        self.assertEqual(result["error"], None)
        self.assertEqual(by_id["old"]["decision"], "drop")
        self.assertEqual(by_id["new"]["decision"], "keep")
        self.assertEqual(by_id["unknown"]["decision"], "keep")

    def test_policy_receives_no_text(self):
        seen = {}

        def evaluate(records, **options):
            seen["records"] = records
            return [{"id": item["id"], "decision": "keep",
                     "reason": "seen", "expires_at": None} for item in records]

        fake = type("FakePolicy", (), {"__name__": "fake", "MANIFEST": {}})
        with patch.object(cull, "get", return_value=fake):
            fake.evaluate = evaluate
            cull.decide("fake", [record("one", NEW)])
        self.assertEqual(set(seen["records"][0]), set(cull.FIELDS))
        self.assertNotIn("text", seen["records"][0])

    def test_malformed_decisions_keep(self):
        fake = type("FakePolicy", (), {
            "__name__": "fake", "MANIFEST": {},
            "evaluate": lambda records, **options: [
                {"id": "one", "decision": "delete-everything", "reason": "bad",
                 "expires_at": None}]})
        with patch.object(cull, "get", return_value=fake):
            result = cull.decide("fake", [record("one", NEW)])
        self.assertEqual(result["decisions"][0]["decision"], "keep")
        self.assertEqual(result["decisions"][0]["reason"], "no-decision")

    def test_policy_error_keeps_every_record(self):
        def explode(records, **options):
            raise RuntimeError("private detail must not escape")

        fake = type("FakePolicy", (), {"__name__": "fake", "MANIFEST": {},
                                       "evaluate": explode})
        with patch.object(cull, "get", return_value=fake):
            result = cull.decide("fake", [record("one", NEW)])
        self.assertEqual(result["error"], "policy-error")
        self.assertEqual(result["decisions"][0]["decision"], "keep")
        self.assertEqual(result["decisions"][0]["reason"], "policy-error")
        self.assertNotIn("private detail", str(result))


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="cull-test-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.config = self.home / "ichna.toml"
        ichna_config.reset()
        self.addCleanup(ichna_config.reset)

    def test_default_policy_is_age(self):
        self.assertEqual(ichna_config.cull_policy(path=self.config), "age")
        self.assertTrue(cull.enabled("age", path=self.config))
        self.assertFalse(cull.enabled("none", path=self.config))

    def test_none_disables_the_policy(self):
        self.config.write_text('[plugins.cull]\npolicy = "none"\n', encoding="utf-8")
        ichna_config.reset()
        self.assertEqual(ichna_config.cull_policy(path=self.config), "none")
        self.assertFalse(cull.enabled("age", path=self.config))

    def test_unknown_policy_is_rejected_by_schema(self):
        self.config.write_text('[plugins.cull]\npolicy = "nope"\n', encoding="utf-8")
        ichna_config.reset()
        with self.assertRaises(ichna_config.ConfigError):
            ichna_config.cull_policy(path=self.config)


class CorePruneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="cull-prune-")
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "archive.sqlite3"
        self.conn = query.connect_db(self.db)
        self.addCleanup(self.conn.close)
        ichna_config.reset()
        self.addCleanup(ichna_config.reset)
        for identifier, moment in (("old", OLD), ("new", query.now()), ("unknown", "")):
            self.conn.execute(
                "INSERT INTO records (id,source,source_id,kind,time,text,host,origin,ingested_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (identifier, "chat", identifier, "user", moment, "text " + identifier,
                 "fixture", "fixture", NOW, NOW))
        self.conn.commit()

    def test_preview_and_confirm_use_the_policy(self):
        preview = query.prune(self.conn, 180, False)
        self.assertEqual(preview["policy"], "age")
        self.assertEqual(preview["eligible"], 1)
        self.assertEqual(preview["deleted"], 0)
        result = query.prune(self.conn, 180, True)
        self.assertEqual(result["deleted"], 1)
        remaining = [row[0] for row in self.conn.execute("SELECT id FROM records ORDER BY id")]
        self.assertEqual(remaining, ["new", "unknown"])
        self.assertTrue(Path(result["backup"]).is_file())
        self.assertEqual(Path(result["backup"]).stat().st_mode & 0o077, 0)

    def test_broken_policy_keeps_everything(self):
        preview = query.prune(self.conn, 180, False, policy="not-installed")
        self.assertEqual(preview["eligible"], 0)
        self.assertEqual(preview["policy_error"], "policy-error")

    def test_none_uses_the_core_age_rule_without_a_plugin(self):
        result = query.prune(self.conn, 180, False, policy="none")
        self.assertEqual(result["policy"], "none")
        self.assertEqual(result["eligible"], 1)
        self.assertNotIn("policy_error", result)


if __name__ == "__main__":
    unittest.main()
