"""`fanops daemon`: the plist the pump is installed with, and how it is loaded and stopped. What the pump is doing is
`health.pump_state` (tests/test_pump_state.py)."""

from __future__ import annotations

import contextlib
import logging
import os
import plistlib
import subprocess
from pathlib import Path

import pytest

from fanops import daemon, daemon_studio
from fanops.cli import main
from fanops.config import Config
from fanops.errors import ToolchainMissingError
from tests.conftest import run_cli
from tests.fakes import FakeHost, FakeMac


def _fake_launchctl(**spec):
    """Recorder for subprocess.run. `spec` maps the launchctl sub-verb (cmd[1]) to (rc, stdout);
    unmapped verbs default to (0, ""). Records every cmd list in `.calls`."""
    calls: list[list[str]] = []

    def run(cmd, *a, **k):
        calls.append(list(cmd))
        verb = cmd[1] if len(cmd) > 1 else ""
        if verb == "print" and len(cmd) > 2:
            key = cmd[2]  # gui/{uid}/{label}
            if key in spec:
                rc, out = spec[key]
            else:
                rc, out = spec.get("print", (0, ""))
        else:
            rc, out = spec.get(verb, (0, ""))
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")

    run.calls = calls
    return run


# ── Task 1: pure renderers + path helpers (plist/wrapper specifics → test_daemon_plist.py) ───

# ── parse_interval (pure; Task 5 helper, lives in daemon for testability) ────────────────────


@pytest.mark.parametrize("raw,secs", [("10m", 600), ("90s", 90), ("2h", 7200), ("600", 600), ("60s", 60)])
def test_parse_interval_units(raw, secs):
    assert daemon.parse_interval(raw) == secs


@pytest.mark.parametrize("raw", ["45", "30s", "0", "59s", "-5m"])
def test_parse_interval_rejects_sub_minute(raw):
    # launchd ThrottleInterval floors restart cadence; reject < 60s with a clean ValueError, not a silent clamp.
    with pytest.raises(ValueError):
        daemon.parse_interval(raw)


def test_studio_plist_uses_managed_launch_path(tmp_path):
    cfg = Config(root=tmp_path)

    pl = plistlib.loads(daemon_studio.render_studio_plist(cfg).encode())

    assert pl["ProgramArguments"] == [
        daemon._fanops_bin(),
        "studio",
        "--managed",
        "--host",
        daemon_studio.STUDIO_DEFAULT_HOST,
        "--port",
        str(daemon_studio.STUDIO_DEFAULT_PORT),
    ]


# ── Task 2: install (side-effecting, mocked launchctl) ───────────────────────────────────────


def test_install_writes_files_and_bootstraps(tmp_path):
    fake = _fake_launchctl(bootout=(1, ""), bootstrap=(0, ""))
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = fake

    res = daemon.install(cfg, interval=600)

    assert daemon.plist_path(cfg).exists()
    pl = plistlib.loads(daemon.plist_path(cfg).read_bytes())
    assert pl["WorkingDirectory"] == str(tmp_path)  # the gotcha, on the file actually written
    assert pl["ProgramArguments"][0] == daemon._fanops_bin()
    assert daemon.installed_interval(cfg) == 600  # status reads cadence back from the written plist
    uid = os.getuid()
    assert ["launchctl", "bootstrap", f"gui/{uid}", str(daemon.plist_path(cfg))] in fake.calls
    assert res["loaded"] is True


def test_install_falls_back_to_load_when_bootstrap_never_confirms(tmp_path):
    uid = os.getuid()
    main_print = f"gui/{uid}/{daemon.LABEL}"
    main_print_n = [0]

    def run(cmd, *a, **k):
        verb = cmd[1] if len(cmd) > 1 else ""
        if verb == "print" and len(cmd) > 2 and cmd[2] == main_print:
            main_print_n[0] += 1
            rc = 0 if main_print_n[0] >= 4 else 1  # fail 3 bootstrap confirms; succeed after load -w
        else:
            rc = 0
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")

    run.calls = []

    def tracked(cmd, *a, **k):
        run.calls.append(list(cmd))
        return run(cmd, *a, **k)

    tracked.calls = run.calls
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.sleep = lambda *_: None
    cfg.host.run = tracked

    res = daemon.install(cfg, interval=600)

    assert ["launchctl", "load", "-w", str(daemon.plist_path(cfg))] in tracked.calls
    assert res["loaded"] is True


