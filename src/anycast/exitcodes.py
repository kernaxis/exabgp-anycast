"""Process exit codes shared by every command (SPEC §7, ADR-0008)."""

from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    ANOMALY = 1  # doctor: live state non-conforming; run: stopped on a failure or left residues
    CONFIG = 2  # invalid configuration or command line
    ENVIRONMENT = 3  # I/O, missing capability, or ExaBGP rejected the rendered configuration
