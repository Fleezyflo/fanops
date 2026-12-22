"""MOL-965 WP2: strip / Go-Live / daemon / metrics project from one HealthReport."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from fanops.config import Config
from fanops.doctor import _check
from fanops.studio import views
from fanops.timeutil import iso_z
from fanops.health_model import build_health_report
from fanops.health_projectors import (
    half_live_state,
    project_daemon_slice,
    project_daemon_strip,
    project_deps_from_rows,
    project_golive_readiness,
    project_half_live,
    project_prometheus_health,
    project_strip_health,
)
from fanops.health_types import HALF_LIVE_CHECK_LABEL, DepHealth, HealthReport, Severity


def test_half_live_state_is_the_one_compute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "zernoi")
    (tmp_path / "accounts.json").write_text(
        '{"accounts":[{"handle":"@ig","account_id":"1","platforms":["instagram"],"status":"active"}]}'
    )
    cfg = Config(root=tmp_path)
    hl = half_live_state(cfg)
    assert hl.is_half_live is True and "zernoi" in hl.hint


def test_project_half_live_from_report_matches_check():
    fail = HealthReport(
        checks=[_check(HALF_LIVE_CHECK_LABEL, False, "LIVE flag set but nothing routes live — FANOPS_POSTER=x")],
        notes=[],
    )
    half, hint = project_half_live(fail)
    assert half is True and "FANOPS_POSTER=x" in hint

    ok = HealthReport(checks=[_check(HALF_LIVE_CHECK_LABEL, True)], notes=[])
    assert project_half_live(ok) == (False, "")

    dry = HealthReport(checks=[_check("accounts valid", True)], notes=[])
    assert project_half_live(dry) == (False, "")  # no live-route check → not half-live


def test_project_golive_readiness_is_pure_of_report():
    rep = HealthReport(
        checks=[
            _check(HALF_LIVE_CHECK_LABEL, False, "half live hint"),
            _check("publish daemon alive + queue draining (heartbeat + past-due backlog)", False, "dead"),
        ],
        notes=["note-a"],
        deps=[DepHealth("zernio", True, "up")],
    )
    ready = project_golive_readiness(rep)
    assert ready["checks"] is rep.checks
    assert ready["notes"] == ["note-a"]
    assert ready["half_live"] is True and ready["half_live_hint"] == "half live hint"
    assert ready["healthy"] is False
    assert ready["severity"] is Severity.FAIL
    assert ready["daemon_slice"]["ok"] is False
    assert ready["daemon_slice"]["severity"] == "fail"


def test_project_strip_health_shares_half_live_with_golive():
    rep = HealthReport(
        checks=[_check(HALF_LIVE_CHECK_LABEL, False, "shared hint")],
        notes=[],
    )
    assert project_strip_health(rep)["half_live_hint"] == project_golive_readiness(rep)["half_live_hint"]


def test_project_daemon_strip_fresh_heartbeat_is_alive():
    snap = {"loaded": True, "installed": True, "interval": 600, "verdict": "stale-seed"}
    out = project_daemon_strip(snap, age=12.0, stale=False, pending_gates=2, run_line="run=idle")
    assert out["verdict"] == "alive"
    assert out["heartbeat_age_s"] == 12.0
    assert out["pending_gates"] == 2
    assert "run_line" not in out


def test_project_daemon_strip_live_activity_wins_stale_heartbeat():
    snap = {"loaded": True, "installed": True, "interval": 600, "verdict": "stale-seed"}
    mid = project_daemon_strip(
        snap,
        age=9999.0,
        stale=True,
        pending_gates=None,
        run_line="run=1600 stage=transcribe",
        alive_mid=True,
    )
    assert mid["verdict"] == "alive"
    assert mid["run_line"] == "run=1600 stage=transcribe"
    assert mid["heartbeat_age_s"] == 9999.0
    empty = project_daemon_strip({}, age=9999.0, stale=True, run_line="run=1 stage=x", alive_mid=True)
    assert empty["loaded"] is True and empty["verdict"] == "alive"


def test_project_daemon_strip_ignores_frozen_snapshot_verdict():
    snap = {"loaded": True, "installed": True, "interval": 600, "verdict": "alive"}
    dead = project_daemon_strip(snap, age=9999.0, stale=True, run_line=None, alive_mid=False)
    assert "stale" in dead["verdict"]


def test_project_daemon_strip_stale_without_activity():
    snap = {"loaded": True, "installed": True, "interval": 600, "verdict": "stale-seed"}
    dead = project_daemon_strip(snap, age=9999.0, stale=True, pending_gates=None, run_line=None)
    assert "stale" in dead["verdict"]


def test_project_daemon_strip_keeps_exec_fail_verdict():
    snap = {
        "loaded": True,
        "installed": True,
        "interval": 600,
        "verdict": "loaded but interpreter not executable: /missing/fanops",
    }
    none = project_daemon_strip(snap, age=None, stale=True, run_line=None, alive_mid=False)
    assert "interpreter not executable" in none["verdict"]
    mid = project_daemon_strip(
        snap,
        age=None,
        stale=True,
        run_line="run=1 stage=x",
        alive_mid=True,
    )
    assert "interpreter not executable" in mid["verdict"]
    assert mid["verdict"] != "alive"
    assert "no heartbeat" not in mid["verdict"]


def test_project_daemon_slice_from_report():
    rep = HealthReport(
        checks=[_check("publish daemon alive + queue draining (heartbeat + past-due backlog)", True)],
        notes=[],
    )
    assert project_daemon_slice(rep)["ok"] is True
    assert project_daemon_slice(HealthReport(checks=[], notes=[])) is None


def test_project_deps_from_rows():
    rows = [{"name": "zernio", "ok": False, "detail": "down", "severity": "fail"}]
    deps = project_deps_from_rows(rows)
    assert len(deps) == 1 and deps[0].name == "zernio" and deps[0].ok is False
    assert deps[0].severity is Severity.FAIL


def test_project_prometheus_health_gauges():
    rep = HealthReport(
        checks=[],
        notes=[],
        deps=[DepHealth("claude", True, "up"), DepHealth("zernio", False, "down")],
    )
    lines = project_prometheus_health(rep, heartbeat=(3.5, False, 600))
    body = "\n".join(lines)
    assert 'fanops_dep_up{dep="claude"} 1' in body
    assert 'fanops_dep_up{dep="zernio"} 0' in body
    assert "fanops_daemon_heartbeat_age_seconds 3.5" in body
    assert "fanops_daemon_heartbeat_stale 0" in body


def test_golive_status_unhealthy_on_empty_root(tmp_path, monkeypatch):
    """Go-Live readiness uses the real constructor — empty root is not doctor-clean."""
    monkeypatch.chdir(tmp_path)
    from fanops.studio import views_golive

    st = views_golive.golive_status(Config(root=tmp_path))
    assert st.checks and any(not c.get("ok", True) for c in st.checks)


def test_build_system_strip_half_live_from_live_flag_without_route(tmp_path, monkeypatch):
    """Strip half_live comes from half_live_state on real cfg (LIVE + nothing routes)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "zernoi")
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        '{"accounts":[{"handle":"@ig","account_id":"1","platforms":["instagram"],"status":"active"}]}'
    )
    from fanops.studio import views

    strip = views.build_system_strip(cfg)
    assert strip["half_live"] is True
    assert "zernoi" in (strip.get("half_live_hint") or "")


