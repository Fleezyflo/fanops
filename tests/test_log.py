import json
import logging
import os
import re

import pytest

from fanops.config import Config
from fanops.log import configure, get_logger, state
from tests.conftest import unhook_run_log
from tests.fakes import FakeHost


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
    """Compact JSON, `ts` first, then level/stage/unit_id/outcome, then the fields in call order, then who wrote it, every
    value a string. The daemon, the doctor and the census scripts read this file."""
    cfg = Config(root=tmp_path)
    get_logger(cfg)("publish", None, "ok", level="warning", n=3, gone=None, paused=False, text='é "q" \\ 🎵\nb')
    line = cfg.log_path.read_text()
    ts = re.match(r'\{"ts":"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{6})?\+00:00)",', line)
    assert ts, line
    assert line == (
        f'{{"ts":"{ts[1]}","level":"warning","stage":"publish","unit_id":"None","outcome":"ok","n":"3","gone":"None",'
        f'"paused":"False","text":"é \\"q\\" \\\\ 🎵 b","pid":"{os.getpid()}"}}\n'
    )
    assert capsys.readouterr().err == line


def test_a_state_is_logged_when_it_changes(tmp_path):
    """Every pass finds the same again. A line says so when a word of it changes and once a day; a new number is no news."""
    cfg = Config(tmp_path, host=FakeHost())

    def passes(times: int, *words: str) -> list[tuple[str, ...]]:
        before = len(_lines(cfg)) if cfg.log_path.exists() else 0
        for n in range(times):
            state(cfg, "learn", "ig", *words, posts=n)
            state(cfg, "learn", "tt", "held")
            cfg.host.sleep(600)
        return [(r["unit_id"], r["outcome"], r["level"]) for r in _lines(cfg)[before:]]

    assert passes(50, "held") == [("ig", "held", "info"), ("tt", "held", "info")]
    assert passes(50, "held", "warning") == [("ig", "held", "warning")]
    assert passes(50, "held", "warning") == [("tt", "held", "info")]  # it began a day ago
    assert passes(50, "free") == [("ig", "free", "info")]


def test_stdlib_warnings_land_in_run_log_in_the_same_shape(tmp_path):
    cfg = Config(root=tmp_path)
    configure(cfg)
    configure(cfg)  # once per process: a second call adds no second line
    logging.getLogger("lib.pool").info("quiet")
    logging.getLogger("lib.pool").warning("retry %s\nof %s", 1, 3)
    (rec,) = _lines(cfg)
    assert list(rec) == ["ts", "level", "stage", "unit_id", "outcome", "msg", "pid"]
    assert list(rec.values())[1:] == ["warning", "lib.pool", "-", "log", "retry 1 of 3", str(os.getpid())]
    assert oct(cfg.log_path.stat().st_mode & 0o777) == "0o600"


def test_a_logged_error_carries_its_traceback_on_one_line_without_secrets(tmp_path):
    keys = {
        "ZERNIO_API_KEY": "zk-secret",
        "META_GRAPH_TOKEN": "graph-secret",
        "CLAUDE_CODE_OAUTH_TOKEN": "claude-secret",
    }
    cfg = Config(tmp_path, env=keys)
    configure(cfg)
    url = "https://b.s3.amazonaws.com/v.mp4?X-Amz-Signature=signed-secret&x=1"
    try:
        raise OSError(f"zk-secret graph-secret claude-secret {url}")
    except OSError as exc:
        logging.getLogger("lib.probe").warning("probe failed: %s", exc, exc_info=True)
    (rec,) = _lines(cfg)
    assert list(rec) == ["ts", "level", "stage", "unit_id", "outcome", "msg", "exc", "pid"]
    assert (rec["stage"], rec["outcome"]) == ("lib.probe", "log") and rec["msg"].startswith("probe failed: *** ***")
    assert rec["exc"].startswith("Traceback (most recent call last):") and "OSError: *** *** ***" in rec["exc"]
    assert "-secret" not in cfg.log_path.read_text()


def test_the_cli_and_the_studio_configure_logging(tmp_path):
    """`cli.main` is every process's entry: the launchd pump is `fanops run --loop`."""
    pytest.importorskip("flask")
    from fanops.cli import main
    from fanops.studio.app import create_app

    for name, start in (("cli", lambda cfg: main(["status"], {"FANOPS_ROOT": str(cfg.root)})), ("studio", create_app)):
        cfg = Config(root=tmp_path / name)
        cfg.root.mkdir()
        start(cfg)
        logging.getLogger("lib").warning("from %s", name)
        assert _lines(cfg)[-1]["msg"] == f"from {name}"
        unhook_run_log()
