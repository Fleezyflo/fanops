"""MOL-298: unified health model — one owner, thin views."""

from datetime import UTC

from fanops import health
from fanops.config import Config
from fanops.health_model import build_health_report
from fanops.health_probes import dep_health_list, zernio_dep_health
from fanops.health_types import HealthReport


def test_health_report_composes_checks_and_deps_without_the_analytics(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from fanops.health_types import DepHealth

    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    (tmp_path / ".env").write_text("ZERNIO_API_KEY=k\nFANOPS_POSTER=zernio\n")
    monkeypatch.setattr("fanops.health_probes.zernio_dep_health", lambda c: DepHealth("zernio", True, "reachable"))

    def download(*a, **k):
        raise AssertionError("30 days of analytics downloaded for a report that does not judge them")

    monkeypatch.setattr("fanops.field_shape.field_shape_report", download)
    cfg = Config(root=tmp_path)
    rep = build_health_report(cfg, zernio_auth=lambda c: True)
    assert isinstance(rep, HealthReport)
    assert rep.checks and rep.notes
    assert [d.name for d in rep.deps] == ["zernio", "claude"]


def test_system_health_matches_dep_health_list(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = Config(root=tmp_path)
    monkeypatch.setattr(health, "dep_health_list", lambda c, **kw: dep_health_list(c))
    assert health.system_health(cfg) == dep_health_list(cfg)


def test_doctor_report_includes_deps_key(tmp_path, monkeypatch):
    from fanops.doctor import doctor_report

    monkeypatch.chdir(tmp_path)
    rep = doctor_report(Config(root=tmp_path))
    assert "checks" in rep and "notes" in rep
    assert "deps" in rep


def test_daemon_progress_absent_when_no_lease(tmp_path):
    from fanops.health_probes import daemon_progress

    cfg = Config(root=tmp_path)
    alive, line, snap = daemon_progress(cfg)
    assert alive is False and line is None and snap is None


def _write_log_line(cfg, *, stage="stage", ts=None):
    """Append one run.log line at `ts` (any stage) — the activity signal daemon_progress now reads."""
    import json
    from datetime import datetime

    cfg.reports.mkdir(parents=True, exist_ok=True)
    ts = ts or datetime.now(UTC).isoformat()
    rec = {"ts": ts, "level": "info", "stage": stage, "unit_id": "-", "outcome": "ok"}
    with cfg.log_path.open("a") as fh:
        fh.write(json.dumps(rec) + "\n")


def test_daemon_progress_alive_when_fresh_stage(tmp_path):
    # ALIVE = a stage is held AND the log is FRESH (still emitting). The mid-pass line names the stage.
    import fcntl
    import os

    from fanops.health_probes import _STAGE_HANG_CEILING_S, daemon_progress
    from fanops.pipeline_run import _lock_path, note_stage

    cfg = Config(root=tmp_path)
    _write_log_line(cfg, stage="llm")  # fresh run.log line == the pump is emitting
    lp = _lock_path(cfg)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        note_stage(cfg, "transcribe", "src-1")
        alive, line, snap = daemon_progress(cfg)
        assert alive is True and snap is not None
        assert line is not None and "mid-pass: transcribe" in line and "src-1" in line
        assert _STAGE_HANG_CEILING_S == 3600
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_daemon_progress_alive_when_stage_old_but_log_fresh(tmp_path):
    # THE DEVIATION PROOF: a long-running stage (stage_age >> ceiling) that is STILL LOGGING is ALIVE,
    # not wedged. Wedged is LOG SILENCE, never stage_age — a big transcribe legitimately runs >1h.
    import fcntl
    import json
    import os
    from datetime import datetime, timedelta

    from fanops.health_probes import _STAGE_HANG_CEILING_S, daemon_progress
    from fanops.pipeline_run import _lock_path

    cfg = Config(root=tmp_path)
    _write_log_line(cfg, stage="llm")  # fresh activity NOW
    old = (datetime.now(UTC) - timedelta(seconds=_STAGE_HANG_CEILING_S + 600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    lp = _lock_path(cfg)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(
        fd,
        json.dumps({"pid": 1, "started": old, "stage": "transcribe", "unit": "src-1", "stage_started": old}).encode(),
    )  # stage_age > ceiling
    try:
        alive, line, snap = daemon_progress(cfg)
        assert alive is True and snap is not None  # long-but-logging != wedged
        assert line is not None and "mid-pass: transcribe" in line
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_daemon_progress_wedged_when_stage_held_and_log_silent(tmp_path):
    # WEDGED = a stage IS held AND the newest run.log line is SILENT past the ceiling.
    import fcntl
    import json
    import os
    from datetime import datetime, timedelta

    from fanops.health_probes import _STAGE_HANG_CEILING_S, daemon_progress
    from fanops.pipeline_run import _lock_path

    cfg = Config(root=tmp_path)
    old = datetime.now(UTC) - timedelta(seconds=_STAGE_HANG_CEILING_S + 120)
    _write_log_line(cfg, stage="transcribe", ts=old.isoformat())  # newest log line is SILENT > ceiling
    old_s = old.strftime("%Y-%m-%dT%H:%M:%SZ")
    lp = _lock_path(cfg)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(
        fd,
        json.dumps(
            {"pid": 1, "started": old_s, "stage": "transcribe", "unit": "src-1", "stage_started": old_s}
        ).encode(),
    )
    try:
        alive, line, snap = daemon_progress(cfg)
        assert alive is False and snap is not None
        assert line is not None and "transcribe" in line and "SILENT" in line
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_heartbeat_stale_shape_unchanged(tmp_path, monkeypatch):
    from fanops import daemon
    from fanops.health_probes import heartbeat_stale

    cfg = Config(root=tmp_path)
    monkeypatch.setattr(daemon, "_heartbeat_age_s", lambda c: 42.5)
    age, stale, iv = heartbeat_stale(cfg, interval=600)
    assert age == 42.5 and stale is False and iv == 600
    monkeypatch.setattr(daemon, "_heartbeat_age_s", lambda c: 350.0)
    _age2, stale2, iv2 = heartbeat_stale(cfg, interval=100)
    assert stale2 is True and iv2 == 100


def _zernio_cfg(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("fanops.secret_provider.get_secret", lambda *_a, **_k: None)
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    monkeypatch.setenv("ZERNIO_API_URL", "http://zernio.test/v2")
    return Config(root=tmp_path)


def test_zernio_dep_health_status(tmp_path, monkeypatch):
    """2xx is up (HTTP 200 included). 401 and 5xx are down. A connection error stays unreachable."""
    import requests

    cfg = _zernio_cfg(tmp_path, monkeypatch)

    def fake_get(url, params, timeout, *, code):
        assert url == "http://zernio.test/v2/accounts" and params == {"limit": 1} and timeout == 3
        return type("R", (), {"status_code": code})()

    for code, ok, detail in (
        (200, True, "reachable"),
        (401, False, "HTTP 401 — check ZERNIO_API_KEY"),
        (404, False, "HTTP 404"),
        (500, False, "HTTP 500"),
        (503, False, "HTTP 503"),
    ):
        monkeypatch.setattr(
            requests,
            "get",
            lambda url, params=None, timeout=None, headers=None, code=code: fake_get(url, params, timeout, code=code),
        )
        h = zernio_dep_health(cfg)
        assert h.name == "zernio" and h.ok is ok and h.detail == detail

    def boom(*_a, **_k):
        raise requests.exceptions.ConnectionError("refused")

    monkeypatch.setattr(requests, "get", boom)
    h = zernio_dep_health(cfg)
    assert h.ok is False and h.detail == "unreachable"


def test_zernio_dep_health_skipped_when_not_configured(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    monkeypatch.setattr("fanops.secret_provider.get_secret", lambda *_a, **_k: None)

    def boom(*_a, **_k):
        raise AssertionError("network")

    monkeypatch.setattr("requests.get", boom)
    h = zernio_dep_health(Config(root=tmp_path))
    assert h.ok is True and h.detail == "skipped (not configured)"
