import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import publish


class AliasTests(unittest.TestCase):
    def test_each_alias_names_the_highest_version_it_covers(self) -> None:
        aliases = publish.desired_aliases([(0, 1, 0), (1, 2, 3), (1, 10, 0), (0, 1, 2), (1, 2, 0)])
        self.assertEqual(
            aliases,
            {
                "latest": (1, 10, 0),
                "1": (1, 10, 0),
                "1.10": (1, 10, 0),
                "1.2": (1, 2, 3),
                "0": (0, 1, 2),
                "0.1": (0, 1, 2),
            },
        )

    def test_a_patch_of_an_older_line_does_not_take_latest(self) -> None:
        aliases = publish.desired_aliases([(0, 2, 0), (0, 1, 1)])
        self.assertEqual((aliases["latest"], aliases["0.1"]), ((0, 2, 0), (0, 1, 1)))


class ReleaseVersionTests(unittest.TestCase):
    def test_only_release_tags_count(self) -> None:
        tags = ["1.2.3", "0.10.0", "latest", "1", "1.2", "edge", "sha-" + "a" * 40, "1.2.3-rc1"]
        self.assertEqual(publish.release_versions(tags), {(1, 2, 3), (0, 10, 0)})


class EdgeTests(unittest.TestCase):
    def test_history_order_wins_over_completion_order(self) -> None:
        published = {"b": "sha256:b", "c": "sha256:c"}
        self.assertEqual(publish.edge_digest(["a", "b", "c"], published.get), "sha256:b")
        self.assertIsNone(publish.edge_digest(["a"], published.get))


class ImmutableTests(unittest.TestCase):
    def test_a_missing_or_malformed_candidate_is_refused_before_any_registry_call(self) -> None:
        for value in ("", "sha256:abc", "latest"):
            env = {"CANDIDATE_DIGEST": value, "CHANNEL": "edge", "REVISION": "a" * 40}
            with mock.patch.dict(os.environ, env), self.assertRaises(SystemExit):
                publish.immutable()

    def test_same_digest_is_a_rerun_another_is_refused(self) -> None:
        publish.check_immutable("1.0.0", "sha256:a", [None, "sha256:a"])
        with self.assertRaises(SystemExit):
            publish.check_immutable("1.0.0", "sha256:a", [None, "sha256:b"])


class MultiarchTests(unittest.TestCase):
    amd64 = "sha256:" + "a" * 64
    arm64 = "sha256:" + "b" * 64
    index = "sha256:" + "c" * 64

    def env(self, output: str) -> dict[str, str]:
        return {
            "GHCR_IMAGE": "ghcr.io/example/anycast",
            "DOCKERHUB_IMAGE": "",
            "CHANNEL": "release",
            "VERSION": "0.2.0",
            "AMD64_DIGEST": self.amd64,
            "ARM64_DIGEST": self.arm64,
            "GITHUB_OUTPUT": output,
        }

    def test_existing_index_must_not_move(self) -> None:
        with (
            tempfile.NamedTemporaryFile() as output,
            mock.patch.dict(os.environ, self.env(output.name)),
            mock.patch.object(publish, "digest", return_value=self.index),
            mock.patch.object(publish, "index_children", return_value={"amd64": self.arm64}),
            mock.patch.object(publish, "run") as run,
            self.assertRaises(SystemExit),
        ):
            publish.multiarch()
        run.assert_not_called()

    def test_new_index_is_created_only_from_verified_children(self) -> None:
        with (
            tempfile.NamedTemporaryFile() as output,
            mock.patch.dict(os.environ, self.env(output.name)),
            mock.patch.object(publish, "digest", side_effect=[None, self.index]),
            mock.patch.object(
                publish, "index_children", return_value={"amd64": self.amd64, "arm64": self.arm64}
            ),
            mock.patch.object(
                publish, "run", return_value=subprocess.CompletedProcess([], 0, "", "")
            ) as run,
        ):
            publish.multiarch()
            self.assertEqual(output.read().decode().strip(), f"digest={self.index}")
        args = run.call_args.args
        self.assertIn(f"ghcr.io/example/anycast@{self.amd64}", args)
        self.assertIn(f"ghcr.io/example/anycast@{self.arm64}", args)

    def test_duplicate_platform_descriptors_are_rejected(self) -> None:
        document = {
            "manifests": [
                {"platform": {"os": "linux", "architecture": "amd64"}, "digest": value}
                for value in (self.amd64, self.arm64)
            ]
        }
        with (
            mock.patch.object(
                publish,
                "run",
                return_value=subprocess.CompletedProcess([], 0, json.dumps(document), ""),
            ),
            self.assertRaises(SystemExit),
        ):
            publish.index_children("example")


if __name__ == "__main__":
    unittest.main()
