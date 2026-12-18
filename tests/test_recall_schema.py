"""Conformance tests for the recall v3 contract: no dependencies, no live data.

Validates every fixture against the schema using the shipped dependency-free
validator, which itself refuses keywords it does not implement. That keeps the
contract from silently outgrowing its own tests.

Run: python3 -B -m unittest discover -s tests -p test_recall_schema.py -v
"""
import json
import sys
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
ICHNA = ROOT
sys.path.insert(0, str(ICHNA))
import schema_validate as sv  # noqa: E402  (path must exist first)

SCHEMA_DIR = ICHNA / "schema"
SCHEMA_PATH = SCHEMA_DIR / "recall-v3.schema.json"
PROFILES_PATH = SCHEMA_DIR / "profiles.json"
FIXTURES = SCHEMA_DIR / "fixtures"


def load(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


class RecallSchemaTests(unittest.TestCase):
    def setUp(self):
        self.schema = sv.load_schema(SCHEMA_PATH)
        self.profiles = load(PROFILES_PATH)

    def entry(self, document):
        return "#/$defs/request" if "arguments" in document else "#/$defs/response"

    def assertValid(self, document):
        definition = self.entry(document)
        sv.validate(document, {"$ref": definition}, self.schema)
        return definition

    def assertInvalid(self, document, reason):
        with self.subTest(reason=reason):
            with self.assertRaises(sv.Invalid):
                self.assertValid(document)

    def valid_response(self):
        return load(FIXTURES / "search-quick.response.json")

    def test_schema_is_self_consistent(self):
        self.assertEqual(self.schema["$schema"],
                         "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(self.schema["$id"], "urn:ichna:recall:3")
        self.assertEqual(set(self.schema), {"$schema", "$id", "title", "description",
                                            "oneOf", "$defs"})
        self.assertEqual(self.schema["oneOf"],
                         [{"$ref": "#/$defs/request"}, {"$ref": "#/$defs/response"}])
        for name in ("request", "response", "describeResponse", "resultResponse",
                     "error", "result", "coverageItem", "notice", "limits",
                     "redaction", "selection", "pageResponse"):
            self.assertIn(name, self.schema["$defs"])

    def test_request_operations_and_arguments_are_correlated(self):
        base = {"contract": "ichna.recall", "version": 3, "operation": "search",
                "request_id": "req-1", "profile": "skill.cli", "arguments": {}}
        self.assertInvalid(base, "search without terms")
        self.assertValid(dict(base, arguments={"terms": ["one"]}))
        self.assertInvalid(dict(base, operation="write", arguments={}), "no write operations")
        self.assertInvalid(dict(base, operation="refresh", arguments={}),
                           "refresh is not a recall operation")
        self.assertInvalid(dict(base, version=2, arguments={"terms": ["one"]}), "wrong version")
        self.assertInvalid(dict(base, profile="Skill.CLI", arguments={"terms": ["one"]}),
                           "profile casing")
        self.assertInvalid(dict(base, arguments={"terms": []}), "empty terms")
        self.assertInvalid(dict(base, arguments={"terms": ["x"], "page": {"size": 33}}),
                           "page too large")
        self.assertInvalid(dict(base, arguments={"terms": ["x"], "mode": "auto"}),
                           "no auto mode")
        self.assertInvalid(dict(base, arguments={"terms": ["x"], "generated": True}),
                           "unknown argument")
        self.assertInvalid(dict(base, request_id="req 1", arguments={"terms": ["x"]}),
                           "request id charset")
        self.assertValid(dict(base, operation="describe", arguments={}))
        self.assertInvalid(dict(base, operation="record", arguments={}), "record needs an id")
        self.assertValid(dict(base, operation="record",
                              arguments={"id": "a" * 64, "max_chars": 8000}))
        self.assertInvalid(dict(base, operation="record",
                                arguments={"id": "a" * 63, "max_chars": 8000}),
                           "bad id length")

    def test_result_response_outcomes_are_consistent(self):
        ok = self.valid_response()
        self.assertValid(ok)
        self.assertInvalid(dict(ok, outcome="failed"), "failed with results")
        self.assertInvalid(dict(ok, error={"code": "policy_denied", "retryable": False}),
                           "ok with an error")
        self.assertInvalid(dict(ok, outcome="partial",
                                error={"code": "policy_denied", "retryable": False}),
                           "partial must keep a null error")
        self.assertInvalid(dict(ok, outcome="cancelled", error=None),
                           "cancelled without a code")
        failed = load(FIXTURES / "error-policy-denied.response.json")
        self.assertValid(failed)
        self.assertInvalid(dict(ok, error={"code": "policy_denied", "retryable": False,
                                           "message": "your query was bad"}),
                           "no free-form error text")
        self.assertInvalid(dict(ok, error={"code": "boom", "retryable": False}),
                           "unknown error code")

    def test_results_and_coverage_are_strict(self):
        ok = self.valid_response()
        self.assertInvalid(dict(ok, results=ok["results"] * 33), "over the result ceiling")
        self.assertInvalid(dict(ok, coverage=[]), "missing coverage must be visible")
        self.assertInvalid(dict(ok, limits=dict(ok["limits"], record_chars=99999)),
                           "limit bound")
        self.assertInvalid(dict(ok, selection=dict(ok["selection"], mode="auto")),
                           "no auto mode")
        self.assertInvalid(dict(ok, redaction=dict(ok["redaction"],
                                                   guarantee="secrets-free")),
                           "redaction is best-effort only")
        self.assertInvalid(dict(ok, page=dict(ok["page"], snapshot="x" * 129)),
                           "snapshot length")
        self.assertInvalid(dict(ok, results=[dict(ok["results"][0], client="gemini")]),
                           "unknown client")
        self.assertInvalid(dict(ok, results=[dict(ok["results"][0], source="atuin")]),
                           "v3 vocabulary is command, not atuin")
        self.assertInvalid(dict(ok, results=[dict(ok["results"][0], recorded_hosts=[])]),
                           "empty provenance")
        self.assertInvalid(dict(ok, results=[dict(ok["results"][1], exit=-1)]),
                           "negative exit code")
        self.assertInvalid(dict(ok, results=[dict(ok["results"][1], timestamp_ns=None)]),
                           "commands always carry a timestamp")
        self.assertInvalid(dict(ok, notice=None), "unknown property name")
        self.assertInvalid(dict(ok, surprise=1), "unknown top-level property")

    def test_every_fixture_validates(self):
        fixtures = sorted(FIXTURES.glob("*.json"))
        self.assertGreaterEqual(len(fixtures), 6)
        for path in fixtures:
            with self.subTest(fixture=path.name):
                document = load(path)
                definition = self.assertValid(document)
                if path.name.endswith(".request.json"):
                    self.assertEqual(definition, "#/$defs/request")
                    self.assertIn("arguments", document)
                else:
                    self.assertEqual(definition, "#/$defs/response")
                    if document.get("operation") == "describe":
                        self.assertIn("capabilities", document)
                    else:
                        self.assertIn("outcome", document)

    def test_describe_is_granted_to_every_profile(self):
        self.assertEqual(self.profiles["contract"], "ichna.recall")
        self.assertEqual(self.profiles["version"], 3)
        self.assertEqual(self.profiles["always_granted"], ["describe"])
        enum = self.schema["$defs"]["request"]["properties"]["operation"]["enum"]
        modes = self.schema["$defs"]["mode"]["enum"]
        sources = self.schema["$defs"]["sourceFilter"]["enum"]
        strict = self.schema["$defs"]["limits"]["properties"]
        for name, profile in self.profiles["profiles"].items():
            with self.subTest(profile=name):
                self.assertRegex(name, r"^[a-z][a-z0-9_.-]+$")
                self.assertNotIn("describe", profile["operations"])
                self.assertLessEqual(set(profile["operations"]), set(enum))
                self.assertLessEqual(set(profile["modes"]), set(modes))
                self.assertLessEqual(set(profile["sources"]), set(sources))
                self.assertIsInstance(profile["local_only"], bool)
                for key, value in profile["limits"].items():
                    self.assertIn(key, strict)
                    self.assertGreaterEqual(value, strict[key]["minimum"])
                    self.assertLessEqual(value, strict[key]["maximum"])
        describe = load(FIXTURES / "describe.response.json")
        self.assertEqual(sorted(describe["profiles"]), sorted(self.profiles["profiles"]))
        self.assertNotIn("record", self.profiles["profiles"]["surface.tool"]["operations"])
        self.assertEqual(self.profiles["profiles"]["surface.palette"]["modes"], ["quick"])
        self.assertTrue(self.profiles["profiles"]["surface.palette"]["local_only"])

    def test_no_write_operation_appears_anywhere(self):
        text = SCHEMA_PATH.read_text(encoding="utf-8")
        for verb in ("refresh", "sync", "handoff", "prune", "export", "import"):
            with self.subTest(verb=verb):
                self.assertNotIn(f'"{verb}"', text)
                self.assertNotIn(verb, {op for profile in
                                        self.profiles["profiles"].values()
                                        for op in profile["operations"]})


if __name__ == "__main__":
    unittest.main()
