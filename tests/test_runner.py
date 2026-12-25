"""A pass is a list of steps and a loop a list of units: one that fails costs the others nothing."""

import json

import pytest

from fanops.config import Config
from fanops.errors import RunBusyError
from fanops.runner import Step, run_each, run_steps
from tests.fakes import FakeHost


def _fails(exc):
    def run(_cfg):
        raise exc

    return run


def _lines(cfg) -> list[dict]:
    return [json.loads(line) for line in cfg.log_path.read_text().splitlines()]


def test_a_unit_that_fails_is_handed_over_and_the_others_are_done():
    done, failed = [], []

    def do(n):
        done.append(10 // n)

    run_each([5, 0, 2], do, lambda n, exc: failed.append((n, type(exc))))
    assert done == [2, 5] and failed == [(0, ZeroDivisionError)]


@pytest.mark.parametrize("ends", [KeyboardInterrupt, SystemExit])
def test_what_ends_the_program_ends_the_pass(tmp_path, ends):
    later = []
    with pytest.raises(ends):
        run_steps(Config(root=tmp_path), [Step("ends", _fails(ends())), Step("later", later.append)])
    assert later == []


def test_a_step_returns_what_it_found_and_logs_how_long_it_took(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    done, undone = run_steps(cfg, [Step("slow", lambda cfg: cfg.host.sleep(2.5) or "found"), Step("quick", id)])
    assert done == {"slow": "found", "quick": id(cfg)} and undone == {}
    assert [(r["unit_id"], r["outcome"], r["level"], r["seconds"]) for r in _lines(cfg)] == [
        ("slow", "ok", "debug", "2.5"),
        ("quick", "ok", "debug", "0.0"),
    ]


def test_a_failed_step_stops_only_what_needs_it(tmp_path):
    cfg = Config(root=tmp_path)
    steps = [
        Step("reads", _fails(OSError("disk full"))),
        Step("sends", _fails(AssertionError("no turn")), needs=("reads",)),
        Step("counts", lambda _cfg: 3),
        Step("sums", _fails(AssertionError("no turn")), needs=("counts", "sends")),
    ]
    done, undone = run_steps(cfg, steps)
    assert done == {"counts": 3}
    assert undone == {"reads": "OSError: disk full", "sends": "needs reads", "sums": "needs sends"}
    failed, sends, _counts, sums = _lines(cfg)
    assert (failed["outcome"], failed["level"], failed["err"]) == ("failed", "error", "OSError: disk full")
    assert failed["at"].endswith(" run") and "runner:" in failed["at"]  # the functions it came through
    assert [(r["outcome"], r["level"], r["needs"]) for r in (sends, sums)] == [
        ("skipped", "warning", "reads"),
        ("skipped", "warning", "sends"),
    ]


def test_a_run_that_another_driver_holds_is_no_failure(tmp_path):
    cfg = Config(root=tmp_path)
    done, undone = run_steps(
        cfg, [Step("makes", _fails(RunBusyError("run busy (pid 7)"))), Step("counts", lambda _c: 1)]
    )
    assert (done, undone) == ({"counts": 1}, {"makes": "run busy (pid 7)"})
    line, _ok = _lines(cfg)
    assert (line["outcome"], line["level"], line["needs"], line["err"]) == (
        "skipped",
        "warning",
        "the run lease",
        "run busy (pid 7)",
    )