def test_install_loaded_false_when_print_fails_despite_bootstrap_rc0(tmp_path):
    uid = os.getuid()
    fail = f"gui/{uid}/{daemon.LABEL}"
    fake = _fake_launchctl(bootout=(1, ""), bootstrap=(0, ""), load=(0, ""), print=(1, ""), **{fail: (1, "")})
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.sleep = lambda *_: None
    cfg.host.run = fake

    res = daemon.install(cfg, interval=600)

    assert res["loaded"] is False


def test_install_retries_bootstrap_until_print_succeeds(tmp_path):
    sleeps: list[float] = []
    uid = os.getuid()
    main_print = f"gui/{uid}/{daemon.LABEL}"
    main_tries = [0]

    def run(cmd, *a, **k):
        verb = cmd[1] if len(cmd) > 1 else ""
        if verb == "print":
            key = cmd[2] if len(cmd) > 2 else ""
            if key == main_print:
                main_tries[0] += 1
                rc = 0 if main_tries[0] >= 3 else 1
            else:
                rc = 0
            return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    run.calls = []
    orig = run

    def tracked(cmd, *a, **k):
        run.calls.append(list(cmd))
        return orig(cmd, *a, **k)

    tracked.calls = run.calls
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.sleep = lambda s: sleeps.append(s)
    cfg.host.run = tracked

    res = daemon.install(cfg, interval=600)

    assert res["loaded"] is True
    assert main_tries[0] == 3
    assert sleeps == [2.0, 2.0]
    bootstraps = [c for c in tracked.calls if c[1:3] == ["bootstrap", f"gui/{uid}"]]
    assert len(bootstraps) >= 3


def test_install_raises_on_non_darwin(tmp_path):
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "linux"
    with pytest.raises(RuntimeError, match="macOS"):
        daemon.install(cfg, interval=600)


def test_install_raises_clean_when_launchctl_absent(tmp_path):

    def absent(cmd, *a, **k):
        raise FileNotFoundError("launchctl")

    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = absent
    with pytest.raises(ToolchainMissingError, match="launchctl"):
        daemon.install(cfg, interval=600)


# ── Task 4: stop + tail_logs ─────────────────────────────────────────────────────────────────


def test_stop_boots_out_keeper_before_main(tmp_path):
    fake = _fake_launchctl(bootout=(0, ""), list=(1, ""))
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = fake
    uid = os.getuid()
    daemon.stop(cfg)
    bootouts = [c for c in fake.calls if len(c) > 1 and c[1] == "bootout"]
    keeper_idx = next(i for i, c in enumerate(bootouts) if c[-1] == f"gui/{uid}/{daemon.KEEPER_LABEL}")
    main_idx = next(i for i, c in enumerate(bootouts) if c[-1] == f"gui/{uid}/{daemon.LABEL}")
    assert keeper_idx < main_idx


def test_stop_reports_keeper_stopped(tmp_path):
    lists = {daemon.KEEPER_LABEL: (1, ""), daemon.LABEL: (1, "")}

    def run(cmd, *a, **k):
        fake.calls.append(list(cmd))
        verb = cmd[1] if len(cmd) > 1 else ""
        if verb == "list" and len(cmd) > 2:
            label = cmd[2]
            rc, out = lists.get(label, (1, ""))
        else:
            rc, out = (0, "")
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")

    fake = run
    fake.calls = []
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = fake
    res = daemon.stop(cfg)
    assert res["keeper_stopped"] is True


