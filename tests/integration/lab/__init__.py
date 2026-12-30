"""Disposable BGP/netns lab used by the integration tests.

Each module owns one moving part:

- ``topology``: addresses and ports shared by the lab components
- ``wait``: polling with an explicit deadline
- ``bird``: BIRD 2 peer (process, configuration, ``birdc`` parsing)
- ``exabgp``: ExaBGP speaker (process, configuration, environment)
- ``api``: controller-side end of the API bridge socket
- ``bridge.py``: stdlib-only helper run *by* ExaBGP (copied into the lab directory)
- ``netns``: named network namespaces via iproute2
"""
