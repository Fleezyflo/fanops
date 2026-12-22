import json
import logging
import re

import pytest

from fanops.config import Config
from fanops.errors import fail_open
from fanops.log import configure, get_logger
from tests.conftest import unhook_run_log


def test_logger_writes_line(tmp_path):
    cfg = Config(root=tmp_path)
    log = get_logger(cfg)
    log("transcribe", "src_1", "ok", extra="turbo")
    rec = json.loads(cfg.log_path.read_text().splitlines()[0])
    assert "T" in rec["ts"]
    assert rec["stage"] == "transcribe" and rec["unit_id"] == "src_1" and rec["outcome"] == "ok"
    assert rec["level"] == "info" and rec["extra"] == "turbo"


def test_logger_sanitizes_newlines_and_tabs(tmp_path):
    cfg = Config(root=tmp_path)
    get_logger(cfg)("reconcile", "p_1", "poll-error", err="line1\nFORGED\tcol\rsplit")
    lines = cfg.log_path.read_text().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["stage"] == "reconcile" and rec["unit_id"] == "p_1" and rec["outcome"] == "poll-error"
    assert "FORGED" in rec["err"] and "\n" not in lines[0] and "\r" not in lines[0]


def _lines(cfg) -> list[dict]:
    return [json.loads(line) for line in cfg.log_path.read_text().splitlines()]


def test_a_line_is_byte_for_byte_the_shape_the_readers_parse(tmp_path, capsys):
    """Compact JSON, `ts` first, then level/stage/unit_id/outcome, then the fields in call order, every value a string.
    The daemon, the doctor and the census scripts read this file."""
    cfg = Config(root=tmp_path)
    get_logger(cfg)("publish", None, "ok", level="warning", n=3, gone=None, paused=False, text='é "q" \\ 🎵\nb')
    line = cfg.log_path.read_text()
    ts = re.match(r'\{"ts":"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{6})?\+00:00)",', line)
    assert ts, line
    assert line == (
        f'{{"ts":"{ts[1]}","level":"warning","stage":"publish","unit_id":"None","outcome":"ok","n":"3","gone":"None",'
        '"paused":"False","text":"é \\"q\\" \\\\ 🎵 b"}\n'
    )
    assert capsys.readouterr().err == line


def test_stdlib_warnings_land_in_run_log_in_the_same_shape(tmp_path):
    cfg = Config(root=tmp_path)
    configure(cfg)
    configure(cfg)  # once per process: a second call adds no second line
    logging.getLogger("lib.pool").info("quiet")
    logging.getLogger("lib.pool").warning("retry %s\nof %s", 1, 3)
    (rec,) = _lines(cfg)
    assert list(rec) == ["ts", "level", "stage", "unit_id", "outcome", "msg"]
    assert list(rec.values())[1:] == ["warning", "lib.pool", "-", "log", "retry 1 of 3"]
    assert oct(cfg.log_path.stat().st_mode & 0o777) == "0o600"


def test_a_fail_open_breadcrumb_carries_its_traceback_on_one_line_without_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("ZERNIO_API_KEY", "zk-secret")
    monkeypatch.setenv("META_GRAPH_TOKEN", "graph-secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "claude-secret")
    cfg = Config(root=tmp_path)
    configure(cfg)
    url = "https://b.s3.amazonaws.com/v.mp4?X-Amz-Signature=signed-secret&x=1"
    with pytest.raises(OSError, match="zk-secret"), fail_open("tick.probe"):
        raise OSError(f"zk-secret graph-secret claude-secret {url}")
    (rec,) = _lines(cfg)
    assert list(rec) == ["ts", "level", "stage", "unit_id", "outcome", "msg", "exc"]
    assert (rec["stage"], rec["outcome"]) == ("fanops.errors", "log") and rec["msg"].startswith("tick.probe fail-open")
    assert rec["exc"].startswith("Traceback (most recent call last):") and "OSError: *** *** ***" in rec["exc"]
    assert "-secret" not in cfg.log_path.read_text()


def test_a_command_on_a_diverged_root_starts_no_log_there(tmp_path, monkeypatch):
    """`daemon status` runs even when the installed daemon is pinned to another root."""
    from fanops import cli

    monkeypatch.setenv("FANOPS_ROOT", str(tmp_path))
    monkeypatch.setattr("fanops.daemon.root_divergence", lambda _cfg: tmp_path / "live")
    monkeypatch.setattr("fanops.cli_dispatch.dispatch", lambda _args, _cfg: 0)
    assert cli.main(["daemon", "status"]) == 0
    logging.getLogger("lib").warning("x")
    assert not Config(root=tmp_path).log_path.exists()


def test_the_cli_and_the_studio_configure_logging(tmp_path, monkeypatch):
    """`cli.main` is every process's entry: the launchd pump is `fanops run --loop`."""
    pytest.importorskip("flask")
    from fanops import cli
    from fanops.studio.app import create_app

    for name, start in (("cli", lambda cfg: cli.main(["status"])), ("studio", create_app)):
        cfg = Config(root=tmp_path / name)
        cfg.root.mkdir()
        monkeypatch.setenv("FANOPS_ROOT", str(cfg.root))
        start(cfg)
        logging.getLogger("lib").warning("from %s", name)
        assert _lines(cfg)[-1]["msg"] == f"from {name}"
        unhook_run_log()
