# tests/test_vocals.py
import subprocess
import sys
from pathlib import Path

import pytest

import fanops.vocals as vocals
from fanops.errors import ToolchainMissingError
from fanops.vocals import demucs_cmd, isolate_vocals


def test_demucs_cmd_shape():
    cmd = demucs_cmd("/s/x.mp4", "/out")
    assert cmd[:3] == [sys.executable, "-m", "demucs"]
    assert "--two-stems=vocals" in cmd  # only split vocals vs the rest (faster than 4-stem)
    assert "--mp3" in cmd  # write via lameenc, NOT torchaudio.save (torchcodec)
    assert "-o" in cmd and "/out" in cmd
    assert cmd[-1] == "/s/x.mp4"


def test_isolate_vocals_returns_vocals_path_on_success(tmp_path, mocker):
    # demucs writes <out>/<model>/<stem>/vocals.mp3 -> isolate_vocals returns THAT path
    src = tmp_path / "src_1.mp4"
    src.write_bytes(b"VID")
    out = tmp_path / "work"
    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        stem = Path(cmd[-1]).stem
        d = out / "htdemucs" / stem
        d.mkdir(parents=True, exist_ok=True)
        (d / "vocals.mp3").write_bytes(b"VOCALS")

        class R:
            returncode = 0
            stderr = ""
            stdout = ""

        return R()

    mocker.patch("fanops.vocals.subprocess.run", side_effect=fake_run)
    got = isolate_vocals(str(src), str(out))
    assert captured["cmd"][:3] == [sys.executable, "-m", "demucs"]
    assert "--two-stems=vocals" in captured["cmd"] and "--mp3" in captured["cmd"]
    assert captured["cmd"][-1] == str(src)
    assert got.endswith("htdemucs/src_1/vocals.mp3") and Path(got).exists()


def test_isolate_vocals_fail_closed_when_demucs_absent(tmp_path, mocker):
    # demucs not installed -> subprocess.run raises FileNotFoundError BEFORE the process starts.
    # isolate_vocals must raise ToolchainMissingError (never decode the mix).
    src = tmp_path / "src_1.mp4"
    src.write_bytes(b"VID")
    mocker.patch("fanops.vocals.subprocess.run", side_effect=FileNotFoundError(2, "No such file", "demucs"))
    with pytest.raises(ToolchainMissingError):
        isolate_vocals(str(src), str(tmp_path / "w"))


def test_isolate_vocals_fail_closed_on_nonzero_and_timeout(tmp_path, mocker):
    src = tmp_path / "src_1.mp4"
    src.write_bytes(b"VID")

    # nonzero rc (e.g. model download blocked) -> ToolchainMissingError
    class R:
        returncode = 1
        stderr = "boom"
        stdout = ""

    mocker.patch("fanops.vocals.subprocess.run", return_value=R())
    with pytest.raises(ToolchainMissingError):
        isolate_vocals(str(src), str(tmp_path / "w1"))
    # hung -> killed at the bound -> ToolchainMissingError, never a raw path return
    mocker.patch("fanops.vocals.subprocess.run", side_effect=subprocess.TimeoutExpired("demucs", 1800.0))
    with pytest.raises(ToolchainMissingError):
        isolate_vocals(str(src), str(tmp_path / "w2"))


def test_isolate_vocals_fail_closed_when_stem_missing(tmp_path, mocker):
    # rc 0 but no vocals.mp3 written (schema drift) -> ToolchainMissingError
    src = tmp_path / "src_1.mp4"
    src.write_bytes(b"VID")

    class R:
        returncode = 0
        stderr = ""
        stdout = ""

    mocker.patch("fanops.vocals.subprocess.run", return_value=R())
    with pytest.raises(ToolchainMissingError):
        isolate_vocals(str(src), str(tmp_path / "w"))


def test_isolate_vocals_fail_closed_logs_breadcrumb(tmp_path, mocker, caplog):
    # Every isolation-failure branch must leave a WARNING breadcrumb (house norm): a silent isolation
    # skip left the 2026-07-12 subtitle-garbage incident undiagnosable — nothing recorded WHY the raw
    # mix was transcribed. One test, all three branches; caplog cleared between phases.
    import logging

    src = tmp_path / "src_1.mp4"
    src.write_bytes(b"VID")
    with caplog.at_level(logging.WARNING, logger="fanops.vocals"):
        # (1) demucs absent -> FileNotFoundError before the process starts
        mocker.patch("fanops.vocals.subprocess.run", side_effect=FileNotFoundError(2, "No such file", "demucs"))
        with pytest.raises(ToolchainMissingError):
            isolate_vocals(str(src), str(tmp_path / "w1"))
        assert any("fail-closed" in r.message and "FileNotFoundError" in r.message for r in caplog.records)
        caplog.clear()

        # (2) nonzero rc -> the stderr tail is the diagnosis; it must survive into the log
        class R:
            returncode = 1
            stderr = "model fetch blocked"
            stdout = ""

        mocker.patch("fanops.vocals.subprocess.run", return_value=R())
        with pytest.raises(ToolchainMissingError):
            isolate_vocals(str(src), str(tmp_path / "w2"))
        assert any("rc=1" in r.message and "model fetch blocked" in r.message for r in caplog.records)
        caplog.clear()

        # (3) rc 0 but the stem never landed (schema drift)
        class R0:
            returncode = 0
            stderr = ""
            stdout = ""

        mocker.patch("fanops.vocals.subprocess.run", return_value=R0())
        with pytest.raises(ToolchainMissingError):
            isolate_vocals(str(src), str(tmp_path / "w3"))
        assert any("vocals.mp3" in r.message and "missing" in r.message for r in caplog.records)


def test_demucs_env_sets_certifi_bundle(monkeypatch):
    # the macOS SSL cert fix: demucs fetches its model over https; point SSL_CERT_FILE at certifi
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    env = vocals._demucs_env()
    import certifi

    assert env.get("SSL_CERT_FILE") == certifi.where()
    assert env.get("REQUESTS_CA_BUNDLE") == certifi.where()
