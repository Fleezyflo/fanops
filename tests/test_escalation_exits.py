"""The exit code of an unattended pass: 1 while a question waits, 0 otherwise."""

import pytest

from fanops.health_types import DepHealth, HealthReport, report_is_healthy
from tests.conftest import run_cli


@pytest.mark.parametrize(
    ("waiting", "exit_code"),
    [
        pytest.param(1, 1, id="gates_blocked_exits_1"),
        pytest.param(0, 0, id="converged_exits_0"),
    ],
)
def test_cmd_run_exits_1_while_a_gate_waits(tmp_path, monkeypatch, waiting, exit_code):
    from fanops import cli, cli_run

    monkeypatch.setattr(cli, "_check_accounts", lambda cfg: 0)
    left = {"awaiting": {"moments": waiting}, "auth_refused": {}, "undone": {}}
    monkeypatch.setattr(cli_run, "cmd_run_pass", lambda cfg: left)
    monkeypatch.setattr(cli, "_heartbeat", lambda *a, **k: None)
    assert run_cli(Config(tmp_path), "run") == exit_code


def test_cmd_run_pause_exits_0(tmp_path, monkeypatch):
    from fanops.config import Config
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
