import unittest
from datetime import UTC, datetime

import debian_snapshot

NOW = datetime(2026, 12, 16, 14, 30, tzinfo=UTC)
DOCKERFILE = "FROM base\nARG DEBIAN_SNAPSHOT=20261123T000000Z\nRUN true\n"


class SnapshotIdTests(unittest.TestCase):
    def test_today_or_a_given_day_at_midnight(self) -> None:
        self.assertEqual(debian_snapshot.snapshot_id(None, NOW), "20261216T000000Z")
        self.assertEqual(debian_snapshot.snapshot_id("20261201", NOW), "20261201T000000Z")

    def test_future_or_malformed_days_are_refused(self) -> None:
        with self.assertRaises(SystemExit):
            debian_snapshot.snapshot_id("20270101", NOW)
        with self.assertRaises(ValueError):
            debian_snapshot.snapshot_id("2026-12-01", NOW)


class ReplaceTests(unittest.TestCase):
    def test_only_the_arg_line_changes(self) -> None:
        text, previous = debian_snapshot.replace(DOCKERFILE, "20261215T000000Z")
        self.assertEqual(previous, "20261123T000000Z")
        self.assertEqual(text, DOCKERFILE.replace("20261123", "20261215"))

    def test_exactly_one_arg_line(self) -> None:
        with self.assertRaises(SystemExit):
            debian_snapshot.replace("FROM base\n", "20261215T000000Z")
        with self.assertRaises(SystemExit):
            debian_snapshot.replace(DOCKERFILE * 2, "20261215T000000Z")

    def test_the_real_dockerfile_has_one(self) -> None:
        text = debian_snapshot.DOCKERFILE.read_text()
        self.assertEqual(len(debian_snapshot.ARG.findall(text)), 1)


if __name__ == "__main__":
    unittest.main()
