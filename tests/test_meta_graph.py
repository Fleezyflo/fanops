"""Meta's Hashtag Search, as the real client reads it: which hashtags count now, a hashtag's id, and Meta's refusals, each
of its own kind. The top Reel's likes are `test_tag_measure`'s."""

import pytest
import requests
from instagram_fakes import GRAPH, TOKEN, USER_ID, Meta

from fanops import meta_graph
from fanops.config import Config
from tests.fakes import FakeHost

ENV = Meta.env
QUOTA = {"code": 18, "error_subcode": 2207034, "type": "OAuthException", "message": "resource limits"}


def _cfg(root, path, *answers):
    host = FakeHost(http={("GET", f"{GRAPH}/{path}"): list(answers)})
    return Config(root, env=ENV, host=host)


def test_the_hashtags_that_count_now_come_with_their_ids(tmp_path):
    rows = [{"id": "17", "name": "Arabrap"}, {"id": "18", "name": "damascus"}, {"id": "19"}]
    cfg = _cfg(tmp_path, f"{USER_ID}/recently_searched_hashtags", (200, {"data": rows, "paging": {}}))
    assert meta_graph.recently_searched(cfg) == {"#arabrap": "17", "#damascus": "18"}
    assert "limit=30" in cfg.host.http.sent[0].url


def test_resolve_hashtag_parses_first_data_id(tmp_path):
    cfg = _cfg(tmp_path, "ig_hashtag_search", (200, {"data": [{"id": "177"}]}))
    assert meta_graph.resolve_hashtag(cfg, "#hiphop") == "177"
    assert "q=hiphop&" in cfg.host.http.sent[0].url  # `q` carries no leading '#'


def test_resolve_hashtag_none_means_no_such_hashtag(tmp_path):
    """None is reserved for Meta's empty match (HTTP 200, empty data). Nothing else may collapse into it."""
    assert meta_graph.resolve_hashtag(_cfg(tmp_path, "ig_hashtag_search", (200, {"data": []})), "#x") is None


def test_a_spent_week_is_no_throttle_and_is_not_tried_again(tmp_path):
    cfg = _cfg(tmp_path, "ig_hashtag_search", (400, {"error": QUOTA}))  # a second request would end the test
    with pytest.raises(meta_graph.GraphQuotaExhausted, match="resource limits") as said:
        meta_graph.resolve_hashtag(cfg, "#a")
    assert (said.value.code, said.value.subcode, said.value.type) == (18, 2207034, "OAuthException")
    assert cfg.host.slept == []


def test_a_throttle_is_tried_again_later_and_then_given_up(tmp_path):
    busy = (400, {"error": {"code": 4, "message": "rate limit"}})
    cfg = _cfg(tmp_path, "ig_hashtag_search", busy, (200, {"data": [{"id": "1"}]}))
    assert meta_graph.resolve_hashtag(cfg, "#a") == "1" and len(cfg.host.slept) == 1
    cfg = _cfg(tmp_path, "ig_hashtag_search", *[busy] * (meta_graph._MAX_RL_RETRIES + 1))
    with pytest.raises(meta_graph.GraphThrottled):
        meta_graph.resolve_hashtag(cfg, "#a")
    assert cfg.host.slept == sorted(cfg.host.slept) and len(cfg.host.slept) == meta_graph._MAX_RL_RETRIES


@pytest.mark.parametrize("answer", [(200, "<html>"), (200, ["no object"]), requests.exceptions.ConnectionError("down")])
def test_no_answer_from_meta_is_not_an_empty_one(tmp_path, answer):
    with pytest.raises(meta_graph.GraphUnreachable):
        meta_graph.resolve_hashtag(_cfg(tmp_path, "ig_hashtag_search", answer), "#x")


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(requests.exceptions.ConnectionError(f"url: /v21.0/x?access_token={TOKEN}"), id="no_connection"),
        pytest.param((404, None), id="no_error_object"),
        pytest.param((400, {"error": {"code": 100, "message": "unsupported get request"}}), id="refused"),
    ],
)
def test_the_token_is_in_no_error_text(tmp_path, answer):
    """requests puts the whole address, the token included, into the text of a failed connection."""
    with pytest.raises((meta_graph.GraphRefused, meta_graph.GraphUnreachable)) as said:
        meta_graph.top_reel_likes(_cfg(tmp_path, "1/top_media", answer), "1", now=FakeHost().now())
    assert TOKEN not in str(said.value) and said.value.__cause__ is None
