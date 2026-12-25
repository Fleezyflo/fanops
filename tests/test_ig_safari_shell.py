"""Instagram through a login's own Safari: the window, a request, a search, and what each answer means. The real code runs
down to `osascript`, whose answers are in the shape Instagram's own page received on 20 December 2026."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from instagram_fakes import HOME, Safari, answered, found, item

from fanops.config import Config
from fanops.hashtag_scrape_policy import _SCRAPE_DAY_BUDGET, _account_rec, _load_cooldown_blob
from fanops.ig_hashtag_scrape import _SAFARI_PROFILES, ScrapeUnavailable, ensure_scrape_safari
from fanops.ig_safari_shell import (
    ChallengeRequired,
    EndpointGone,
    LoginRequired,
    NoAnswer,
    NotSent,
    WebThrottled,
    safari_keyword,
    safari_logged_in,
)
from fanops.ig_web_scrape import open_web_session
from tests.fakes import FakeHost

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
PAGE = "<!DOCTYPE html><html><head><title>{}</title></head><body></body></html>"
REEL = item(120, NOW - timedelta(hours=1))


def _cfg(root, safari, *logins, now=NOW, **env):
    env = {"FANOPS_IG_SCRAPE_USER": ",".join(logins or ("one",)), **env}
    return Config(root, env=env, host=FakeHost(run={"osascript": safari}, now=now))


def _record(cfg, login="one"):
    return _account_rec(_load_cooldown_blob(cfg), login)


# --- the window ------------------------------------------------------------------------------------------------


def test_a_closed_profile_window_is_opened_again(tmp_path):
    """Unattended: Safari's File menu opens the profile's window, and its empty tab goes to Instagram. The other
    profile's window is left alone."""
    safari = Safari("two", answers={})
    assert ensure_scrape_safari(_cfg(tmp_path, safari), "one") is True
    assert safari.done == [("opened", "one"), ("loaded", "one")] and safari.windows["two"] == HOME


def test_a_live_instagram_tab_is_never_loaded_again(tmp_path):
    """Setting its address or reloading it ends the session. Also while the tab does not answer yet."""
    safari = Safari("one", answers={})
    cfg = _cfg(tmp_path, safari)
    assert ensure_scrape_safari(cfg, "one") is True and safari.done == []
    safari.refuses = "execution error: Safari got an error: the page is loading (-1712)"
    assert ensure_scrape_safari(cfg, "one") is False and safari.done == []
    assert 20 <= sum(cfg.host.slept) < 21  # it waited for the page, on the host's clock


@pytest.mark.parametrize(
    "refusal",
    [
        "execution error: System Events got an error: osascript is not allowed assistive access. (-1719)",
        "Not authorized to send Apple events to System Events. (-1743)",
    ],
)
def test_a_refused_menu_click_keeps_the_macs_own_words(tmp_path, refusal):
    safari = Safari(answers={})
    safari.menu_refuses = refusal
    with pytest.raises(ScrapeUnavailable) as said:
        open_web_session(_cfg(tmp_path, safari), "one")
    assert refusal in str(said.value) and '"one"' in str(said.value)


def test_a_mac_without_osascript_says_so(tmp_path):
    with pytest.raises(ScrapeUnavailable, match="osascript"):
        open_web_session(_cfg(tmp_path, None), "one")


def test_the_setting_that_only_the_operator_can_turn_on_is_named(tmp_path):
    """Safari refuses `do JavaScript` while Allow JavaScript from Apple Events is off. The reason names Safari's menu, and
    the first refusal ends it."""
    safari = Safari("one", answers={})
    safari.refuses = (
        "173:196: execution error: Safari got an error: You must enable “Allow JavaScript from Apple "
        "Events” in the Developer section of Safari Settings to use “do JavaScript”. (8)"
    )
    with pytest.raises(ScrapeUnavailable) as said:
        open_web_session(_cfg(tmp_path, safari), "one")
    reason = str(said.value)
    assert "Safari > Settings > Advanced > Show features for web developers" in reason
    assert "Developer > Allow JavaScript from Apple Events" in reason
    assert "scrape-login" not in reason and "execution error" not in reason and "(8)" not in reason
    assert len(safari.said) == 1


