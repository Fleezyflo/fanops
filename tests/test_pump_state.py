"""Is the pump alive? One answer, `health.pump_state`, on a Mac that answers as the real one does (`FakeMac`). `fanops daemon
status`, the doctor and both pages print it."""

import os

import pytest

from fanops import daemon, launchd
from fanops.config import Config
from fanops.health import pump_state
from fanops.log import get_logger
from fanops.pipeline_run import note_stage, run_lease, set_paused
from fanops.studio.app import create_app
from tests.conftest import doctor_report, run_cli
from tests.fakes import FakeMac


@pytest.fixture
def mac(tmp_path) -> FakeMac:
    """The pump has begun its first turn."""
    mac = FakeMac(Config(tmp_path, env={"HOME": str(tmp_path)}))
    daemon.install(mac.cfg, interval=600)
    return mac


def _writes(mac, stage: str, outcome: str) -> None:
    """The pump writes a line."""
    get_logger(mac.cfg)(stage, "-", outcome, pid=mac.jobs[launchd.PUMP_LABEL])


def _home(cfg) -> str:
    return create_app(cfg).test_client().get("/home/daemon-health").get_data(as_text=True)


def test_a_dead_pump_is_not_alive_while_the_studio_logs(mac):
    mac.jobs[launchd.PUMP_LABEL] = None  # its process ended, and launchd has not started another
    get_logger(mac.cfg)("studio", "-", "opened")
    assert str(pump_state(mac.cfg)) == "crashed: it ended with exit code 0"
    assert "The pump is crashed" in _home(mac.cfg)


def test_a_long_render_is_working_not_silent(mac):
    mac.sleep(2 * 3600)
    assert str(pump_state(mac.cfg)) == "working: in its turn for 2 h"
    mac.sleep(3601)
    assert str(pump_state(mac.cfg)) == "silent: no line of it for 3 h"
    _writes(mac, "clip", "rendered")
    assert pump_state(mac.cfg).word == "working"


def test_between_two_turns_it_is_running_until_it_misses_three(mac):
    mac.sleep(60)
    _writes(mac, "run", "done")
    mac.sleep(29 * 60)
    assert str(pump_state(mac.cfg)) == "running: its last turn began 30 min ago"
    mac.sleep(2 * 60)
    assert str(pump_state(mac.cfg)) == "silent: no line of it for 31 min"


def test_it_names_the_step_its_turn_is_at(mac):
    pump = mac.jobs[launchd.PUMP_LABEL] = os.getpid()  # this process is the pump
    mac.born[pump] = mac.clock
    get_logger(mac.cfg)("run", "-", "tick", code="c0de")
    with run_lease(mac.cfg):
        note_stage(mac.cfg, "render", "clip_1")
        mac.sleep(300)
        state = pump_state(mac.cfg)
    assert (state.step, state.commit, state.pid) == ("render clip_1", "c0de", pump)
    assert str(state) == "working: at render clip_1, in its turn for 5 min"


def test_a_pump_that_has_not_written_yet_has_just_started(tmp_path):
    mac = FakeMac(Config(tmp_path, env={"HOME": str(tmp_path)}))
    mac.mute = True
    daemon.install(mac.cfg, interval=600)
    assert (pump_state(mac.cfg).word, pump_state(mac.cfg).commit) == ("running", None)
    mac.sleep(3600)
    assert pump_state(mac.cfg).word == "silent"


def test_the_lines_of_an_earlier_process_with_the_same_number_are_not_its_own(mac):
    pid = mac.jobs[launchd.PUMP_LABEL]
    mac.sleep(5 * 86400)
    mac.born[pid] = mac.clock  # the number was given out again
    assert str(pump_state(mac.cfg)) == "running: it has just started"


def test_unloaded_paused_and_a_program_that_cannot_be_started(mac, tmp_path):
    set_paused(mac.cfg, True)
    assert str(pump_state(mac.cfg)) == "paused: by you"
    mac.jobs[launchd.PUMP_LABEL] = None
    program = tmp_path / "fanops"
    program.write_text("#!/bin/sh\n")  # not executable
    plist = launchd.plist_path(mac.cfg)
    plist.write_text(plist.read_text().replace(launchd.fanops_bin(), str(program)))
    assert str(pump_state(mac.cfg)) == f"crashed: {program} cannot be started"
    daemon.stop(mac.cfg)
    assert str(pump_state(mac.cfg)) == "unloaded: launchd does not have it"
    assert pump_state(Config(tmp_path)).word == "unloaded"  # a machine without launchd


def test_every_surface_prints_the_same_answer(mac, capsys):
    daemon.stop(mac.cfg)
    said = "unloaded: launchd does not have it"
    assert run_cli(mac.cfg, "daemon", "status") == 0
    printed = capsys.readouterr().out
    (row,) = [c for c in doctor_report(mac.cfg)["checks"] if c["label"] == "the pump runs"]
    go_live = create_app(mac.cfg).test_client().get("/golive").get_data(as_text=True)
    assert row["severity"] == "fail" and all(said in text for text in (printed, row["hint"], _home(mac.cfg), go_live))


def test_the_keeper_notes_when_the_pump_changes(mac):
    def notes():
        lines = [r for r in daemon.log_records(mac.cfg) if r["outcome"] == "pump"]
        return [(r["was"], r["now"]) for r in reversed(lines)]

    for _ in range(2):
        assert run_cli(mac.cfg, "daemon", "ensure") == 0
    assert notes() == [("None", "working")]
    del mac.jobs[launchd.PUMP_LABEL]
    run_cli(mac.cfg, "daemon", "ensure")  # which loads it again
    assert notes()[1:] == [("working", "unloaded")] and pump_state(mac.cfg).alive
