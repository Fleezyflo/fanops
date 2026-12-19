"""MOL-355: poll-timer siblings (postiz-reaper, media-sync) share M2-C readiness-alarm coverage."""
from __future__ import annotations
import plistlib, subprocess

import pytest

from fanops.config import Config
from fanops import daemon, doctor
from fanops import daemon_siblings


def _fake_launchctl(**spec):
    def run(cmd, *a, **k):
        verb = cmd[1] if len(cmd) > 1 else ""
        if verb == "print" and len(cmd) > 2:
            label = cmd[2].rsplit("/", 1)[-1]
            rc, out = spec.get(label, spec.get("print", (0, "")))
        elif verb == "list" and len(cmd) > 2:
            rc, out = spec.get(cmd[2], spec.get("list", (0, "")))
        else:
            rc, out = spec.get(verb, (0, ""))
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")
    return run


def _poll_interval(label: str) -> int:
    for s in daemon_siblings.SIBLING_POLL_AGENTS:
        if s["label"] == label:
            return int(s.get("poll_interval_s", daemon_siblings.SIBLING_POLL_INTERVAL_S))
    return daemon_siblings.SIBLING_POLL_INTERVAL_S


def _write_sibling_plist(tmp_path, monkeypatch, label: str):
    monkeypatch.setenv("HOME", str(tmp_path))
    pp = daemon_siblings.sibling_plist_path(label)
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_bytes(plistlib.dumps({"Label": label, "StartInterval": _poll_interval(label)}))


@pytest.mark.parametrize("label,short", [(s["label"], s["short"]) for s in daemon_siblings.SIBLING_POLL_AGENTS])
def test_sibling_status_alarm_when_plist_on_disk_but_not_loaded(tmp_path, monkeypatch, label, short):
    _write_sibling_plist(tmp_path, monkeypatch, label)
    monkeypatch.setattr(daemon.subprocess, "run", _fake_launchctl(**{label: (1, "")}))

    rep = daemon_siblings.sibling_agent_status(label, short=short)

    assert rep["installed"] is True
    assert rep["loaded"] is False
    assert rep["alarm"] is True
    assert rep["verdict"] == daemon._VERDICT_UNLOADED_ALARM
    assert rep["poll_interval_s"] == _poll_interval(label)


@pytest.mark.parametrize("label,short", [(s["label"], s["short"]) for s in daemon_siblings.SIBLING_POLL_AGENTS])
def test_sibling_status_not_installed_when_no_plist(tmp_path, monkeypatch, label, short):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(daemon.subprocess, "run", _fake_launchctl(**{label: (1, "")}))

    rep = daemon_siblings.sibling_agent_status(label, short=short)

    assert rep["installed"] is False
    assert rep["loaded"] is False
    assert rep["alarm"] is False
    assert rep["verdict"] == "not installed"


@pytest.mark.parametrize("label,short", [(s["label"], s["short"]) for s in daemon_siblings.SIBLING_POLL_AGENTS])
def test_sibling_status_loaded_when_plist_and_launchctl_ok(tmp_path, monkeypatch, label, short):
    _write_sibling_plist(tmp_path, monkeypatch, label)
    monkeypatch.setattr(daemon.subprocess, "run", _fake_launchctl(**{label: (0, '\t"PID" = 9;\n')}))

    rep = daemon_siblings.sibling_agent_status(label, short=short)

    assert rep["installed"] is True
    assert rep["loaded"] is True
    assert rep["alarm"] is False
    assert rep["verdict"] == "loaded"


def test_sibling_agents_status_covers_fleet(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    expected = {s["label"]: _poll_interval(s["label"]) for s in daemon_siblings.SIBLING_POLL_AGENTS}
    monkeypatch.setattr(daemon.subprocess, "run", _fake_launchctl())

    reps = daemon_siblings.sibling_agents_status()

    assert {r["label"] for r in reps} == set(expected)
    for r in reps:
        assert r["poll_interval_s"] == expected[r["label"]]


def test_render_postiz_reaper_plist_reaps_on_interval(tmp_path, monkeypatch):
    from pathlib import Path
    script = tmp_path / "postiz-ondemand.sh"
    script.write_text("#!/usr/bin/env bash\n")
    monkeypatch.setenv("FANOPS_POSTIZ_ONDEMAND", str(script))
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = Config(root=tmp_path)

    pl = plistlib.loads(daemon_siblings.render_postiz_reaper_plist(cfg).encode())

    assert pl["Label"] == "com.fanops.postiz-reaper"
    assert any(s["label"] == pl["Label"] for s in daemon_siblings.SIBLING_POLL_AGENTS)
    assert pl["ProgramArguments"] == ["bash", str(script), "reap"]
    assert pl["StartInterval"] == daemon_siblings.SIBLING_POLL_INTERVAL_S
    assert "KeepAlive" not in pl
    assert pl["WorkingDirectory"] == str(cfg.root)
    assert pl["StandardOutPath"] == str(cfg.reports / "postiz-reaper.out")
    assert pl["StandardErrorPath"] == str(cfg.reports / "postiz-reaper.err")
    assert pl["EnvironmentVariables"]["HOME"] == str(Path.home())
    assert pl["EnvironmentVariables"]["PATH"]


def test_poll_timer_rationale_documents_why_not_keepalive():
    assert "poll-timer" in daemon_siblings.SIBLING_POLL_TIMERS_RATIONALE.lower()
    assert "postiz-reaper" in daemon_siblings.SIBLING_POLL_TIMERS_RATIONALE
    assert "media-sync" in daemon_siblings.SIBLING_POLL_TIMERS_RATIONALE
    assert "cron-style" in daemon_siblings.SIBLING_POLL_TIMERS_RATIONALE
    assert "300s" in daemon_siblings.SIBLING_POLL_TIMERS_RATIONALE


def test_doctor_fails_on_unloaded_sibling_plist_alarm(tmp_path, monkeypatch):
    label = "com.fanops.postiz-reaper"
    _write_sibling_plist(tmp_path, monkeypatch, label)
    cfg = Config(root=tmp_path)
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    monkeypatch.setattr(daemon.subprocess, "run", _fake_launchctl(**{label: (1, ""), "list": (1, "")}))

    rep = doctor.doctor_report(cfg)
    chk = next((c for c in rep["checks"] if "Postiz reaper" in c["label"]), None)

    assert chk is not None and chk["ok"] is False
    assert "NOT loaded" in chk["hint"]


def test_studio_daemon_health_surfaces_unloaded_sibling_alarm(tmp_path, monkeypatch):
    from fanops.studio.app import create_app

    label = "com.fanops.media-sync"
    _write_sibling_plist(tmp_path, monkeypatch, label)
    cfg = Config(root=tmp_path)
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    monkeypatch.setattr(daemon.subprocess, "run", _fake_launchctl(**{label: (1, ""), "list": (1, "")}))
    from fanops.health import refresh_daemon_strip_snapshot
    refresh_daemon_strip_snapshot(cfg)
    app = create_app(cfg)
    with app.test_client() as client:
        html = client.get("/home/daemon-health").data.decode()
    assert "media-sync" in html
    assert "NOT loaded" in html
    assert "poll-timer" in html