def test_a_login_that_is_not_listed_or_logged_out_has_no_session(tmp_path):
    safari = Safari("one", "two", answers={})
    cfg = _cfg(tmp_path, safari, "one")
    with pytest.raises(ScrapeUnavailable, match="'two' not in FANOPS_IG_SCRAPE_USER"):
        open_web_session(cfg, "two")
    safari.windows["one"] = HOME + "accounts/login/"
    with pytest.raises(ScrapeUnavailable, match="scrape-login"):
        open_web_session(cfg, "one")


def test_the_login_check_reads_the_page_and_asks_instagram_nothing(tmp_path):
    """A request for this question, once per video, is what Instagram answered with a logout."""
    safari = Safari("one", answers={})
    cfg = _cfg(tmp_path, safari)
    assert safari_logged_in(cfg, "one") is True
    (script,) = safari.scripts
    assert not any(word in script for word in ("XMLHttpRequest", "fetch(", "/api/", "sessionid"))
    safari.windows["one"] = HOME + "accounts/login/"
    assert safari_logged_in(cfg, "one") is False
    assert _record(cfg) == {}  # not counted as a request


def test_only_safari_is_ever_scripted(tmp_path):
    safari = Safari(answers={"#a": found(REEL)})
    open_web_session(_cfg(tmp_path, safari), "one").top_reel_likes("#a")
    assert all('application "Safari"' in script for script in safari.said)
    assert not any("Chrome" in script for script in safari.said)


def test_a_login_is_reached_in_its_own_profile(tmp_path):
    """Safari's profile need not be called like the login."""
    for login, profile in _SAFARI_PROFILES.items():
        safari = Safari(profile, answers={"#a": found(REEL)})
        cfg = Config(tmp_path / profile, env={"FANOPS_IG_SCRAPE_USER": login}, host=FakeHost(run={"osascript": safari}))
        open_web_session(cfg, login).top_reel_likes("#a")
        assert safari.searched == [(profile, "#a")] and safari.done == []


# --- a search --------------------------------------------------------------------------------------------------


def test_a_search_returns_its_reels(tmp_path):
    items = [REEL, item(5, NOW, kind="feed")]
    safari = Safari("one", answers={"#hiphop": found(*items)})
    assert safari_keyword(_cfg(tmp_path, safari), "one", "#hiphop") == items


def test_instagrams_own_page_sends_the_search(tmp_path):
    """A request that FanOps builds itself is refused (error 1357054): it needs Instagram's rotating form fields and
    headers. The script installs a recorder once and routes Instagram's own app to the search."""
    safari = Safari("one", answers={"#hiphop": found(REEL)})
    safari_keyword(_cfg(tmp_path, safari), "one", "#hiphop")
    opener, read = safari.scripts
    for needle in (
        "if(!window.__fkw)",
        "fb_api_req_friendly_name=PolarisKeywordSearchExplorePageRelayQuery",
        "/explore/search/keyword/?q=",
        "new PopStateEvent('popstate'",
    ):
        assert needle in opener
    for built in ("doc_id", "fb_dtsg", "X-FB-", "X-ASBD-ID", "new XMLHttpRequest", "setRequestHeader"):
        assert built not in opener + read


def test_a_search_without_results_is_an_answer(tmp_path):
    safari = Safari("one", answers={"#nothing": found()})
    cfg = _cfg(tmp_path, safari)
    session = open_web_session(cfg, "one")
    assert session.top_reel_likes("#nothing") is None
    assert _record(cfg)["used"] == 1 and "reason" not in _record(cfg)


def test_an_answer_is_awaited_and_its_absence_ends_the_wait(tmp_path):
    safari = Safari("one", "two", answers={"#late": ["", "", found(REEL)], "#never": ""})
    cfg = _cfg(tmp_path, safari, "one", "two")
    assert safari_keyword(cfg, "one", "#late") == [REEL] and sum(cfg.host.slept) == 1.0
    with pytest.raises(NoAnswer, match="no response"):
        safari_keyword(cfg, "two", "#never")
    assert 10 <= sum(cfg.host.slept) - 1.0 < 11


def test_a_search_the_page_never_sent_is_told_from_one_without_an_answer(tmp_path):
    """The recorder notes a search when it goes out. Without that note the name is not to blame; the login waits."""
    safari = Safari("one", answers={})
    safari.deaf.add("one")
    cfg = _cfg(tmp_path, safari)
    with pytest.raises(NotSent):
        safari_keyword(cfg, "one", "#a")
    assert _record(cfg)["reason"] == "NotSent" and _record(cfg)["used"] == 1
    assert "window.__fkw[k]={};" in safari.scripts[0]