def test_observe_build_health_report_skips_live_probes_and_daemon_status(tmp_path, monkeypatch):
    """probe_policy=observe must not HTTP or launchctl — snapshot + local cfg only."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        '{"accounts":[{"handle":"@ig","account_id":"1","platforms":["instagram"],"status":"active"}]}'
    )
    cfg.control.mkdir(parents=True, exist_ok=True)
    from datetime import datetime, timezone
    import json
    from fanops.timeutil import iso_z

    cfg.deps_health_path.write_text(
        json.dumps(
            {
                "checked_at": iso_z(datetime.now(timezone.utc)),
                "deps": [
                    {"name": "zernio", "ok": False, "detail": "HTTP 502", "status_code": None},
                    {"name": "claude", "ok": True, "detail": "on PATH", "status_code": None},
                ],
            }
        )
    )
    http = []

    def fake_get(*a, **k):
        http.append(a)
        raise AssertionError("observe must not HTTP")

    monkeypatch.setattr("requests.get", fake_get)
    from fanops.health_model import build_health_report
    from fanops.health_projectors import project_strip_health

    rep = build_health_report(cfg, probe_policy="observe")
    strip = project_strip_health(rep)
    assert http == []
    assert "half_live" in strip


def test_doctor_note_and_strip_render_the_same_sending_backend(tmp_path, monkeypatch):
    """Live with FANOPS_POSTER unset: the doctor dict note and the Studio system strip both name the
    routed backend and its DepHealth detail from the same deps_health.json rows — never 'dryrun'."""
    pytest.importorskip("flask")
    from flask import render_template  # studio extra: imported only after importorskip
    from fanops.studio.app import create_app

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")

    def fake_get(*a, **k):
        raise AssertionError("observe/strip must not HTTP")

    monkeypatch.setattr("requests.get", fake_get)
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@ig",
                        "account_id": "1",
                        "platforms": ["instagram"],
                        "status": "active",
                        "backends": {"instagram": "zernio"},
                        "integrations": {"instagram": "1"},
                    }
                ]
            }
        )
    )
    cfg.control.mkdir(parents=True, exist_ok=True)
    cfg.deps_health_path.write_text(
        json.dumps(
            {
                "checked_at": iso_z(datetime.now(timezone.utc)),
                "deps": [
                    {"name": "zernio", "ok": False, "detail": "unreachable", "status_code": None},
                    {"name": "claude", "ok": True, "detail": "on PATH", "status_code": None},
                ],
            }
        )
    )
    assert cfg.poster_backend == "dryrun"
    note = build_health_report(cfg, probe_policy="observe").as_dict()["notes"][0]
    assert note == "poster backend: zernio (unreachable) (LIVE)"
    strip = views.build_system_strip(cfg)
    assert strip["mode"] == "zernio (unreachable)"
    app = create_app(cfg)
    app.config.update(TESTING=True)
    with app.test_request_context():
        html = render_template("_system_strip.html", system_strip=strip)
    assert "● LIVE" in html and "· zernio (unreachable)" in html
    assert "dryrun" not in html.lower()
