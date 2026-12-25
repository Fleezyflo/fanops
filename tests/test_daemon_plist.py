"""MOL-353: KeepAlive plist shape + resident --loop direct exec (replaces StartInterval one-shot)."""

from __future__ import annotations

import os
import plistlib

from fanops import daemon
from fanops.config import Config
from tests.fakes import FakeHost


def test_render_plist_keepalive_no_start_interval(tmp_path):
    cfg = Config(root=tmp_path)
    pl = plistlib.loads(daemon.render_plist(cfg, interval=600).encode())
    assert pl["KeepAlive"] == {"SuccessfulExit": False}
    assert "StartInterval" not in pl
    assert pl["RunAtLoad"] is True
    assert pl["Label"] == daemon.LABEL == "com.fanops.run"
    assert pl["ProgramArguments"] == [daemon._fanops_bin(), "run", "--loop", "--interval", "600"]
    assert pl["StandardOutPath"] == str(cfg.reports / "daemon.out")
    assert pl["StandardErrorPath"] == str(cfg.reports / "daemon.err")
    assert pl["EnvironmentVariables"]["FANOPS_DAEMON_INTERVAL"] == "600"
    assert "PATH" in pl["EnvironmentVariables"] and "HOME" in pl["EnvironmentVariables"]


def test_render_plist_pins_working_dir_to_root_not_base(tmp_path):
    cfg = Config(root=tmp_path)
    pl = plistlib.loads(daemon.render_plist(cfg, interval=600).encode())
    assert pl["WorkingDirectory"] == str(tmp_path)
    assert pl["WorkingDirectory"] != str(cfg.base)


def test_render_plist_prohibits_multiple_instances(tmp_path):
    cfg = Config(root=tmp_path)
    pl = plistlib.loads(daemon.render_plist(cfg, interval=600).encode())
    assert pl.get("LSMultipleInstancesProhibited") is True
    assert pl["RunAtLoad"] is True
    assert pl["ThrottleInterval"] == daemon._MIN_INTERVAL


def test_installed_interval_falls_back_to_plist_env(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    pp = daemon.plist_path(cfg)
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_bytes(
        plistlib.dumps(
            {
                "Label": daemon.LABEL,
                "EnvironmentVariables": {"FANOPS_DAEMON_INTERVAL": "120"},
            }
        )
    )
    assert daemon.installed_interval(cfg) == 120


def test_installed_interval_legacy_start_interval(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    pp = daemon.plist_path(cfg)
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_bytes(plistlib.dumps({"Label": daemon.LABEL, "StartInterval": 600}))
    assert daemon.installed_interval(cfg) == 600


def test_installed_interval_missing_or_corrupt_returns_none(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    pp = daemon.plist_path(cfg)
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_bytes(plistlib.dumps({"Label": daemon.LABEL}))
    assert daemon.installed_interval(cfg) is None
    pp.write_bytes(b"not a plist at all")
    assert daemon.installed_interval(cfg) is None


def _claude_in(folder):
    folder.mkdir(parents=True)
    (folder / "claude").write_text("#!/bin/sh\n")
    (folder / "claude").chmod(0o755)
    return str(folder)


def _path(tmp_path, *folders: str) -> list[str]:
    """The PATH written for launchd when `install` runs with these folders on its own."""
    cfg = Config(tmp_path, env={"HOME": str(tmp_path), "PATH": ":".join(folders)})
    return daemon._daemon_path(cfg).split(":")


def test_the_daemon_finds_the_claude_that_is_installed_now(tmp_path):
    """12 Jul 2026: the PATH held the folder of an old claude that `which` had found at install time, and the keeper
    found the same one again in the PATH it had been given. ~/.local/bin/claude is a link to the current one."""
    stable, stale = str(tmp_path / ".local" / "bin"), _claude_in(tmp_path / "nvm" / "v18" / "bin")
    assert stale in _path(tmp_path, stale) and stable not in _path(tmp_path, stale)
    _claude_in(tmp_path / ".local" / "bin")
    assert stable in _path(tmp_path)
    path = _path(tmp_path, stale)
    assert path.index(stable) < path.index(stale)


def test_the_ffmpeg_that_draws_text_comes_first(tmp_path):
    full, lite = "/opt/homebrew/opt/ffmpeg-full/bin", "/opt/homebrew/bin"
    path = daemon._daemon_path(Config(tmp_path, host=FakeHost(run={f"{full}/ffmpeg": 0}))).split(":")
    assert path.index(full) < path.index(lite)
    path = daemon._daemon_path(Config(tmp_path, host=FakeHost())).split(":")
    assert full not in path and lite in path


def test_install_bootstraps_idempotently(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    def run(cmd, *a, **k):
        calls.append(list(cmd))
        verb = cmd[1] if len(cmd) > 1 else ""
        rc = 1 if verb == "bootout" else 0
        import subprocess

        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")

    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = run

    res = daemon.install(cfg, interval=600)

    assert daemon.plist_path(cfg).exists()
    pl = plistlib.loads(daemon.plist_path(cfg).read_bytes())
    assert pl["KeepAlive"] == {"SuccessfulExit": False}
    assert "StartInterval" not in pl
    assert pl["WorkingDirectory"] == str(tmp_path)
    assert pl["ProgramArguments"][0] == daemon._fanops_bin()
    assert daemon.installed_interval(cfg) == 600
    uid = os.getuid()
    assert ["launchctl", "bootout", f"gui/{uid}/{daemon.LABEL}"] in calls
    assert ["launchctl", "bootstrap", f"gui/{uid}", str(daemon.plist_path(cfg))] in calls
    assert res["loaded"] is True
