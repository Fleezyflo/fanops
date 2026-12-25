# tests/test_hashtag_attribution_severance.py
"""INVARIANT (operator 2026-06-27): a hashtag is NEVER an attributed or learned dimension. A post's success
or failure attributes to the HOOK, the CLIP, and the ACCOUNT developed in the stitch — never to its hashtags.
Hashtags are judged ONLY by the platforms' own numbers (hashtag_refresh, tag_activity), a path that reads no ledger
and no post. These tests RED-fail if anyone gives a hashtag a weight in how a post stands, or wires a learning module to
read a post's hashtags to score/rank/weight it."""

import re
from pathlib import Path

from fanops.track import _WEIGHTS

# The learning/scoring surface that must stay blind to hashtags.
_LEARNING_MODULES = ["track.py", "adjust.py"]
_TAG_KEY = re.compile(r"hashtag|(^|_)tags?($|_)", re.IGNORECASE)


def test_no_hashtag_has_a_weight():
    assert not any(_TAG_KEY.search(k) for k in _WEIGHTS), f"a hashtag/tag dimension leaked into _WEIGHTS: {_WEIGHTS}"
    assert {"saves", "shares", "likes", "views"} == set(_WEIGHTS)


def test_no_learning_module_attributes_a_post_outcome_to_hashtags():
    # SOURCE GUARD: the deleted own-reach attribution must never return, and no learning/scoring module may
    # read a post's `.hashtags` to score/rank/weight it. (What a tag is worth is measured in hashtag_refresh and
    # tag_activity, which read no post.)
    src = Path(__file__).resolve().parents[1] / "src" / "fanops"
    for name in _LEARNING_MODULES:
        text = (src / name).read_text()
        assert "tag_reach_means" not in text, f"{name} references the deleted own-reach attribution"
        assert "rank_tags_by_reach" not in text, f"{name} references the deleted own-reach attribution"
        assert ".hashtags" not in text, f"{name} reads a post's hashtags — attribution leak"
