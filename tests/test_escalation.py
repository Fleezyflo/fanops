"""How often a question is tried: a count for each, and one limit for all of them (`agentstep`)."""

import json

import pytest

from fanops.agentstep import ATTEMPT_CEILING, _attempts_path, attempts, bump_attempts, clear_attempts
from fanops.config import Config


def test_attempt_ceiling_is_three_sole_home():
    assert ATTEMPT_CEILING == 3


def test_tries_are_counted_until_they_are_cleared(tmp_path):
    cfg = Config(root=tmp_path)
    assert attempts(cfg, "moments", "src_1") == 0
    assert [bump_attempts(cfg, "moments", "src_1") for _ in range(2)] == [1, 2]
    assert attempts(cfg, "moments", "src_1") == 2 and attempts(cfg, "moments", "src_2") == 0
    clear_attempts(cfg, "moments", "src_1")
    assert not _attempts_path(cfg, "moments", "src_1").exists()


@pytest.mark.parametrize("torn", ["", "{", "[]", "{}", '{"n": null}'])
def test_a_count_that_cannot_be_read_is_used_up(tmp_path, torn):
    cfg = Config(root=tmp_path)
    bump_attempts(cfg, "moments", "src_1")
    _attempts_path(cfg, "moments", "src_1").write_text(torn)
    assert attempts(cfg, "moments", "src_1") == ATTEMPT_CEILING
    (line,) = map(json.loads, cfg.log_path.read_text().splitlines())
    assert (line["unit_id"], line["outcome"], line["level"]) == ("moments:src_1", "attempts_unreadable", "warning")
    assert bump_attempts(cfg, "moments", "src_1") > ATTEMPT_CEILING