def test_stop_remove_unlinks_keeper_plist(tmp_path):
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = _fake_launchctl(bootout=(0, ""), list=(1, ""))
    kp = daemon.keeper_plist_path(cfg)
    kp.parent.mkdir(parents=True, exist_ok=True)
    kp.write_text("<plist/>")
    pp = daemon.plist_path(cfg)
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_text("<plist/>")
    daemon.stop(cfg, remove=True)
    assert not kp.exists()
    assert not pp.exists()


def test_install_refuses_cross_checkout_working_directory(tmp_path):
    other = tmp_path / "other-root"
    other.mkdir()
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    pp = daemon.plist_path(cfg)
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_bytes(plistlib.dumps({"Label": daemon.LABEL, "WorkingDirectory": str(other)}))
    cfg.host.platform = "darwin"
    cfg.host.run = _fake_launchctl(bootout=(0, ""), bootstrap=(0, ""))
    with pytest.raises(ValueError, match="WorkingDirectory"):
        daemon.install(cfg, interval=600)


def test_stop_boots_out_label(tmp_path):
    fake = _fake_launchctl(bootout=(0, ""), list=(1, ""))  # after bootout the label is not loaded
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = fake

    res = daemon.stop(cfg)

    uid = os.getuid()
    assert ["launchctl", "bootout", f"gui/{uid}/{daemon.LABEL}"] in fake.calls
    assert res["stopped"] is True  # list confirms it's no longer loaded


@pytest.mark.parametrize(
    ("list_exit", "list_output", "stopped"),
    [
        # Booting out an already-stopped label returns rc != 0 — that is "already stopped", not an error.
        # The list confirm finds it not loaded (rc != 0), so stopped is still True (W10: confirmed, not
        # hardcoded).
        # must not raise
        pytest.param(1, "", True, id="idempotent_when_not_loaded"),
        # W10 (the honest part): if bootout AND the unload fallback both fail and the agent is STILL loaded
        # (list rc == 0), stopped must be False — not a hardcoded True that lies about the outcome.
        # still loaded -> honestly not stopped
        pytest.param(0, '\t"PID" = 5;\n', False, id="reports_not_stopped_when_still_loaded"),
    ],
)
def test_stop_reports_whether_the_agent_is_gone(tmp_path, list_exit, list_output, stopped):
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = _fake_launchctl(bootout=(1, ""), unload=(1, ""), list=(list_exit, list_output))
    res = daemon.stop(cfg)
    assert res["stopped"] is stopped


# ── Task 5: CLI wiring (main(["daemon", ...]) idiom) ─────────────────────────────────────────


def _mac(tmp_path) -> FakeMac:
    return FakeMac(Config(tmp_path, env={"HOME": str(tmp_path)}))


def test_the_command_installs_reports_and_stops(tmp_path, capsys):
    mac = _mac(tmp_path)
    assert run_cli(mac.cfg, "daemon", "status") == 0 and "unloaded" in capsys.readouterr().out
    assert run_cli(mac.cfg, "daemon", "install", "--interval", "30s") == 2 and "interval" in capsys.readouterr().err
    assert not daemon.plist_path(mac.cfg).exists() and mac.jobs == {}  # a bad interval writes and loads nothing
    assert run_cli(mac.cfg, "daemon", "install", "--interval", "10m") == 0
    assert set(mac.jobs) == {daemon.LABEL, daemon.KEEPER_LABEL}
    assert run_cli(mac.cfg, "daemon", "stop") == 0 and "daemon stopped" in capsys.readouterr().out
    assert mac.jobs == {}


def test_a_stop_that_does_not_stop_it_says_so(tmp_path, capsys):
    mac = _mac(tmp_path)
    daemon.install(mac.cfg, interval=600)
    launchctl = mac.programs["launchctl"]
    mac.programs["launchctl"] = lambda argv, **kw: 1 if argv[1] in ("bootout", "unload") else launchctl(argv, **kw)
    assert run_cli(mac.cfg, "daemon", "stop") == 1
    assert "may still be loaded" in capsys.readouterr().err


# ── review hardening (python-review HIGH/MEDIUM) ─────────────────────────────────────────────


