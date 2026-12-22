# tests/test_ci_log_producer_guards.py — which extras the macOS job installs.
from __future__ import annotations

from pathlib import Path

import yaml

_WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _sync(workflow: str, job: str) -> str:
    steps = yaml.safe_load((_WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"][job]["steps"]
    (run,) = [s["run"] for s in steps if (s.get("run") or "").startswith("uv sync")]
    return run


def test_launchd_e2e_job_installs_the_unit_extras():
    """The macOS job runs the unit environment, not the torch one the ubuntu e2e job needs."""
    assert _sync("ci-e2e.yml", "launchd-e2e") == _sync("ci.yml", "unit")