def test_a_window_is_ready_once_instagrams_own_page_stands_in_it(tmp_path):
    """Right after it opens, the tab shows Instagram's address while the old page still answers."""
    safari = Safari(answers={})
    safari.slow = 12
    cfg = _cfg(tmp_path, safari)
    assert ensure_scrape_safari(cfg, "one") is True and sum(cfg.host.slept) == 3.0
    assert all("document.readyState" in js and "location.hostname" in js for js in safari.scripts)
    del safari.windows["one"]
    safari.slow = 1_000  # it never finishes loading
    assert ensure_scrape_safari(cfg, "one") is False


def test_a_login_page_is_not_a_result(tmp_path):
    page = answered(PAGE.format("Login"), url=HOME + "accounts/login/?next=%2Fexplore%2F")
    cfg = _cfg(tmp_path, Safari("one", answers={"#a": page}))
    with pytest.raises(LoginRequired):
        safari_keyword(cfg, "one", "#a")
    assert _record(cfg)["reason"] == "auth_death"


ANSWERS = [
    pytest.param(answered({"message": "login_required", "require_login": True}), LoginRequired, id="logged_out"),
    pytest.param(
        answered({"error_title": "You've Been Logged Out", "logout_reason": 8}), LoginRequired, id="logged_out_title"
    ),
    pytest.param(answered(PAGE.format("x"), url=HOME + "challenge/?next=%2F"), ChallengeRequired, id="challenge_page"),
    pytest.param(answered({"message": "checkpoint_required"}), ChallengeRequired, id="checkpoint"),
    pytest.param(answered({"message": "", "checkpoint_url": "/c/1/"}), ChallengeRequired, id="checkpoint_url"),
    pytest.param(answered({"challenge": {"url": "https://i.instagram.com/c/1/"}}), ChallengeRequired, id="challenge"),
    pytest.param(answered({}, status=429), WebThrottled, id="http_429"),
    pytest.param(answered({"message": "Please wait a few minutes before you try again."}), WebThrottled, id="wait"),
    pytest.param(answered({"message": "feedback_required", "spam": True}), WebThrottled, id="feedback"),
    pytest.param(answered({"error_type": "rate_limit_error"}), WebThrottled, id="rate_limit"),
    pytest.param(answered({"error_type": "sentry_block"}), WebThrottled, id="sentry_block"),
    pytest.param(answered({"message": "forbidden"}, status=403), WebThrottled, id="bare_403"),
    pytest.param(answered("<html>Please wait a few minutes</html>"), WebThrottled, id="a_page_that_says_wait"),
    # Instagram's pages carry these words in inline script; a word match once held logged-in accounts for good.
    pytest.param(answered("<html><script>checkpoint challenge_required login</script></html>"), NoAnswer, id="words"),
    pytest.param(answered(PAGE.format("x")), NoAnswer, id="a_page"),
    pytest.param(answered("not-json"), NoAnswer, id="no_json"),
    pytest.param("not even the recorder's", NoAnswer, id="no_record"),
    pytest.param(answered(PAGE.format("Page not found"), status=404), EndpointGone, id="retired_endpoint"),
]


@pytest.mark.parametrize(("said", "kind"), ANSWERS)
def test_what_instagram_says_decides_how_long_the_login_waits(tmp_path, said, kind):
    """The same reading for a search and for a request. Logged out or asked to confirm: until the operator is back. Anything
    else: half an hour, then longer."""
    safari = Safari("one", "two", answers={"#a": said, "request": said})
    cfg = _cfg(tmp_path, safari, "one", "two")
    with pytest.raises(kind) as stopped:
        safari_keyword(cfg, "one", "#a")
    assert type(stopped.value) is kind
    with pytest.raises(kind):
        open_web_session(cfg, "two").edit_caption("1", "x")
    for login in ("one", "two"):
        rec = _record(cfg, login)
        assert rec["used"] == 1
        if kind in (LoginRequired, ChallengeRequired):
            assert rec["reason"] == "auth_death" and "until" not in rec
        else:
            assert rec["reason"] == kind.__name__
            assert datetime.fromisoformat(rec["until"]) - datetime.fromisoformat(rec["updated_at"]) == timedelta(
                minutes=30
            )


