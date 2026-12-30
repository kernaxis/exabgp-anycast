import unittest
from typing import Any

import prune


def version(i: int, tags: list[str] | None = None) -> dict[str, Any]:
    sha = [f"sha-{i:040x}"] if tags is None else tags
    return {"id": i, "name": f"sha256:{i}", "created_at": f"2026-01-{i:02d}",
            "metadata": {"container": {"tags": sha}}}  # fmt: skip


class GhcrPlanTests(unittest.TestCase):
    def test_only_old_edge_builds_and_their_exclusive_children(self) -> None:
        versions = [version(i) for i in range(1, 23)]
        versions += [version(30, ["edge"]), version(31, ["1.2.0", "latest"])]
        versions += [version(i, []) for i in range(40, 44)]
        refs = {"sha256:1": {"sha256:40", "sha256:41"}, "sha256:2": {"sha256:42"},
                "sha256:31": {"sha256:41"}}  # fmt: skip
        planned = prune.ghcr_plan(versions, lambda d: refs.get(d, set()))
        self.assertEqual({v["id"] for v in planned}, {1, 2, 40, 42})

    def test_an_old_build_with_another_tag_is_kept(self) -> None:
        versions = [version(i) for i in range(1, 23)]
        versions[0]["metadata"]["container"]["tags"].append("1.0.0")
        versions[1]["metadata"]["container"]["tags"].append("edge")
        self.assertEqual(prune.ghcr_plan(versions, lambda _: set()), [])

    def test_unknown_tags_and_untagged_candidates_are_kept(self) -> None:
        versions = [version(1, ["sha-not-a-commit"]), version(2, [])]
        self.assertEqual(prune.ghcr_plan(versions, lambda _: set()), [])


class DockerHubTests(unittest.TestCase):
    def test_sorted_by_push_time_not_api_order(self) -> None:
        records = [{"name": f"sha-{i:040x}", "tag_last_pushed": f"2026-01-{i:02d}"}
                   for i in range(1, 23)]  # fmt: skip
        records += [{"name": "edge", "tag_last_pushed": "2026-01-23"}]
        old = prune.obsolete(
            list(reversed(records)), lambda r: [r["name"]], lambda r: r["tag_last_pushed"]
        )
        self.assertEqual({r["name"] for r in old}, {f"sha-{i:040x}" for i in (1, 2)})


if __name__ == "__main__":
    unittest.main()
