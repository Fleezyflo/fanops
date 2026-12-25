"""What Meta's Graph API really answers: recorded once (`tests/cassettes/`, without the token and the login), replayed offline.
When Meta changes the shape, record it again and this file says what broke."""

import pytest

from fanops import meta_graph
from fanops.config import Config


@pytest.mark.vcr
def test_a_tag_search_answers_as_recorded(tmp_path):
    cfg = Config(tmp_path, env={"META_GRAPH_TOKEN": "t", "META_IG_USER_ID": "1"})
    assert meta_graph.resolve_hashtag(cfg, "#hiphop") == "17841563854111824"
