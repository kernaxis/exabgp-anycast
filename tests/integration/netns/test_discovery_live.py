"""Discovery on real namespaces with both checks: NS_GET_NSTYPE, and setns (Linux < 4.11).

Both must give the same answer: same namespaces, same identities, the host excluded by identity,
anything else skipped. The setns fallback runs on the CI kernel too, so it is never untested.
"""

import os
from pathlib import Path

import pytest

from anycast.netns.discovery import NetnsId, TypeCheck, discover

from ..lab.netns import identity
from ..lab.site import Site


@pytest.mark.parametrize("check", list(TypeCheck), ids=str)
def test_both_checks_see_the_same_namespaces(site: Site, check: TypeCheck) -> None:
    web = site.namespace("web")
    api = site.namespace("api")
    site.dir.link("web-alias", web.path)
    site.dir.link_host("default")
    (site.dir.path / "plain").write_text("")
    os.mkfifo(site.dir.path / "fifo")
    site.dir.link("uts", Path(f"/proc/{os.getpid()}/ns/uts"))  # a namespace, not a network one

    with discover(site.dir.path, check=check) as discovery:
        found = {namespace.names: namespace.identity for namespace in discovery.namespaces}
        assert found == {
            ("api",): NetnsId(*identity(api.path)),
            ("web", "web-alias"): NetnsId(*identity(web.path)),
        }
        assert discovery.host_aliases == ["default"]
        assert discovery.skipped == {
            "fifo": "not a network namespace",
            "plain": "not a network namespace",
            "uts": "not a network namespace",
        }
        assert discovery.unopened == {}
