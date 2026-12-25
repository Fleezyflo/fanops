"""How a post stands among the others of its account: by its numbers at 72 hours, whatever they are today."""

import json

import pytest

from fanops.cli_run import learn_pass
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Platform, Post, PostState
from fanops.track import score_at, standings


def _post(led, pid, at_72h, *, account="a", platform="instagram", now=None):
    """A post with these numbers when it was 72 hours old, and `now` today."""
    series = [{**at_72h, "offset": "72h", "captured_at": "2026-01-04T00:00:00Z"}] if at_72h is not None else []
    led.add_post(
        Post(
            id=pid,
            parent_id=f"c_{pid}",
            account=account,
            account_id="1",
            platform=Platform(platform),
            caption="x",
            state=PostState.analyzed,
            public_url=f"https://www.instagram.com/p/{pid}/",
            metrics=now or at_72h or {},
            metrics_series=series,
        )
    )


def test_an_old_post_does_not_win_by_age(tmp_path):
    led = Ledger.load(Config(tmp_path))
    _post(led, "old", {"views": 100}, now={"views": 9000, "likes": 40})
    _post(led, "new", {"views": 100})
    _post(led, "weak", {"views": 10})
    assert standings(led) == {"old": 50, "new": 50, "weak": 0}


def test_a_small_account_has_its_own_best(tmp_path):
    led = Ledger.load(Config(tmp_path))
    for n in range(5):
        _post(led, f"big{n}", {"views": 1000 + n}, account="big")
    _post(led, "small", {"views": 9}, account="small")
    _post(led, "smaller", {"views": 3}, account="small")
    _post(led, "elsewhere", {"views": 2}, account="big", platform="tiktok")
    _post(led, "elsewhere2", {"views": 1}, account="big", platform="tiktok")
    standing = standings(led)
    assert {pid for pid, percent in standing.items() if percent == 100} == {"big4", "small", "elsewhere"}
    assert standing["big1"] == 25


def test_a_post_without_the_row_is_not_ranked(tmp_path):
    led = Ledger.load(Config(tmp_path))
    _post(led, "p1", {"views": 5})
    _post(led, "p2", {"views": 4})
    _post(led, "young", None, now={"views": 900})
    _post(led, "alone", {"views": 7}, account="b")  # nothing to compare it with
    assert standings(led) == {"p1": 100, "p2": 0}


@pytest.mark.parametrize(
    ("counts", "score"),
    [
        ({"saves": 1}, 4.0),
        ({"shares": 1}, 4.0),
        ({"likes": 100}, 5.0),
        ({"views": 1000}, 1.0),
        ({"saves": 10, "shares": 5, "likes": 20, "views": 1000}, 62.0),
        ({"views": None, "reach": 9000, "comments": 3}, 0.0),
    ],
)
def test_what_each_count_is_worth(tmp_path, counts, score):
    led = Ledger.load(Config(tmp_path))
    _post(led, "p1", counts)
    assert score_at(led.posts["p1"]) == pytest.approx(score)


def test_a_pass_says_how_many_posts_can_be_compared(tmp_path):
    cfg = Config(tmp_path)
    with Ledger.transaction(cfg) as led:
        _post(led, "p1", {"views": 5})
        _post(led, "p2", {"views": 4})
        _post(led, "young", None, now={"views": 900})
    learn_pass(cfg)
    (said,) = [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["stage"] == "metrics"]
    assert (said["outcome"], said["posts"], said["compared"]) == ("scored", "3", "2")
