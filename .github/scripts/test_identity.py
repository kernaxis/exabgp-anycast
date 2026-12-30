import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import identity

SCRIPT = Path(__file__).with_name("identity.py")
LOCK = '[[package]]\nname = "exabgp"\nversion = "5.0.15"\n'


class IdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        (self.repo / "uv.lock").write_text(LOCK)
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.commit()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def git(self, *argv: str) -> str:
        return subprocess.check_output(["git", *argv], cwd=self.repo, text=True).strip()

    def commit(self) -> str:
        self.git("commit", "--allow-empty", "-qm", "change")
        return self.git("rev-parse", "HEAD")

    def identity(self, *argv: str) -> dict[str, str]:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *argv],
            cwd=self.repo, capture_output=True, text=True, env={**os.environ, "TZ": "Europe/Paris"},
        )  # fmt: skip
        if result.returncode:
            raise AssertionError(result.stderr)
        return dict(line.split("=", 1) for line in result.stdout.splitlines())

    def test_edge_without_any_release(self) -> None:
        revision = self.commit()
        found = self.identity("edge")
        self.assertEqual(found["VERSION"], f"0.0.0.post2+g{revision[:7]}")
        self.assertEqual((found["CHANNEL"], found["REVISION"]), ("edge", revision))
        self.assertEqual(found["EXABGP_VERSION"], "5.0.15")
        self.assertRegex(found["BUILD_DATE"], r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")

    def test_edge_counts_from_the_highest_release_and_ignores_other_tags(self) -> None:
        self.git("tag", "v0.9.0")
        self.git("tag", "v0.10.0")
        self.git("tag", "v1.0.0-rc1")
        revision = self.commit()
        self.assertEqual(self.identity("edge")["VERSION"], f"0.10.0.post1+g{revision[:7]}")

    def test_release_is_new_or_reruns_its_own_tag(self) -> None:
        self.assertEqual(self.identity("release", "1.2.3")["VERSION"], "1.2.3")
        self.assertEqual(self.identity("release", "v1.2.3")["CHANNEL"], "release")
        self.git("tag", "-a", "-m", "release", "v1.2.3")
        self.assertEqual(self.identity("release", "v1.2.3")["VERSION"], "1.2.3")
        self.commit()
        with self.assertRaisesRegex(AssertionError, "another commit"):
            self.identity("release", "1.2.3")

    def test_release_version_format(self) -> None:
        for bad in ("1.2", "01.2.3", "1.2.3-rc1", "latest"):
            with self.assertRaises(SystemExit):
                identity.check_release(bad, "0" * 40, {})


if __name__ == "__main__":
    unittest.main()
