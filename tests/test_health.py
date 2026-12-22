"""Issue 1 — live dependency health, so a down dependency is VISIBLE immediately
(not discovered later via a buried downstream error).
HTTP is mocked; these prove the health verdicts, never a real dependency."""

import types
from pathlib import Path

from fanops import health
from fanops.config import Config


def _cfg(tmp_path, monkeypatch, **env):
    monkeypatch.chdir(tmp_path)
    for k in ("ZERNIO_API_URL",):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Config(root=tmp_path)


# ---------------------------------------------------------------- per-dependency verdicts ----
def test_system_health_lists_zernio_and_claude(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    rows = health.system_health(cfg)
    assert [d.name for d in rows] == ["zernio", "claude"]
    assert rows[-1].ok is True and rows[-1].detail == "on PATH"


def test_missing_claude_cli_dep_row_is_a_failure(tmp_path, monkeypatch):
    """A missing claude binary is a failing dependency row. Publish deps are untouched."""
    from fanops.health_types import Severity

    cfg = _cfg(tmp_path, monkeypatch)
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: None if name == "claude" else f"/usr/bin/{name}")
    rows = {d.name: d for d in health.system_health(cfg)}
    claude = rows["claude"]
    assert claude.ok is False and claude.severity is Severity.FAIL
    assert claude.detail == "claude CLI not on PATH"
    assert rows["zernio"].ok is True


# MOL-61 — a degraded dependency row must render the SAME err class + dep-alert as an unreachable one
# (MOL-48's machinery keys off d.ok, so a not-ok degraded row fires it with zero template change).
def test_golive_health_renders_dep_alert_for_a_degraded_dep(tmp_path, monkeypatch):
    from jinja2 import Environment, FileSystemLoader

    tpl_dir = Path(__file__).resolve().parents[1] / "src" / "fanops" / "studio" / "templates"
    env = Environment(loader=FileSystemLoader(str(tpl_dir)))
    env.globals["url_for"] = lambda *a, **k: "/golive/health?refresh=1"  # template-only render; no Flask app
    rows = [health.DepHealth("zernio", False, "HTTP 502"), health.DepHealth("claude", True, "on PATH")]
    blocking_deps = [d for d in rows if not d.ok]  # the /golive/health route contract
    out = env.get_template("_golive_health.html").render(health=rows, blocking_deps=blocking_deps)
    assert "dep-alert" in out and "zernio" in out  # Tier-1 alert fires on the degraded row
    assert 'class="err"' in out  # the row itself carries the err treatment


def test_read_snapshots_missing_are_missing(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    for sr in (health.read_dep_snapshot(cfg), health.read_daemon_strip_snapshot(cfg), health.read_strip_metrics(cfg)):
        assert sr.freshness is health.SnapshotFreshness.MISSING
        assert sr.data is None


def test_refresh_runtime_snapshots_writes_three_json_files(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "fanops.daemon.subprocess.run", lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr="")
    )
    health.refresh_runtime_snapshots(cfg)
    assert cfg.deps_health_path.exists()
    assert cfg.daemon_strip_path.exists()
    assert cfg.strip_metrics_path.exists()
    for sr in (health.read_dep_snapshot(cfg), health.read_daemon_strip_snapshot(cfg), health.read_strip_metrics(cfg)):
        assert sr.freshness is health.SnapshotFreshness.FRESH
        assert isinstance(sr.data, dict)


def test_ancient_checked_at_is_stale_not_fresh(tmp_path, monkeypatch):
    """Anti-regression B: ancient checked_at → STALE; consumers must not treat as calm truth."""
    import json

    cfg = _cfg(tmp_path, monkeypatch)
    cfg.control.mkdir(parents=True, exist_ok=True)
    cfg.strip_metrics_path.write_text(
        json.dumps(
            {
                "checked_at": "2020-01-01T00:00:00Z",
                "blocked_gates": 0,
                "recoverable_sources": 0,
                "errored_first_id": None,
            }
        )
    )
    sr = health.read_strip_metrics(cfg)
    assert sr.freshness is health.SnapshotFreshness.STALE
    assert isinstance(sr.data, dict)


def test_only_cli_calls_refresh_runtime_snapshots():
    """CPDP-02: the only src/fanops Call of refresh_runtime_snapshots is cli.py (pump)."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "src" / "fanops"
    hits = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            cname = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
            if cname == "refresh_runtime_snapshots":
                hits.append(str(path.relative_to(root)))
    assert set(hits) == {"cli.py"}, hits


def test_snapshot_readers_never_call_refresh_write_or_probe():
    """CPDP-WP4: named snapshot readers must not Call refresh_*/write_json_atomic."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "src" / "fanops"
    targets = (
        ("health.py", "_read_snapshot"),
        ("health.py", "read_dep_snapshot"),
        ("health.py", "read_daemon_strip_snapshot"),
        ("health.py", "read_strip_metrics"),
        ("health_model.py", "snapshot_daemon_status"),
        ("health_model.py", "deps_from_snapshot"),
        ("health_model.py", "strip_metrics_freshness_check"),
        ("studio/app_routes_golive.py", "do_golive_health"),
    )
    banned = {
        "refresh_runtime_snapshots",
        "refresh_dep_snapshot",
        "refresh_daemon_strip_snapshot",
        "refresh_strip_metrics",
        "write_json_atomic",
    }
    hits = []
    for rel, fname in targets:
        tree = ast.parse((root / rel).read_text())
        fn = next((n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == fname), None)
        assert fn is not None, f"missing FunctionDef {rel}:{fname}"
        for sub in ast.walk(fn):
            if not isinstance(sub, ast.Call):
                continue
            f = sub.func
            cname = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
            if cname in banned:
                hits.append(f"{rel}:{fname}->{cname}")
    assert hits == [], f"snapshot readers must not call writers/probes: {hits}"
