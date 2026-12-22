# Unit: ig_hashtag_scrape resolve / measure / harvest / Safari seat (no network).
from datetime import UTC
from pathlib import Path

import pytest
from hashtag_scrape_fakes import _FakeClient, _Media

from fanops.config import Config
from fanops.ig_hashtag_scrape import measure_and_harvest_scrape, resolve_hashtag_scrape, search_hashtags_scrape


def test_resolve_hashtag_scrape_returns_id(tmp_path):
    c = _FakeClient({"#hiphop": 1})
    assert resolve_hashtag_scrape(c, "#HipHop") == ("id-hiphop", None)
    assert "hiphop" in c.info_calls


def test_search_hashtags_feedback_required_does_not_fail_open():
    """FeedbackRequired was named in docs/cooldown copy but not _SESSION_DEAD_NAMES — search
    swallowed it to [] and the pass kept walking."""
    from fanops.ig_hashtag_scrape import scrape_session_dead

    class FeedbackRequired(Exception):
        pass

    class _C:
        def search_hashtags(self, query):
            raise FeedbackRequired("feedback_required")

    assert scrape_session_dead(FeedbackRequired("x")) is True
    try:
        search_hashtags_scrape(_C(), "#x")
        raise AssertionError("must not fail-open to []")
    except FeedbackRequired:
        pass


def test_search_hashtags_rate_limit_does_not_fail_open():
    from fanops.ig_hashtag_scrape import scrape_session_dead

    class RateLimitError(Exception):
        pass

    class _C:
        def search_hashtags(self, query):
            raise RateLimitError("rate_limit_error")

    assert scrape_session_dead(RateLimitError("x")) is True
    try:
        search_hashtags_scrape(_C(), "#x")
        raise AssertionError("must not fail-open to []")
    except RateLimitError:
        pass


def test_search_hashtags_scrape_unavailable_does_not_fail_open():
    from fanops.ig_hashtag_scrape import ScrapeUnavailable

    class _C:
        def search_hashtags(self, query):
            raise ScrapeUnavailable("safari scrape not ready")

    try:
        search_hashtags_scrape(_C(), "#x")
        raise AssertionError("must not fail-open to []")
    except ScrapeUnavailable:
        pass


def test_resolve_passes_platform_throttle_through(tmp_path):
    """Bare hashtag_info — platform exception is the caller exception (identity)."""

    class PleaseWaitFewMinutes(Exception):
        pass

    c = _FakeClient({})

    def boom(name):
        raise PleaseWaitFewMinutes("please_wait")

    c.hashtag_info = boom
    with pytest.raises(PleaseWaitFewMinutes, match="please_wait"):
        resolve_hashtag_scrape(c, "#a")


def test_resolve_passes_platform_refuse_through(tmp_path):
    """Bare hashtag_info — non-throttle platform error is not retyped."""

    class ClientNotFoundError(Exception):
        pass

    c = _FakeClient({})

    def boom(name):
        raise ClientNotFoundError("not found")

    c.hashtag_info = boom
    with pytest.raises(ClientNotFoundError, match="not found"):
        resolve_hashtag_scrape(c, "#a")


def test_measure_median_like_and_harvest(tmp_path):
    c = _FakeClient(media_by_tag={"#hiphop": [_Media(None, "#alpha"), _Media(777, "#alpha #beta"), _Media(1, "")]})
    metric, cotags = measure_and_harvest_scrape(c, "#hiphop")
    assert metric == {"like_count": 389.0}  # median of [777, 1]
    assert cotags["#alpha"] == 2 and cotags["#beta"] == 1


def test_measure_play_count_median_preferred(tmp_path):
    c = _FakeClient(
        media_by_tag={
            "#hiphop": [
                _Media(10, "", play_count=1000),
                _Media(90, "", play_count=2000),
                _Media(50, "", play_count=3000),
            ]
        }
    )
    metric, _ = measure_and_harvest_scrape(c, "#hiphop")
    assert metric["play_count"] == 2000.0
    assert metric["like_count"] == 50.0


def test_measure_asks_for_the_full_top_sample(tmp_path):
    from fanops.hashtags import TOP_SAMPLE_N

    c = _FakeClient(media_by_tag={"#hiphop": [_Media(10, "")]})
    measure_and_harvest_scrape(c, "#hiphop")
    assert c.amounts == [TOP_SAMPLE_N] and TOP_SAMPLE_N == 27


