import json

from anycast.doctor.report import Report, Status
from anycast.exitcodes import ExitCode


def _report(*statuses: Status) -> Report:
    report = Report("lab")
    for index, status in enumerate(statuses):
        report.add("check", status, f"subject{index}", "message")
    return report


def test_exit_code_precedence() -> None:
    assert _report(Status.OK, Status.INFO, Status.NOT_CHECKED).exit_code == ExitCode.OK
    assert _report(Status.OK, Status.ANOMALY).exit_code == ExitCode.ANOMALY
    assert _report(Status.ANOMALY, Status.ERROR).exit_code == ExitCode.ENVIRONMENT


def test_text_lists_every_finding_and_a_summary() -> None:
    text = _report(Status.OK, Status.ANOMALY, Status.ANOMALY).to_text()

    lines = text.splitlines()
    assert lines[0] == "site lab"
    assert lines[2].startswith("ANOMALY     check       subject1: message")
    assert lines[-1] == "result: 1 ok, 2 anomaly (exit 1)"


def test_json_is_machine_readable() -> None:
    document = json.loads(_report(Status.ERROR).to_json())

    assert document["exit_code"] == 3
    assert document["findings"] == [
        {"check": "check", "status": "error", "subject": "subject0", "message": "message"}
    ]
