# tests/test_source_tag_lock.py
"""lock_from_pile is a positive 7-day Reel like max, like_rank_key order, cap 12."""

from fanops.hashtags import like_rank_key, lock_from_pile, lock_from_shortlist, size_rank_key

R = "current_top_reel_like_max_7d"
# Same mid band (10k–2M) so size_rank_key is media_count DESC, not a band flip.
BIG_FOLDER = {"media_count": 1_500_000, "like_count": 10, R: 1, "graph_metric": 5}
HOT_REEL = {"media_count": 50_000, "like_count": 9_000, R: 100, "graph_metric": 5}


def test_high_media_low_reel_likes_loses_to_hot_reel():
    names = ["#bigfolder", "#hotreel"]
    measurements = {"#bigfolder": BIG_FOLDER, "#hotreel": HOT_REEL}
    assert lock_from_pile(names, measurements) == ["#hotreel", "#bigfolder"]


def test_unmeasured_names_excluded():
    names = ["#missing", "#noreelfield", "#zeroreel", "#kept"]
    measurements = {
        "#noreelfield": {"media_count": 1000, "graph_metric": 9},
        "#zeroreel": {R: 0, "like_count": 999, "graph_metric": 9},
        "#kept": {R: 5, "graph_metric": 2},
    }
    assert lock_from_pile(names, measurements) == ["#kept"]


def test_plays_and_like_median_without_a_recent_reel_are_excluded():
    """NEGATIVE CONTROL. The lock and the posted line agree: a name enters only with the 7-day Reel like max
    Instagram's posted line ranks by. Plays (the retired REST measure) and a like median with no recent Reel
    used to admit; neither does now."""
    names = ["#plays", "#likes", "#graphonly", "#reel"]
    measurements = {
        "#plays": {"play_count": 99_000, "current_top_reel_play_max_7d": 500, "media_count": 1_000_000},
        "#likes": {"like_count": 99_000, "graph_metric": 4},
        "#graphonly": {"graph_metric": 80},
        "#reel": {R: 1},
    }
    assert lock_from_pile(names, measurements) == ["#reel"]
    assert lock_from_shortlist(names, measurements) == ["#reel"]


def test_equal_reel_likes_higher_like_median_wins():
    names = ["#a", "#b"]
    measurements = {
        "#a": {R: 100, "like_count": 10, "graph_metric": 1},
        "#b": {R: 100, "like_count": 50, "graph_metric": 1},
    }
    assert lock_from_pile(names, measurements) == ["#b", "#a"]


def test_reel_likes_outrank_plays():
    """NEGATIVE CONTROL. The rank is the Reel like max, never plays: #plays would lead on play_count."""
    names = ["#plays", "#likes"]
    measurements = {
        "#plays": {R: 2, "play_count": 1_000_000, "current_top_reel_play_max_7d": 1_000_000},
        "#likes": {R: 300, "play_count": 1},
    }
    assert lock_from_pile(names, measurements) == ["#likes", "#plays"]
    assert like_rank_key("#likes", measurements["#likes"]) < like_rank_key("#plays", measurements["#plays"])


def test_cap_twelve_highest_reel_likes_first():
    names = [f"#t{i}" for i in range(13)]
    measurements = {f"#t{i}": {R: i + 1, "graph_metric": 1} for i in range(13)}
    lock = lock_from_pile(names, measurements)
    assert len(lock) == 12
    assert lock[0] == "#t12"
    assert "#t0" not in lock


def test_lock_from_shortlist_keeps_input_order_not_like_rank():
    names = ["#low", "#high"]
    measurements = {
        "#low": {R: 1},
        "#high": {R: 9000},
    }
    assert lock_from_shortlist(names, measurements) == ["#low", "#high"]


def test_lock_from_shortlist_drops_unmeasured_and_caps():
    names = [f"#t{i}" for i in range(13)] + ["#zero", "#gone"]
    measurements = {f"#t{i}": {R: 1} for i in range(13)}
    measurements["#zero"] = {R: 0}
    assert lock_from_shortlist(names, measurements, n=12) == [f"#t{i}" for i in range(12)]


def test_incomplete_and_nondict_recs_do_not_raise():
    names = ["#ok", "#none", "#str", "#list", "#partial"]
    measurements = {
        "#ok": {R: 8, "graph_metric": 1},
        "#none": None,
        "#str": "garbage",
        "#list": [1, 2],
        "#partial": {"media_count": 10},
    }
    assert lock_from_pile(names, measurements) == ["#ok"]
    assert lock_from_pile([], None) == []
    assert lock_from_pile(None, "garbage") == []
    assert like_rank_key("#x", None) == (0.0, 0.0, "#x")
    assert like_rank_key("#x", "nope") == (0.0, 0.0, "#x")
    assert like_rank_key("#x", []) == (0.0, 0.0, "#x")


def test_size_rank_key_still_orders_by_media_count():
    # loser-on-reel-likes still wins on size — the two keys disagree and size is unchanged.
    assert size_rank_key("#bigfolder", BIG_FOLDER) < size_rank_key("#hotreel", HOT_REEL)
    assert like_rank_key("#hotreel", HOT_REEL) < like_rank_key("#bigfolder", BIG_FOLDER)
