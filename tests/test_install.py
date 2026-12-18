"""Offline installer tests: temporary bin directories only."""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "install.sh"


@unittest.skipUnless(shutil.which("sh"), "sh required")
class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = Path(self.tmp.name) / "bin"
        self.env = dict(os.environ, ICHNA_BIN_DIR=str(self.bin))

    def install(self, *, check=True):
        return subprocess.run(
            ["sh", str(INSTALL)], env=self.env, capture_output=True, text=True,
            timeout=10, check=check,
        )

    def test_links_entry_points_and_preserves_executable_help(self):
        first = self.install()
        self.assertIn("linked", first.stdout)
        target = self.bin / "ichna"
        self.assertTrue(target.is_symlink())
        self.assertEqual(target.resolve(), (ROOT / "ichna").resolve())
        again = self.install()
        self.assertEqual(again.returncode, 0)
        self.assertTrue((self.bin / "ichna").is_symlink())
        result = subprocess.run(
            [str(self.bin / "ichna"), "--help"], capture_output=True, text=True,
            timeout=10, cwd=self.tmp.name,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ichna", result.stdout.lower())

    def test_refuses_to_overwrite_a_regular_file(self):
        self.bin.mkdir(parents=True)
        existing = self.bin / "ichna"
        existing.write_text("do not replace\n", encoding="utf-8")
        result = self.install(check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(existing.read_text(encoding="utf-8"), "do not replace\n")


if __name__ == "__main__":
    unittest.main()
