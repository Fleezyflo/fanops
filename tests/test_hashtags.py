"""The reader of what Instagram said about each name."""

import json

import pytest

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.hashtags import LIKES, LIKES_AT, load_measurements, ranked_tags

AT = "2026-07-20T00:00:00+00:00"


def _stored(root, table):
    cfg = Config(root)
    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.hashtags_path.write_text(table if isinstance(table, str) else json.dumps(table))
    return cfg


def test_load_measurements_absent_corrupt_and_mis_shaped(tmp_path):
    assert load_measurements(Config(tmp_path)) == {}  # absent -> {} (no cache yet)
    for torn in ("{ corrupt", json.dumps(["#a", "#b"])):
        with pytest.raises(ControlFileError):
            load_measurements(_stored(tmp_path, torn))


def test_load_measurements_keeps_what_was_answered_and_nothing_else(tmp_path):
    """A name without a recent Reel has its answer too, so it is not asked again at once. The numbers of older versions
    decide nothing and are not read."""
    failed = {"reason": "NoAnswer", "at": AT}
    cfg = _stored(
        tmp_path,
        {
            "#Good": {"measured_at": AT, LIKES: 900, LIKES_AT: AT, "graph_id": "1", "play_count": 5.0, "from": {}},
            "#quiet": {"measured_at": AT},
            "#failed": {"failed": failed},
            "#negative": {"measured_at": AT, LIKES: -1.0},
            "#nostamp": {LIKES: 5.0},
            "last_complete_pass": AT,
        },
    )
    assert load_measurements(cfg) == {
        "#good": {"measured_at": AT, LIKES: 900.0, LIKES_AT: AT},
        "#quiet": {"measured_at": AT},
        "#failed": {"failed": failed},
        "#negative": {"measured_at": AT},
    }


def test_ranked_tags_puts_the_most_liked_first_and_a_name_without_a_number_last():
    known = {"#none": {"measured_at": AT}, "#b": {LIKES: 5.0}, "#a": {LIKES: 5.0}, "#top": {LIKES: 9.0}}
    assert ranked_tags(known) == ["#top", "#a", "#b", "#none"]