@pytest.mark.parametrize("raw", ["m", "h", "", "abc", "10x"])
def test_parse_interval_rejects_malformed(raw):
    # Pure-suffix / non-numeric inputs raise ValueError (-> cmd_daemon catches -> exit 2, never a trace).
    with pytest.raises(ValueError):
        daemon.parse_interval(raw)


def test_install_written_plist_prohibits_multiple_instances(tmp_path):
    # The key must be present on the plist ACTUALLY WRITTEN to disk (what launchctl loads), not just the
    # in-memory render — mirrors test_install_writes_files_and_bootstraps asserting the gotcha on disk.
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = _fake_launchctl(bootout=(1, ""), bootstrap=(0, ""))
    daemon.install(cfg, interval=600)
    pl = plistlib.loads(daemon.plist_path(cfg).read_bytes())
    assert pl.get("LSMultipleInstancesProhibited") is True


def _pinned(tmp_path) -> tuple[Path, Path]:
    """The folder that the installed daemon works on, and another one with data."""
    pinned, other = tmp_path / "pinned", tmp_path / "other"
    for folder in (pinned, other):
        (folder / "MohFlow-FanOps").mkdir(parents=True)
    p = daemon.plist_path(Config(tmp_path, env={"HOME": str(tmp_path)}))
    p.parent.mkdir(parents=True)
    p.write_bytes(plistlib.dumps({"WorkingDirectory": str(pinned)}))
    return pinned, other


def test_root_divergence(tmp_path):
    env = {"HOME": str(tmp_path)}
    assert daemon.root_divergence(Config(tmp_path, env=env)) is None  # no daemon is installed
    pinned, other = _pinned(tmp_path)
    assert daemon.root_divergence(Config(other, env=env)) == pinned.resolve()
    assert daemon.root_divergence(Config(pinned, env=env)) is None


def test_a_command_in_another_folder_than_the_daemons_is_refused(tmp_path, capsys):
    """Without FANOPS_ROOT a command works in its folder, and there it would meet another ledger than the daemon."""
    pinned, other = _pinned(tmp_path)
    launchctl = tmp_path / "bin" / "launchctl"
    launchctl.parent.mkdir()
    launchctl.write_text("#!/bin/sh\nexit 113\n")
    launchctl.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{launchctl.parent}:/bin"}
    with contextlib.chdir(other):
        assert main(["run"], env) == 2 and main(["doctor"], env) == 2
        err = capsys.readouterr().err
        assert "ERROR:" in err and str(pinned.resolve()) in err
        assert main(["daemon", "status"], env) == 0 and "DIFFERS" in capsys.readouterr().out  # the one that explains it
    logging.getLogger("lib").warning("x")
    assert not (other / "MohFlow-FanOps" / "07_reports").exists()  # no log was started there


def test_the_version_is_that_of_the_code_not_of_the_data(tmp_path):
    host = FakeHost(run={"git": lambda argv, **_: "c0ffee\n" if argv[3:] == ["rev-parse", "HEAD"] else 128})
    assert daemon._version_signal(Config(tmp_path, host=host)) == ("c0ffee", "git-head")
    assert host.ran[0][2] == str(Path(daemon.__file__).parent)


def test_version_signal_degrades_when_git_is_missing_or_hangs(tmp_path):
    """NEGATIVE CONTROL. The docstring promised that a missing git binary degrades to the version fallback, but
    fail_open logs and re-raises: a missing git (FileNotFoundError) or a hung rev-parse (TimeoutExpired) escaped
    into the keeper's ensure, the pump's start and the doctor's deploy check."""
    import fanops

    cfg = Config(root=tmp_path)
    expected = (str(fanops.__version__), "version") if fanops.__version__ else (None, "unavailable")
    for exc in (FileNotFoundError(2, "No such file or directory: 'git'"), subprocess.TimeoutExpired(["git"], 15)):

        def boom(*_a, _exc=exc, **_k):
            raise _exc

        cfg.host.run = boom
        assert daemon._version_signal(cfg) == expected
