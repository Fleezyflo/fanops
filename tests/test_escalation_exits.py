"""MOL-960 Wave B: unattended exit contract — stuck gates → 1; pause → 0; progress warn → unhealthy."""

import pytest

from fanops.health_types import DepHealth, HealthReport, report_is_healthy


def test_cmd_advance_open_gates_exits_1(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from fanops import cli

    @contextmanager
    def _lease(_cfg):
        yield

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_check_accounts", lambda cfg: 0)
    monkeypatch.setattr(cli, "_check_preflight", lambda cfg: 0)
    monkeypatch.setattr(cli, "advance", lambda cfg, base_time: {"awaiting": {"moments": 1}})
    monkeypatch.setattr(cli, "_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr("fanops.pipeline_run.run_lease", _lease)
    assert cli.main(["advance"]) == 1


@pytest.mark.parametrize(
    ("waiting", "exit_code"),
    [
        pytest.param(1, 1, id="gates_blocked_exits_1"),
        pytest.param(0, 0, id="converged_exits_0"),
    ],
)
def test_cmd_run_exits_1_while_a_gate_waits(tmp_path, monkeypatch, waiting, exit_code):
    from fanops import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_check_accounts", lambda cfg: 0)
    monkeypatch.setattr(cli, "_check_preflight", lambda cfg: 0)
    monkeypatch.setattr(cli, "_cmd_run_pass", lambda cfg, base_time: {"awaiting": {"moments": waiting, "captions": 0}})
    monkeypatch.setattr(cli, "_heartbeat", lambda *a, **k: None)
    assert cli.main(["run"]) == exit_code


def test_cmd_run_pause_exits_0(tmp_path, monkeypatch):
    from fanops import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_check_accounts", lambda cfg: 0)
    monkeypatch.setattr(cli, "_check_preflight", lambda cfg: 0)
    monkeypatch.setattr(cli, "_cmd_run_pass", lambda cfg, base_time: {"paused": True, "awaiting": {}})
    monkeypatch.setattr(cli, "_heartbeat", lambda *a, **k: None)
    assert cli.main(["run"]) == 0


def test_progress_blocking_sensor_makes_report_unhealthy():
    """Progress-blocking operational check (severity=fail) flips report_is_healthy — not warn-only."""
    rep = HealthReport(
        checks=[{"label": "no stale agent gates (responder answering)", "ok": False, "severity": "fail"}],
        notes=[],
        deps=[DepHealth("docker", True, "up")],
    )
    assert report_is_healthy(rep) is False
