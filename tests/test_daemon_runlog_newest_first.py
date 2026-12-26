"""run.log is long, so its readers begin at its end (`daemon._log_lines_newest_first`) and stop at the line they look
for. The lines must be exactly those of a read from the start, for every block size: records split across blocks, blank and
TSV lines, CRLF, U+2028 inside a record (`str.splitlines` breaks it), multi-byte text, and a file without a last newline."""

from __future__ import annotations

import json

import pytest

from fanops import daemon, launchd
from fanops.config import Config
from fanops.log import get_logger
from tests.fakes import FakeMac


def _rec(**kw) -> str:
    return json.dumps({"level": "info", "unit_id": "-", **kw}, separators=(",", ":"), ensure_ascii=False)


_LINES = [
    "2026-07-01T00:00:00+00:00\theartbeat\tok",  # legacy TSV loop heartbeat
    _rec(ts="2026-12-19T09:00:00+00:00", stage="heartbeat", outcome="ok", origin="loop", code="aaa"),
    _rec(ts="2026-12-19T09:00:01+00:00", stage="run", outcome="tick", pid="4321", code="aaa"),
    "",
    "   ",
    "x\ty\tz",
    _rec(ts="2026-12-19T09:30:00+00:00", stage="heartbeat", outcome="ok", origin="loop", code="bbb"),
    _rec(ts="2026-12-19T10:00:00+00:00", stage="heartbeat", outcome="ok", code="manual"),  # MANUAL
    _rec(ts="2026-12-19T10:09:40+00:00", stage="run", outcome="tick", pid="93104", code="322a81b4"),
    _rec(ts="2026-12-19T10:09:41+00:00", stage="run", outcome="tick", pid="4321", code="ccc"),
    _rec(ts="2026-12-19T10:10:00+00:00", stage="llm", outcome="ok", note="a b"),  # splitlines breaks it
    _rec(ts="2026-12-19T10:11:00+00:00", stage="llm", outcome="ok", note="é" * 40),
    _rec(ts="", stage="llm", outcome="ok"),  # falsy ts is not activity
]
_NO_MATCH = ["", "x\ty\tz", _rec(ts="2026-12-19T10:00:00+00:00", stage="heartbeat", outcome="ok")]
_VARIANTS = {
    "lf": "\n".join(_LINES) + "\n",
    "no_trailing_newline": "\n".join(_LINES),
    "crlf": "\r\n".join(_LINES) + "\r\n",
    "tsv_heartbeat_is_newest": "\n".join(_LINES[1:] + _LINES[:1]) + "\n",
    "no_match": "\n".join(_NO_MATCH) + "\n",
    "empty": "",
}


@pytest.mark.parametrize("variant", sorted(_VARIANTS))
@pytest.mark.parametrize("block", [1, 2, 3, 7, 16, 64, 1 << 16])
def test_the_lines_come_newest_first_whatever_the_block(tmp_path, variant, block):
    p = tmp_path / "run.log"
    p.write_bytes(_VARIANTS[variant].encode())
    forward = [line for line in p.read_text().splitlines() if line]
    assert [line for line in daemon._log_lines_newest_first(p, block) if line] == forward[::-1]


def test_what_the_pump_wrote_is_found_without_reading_the_head(tmp_path):
    """The head of this log is not UTF-8: whoever reads it, fails."""
    mac = FakeMac(Config(tmp_path, env={"HOME": str(tmp_path)}))
    mac.mute = True
    daemon.install(mac.cfg, interval=600)
    mac.cfg.log_path.write_bytes(b"\xff\xfe torn\n" + b"x" * (3 * daemon._LOG_TAIL_BLOCK) + b"\n")
    pump = mac.jobs[launchd.PUMP_LABEL]
    get_logger(mac.cfg)("run", "-", "tick", pid=pump, code="c0ffee")
    get_logger(mac.cfg)("clip", "-", "rendered", pid=pump)
    lines = daemon.pump_lines(mac.cfg, daemon.pump_job(mac.cfg))
    assert (lines.code, lines.in_turn) == ("c0ffee", True)
    with pytest.raises(UnicodeDecodeError):
        list(daemon.log_records(mac.cfg))
