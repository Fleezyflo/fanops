"""The keeper keeps the production venv equal to uv.lock (`daemon._sync_locked_deps`), and checks on every quiet pass."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from fanops import daemon
from fanops.cli import cmd_daemon, main
from fanops.config import Config

_ROOT = Path(__file__).resolve().parents[1]
_EXTRAS = [f"--extra={x}" for x in daemon._DEPLOY_EXTRAS]
_SYNC = [sys.executable, "-m", "uv", "sync", "--frozen", *_EXTRAS]
_CHECK = [*_SYNC, "--check"]


def _project() -> dict:
    return tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _pin() -> str:
    return _project()["project"]["optional-dependencies"]["deploy"][0].removeprefix("uv==")


def _runs(monkeypatch, *answers):
    """Each subprocess call takes the next (rc, stderr); a call past the last one fails the test."""
    calls, left = [], list(answers)

    def run(cmd, **k):
        calls.append(list(cmd))
        assert k["cwd"] == str(_ROOT) and k["env"]["UV_PROJECT_ENVIRONMENT"] == sys.prefix
        rc, err = left.pop(0)
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr=err)

    monkeypatch.setattr(daemon.subprocess, "run", run)
    return calls


def test_only_the_deploy_extra_pins_uv():
    """Dependabot locks with the uv it ships, so an exact required-version stops its Python updates."""
    assert re.fullmatch(r"[\d.]+", _pin())
    assert "==" not in _project()["tool"]["uv"]["required-version"]


def test_the_production_set_names_real_extras_and_never_dev():
    assert set(daemon._DEPLOY_EXTRAS) <= set(_project()["project"]["optional-dependencies"]) - {"dev"}


def test_a_fresh_venv_is_only_checked(monkeypatch):
    monkeypatch.setattr(daemon, "_has_uv", lambda pin: pin == _pin())
    calls = _runs(monkeypatch, (0, ""))
    assert daemon._sync_locked_deps() == (True, "")
    assert calls == [_CHECK]


def test_a_stale_venv_is_synced(monkeypatch):
    monkeypatch.setattr(daemon, "_has_uv", lambda pin: True)
    calls = _runs(monkeypatch, (1, "outdated"), (0, ""))
    assert daemon._sync_locked_deps() == (True, "deps synced")
    assert calls == [_CHECK, _SYNC]


def test_pip_installs_the_pinned_uv_first_when_the_venv_lacks_it(monkeypatch):
    monkeypatch.setattr(daemon, "_has_uv", lambda pin: False)
    calls = _runs(monkeypatch, (0, ""), (1, ""), (0, ""))
    assert daemon._sync_locked_deps() == (True, "deps synced")
    assert calls == [[sys.executable, "-m", "pip", "install", f"uv=={_pin()}"], _CHECK, _SYNC]


@pytest.mark.parametrize(
    "has_uv, answers",
    [(False, [(1, "ERROR: first\nERROR: last")]), (True, [(1, ""), (1, "error: first\n  cause: ERROR: last\n")])],
)
def test_a_failed_step_is_not_ok_and_names_the_last_stderr_line(monkeypatch, has_uv, answers):
    monkeypatch.setattr(daemon, "_has_uv", lambda pin: has_uv)
    _runs(monkeypatch, *answers)
    ok, note = daemon._sync_locked_deps()
    assert ok is False
    assert note.startswith("deps sync failed: ") and note.endswith("ERROR: last") and "first" not in note


@pytest.fixture
def quiet_pump(tmp_path, monkeypatch):
    """A loaded pump on disk code, past the settle window, with no pass running. Returns (cfg, kickstarted labels)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("FANOPS_ROOT", str(tmp_path))
    monkeypatch.setenv("FANOPS_AUTO_ADOPT", "1")
    kicked: list[str] = []
    monkeypatch.setattr(daemon, "_require_darwin", lambda: None)
    monkeypatch.setattr(daemon, "_confirm_loaded", lambda label: True)
    monkeypatch.setattr(daemon, "_fast_forward_checkout", lambda cfg: "current")
    monkeypatch.setattr(daemon, "_pump_pid_age_s", lambda: (4321, 10**6))
    monkeypatch.setattr(daemon, "_pump_code", lambda cfg, pid: "same")
    monkeypatch.setattr(daemon, "_version_signal", lambda cfg: ("same", "git-head"))
    monkeypatch.setattr(daemon, "ensure_keeper_loaded", lambda cfg: None)
    monkeypatch.setattr(daemon, "_launchctl", lambda *a, **k: kicked.append(a[-1].rsplit("/", 1)[-1]))
    monkeypatch.setattr(daemon, "_kickstart_studio_if_present", lambda cfg: kicked.append(daemon.STUDIO_LABEL))
    return Config(root=tmp_path), kicked


def test_a_pump_on_current_code_restarts_once_when_its_packages_changed(quiet_pump, monkeypatch, capsys):
    """The deploy that changes the sync rule kickstarts under the previous rule; the next pass applies the new one."""
    _cfg, kicked = quiet_pump
    notes = [(True, "deps synced"), (True, "")]
    monkeypatch.setattr(daemon, "_sync_locked_deps", lambda: notes.pop(0))

    assert main(["daemon", "ensure"]) == 0
    assert capsys.readouterr().out.strip().endswith("action=kickstart_deps; deps synced")
    assert kicked == [daemon.LABEL, daemon.STUDIO_LABEL]

    assert main(["daemon", "ensure"]) == 0
    assert capsys.readouterr().out.strip().endswith("action=none")
    assert kicked == [daemon.LABEL, daemon.STUDIO_LABEL]


def test_a_failed_keeper_run_leaves_an_error_line(quiet_pump):
    """launchd runs the keeper with nobody watching: its stderr goes to a file that nothing reads."""
    cfg = Config(quiet_pump[0].root, env={"FANOPS_AUTO_ADOPT": "maybee"})
    assert cmd_daemon(cfg, SimpleNamespace(dae_cmd="ensure")) == 2
    (line,) = [x for x in map(json.loads, cfg.log_path.read_text().splitlines()) if x["stage"] == "daemon"]
    assert (line["level"], line["unit_id"], line["outcome"]) == ("error", "ensure", "failed") and "maybee" in line[
        "err"
    ]


def test_a_failed_sync_restarts_nothing(quiet_pump, monkeypatch):
    cfg, kicked = quiet_pump
    monkeypatch.setattr(daemon, "_sync_locked_deps", lambda: (False, "deps sync failed: boom"))
    res = daemon.ensure(cfg)
    assert (res["action"], res["deps"], kicked) == ("none", "", [])


@pytest.mark.parametrize("busy", ["young", "mid-pass"])
def test_packages_never_change_under_a_busy_pump(quiet_pump, monkeypatch, busy):
    cfg, kicked = quiet_pump
    if busy == "young":
        monkeypatch.setattr(daemon, "_pump_pid_age_s", lambda: (4321, 5))
    else:
        monkeypatch.setattr("fanops.pipeline_run.run_held", lambda cfg: True)
    monkeypatch.setattr(daemon, "_sync_locked_deps", lambda: pytest.fail("synced under a busy pump"))
    assert daemon.ensure(cfg)["action"] == "none"
    assert kicked == []
