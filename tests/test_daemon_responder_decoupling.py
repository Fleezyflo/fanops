"""The daemon is SCHEDULING ONLY. Gates are answered ONLY by the LLM, so `daemon install` takes no
responder product choice and the resident `run --loop` answers every gate with the LLM. These tests pin that:

  1. render_plist execs the resident `run --loop`, which reloads .env each tick via
     load_dotenv(override=True) + Config(cfg.root).
  2. install and its CLI take no responder product choice."""
from __future__ import annotations
import plistlib, subprocess

import pytest

from fanops.config import Config
from fanops import daemon


def _fake_launchctl(**spec):
    calls: list[list[str]] = []
    def run(cmd, *a, **k):
        calls.append(list(cmd))
        verb = cmd[1] if len(cmd) > 1 else ""
        rc, out = spec.get(verb, (0, ""))
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")
    run.calls = calls
    return run


# ── 1. render_plist execs the run loop ──────────────────────────────────────────────────────

def test_render_plist_execs_the_run_loop(tmp_path):
    cfg = Config(root=tmp_path)
    pl = plistlib.loads(daemon.render_plist(cfg, interval=600).encode())
    assert pl["ProgramArguments"][0] == daemon._fanops_bin()
    assert pl["ProgramArguments"][1:] == ["run", "--loop", "--interval", "600"]


# ── 2. install: no responder product choice ─────────────────────────────────────────────

def test_install_takes_no_responder_kwarg(tmp_path, monkeypatch):
    # The AI-switch product choice was removed: install must no longer accept a `responder=` keyword.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    monkeypatch.setattr(daemon.subprocess, "run", _fake_launchctl(bootout=(1, ""), bootstrap=(0, "")))
    cfg = Config(root=tmp_path)
    with pytest.raises(TypeError):
        daemon.install(cfg, interval=600, responder="manual")   # type: ignore[call-arg]


# ── CLI ────────────────────────────────────────────────────────────────────────────────────

def test_cli_install_reports_the_llm_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path); monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    monkeypatch.setattr(daemon.subprocess, "run", _fake_launchctl(bootout=(1, ""), bootstrap=(0, "")))
    from fanops.cli import main
    assert main(["daemon", "install"]) == 0
    out = capsys.readouterr().out
    assert "LLM CLI" in out                                    # hands-off answers gates with the LLM CLI


def test_cli_install_rejects_removed_responder_flag(tmp_path, monkeypatch):
    # --responder was retired (there is no manual/inherit product choice) — argparse rejects it.
    monkeypatch.chdir(tmp_path)
    from fanops.cli import main
    with pytest.raises(SystemExit):
        main(["daemon", "install", "--responder", "manual"])