@pytest.mark.parametrize(
    ("said", "words"),
    [
        (answered('for (;;);{"__ar":1,"error":1357054,"errorSummary":"Sorry, something went wrong"}'), "1357054"),
        (answered({"data": {}}), "no search result"),
        (answered({"data": {"xdt_fbsearch__top_serp_graphql": None}}), "no search result"),
    ],
)
def test_an_answer_without_a_result_is_no_answer(tmp_path, said, words):
    """Never a logout, and never `the name has no Reels`."""
    cfg = _cfg(tmp_path, Safari("one", answers={"#a": said}))
    with pytest.raises(NoAnswer, match=words):
        safari_keyword(cfg, "one", "#a")
    assert _record(cfg)["reason"] == "NoAnswer"


# --- the gate every request passes ----------------------------------------------------------------------------


def test_requests_of_one_login_are_spaced(tmp_path):
    safari = Safari("one", "two", answers={"#a": found(REEL)})
    cfg = _cfg(tmp_path, safari, "one", "two", FANOPS_HASHTAG_SCRAPE_DELAY="2,2")
    safari_keyword(cfg, "one", "#a")
    safari_keyword(cfg, "two", "#a")
    assert cfg.host.slept == []  # the first request of each login
    safari_keyword(cfg, "one", "#a")
    assert cfg.host.slept == [2.0]
    cfg.host.sleep(1.5)
    safari_keyword(cfg, "one", "#a")
    assert cfg.host.slept == [2.0, 1.5, 0.5]
    unpaced = _cfg(tmp_path, safari, now=cfg.host.now(), FANOPS_HASHTAG_SCRAPE_DELAY="0")
    safari_keyword(unpaced, "one", "#a")
    assert unpaced.host.slept == []


def test_a_login_that_has_to_wait_sends_nothing(tmp_path):
    safari = Safari("one", answers={"#a": [answered({}, status=429), found(REEL)]})
    cfg = _cfg(tmp_path, safari)
    with pytest.raises(WebThrottled):
        safari_keyword(cfg, "one", "#a")
    with pytest.raises(ScrapeUnavailable, match="frozen"):
        safari_keyword(cfg, "one", "#a")
    assert len(safari.searched) == 1
    later = _cfg(tmp_path, safari, now=NOW + timedelta(minutes=31))
    assert safari_keyword(later, "one", "#a") == [REEL]


def test_a_login_sends_only_so_many_requests_a_day(tmp_path):
    safari = Safari("one", answers={"#a": found(REEL)})
    cfg = _cfg(tmp_path, safari, FANOPS_HASHTAG_SCRAPE_DELAY="0")
    for _ in range(_SCRAPE_DAY_BUDGET):
        safari_keyword(cfg, "one", "#a")
    with pytest.raises(ScrapeUnavailable, match="day budget"):
        safari_keyword(cfg, "one", "#a")
    assert len(safari.searched) == _SCRAPE_DAY_BUDGET
    tomorrow = _cfg(tmp_path, safari, now=NOW.replace(day=25, hour=0))
    safari_keyword(tomorrow, "one", "#a")
    assert _record(tomorrow)["used"] == 1


# --- a caption edit ------------------------------------------------------------------------------------------


def test_a_caption_edit_goes_out_as_instagrams_page_sends_it(tmp_path):
    """Without the page's claim a live login is answered `login_required`."""
    safari = Safari("one", answers={"request": answered({"status": "ok"})})
    cfg = _cfg(tmp_path, safari)
    open_web_session(cfg, "one").edit_caption("64", "He said it first #a & b")
    script = safari.scripts[-1]
    assert "https://www.instagram.com/api/v1/media/64/edit_media/" in script and '"POST"' in script
    assert "caption_text=He+said+it+first+%23a+%26+b" in script
    assert "www-claim-v2" in script and "X-IG-WWW-Claim" in script
    assert _record(cfg)["used"] == 1


def test_an_edit_that_instagram_did_not_take_is_an_error(tmp_path):
    """`status: fail` without a stop is about this post alone; the login goes on."""
    said = answered(json.dumps({"status": "fail", "message": "Media not found"}))
    cfg = _cfg(tmp_path, Safari("one", answers={"request": said}))
    with pytest.raises(RuntimeError, match="Media not found"):
        open_web_session(cfg, "one").edit_caption("64", "x")
    assert "reason" not in _record(cfg)
