"""Contract tests for the one redaction engine every plugin and surface uses.

These tests are independent of live data. They verify that the
published profiles dispatch to the audited implementations, that provenance is
redacted even when a caller forgets, and that unknown profiles fail closed.
"""
import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import atuin_redact  # noqa: E402
import query  # noqa: E402
import redact  # noqa: E402


class ProfileDispatchTests(unittest.TestCase):
    def test_profile_inventory_is_fixed_and_versioned(self):
        self.assertEqual(redact.PROFILES, ("prose", "shell", "metadata"))
        self.assertTrue(redact.PROFILE_VERSION)
        self.assertLessEqual(len(redact.PROFILE_VERSION), 16)
        self.assertEqual(redact.WITHHELD, atuin_redact.WITHHELD)

    def test_prose_profile_masks_known_credential_shapes(self):
        value = ("token sk-abcdefgh12345678 and "
                 "Authorization: Bearer abc.def "
                 "password=hunter2 "
                 "-----BEGIN OPENSSH PRIVATE KEY-----\nsecret\n"
                 "-----END OPENSSH PRIVATE KEY-----")
        result = redact.apply(value, "prose")
        self.assertNotIn("sk-abcdefgh12345678", result)
        self.assertNotIn("abc.def", result)
        self.assertNotIn("hunter2", result)
        self.assertNotIn("secret", result)
        self.assertIn("[REDACTED]", result)

    def test_prose_profile_keeps_explicit_placeholders(self):
        value = "api_key=${OPENAI_API_KEY} token=your_token"
        self.assertEqual(redact.apply(value, "prose"), value)

    def test_shell_profile_is_the_audited_command_redactor(self):
        for command in ("git status", "TOKEN=synthetic curl https://example.test/",
                        "echo $(whoami)", "tool ctrl\x01secret"):
            with self.subTest(command=command):
                self.assertEqual(redact.apply(command, "shell"),
                                 atuin_redact.redact_command(command))

    def test_metadata_profile_removes_home_usernames_and_assignments(self):
        result = redact.redact_metadata("/home/alice/project", "desktop.example")
        self.assertEqual(result["host"], "desktop.example")
        self.assertNotIn("alice", result["cwd"])
        self.assertEqual(redact.redact_metadata("/home/alice/x", "bad host")["host"],
                         redact.WITHHELD)

    def test_unknown_profile_raises_instead_of_echoing(self):
        with self.assertRaises(ValueError):
            redact.apply("private", "none")
        with self.assertRaises(ValueError):
            redact.apply_record({"text": "private"}, "none")

    def test_query_reexports_the_same_implementation(self):
        self.assertIs(query.sanitize, redact.sanitize)
        self.assertIs(query.sanitized, redact.sanitized)

    def test_record_redaction_covers_content_and_provenance(self):
        record = {
            "text": "api_key=super-secret-value",
            "cwd": "/home/alice/private-project",
            "host": "desktop.example",
            "session_id": "sk-abcdefgh12345678",
            "extra": "password=another-secret",
            "seq": 4,
        }
        result = redact.apply_record(record)
        self.assertNotIn("super-secret-value", result["text"])
        self.assertNotIn("alice", result["cwd"])
        self.assertEqual(result["host"], "desktop.example")
        self.assertNotIn("sk-abcdefgh12345678", result["session_id"])
        self.assertNotIn("another-secret", result["extra"])
        self.assertEqual(result["seq"], 4)

    def test_shell_record_uses_the_declared_profile_for_content(self):
        result = redact.apply_record(
            {"command": "tool fake\x01secret", "cwd": "/home/alice/x"}, "shell")
        self.assertEqual(result["command"], redact.WITHHELD)
        self.assertNotIn("alice", result["cwd"])


if __name__ == "__main__":
    unittest.main()
