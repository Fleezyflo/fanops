"""The real [asr] toolchain (demucs, faster-whisper, torch), in the `asr-smoke` job of `ci-e2e.yml`.

The extra is too heavy for a pull request, so the `asr` marker keeps this file out of the other jobs. FANOPS_REQUIRE_E2E=1
turns a skip into a failure there: a green night means that the packages install and that speech was read.
"""

import importlib
import sys

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asr]


def test_asr_libraries_import():
    # the real gap: torch-based demucs + faster-whisper resolving/installing at all in CI
    importlib.import_module("demucs")
    importlib.import_module("faster_whisper")


def test_demucs_module_command_shape():
    # isolate_vocals shells `python -m demucs` via the same interpreter as fanops — not PATH
    importlib.import_module("demucs")
    from fanops import vocals

    cmd = vocals.demucs_cmd("in.wav", "out_dir")
    assert cmd[:3] == [sys.executable, "-m", "demucs"]
    assert "--two-stems=vocals" in cmd and "in.wav" in cmd and "out_dir" in cmd
