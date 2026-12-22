# tests/test_ci_log_producer_guards.py — what the hashed CI locks hold, and which lock the macOS job installs.
#
# The e2e lock must carry the linux/x86_64 closure openai-whisper declares: a lock compiled off linux drops triton
# and its cuda/nvidia pins, and `pip install --require-hashes` then refuses the whole lock.
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
_CI_E2E_YML = _ROOT / ".github" / "workflows" / "ci-e2e.yml"
_CI_UNIT_LOCK = _ROOT / "requirements" / "ci-unit.txt"
_E2E_LOCK = _ROOT / "requirements" / "ci-e2e.txt"
_LOCK_DEPS = _ROOT / "scripts" / "lock-deps.sh"


def _pinned(lock: str, name: str) -> bool:
    return re.search(rf"(?m)^{re.escape(name)}==", lock) is not None


def test_e2e_lock_pins_the_linux_only_whisper_closure():
    """openai-whisper requires triton>=2 on linux/x86_64; --require-hashes refuses it unpinned."""
    lock = _E2E_LOCK.read_text(encoding="utf-8")
    if not _pinned(lock, "openai-whisper"): pytest.skip("openai-whisper no longer in the e2e lock")
    assert _pinned(lock, "triton"), (
        "requirements/ci-e2e.txt pins openai-whisper but not triton — the lock was compiled off "
        "linux/x86_64, so its marker-gated deps were dropped and CI's --require-hashes install "
        "will refuse them. Regenerate with ./scripts/lock-deps.sh on linux/py3.12.")


def test_ci_unit_lock_omits_pywebview():
    """Hashed darwin install of pywebview pulls unpinned pyobjc-core>=9.0; --require-hashes refuses."""
    lock = _CI_UNIT_LOCK.read_text(encoding="utf-8")
    assert not _pinned(lock, "pywebview"), (
        "requirements/ci-unit.txt pins pywebview — hashed install on darwin pulls unpinned "
        "pyobjc-core>=9.0 and --require-hashes refuses. Drop --extra desktop from the ci-unit "
        "compile in scripts/lock-deps.sh; tests mock pywebview (test_studio_desktop.py).")


def test_lock_deps_unit_compile_omits_desktop():
    """The lock can be hand-edited; lock-deps.sh is the writer of the hashed unit extras."""
    script = _LOCK_DEPS.read_text(encoding="utf-8")
    lines = [ln for ln in script.splitlines() if "--output-file requirements/ci-unit.txt" in ln]
    assert lines, "scripts/lock-deps.sh has no ci-unit _compile --output-file"
    assert all("desktop" not in ln for ln in lines), (
        "ci-unit _compile still lists --extra desktop; hashed darwin install of pywebview "
        "pulls unpinned pyobjc-core>=9.0")


def test_launchd_e2e_job_installs_ci_unit_lock():
    """Defect D5: macos launchd-e2e installs the unit lock, not the CUDA e2e lock."""
    doc = yaml.safe_load(_CI_E2E_YML.read_text(encoding="utf-8")) or {}
    job = (doc.get("jobs") or {}).get("launchd-e2e")
    assert isinstance(job, dict), "job launchd-e2e vanished from ci-e2e.yml"
    setup = next((s for s in job.get("steps") or []
                  if isinstance(s, dict) and str(s.get("uses") or "").startswith("actions/setup-python")), None)
    assert setup is not None
    assert setup.get("with", {}).get("cache-dependency-path") == "requirements/ci-unit.txt"
    install = next((s for s in job.get("steps") or []
                    if isinstance(s, dict) and "pip install" in (s.get("run") or "")), None)
    assert install is not None
    run = install.get("run") or ""
    assert "requirements/ci-unit.txt" in run
    assert "ci-e2e.txt" not in run
