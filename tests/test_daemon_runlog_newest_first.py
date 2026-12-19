"""The run.log readers (`_heartbeat_age_s`, `_newest_activity_ts`, `_pump_code`) read the log newest-first
and stop at their first match, so they no longer load an append-only, never-rotated log whole (229 MB,
~2 s and ~800 MiB per call on 2026-12-19). Their answers must be exactly the forward whole-file reads'
answers. Those reads are kept below verbatim as the oracle and compared for every block size: records split
across block boundaries, blank and TSV lines, CRLF, U+2028 inside a record (`str.splitlines` breaks it),
multi-byte text, a falsy `ts`, and a file with no trailing newline."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from fanops import daemon
from fanops.config import Config

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


class _FixedNow(datetime):
    @classmethod
    def now(cls, tz=None):
        return _NOW if tz is not None else _NOW.replace(tzinfo=None)


# ── the forward whole-file reads these readers replaced (the oracle) ─────────────────────────────

def _fwd_heartbeat_age_s(p):
    if not p.exists():
        return None
    try:
        last_ts = None
        for line in p.read_text().splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if rec.get("stage") == "heartbeat" and rec.get("origin") == "loop":
                    last_ts = rec.get("ts")
            except json.JSONDecodeError:
                if "\theartbeat\t" in line:
                    last_ts = line.split("\t", 1)[0]
    except OSError:
        return None
    if last_ts is None:
        return None
    try:
        ts = datetime.fromisoformat(last_ts)
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (_NOW - ts).total_seconds()


def _fwd_newest_activity_ts(p):
    if not p.exists():
        return None
    last_ts = None
    try:
        for line in p.read_text().splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("stage") == "heartbeat" and rec.get("origin") != "loop":
                continue
            ts = rec.get("ts")
            if ts:
                last_ts = ts
    except OSError:
        return None
    if last_ts is None:
        return None
    try:
        ts = datetime.fromisoformat(last_ts)
    except ValueError:
        return None
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts


def _fwd_pump_code(p, pid):
    if pid is None or not p.exists():
        return None
    try:
        code = None
        for line in p.read_text().splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("stage") == "run" and rec.get("outcome") == "tick" and rec.get("pid") == str(pid):
                code = rec.get("code")
        return code
    except OSError:
        return None


# ── fixtures: the shapes get_logger writes, plus the legacy TSV heartbeat ────────────────────────

def _rec(**kw) -> str:
    return json.dumps({"level": "info", "unit_id": "-", **kw}, separators=(",", ":"), ensure_ascii=False)


_LINES = [
    "2026-07-01T00:00:00+00:00\theartbeat\tok",                                  # legacy TSV loop heartbeat
    _rec(ts="2026-12-19T09:00:00+00:00", stage="heartbeat", outcome="ok", origin="loop", code="aaa"),
    _rec(ts="2026-12-19T09:00:01+00:00", stage="run", outcome="tick", pid="4321", code="aaa"),
    "",
    "   ",
    "x\ty\tz",
    _rec(ts="2026-12-19T09:30:00+00:00", stage="heartbeat", outcome="ok", origin="loop", code="bbb"),
    _rec(ts="2026-12-19T10:00:00+00:00", stage="heartbeat", outcome="ok", code="manual"),    # MANUAL
    _rec(ts="2026-12-19T10:09:40+00:00", stage="run", outcome="tick", pid="93104", code="322a81b4"),
    _rec(ts="2026-12-19T10:09:41+00:00", stage="run", outcome="tick", pid="4321", code="ccc"),
    _rec(ts="2026-12-19T10:10:00+00:00", stage="llm", outcome="ok", note="a b"),    # splitlines breaks it
    _rec(ts="2026-12-19T10:11:00+00:00", stage="llm", outcome="ok", note="é" * 40),
    _rec(ts="", stage="llm", outcome="ok"),                                       # falsy ts is not activity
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
def test_newest_first_readers_answer_exactly_as_the_forward_reads(tmp_path, monkeypatch, variant, block):
    cfg = Config(root=tmp_path)
    cfg.reports.mkdir(parents=True, exist_ok=True)
    cfg.log_path.write_bytes(_VARIANTS[variant].encode())
    monkeypatch.setattr(daemon, "_LOG_TAIL_BLOCK", block)
    monkeypatch.setattr(daemon, "datetime", _FixedNow)
    p = cfg.log_path

    assert daemon._heartbeat_age_s(cfg) == _fwd_heartbeat_age_s(p)
    assert daemon._newest_activity_ts(cfg) == _fwd_newest_activity_ts(p)
    for pid in (None, 4321, 93104, 5555):
        assert daemon._pump_code(cfg, pid) == _fwd_pump_code(p, pid)


def test_the_fixture_exercises_every_branch(tmp_path):
    # Guards the parity test against a fixture that silently matches nothing.
    p = tmp_path / "run.log"
    p.write_bytes(_VARIANTS["lf"].encode())
    assert _fwd_heartbeat_age_s(p) == 9000.0                       # the 09:30 loop heartbeat, not MANUAL 10:00
    assert _fwd_newest_activity_ts(p) == datetime(2026, 12, 19, 10, 11, tzinfo=timezone.utc)
    assert (_fwd_pump_code(p, 4321), _fwd_pump_code(p, 93104), _fwd_pump_code(p, 5555)) == ("ccc", "322a81b4", None)
    p.write_bytes(_VARIANTS["tsv_heartbeat_is_newest"].encode())
    assert _fwd_heartbeat_age_s(p) == (_NOW - datetime(2026, 7, 1, tzinfo=timezone.utc)).total_seconds()


def test_a_match_in_the_tail_never_reads_the_head(tmp_path, monkeypatch):
    # The head of this log is not UTF-8. The forward read decoded every byte, so one torn line anywhere
    # broke every call. The newest-first read stops at the newest match, more than a block above the head,
    # and only goes all the way back when nothing newer matches.
    cfg = Config(root=tmp_path)
    cfg.reports.mkdir(parents=True, exist_ok=True)
    head = b"\xff\xfe torn\n" + b"x" * (3 * daemon._LOG_TAIL_BLOCK) + b"\n"
    tail = "\n".join([
        _rec(ts="2026-12-19T11:00:00+00:00", stage="heartbeat", outcome="ok", origin="loop", code="c0ffee"),
        _rec(ts="2026-12-19T11:00:05+00:00", stage="run", outcome="tick", pid="4321", code="c0ffee"),
    ]).encode() + b"\n"
    cfg.log_path.write_bytes(head + tail)
    monkeypatch.setattr(daemon, "datetime", _FixedNow)

    assert daemon._pump_code(cfg, 4321) == "c0ffee"
    assert daemon._heartbeat_age_s(cfg) == 3600.0
    assert daemon._newest_activity_ts(cfg) == datetime(2026, 12, 19, 11, 0, 5, tzinfo=timezone.utc)
    with pytest.raises(UnicodeDecodeError):
        daemon._pump_code(cfg, 5555)                              # no match: it reads back to the head


def test_an_unreadable_log_still_fails_open(tmp_path):
    cfg = Config(root=tmp_path)
    cfg.log_path.mkdir(parents=True)                              # a directory where run.log should be
    assert daemon._heartbeat_age_s(cfg) is None
    assert daemon._newest_activity_ts(cfg) is None
    assert daemon._pump_code(cfg, 4321) is None
