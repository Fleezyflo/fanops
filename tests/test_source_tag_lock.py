# tests/test_source_tag_lock.py
"""lock_from_pile is a positive 7-day Reel like max, like_rank_key order, cap 12. ship_from_lock is picks ∩ lock."""

import json

from fanops.hashtags import like_rank_key, lock_from_pile, lock_from_shortlist, ship_from_lock, size_rank_key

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


def test_ship_from_lock_invented_and_off_lock_die():
    lock = ["#keep", "#also"]
    assert ship_from_lock(["#invented", "#keep", "#offlock"], lock) == ["#keep"]


def test_ship_from_lock_order_is_like_rank_not_picks():
    lock = ["#a", "#b", "#c", "#d"]
    measurements = {
        "#c": {R: 1, "like_count": 1},
        "#a": {R: 50, "like_count": 1},
        "#d": {R: 9, "like_count": 1},
    }
    assert ship_from_lock(["#c", "#a", "#d"], lock, measurements=measurements) == ["#a", "#d", "#c"]


def test_ship_from_lock_cap_four():
    lock = [f"#t{i}" for i in range(10)]
    picks = [f"#t{i}" for i in range(10)]
    measurements = {f"#t{i}": {R: i + 1} for i in range(10)}
    # Cap walks pick order (t0..t3), then like_rank_key reverses those four.
    assert ship_from_lock(picks, lock, measurements=measurements) == ["#t3", "#t2", "#t1", "#t0"]


def test_ship_from_lock_drops_artist_name_and_handle():
    from fanops.hashtags import artist_tag_norms, norm_tag

    assert norm_tag("Moh Flow") != "#mohflow"
    assert artist_tag_norms("Moh Flow") == frozenset({"#mohflow", "#mohflowmusic"})
    lock = ["#mohflow", "#mohflowmusic", "#rap", "#hiphop"]
    picks = ["#hiphop", "#mohflow", "#rap", "#mohflowmusic"]
    measurements = {
        "#mohflow": {R: 9000},
        "#mohflowmusic": {R: 8000},
        "#hiphop": {R: 40},
        "#rap": {R: 10},
    }
    assert ship_from_lock(picks, lock, artist_name="Moh Flow", measurements=measurements) == ["#hiphop", "#rap"]


def test_ship_from_lock_empty_lock_is_empty():
    assert ship_from_lock(["#keep", "#also"], []) == []
    assert ship_from_lock(["#keep"], None) == []


def test_ship_from_lock_no_arabic_floor():
    lock = ["#keep"]
    ar = ["#arabicmusic", "#arabtiktok", "#arabicmusiclovers"]
    assert ship_from_lock(["#keep", *ar], lock) == ["#keep"]
    assert "#arabicmusic" not in ship_from_lock([*ar, "#keep"], lock)


def test_caption_menu_drops_artist_norms_and_orders_by_reel_likes(tmp_path):
    """Menu and the metrics on the row are the lock record, not the global cache."""
    import json

    from fanops.agentstep import request_path
    from fanops.caption import request_captions
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Source
    from fanops.source_tags_sidecar import source_tag_locks_path

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    raw = ["#mohflow", "#low", "#mohflowmusic", "#high"]
    measurements = {
        "#mohflow": {R: 100000.0, "media_count": 10.0},
        "#mohflowmusic": {R: 90000.0},
        "#low": {"like_count": 5.0, R: 1.0},
        "#high": {"like_count": 5.0, R: 40.0},
    }
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "src_1": {
                    "pile": raw,
                    "lock": raw,
                    "researched_at": "2026-08-17T00:00:00Z",
                    "measurements": measurements,
                },
            }
        )
    )
    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.hashtags_path.write_text(
        json.dumps(
            {
                "#low": {"graph_id": "1", "measured_at": "t", "like_count": 99999.0, R: 99999.0},
                "#high": {"graph_id": "2", "measured_at": "t", "like_count": 1.0, R: 1.0},
            }
        )
    )
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            transcript_excerpt="they slept on me",
            state=MomentState.decided,
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    menu = payload["surfaces"][0]["hashtag_store"]
    assert menu == ["#high", "#low"]
    assert payload["hashtag_metrics"]["#high"]["like_count"] == 5.0
    assert payload["hashtag_metrics"]["#high"][R] == 40.0
    assert payload["hashtag_metrics"]["#low"]["like_count"] == 5.0
    assert payload["hashtag_metrics"]["#low"][R] == 1.0
    assert "#mohflow" not in payload["hashtag_metrics"]
    assert "#mohflowmusic" not in menu


def test_caption_request_hashtag_store_equals_lock(tmp_path):
    """Completed lock → every caption-request surface carries hashtag_store == sidecar lock."""
    from fanops.agentstep import request_path
    from fanops.caption import request_captions
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Source
    from fanops.source_tags_sidecar import source_tag_locks_path

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    lock = ["#alpha", "#beta", "#gamma"]
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "src_1": {"pile": lock, "lock": lock, "researched_at": "2026-08-17T00:00:00Z"},
            }
        )
    )
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            transcript_excerpt="they slept on me",
            state=MomentState.decided,
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("b", Platform.tiktok)])
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    for surf in payload["surfaces"]:
        assert surf["hashtag_store"] == lock