def test_recent_reel_max_ignores_feed_rows_and_old_reels(tmp_path):
    from datetime import datetime, timedelta

    now = datetime(2026, 7, 29, tzinfo=UTC)
    c = _FakeClient(
        media_by_tag={
            "#hiphop": [
                _Media(1, "", play_count=300, product_type="clips", taken_at=now - timedelta(days=2)),
                _Media(1, "", play_count=900, product_type="clips", taken_at=now - timedelta(hours=1)),
                _Media(1, "", play_count=10**9, product_type="clips", taken_at=now - timedelta(days=99)),
                _Media(1, "", play_count=10**8, product_type="feed", taken_at=now),
            ]
        }
    )
    metric, _ = measure_and_harvest_scrape(c, "#hiphop", now=now)
    assert metric["current_top_reel_play_max_7d"] == 900.0
    assert metric["top_reel_sample_n"] == 2.0


def test_no_recent_reel_means_no_trend_fields_not_a_zero(tmp_path):
    c = _FakeClient(media_by_tag={"#hiphop": [_Media(10, "", play_count=5)]})
    metric, _ = measure_and_harvest_scrape(c, "#hiphop")
    assert "current_top_reel_play_max_7d" not in metric and "top_reel_sample_n" not in metric


def test_resolve_returns_media_count(tmp_path):
    c = _FakeClient({"#hiphop": 1}, media_count_by_tag={"#hiphop": 12345})
    assert resolve_hashtag_scrape(c, "#hiphop") == ("id-hiphop", 12345.0)


def test_measure_unmeasured_on_empty(tmp_path):
    c = _FakeClient({})
    assert measure_and_harvest_scrape(c, "#x") == (None, {})


def test_search_hashtags_scrape_maps_incomplete_hits():
    class _Hit:
        def __init__(self, name, id=None, media_count=None):
            self.name = name
            self.id = id
            self.media_count = media_count

    class _C:
        def search_hashtags(self, query):
            assert query == "music"
            return [_Hit("alpha"), _Hit("beta", id="1"), _Hit(None), _Hit("gamma", id="2", media_count=9)]

    rows = search_hashtags_scrape(_C(), "#Music")
    assert {r["name"] for r in rows} == {"alpha", "beta", "gamma"}
    alpha = next(r for r in rows if r["name"] == "alpha")
    assert "id" not in alpha and "media_count" not in alpha
    assert all("play_count" not in r for r in rows)


def test_search_hashtags_scrape_client_error_raises():
    """RuntimeError from search_hashtags propagates.
    Was test_search_hashtags_scrape_fail_open_on_client_error."""

    class _Boom:
        def search_hashtags(self, query):
            raise RuntimeError("network")

    try:
        search_hashtags_scrape(_Boom(), "music")
    except RuntimeError as exc:
        assert str(exc) == "network"
        return
    raise AssertionError("RuntimeError must propagate out of search_hashtags_scrape")


def test_ht4_runtime_has_no_cookie_inject_symbols():
    """HT4: cookie inject helpers must not exist — the account's own Safari profile is the only seat."""
    import fanops.ig_hashtag_scrape as igs

    src = Path(igs.__file__).read_text()
    for needle in (
        "import browser_cookie3",
        "def _inject_sessionid",
        "def _profile_auth_for",
        "def profile_instagram_cookies",
    ):
        assert needle not in src, f"{needle} must be deleted from ig_hashtag_scrape"


def test_scrape_launch_argv_is_safari_never_google_chrome(tmp_path, monkeypatch):
    """Scrape launch is Safari. Google Chrome must stay the operator's browser."""
    import fanops.ig_hashtag_scrape as igs

    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "perca.late")
    osa = []

    def fake_co(cmd, *a, **k):
        osa.append(list(cmd) if not isinstance(cmd, str) else cmd)
        input_script = k.get("input") or ""
        osa.append(input_script)
        return "2\n"

    monkeypatch.setattr("subprocess.check_output", fake_co)
    igs.safari_open_instagram("perca.late")
    blob = " ".join(str(x) for x in osa)
    assert "Safari" in blob
    assert "Google Chrome" not in blob
    assert "9222" not in blob and "9223" not in blob
    assert "remote-debugging" not in blob


def test_ensure_scrape_safari_writes_no_safari_plist(tmp_path, monkeypatch):
    """Safari reads its settings from its sandbox container, never ~/Library/Preferences/com.apple.Safari.plist,
    so the write there changed nothing. Allow JavaScript from Apple Events is the operator's switch."""
    import fanops.ig_hashtag_scrape as igs

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    monkeypatch.setattr("subprocess.check_output", lambda *_a, **_k: "2\n")
    assert igs.ensure_scrape_safari(Config(root=tmp_path), "u") is True
    assert list(home.rglob("com.apple.Safari.plist")) == []
