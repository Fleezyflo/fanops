"""The exit code of an unattended pass: 1 while a question waits, 0 otherwise."""

from fanops.config import Config
from fanops.health_types import DepHealth, HealthReport, report_is_healthy
from tests.conftest import run_cli


def test_cmd_run_exits_0_when_nothing_waits(tmp_path):
    assert run_cli(Config(tmp_path), "run") == 0


def test_cmd_run_pause_exits_0(tmp_path):
    from fanops.pipeline_run import set_paused

    set_paused(Config(root=tmp_path), True)
    assert run_cli(Config(tmp_path), "run") == 0


def test_progress_blocking_sensor_makes_report_unhealthy():
    """Progress-blocking operational check (severity=fail) flips report_is_healthy — not warn-only."""
    rep = HealthReport(
        checks=[{"label": "no stale agent gates (responder answering)", "ok": False, "severity": "fail"}],
        notes=[],
        deps=[DepHealth("docker", True, "up")],
    )
    assert report_is_healthy(rep) is False
