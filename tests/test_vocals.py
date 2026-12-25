"""The voice without the music. When it cannot be separated the caller is told why, and never gets the mix instead."""

import logging
import subprocess
import sys
from pathlib import Path

import pytest

import fanops.vocals as vocals
from fanops.config import Config
from fanops.errors import ToolchainMissingError
from fanops.vocals import demucs_cmd, isolate_vocals
from tests.fakes import FakeHost


def _cfg(tmp_path, demucs, **env):
    return Config(tmp_path, env=env, host=FakeHost(run={Path(sys.executable).name: demucs}))


def test_demucs_cmd_shape():
    cmd = demucs_cmd("/s/x.mp4", "/out")
    assert cmd[:3] == [sys.executable, "-m", "demucs"]
    assert "--two-stems=vocals" in cmd  # only split vocals vs the rest (faster than 4-stem)
    assert "--mp3" in cmd  # write via lameenc, NOT torchaudio.save (torchcodec)
    assert "-o" in cmd and "/out" in cmd
    assert cmd[-1] == "/s/x.mp4"


def test_isolate_vocals_returns_vocals_path_on_success(tmp_path):
    def demucs(argv, **_):
        stem = Path(argv[argv.index("-o") + 1]) / "htdemucs" / Path(argv[-1]).stem
        stem.mkdir(parents=True)
        (stem / "vocals.mp3").write_bytes(b"VOCALS")
        return 0

    cfg = _cfg(tmp_path, demucs)
    got = isolate_vocals(cfg, "/s/src_1.mp4", str(tmp_path / "work"))
    assert got.endswith("htdemucs/src_1/vocals.mp3") and Path(got).read_bytes() == b"VOCALS"
    assert cfg.host.ran == [demucs_cmd("/s/src_1.mp4", str(tmp_path / "work"))]


@pytest.mark.parametrize(
    ("demucs", "said"),
    [
        pytest.param(None, "FileNotFoundError", id="not installed"),
        pytest.param(subprocess.TimeoutExpired("demucs", 1800.0), "TimeoutExpired", id="hangs"),
        pytest.param(
            subprocess.CompletedProcess([], 1, stdout="", stderr="model fetch blocked"),
            "rc=1: model fetch blocked",
            id="fails",
        ),
        pytest.param(0, "vocals.mp3 missing", id="leaves nothing"),
    ],
)
def test_isolate_vocals_refuses_and_says_why(tmp_path, caplog, demucs, said):
    with (
        caplog.at_level(logging.WARNING, logger="fanops.vocals"),
        pytest.raises(ToolchainMissingError, match=said),
    ):
        isolate_vocals(_cfg(tmp_path, demucs), "/s/src_1.mp4", str(tmp_path / "w"))
    assert "fail-closed" in caplog.text


def test_demucs_env_sets_certifi_bundle(tmp_path):
    # the macOS SSL cert fix: demucs fetches its model over https; point SSL_CERT_FILE at certifi
    import certifi

    env = vocals._demucs_env(_cfg(tmp_path, 0, HOME="/home/me", SSL_CERT_FILE="/mine.pem"))
    assert env == {"HOME": "/home/me", "SSL_CERT_FILE": "/mine.pem", "REQUESTS_CA_BUNDLE": certifi.where()}
