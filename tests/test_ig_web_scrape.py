"""Lock scrape fetches inside Safari, never Google Chrome."""

import json
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fanops.config import Config
from fanops.ig_hashtag_scrape import (
    ScrapeUnavailable,
    measure_and_harvest_scrape,
    resolve_hashtag_scrape,
    search_hashtags_scrape,
)
from fanops.ig_safari_shell import (
    ChallengeRequired,
    EndpointGone,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    RateLimitError,
    SentryBlock,
    WebThrottled,
    _body_stop,
    _text_stop,
    safari_fetch,
    safari_logged_in,
    safari_xhr,
)
from fanops.ig_web_scrape import IgWebSession, open_web_session
from fanops.source_tags_walk import _iter_lock_clients


def test_body_stop_named_signals_and_missing_tag():
    assert isinstance(
        _body_stop(
            {
                "status": "fail",
                "message": "login_required",
                "require_login": True,
            }
        ),
        LoginRequired,
    )
    assert isinstance(
        _body_stop(
            {
                "status": "fail",
                "message": "Please wait a few minutes before you try again.",
            }
        ),
        PleaseWaitFewMinutes,
    )
    assert isinstance(
        _body_stop(
            {
                "status": "fail",
                "message": "feedback_required",
                "spam": True,
            }
        ),
        FeedbackRequired,
    )
    assert isinstance(
        _body_stop(
            {
                "status": "fail",
                "error_type": "rate_limit_error",
            }
        ),
        RateLimitError,
    )
    assert isinstance(
        _body_stop(
            {
                "status": "fail",
                "error_type": "sentry_block",
            }
        ),
        SentryBlock,
    )
    assert isinstance(
        _body_stop(
            {
                "status": "fail",
                "error_title": "You've Been Logged Out",
                "logout_reason": 8,
            }
        ),
        LoginRequired,
    )
    assert _body_stop({"status": "fail", "message": "Invalid hashtag"}) is None


def test_text_stop_html_is_never_a_login():
    """NEGATIVE CONTROL. Every HTML body read as a login (`<html` / `<!doctype`), so Instagram's 404 page for a
    retired endpoint froze logged-in accounts indefinitely. Non-JSON text is a throttle, a page that merely says
    "checkpoint" or "challenge_required" included; only the feedback / wait words keep their own class."""
    html = '<!DOCTYPE html><html><form><input name="username"></form></html>'
    assert isinstance(_text_stop(html), WebThrottled) and not isinstance(_text_stop(html), LoginRequired)
    assert isinstance(_text_stop("not-json"), WebThrottled)
    for page in ("<html>challenge_required</html>", "<html><script>checkpoint</script></html>"):
        assert isinstance(_text_stop(page), WebThrottled) and not isinstance(_text_stop(page), ChallengeRequired)
    assert isinstance(_text_stop("<html>feedback_required</html>"), FeedbackRequired)
    assert isinstance(_text_stop("<html>Please wait a few minutes</html>"), PleaseWaitFewMinutes)


def _osascript_out(monkeypatch, result, seen=None):
    def fake_co(cmd, *a, **k):
        if seen is not None:
            seen.append({"cmd": list(cmd), "input": k.get("input") or ""})
        text = result if isinstance(result, str) else result()
        return text if text.endswith("\n") else text + "\n"

    monkeypatch.setattr("subprocess.check_output", fake_co)


def test_safari_logged_in_does_not_hit_tags_api(monkeypatch):
    """Login check is the existing tab (login URL / login form). #music/info is a
    private API call and was fired once per unfinished source — that logged
    the accounts out. sessionid is HttpOnly so document.cookie is not a signal."""
    seen = []
    _osascript_out(monkeypatch, "ok", seen)
    assert safari_logged_in("markmakmouly") is True
    blob = " ".join(str(item) for rec in seen for item in (rec["cmd"], rec["input"]))
    assert "/tags/" not in blob
    assert "music" not in blob
    assert "sessionid" not in blob
    _osascript_out(monkeypatch, "login")
    assert safari_logged_in("markmakmouly") is False


def test_safari_xhr_sends_www_claim(monkeypatch):
    """IG web /api/v1/tags needs X-IG-WWW-Claim from sessionStorage www-claim-v2.
    Missing claim is login_required on a live feed."""
    seen = []
    _osascript_out(monkeypatch, '{"status":200,"url":"","text":"{}"}', seen)
    safari_xhr("GET", "https://www.instagram.com/api/v1/tags/music/info/", user="u")
    assert seen
    expr = " ".join(str(x) for x in seen[0]["cmd"])
    assert "www-claim-v2" in expr
    assert "X-IG-WWW-Claim" in expr


class _FakeSafari:
    """Stands in for `ig_hashtag_scrape._safari_osascript`: Safari's profile windows as {prefix: [tab urls]}.
    It runs the script's own logic: `do JavaScript` needs an instagram.com tab, the File-menu script opens a
    window only when none matches, and `set URL` is honoured on a window that already has an instagram.com
    tab only if the script carries no instagram.com guard ahead of it — so a script that drops the guard
    shows up as a URL set on a live tab."""

    def __init__(self, windows=None, *, eval_fails=False, refuse_system_events=None):
        self.windows = {k: list(v) for k, v in (windows or {}).items()}
        self.eval_fails = eval_fails
        self.refuse_system_events = refuse_system_events
        self.events: list[tuple[str, str]] = []

    def __call__(self, script, *args):
        if "do JavaScript" in script:
            prefix = args[1]
            if self.eval_fails or not any("instagram.com" in u for u in self.windows.get(prefix, [])):
                raise RuntimeError("no instagram tab")
            return "2"
        prefix = args[0]
        if "System Events" in script:
            if prefix in self.windows:
                return "have"
            if self.refuse_system_events:
                raise RuntimeError(self.refuse_system_events)
            self.events.append(("file_menu", prefix))
            self.windows[prefix] = ["favorites://"]
            return "opened"
        if "set URL" in script:
            if prefix not in self.windows:
                return "none"
            guarded = 'contains "instagram.com"' in script.split("set URL")[0]
            if guarded and any("instagram.com" in u for u in self.windows[prefix]):
                return "have"
            self.events.append(("set_url", prefix))
            self.windows[prefix][0] = "https://www.instagram.com/"
            return "set"
        raise AssertionError(f"unexpected script: {script[:80]}")


def test_safari_open_instagram_reopens_a_closed_profile_window_from_the_file_menu(monkeypatch):
    """A closed profile window reopens unattended (Safari > File > New Window > New {profile} Window), then
    gets Instagram because it has no instagram.com tab. Sep 8 deleted this restore; the tick then refused
    with "no scrape profile session" whenever a profile window was closed."""
    import fanops.ig_hashtag_scrape as igs

    safari = _FakeSafari({"Personal": ["https://www.instagram.com/"]})
    monkeypatch.setattr(igs, "_safari_osascript", safari)
    igs.safari_open_instagram("markmakmouly")
    assert safari.events == [("file_menu", "mark"), ("set_url", "mark")]
    assert safari.windows["Personal"] == ["https://www.instagram.com/"]


def test_safari_open_instagram_never_sets_a_url_on_a_live_instagram_tab(monkeypatch):
    """The profile window is open on instagram.com but `do JavaScript` did not answer (tab still loading).
    Setting its URL is the session-kill 68fddad5 forbids: nothing is sent to that tab, and no window opens."""
    import fanops.ig_hashtag_scrape as igs

    safari = _FakeSafari({"mark": ["https://www.instagram.com/"]}, eval_fails=True)
    monkeypatch.setattr(igs, "_safari_osascript", safari)
    igs.safari_open_instagram("markmakmouly")
    assert safari.events == []


def test_safari_open_instagram_names_osascripts_refusal(monkeypatch):
    """System Events refusing the File-menu click (no Accessibility permission) is a ScrapeUnavailable that
    carries osascript's own text, so run.log says why — never folded into "no scrape profile session"."""
    import fanops.ig_hashtag_scrape as igs

    refusal = "execution error: System Events got an error: osascript is not allowed assistive access. (-1719)"
    safari = _FakeSafari({}, refuse_system_events=refusal)
    monkeypatch.setattr(igs, "_safari_osascript", safari)
    try:
        igs.safari_open_instagram("perca.late")
        raise AssertionError("expected ScrapeUnavailable")
    except ScrapeUnavailable as e:
        msg = str(e)
    assert refusal in msg and '"perca"' in msg
    assert "no scrape profile session" not in msg


def test_open_web_session_keeps_osascripts_refusal(tmp_path, monkeypatch):
    """The opener passes the refusal text through, for a named user and for the rotation over every user."""
    import fanops.ig_hashtag_scrape as igs

    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    refusal = "Not authorized to send Apple events to System Events. (-1743)"
    monkeypatch.setattr(igs, "_safari_osascript", _FakeSafari({}, refuse_system_events=refusal))
    monkeypatch.setattr(igs, "stop_scrape_chrome", lambda *_a, **_k: None)
    for call in (lambda: open_web_session(Config(root=tmp_path), "u"), lambda: open_web_session(Config(root=tmp_path))):
        try:
            call()
            raise AssertionError("expected ScrapeUnavailable")
        except ScrapeUnavailable as e:
            assert refusal in str(e)


def test_safari_open_instagram_does_not_reload_live_tab(monkeypatch):
    """Reloading a tab that already has instagram.com is the session-kill."""
    import fanops.ig_hashtag_scrape as igs

    seen = []
    _osascript_out(monkeypatch, "2", seen)
    igs.safari_open_instagram("markmakmouly")
    blob = "\n".join(rec["input"] for rec in seen)
    assert "set URL of current tab" not in blob


def test_safari_set_instagram_skips_existing_tab(monkeypatch):
    import fanops.ig_hashtag_scrape as igs

    seen = []
    _osascript_out(monkeypatch, "have", seen)
    igs._safari_set_instagram_if_missing("markmakmouly")
    assert seen
    script = seen[0]["input"]
    assert 'return "have"' in script
    assert "set URL of current tab of w" in script


def test_open_web_session_refuses_without_safari(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")

    def fake_co(cmd, *a, **k):
        raise subprocess.CalledProcessError(1, cmd, output="", stderr="no instagram tab")

    monkeypatch.setattr("subprocess.check_output", fake_co)
    cfg = Config(root=tmp_path)
    try:
        open_web_session(cfg, "u")
        raise AssertionError("expected ScrapeUnavailable")
    except ScrapeUnavailable as e:
        assert "profile" in str(e) or "session" in str(e)


def test_open_web_session_names_safari_setting_when_javascript_refused(tmp_path, monkeypatch):
    """Safari refuses `do JavaScript` while Allow JavaScript from Apple Events is off. Only the operator can
    turn it on, so the opener names the Safari menu path — not scrape-login, which never opens Safari —
    and stops at the first refusal instead of polling it. osascript's own text stays out of the reason."""
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    refusal = (
        "173:196: execution error: Safari got an error: You must enable “Allow JavaScript from Apple "
        "Events” in the Developer section of Safari Settings to use “do JavaScript”. (8)\n"
    )
    scripts = []

    def fake_co(cmd, *a, **k):
        script = k.get("input") or ""
        scripts.append(script)
        if "do JavaScript" in script:
            raise subprocess.CalledProcessError(1, cmd, output="", stderr=refusal)
        return "have\n"

    monkeypatch.setattr("subprocess.check_output", fake_co)
    try:
        open_web_session(Config(root=tmp_path), "u")
        raise AssertionError("expected ScrapeUnavailable")
    except ScrapeUnavailable as e:
        msg = str(e)
    assert "Safari > Settings > Advanced > Show features for web developers" in msg
    assert "Developer > Allow JavaScript from Apple Events" in msg
    assert "scrape-login" not in msg
    assert "execution error" not in msg and "(8)" not in msg
    assert sum("do JavaScript" in s for s in scripts) == 1


def test_lock_walk_uses_unfrozen_users(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "mark,wolf")
    cfg = Config(root=tmp_path)
    seen = []

    def opener(_cfg, user=None, **_k):
        seen.append(user)
        return SimpleNamespace(_fanops_scrape_user=user)

    clients = list(_iter_lock_clients(cfg, client=None, open_client_fn=opener))
    assert seen == ["mark", "wolf"]
    assert [c._fanops_scrape_user for c in clients] == ["mark", "wolf"]


def test_scrape_launch_never_names_google_chrome(tmp_path, monkeypatch):
    from fanops.ig_hashtag_scrape import safari_open_instagram, safari_profile_name

    osa = []

    def fake_co(cmd, *a, **k):
        osa.append(k.get("input") or "")
        return "2\n"

    monkeypatch.setattr("subprocess.check_output", fake_co)
    safari_open_instagram("perca.late")
    blob = "\n".join(osa)
    assert "Safari" in blob
    assert "Google Chrome" not in blob
    assert safari_profile_name("cisumwolfhom") == "Personal"
    assert safari_profile_name("markmakmouly") == "mark"
    assert safari_profile_name("perca.late") == "perca"


def test_open_web_session_passes_user_keyword(tmp_path, monkeypatch):
    """#1029 profile map: open_web_session(cfg, user=u) binds that Safari profile."""
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "markmakmouly,cisumwolfhom")
    cfg = Config(root=tmp_path)
    sess = open_web_session(cfg, user="cisumwolfhom", fetch=lambda *_a, **_k: {})
    assert sess._fanops_scrape_user == "cisumwolfhom"


def _ok_xhr_text():
    return json.dumps(
        {"status": 200, "url": "https://www.instagram.com/api/v1/tags/music/info/", "text": json.dumps({"ok": True})}
    )


def _xhr_json(http, payload, text=None):
    return json.dumps(
        {
            "status": http,
            "url": "https://www.instagram.com/api/v1/tags/music/info/",
            "text": text if text is not None else json.dumps(payload),
        }
    )


def test_igweb_json_paces_safari_xhr(tmp_path, monkeypatch):
    """instagrapi delay_range: first XHR has no wait; the next waits [lo,hi] since the last.
    Injected _fetch does not sleep."""
    import time as _time
    from fanops import ig_safari_shell

    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "2,2")
    ig_safari_shell._LAST_REQUEST_MONO.clear()
    _osascript_out(monkeypatch, _ok_xhr_text())
    cfg = Config(root=tmp_path)
    live = IgWebSession("u", safari=True, cfg=cfg)
    t0 = _time.monotonic()
    live._json("GET", "https://www.instagram.com/api/v1/tags/music/info/")
    live._json("GET", "https://www.instagram.com/api/v1/tags/music/info/")
    assert _time.monotonic() - t0 >= 1.9
    injected = IgWebSession("u", fetch=lambda *_a, **_k: {"ok": True})
    t1 = _time.monotonic()
    injected._json("GET", "https://www.instagram.com/api/v1/tags/music/info/")
    assert _time.monotonic() - t1 < 0.5
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "0")
    ig_safari_shell._LAST_REQUEST_MONO.clear()
    t2 = _time.monotonic()
    live._json("GET", "https://www.instagram.com/api/v1/tags/music/info/")
    assert _time.monotonic() - t2 < 0.5


def test_igweb_json_charges_each_live_xhr(tmp_path, monkeypatch):
    """instagrapi counts every request. Live _json +1 used; injected _fetch does not."""
    from fanops import ig_safari_shell as ig_safari_shell_mod
    from fanops.hashtag_scrape_policy import _cooldown_path

    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "0")
    ig_safari_shell_mod._LAST_REQUEST_MONO.clear()
    _osascript_out(monkeypatch, _ok_xhr_text())
    cfg = Config(root=tmp_path)
    live = IgWebSession("u", safari=True, cfg=cfg)
    live._json("GET", "https://www.instagram.com/api/v1/tags/music/info/")
    live._json("POST", "https://www.instagram.com/api/v1/tags/music/sections/", body="x")
    rec = json.loads(_cooldown_path(cfg).read_text())["accounts"]["u"]
    assert rec["used"] == 2
    assert rec.get("last_request_at")
    injected = IgWebSession("u", fetch=lambda *_a, **_k: {"ok": True}, cfg=cfg)
    injected._json("GET", "https://www.instagram.com/api/v1/tags/music/info/")
    used2 = json.loads(_cooldown_path(cfg).read_text())["accounts"]["u"]["used"]
    assert used2 == 2


def test_safari_fetch_skips_network_when_frozen(tmp_path, monkeypatch):
    """Pinned now — not Aug-19+7d wall clock (expires mid-CI on 2026-08-26)."""
    from fanops.hashtag_scrape_policy import _persist_cooldown
    from datetime import datetime, timezone

    cfg = Config(root=tmp_path)
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "0")
    _persist_cooldown(
        cfg, datetime(2099, 1, 1, tzinfo=timezone.utc), reason="operator_hold", delay_s=7 * 24 * 3600, user="u"
    )
    hit = []

    def fake_co(cmd, *a, **k):
        hit.append(1)
        return _ok_xhr_text() + "\n"

    monkeypatch.setattr("subprocess.check_output", fake_co)
    try:
        safari_fetch("GET", "https://www.instagram.com/api/v1/tags/music/info/", user="u", cfg=cfg)
        raise AssertionError("expected ScrapeUnavailable")
    except ScrapeUnavailable:
        pass
    assert hit == []


def _assert_fetch_freezes(tmp_path, monkeypatch, xhr_raw, exc_cls, reason):
    from fanops import ig_safari_shell as ig_safari_shell_mod
    from fanops.hashtag_scrape_policy import _account_rec, _is_frozen, _load_cooldown_blob
    from datetime import datetime, timezone

    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "0")
    ig_safari_shell_mod._LAST_REQUEST_MONO.clear()
    _osascript_out(monkeypatch, xhr_raw)
    cfg = Config(root=tmp_path)
    try:
        safari_fetch("GET", "https://www.instagram.com/api/v1/tags/music/info/", user="u", cfg=cfg)
        raise AssertionError(f"expected {exc_cls.__name__}")
    except exc_cls:
        pass
    rec = _account_rec(_load_cooldown_blob(cfg), "u")
    assert _is_frozen(rec, datetime.now(timezone.utc))
    assert rec.get("reason") == reason


def test_safari_fetch_429_freezes(tmp_path, monkeypatch):
    from fanops import ig_safari_shell as ig_safari_shell_mod
    from fanops.hashtag_scrape_policy import _account_rec, _is_frozen, _load_cooldown_blob
    from datetime import datetime, timezone

    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "0")
    ig_safari_shell_mod._LAST_REQUEST_MONO.clear()
    _osascript_out(
        monkeypatch,
        json.dumps(
            {
                "status": 429,
                "url": "https://www.instagram.com/api/v1/tags/music/info/",
                "text": "{}",
            }
        ),
    )
    cfg = Config(root=tmp_path)
    try:
        safari_fetch("GET", "https://www.instagram.com/api/v1/tags/music/info/", user="u", cfg=cfg)
        raise AssertionError("expected WebThrottled")
    except WebThrottled:
        pass
    rec = _account_rec(_load_cooldown_blob(cfg), "u")
    assert _is_frozen(rec, datetime.now(timezone.utc))
    assert rec.get("reason") == "WebThrottled"
    assert rec.get("used") == 1


def test_safari_fetch_200_please_wait_freezes(tmp_path, monkeypatch):
    """instagrapi PleaseWaitFewMinutes is a 200 body. HTTP-status-only freeze never fired."""
    _assert_fetch_freezes(
        tmp_path,
        monkeypatch,
        _xhr_json(
            200,
            {
                "status": "fail",
                "message": "Please wait a few minutes before you try again.",
            },
        ),
        PleaseWaitFewMinutes,
        "PleaseWaitFewMinutes",
    )


def test_safari_fetch_200_feedback_required_freezes(tmp_path, monkeypatch):
    _assert_fetch_freezes(
        tmp_path,
        monkeypatch,
        _xhr_json(
            200,
            {
                "status": "fail",
                "message": "feedback_required",
                "spam": True,
                "feedback_title": "We restrict certain activity",
                "feedback_message": "This action was blocked.",
            },
        ),
        FeedbackRequired,
        "FeedbackRequired",
    )


def test_safari_fetch_200_login_required_body_freezes(tmp_path, monkeypatch):
    _assert_fetch_freezes(
        tmp_path,
        monkeypatch,
        _xhr_json(
            200,
            {
                "status": "fail",
                "message": "login_required",
                "require_login": True,
            },
        ),
        LoginRequired,
        "auth_death",
    )


def test_safari_fetch_200_missing_tag_does_not_freeze(tmp_path, monkeypatch):
    """status=fail for a missing hashtag is not an account freeze."""
    from fanops import ig_safari_shell as ig_safari_shell_mod
    from fanops.hashtag_scrape_policy import _account_rec, _is_frozen, _load_cooldown_blob
    from datetime import datetime, timezone

    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "0")
    ig_safari_shell_mod._LAST_REQUEST_MONO.clear()
    _osascript_out(
        monkeypatch,
        _xhr_json(
            200,
            {
                "status": "fail",
                "message": "Invalid hashtag",
            },
        ),
    )
    cfg = Config(root=tmp_path)
    out = safari_fetch("GET", "https://www.instagram.com/api/v1/tags/nope/info/", user="u", cfg=cfg)
    assert out.get("message") == "Invalid hashtag"
    rec = _account_rec(_load_cooldown_blob(cfg), "u")
    assert not _is_frozen(rec, datetime.now(timezone.utc))
    assert rec.get("used") == 1


def test_safari_fetch_200_rate_limit_error_freezes(tmp_path, monkeypatch):
    """instagrapi RateLimitError is error_type on HTTP 200. Text-only please-wait missed it."""
    _assert_fetch_freezes(
        tmp_path,
        monkeypatch,
        _xhr_json(
            200,
            {
                "status": "fail",
                "error_type": "rate_limit_error",
            },
        ),
        RateLimitError,
        "RateLimitError",
    )


def test_safari_fetch_200_sentry_block_freezes(tmp_path, monkeypatch):
    _assert_fetch_freezes(
        tmp_path,
        monkeypatch,
        _xhr_json(
            200,
            {
                "status": "fail",
                "error_type": "sentry_block",
            },
        ),
        SentryBlock,
        "SentryBlock",
    )


def test_safari_fetch_200_logged_out_title_freezes(tmp_path, monkeypatch):
    _assert_fetch_freezes(
        tmp_path,
        monkeypatch,
        _xhr_json(
            200,
            {
                "status": "fail",
                "error_title": "You've Been Logged Out",
                "logout_reason": 8,
            },
        ),
        LoginRequired,
        "auth_death",
    )


def test_safari_fetch_200_html_page_is_a_throttle_not_a_login(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. A 200 HTML page that is not a login redirect still stops the burst (RuntimeError used to
    fail-open the lock walk), but on the throttle ladder: it used to be LoginRequired, an indefinite auth hold."""
    from fanops.hashtag_scrape_policy import _account_rec, _is_auth_hold, _load_cooldown_blob

    html = '<!DOCTYPE html><html><form><input name="username"></form></html>'
    _assert_fetch_freezes(tmp_path, monkeypatch, _xhr_json(200, None, text=html), WebThrottled, "WebThrottled")
    assert not _is_auth_hold(_account_rec(_load_cooldown_blob(Config(root=tmp_path)), "u"))


def test_safari_fetch_404_html_is_endpoint_gone_not_a_logout(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. Dec 20: Instagram retired /api/v1/tags/{t}/info/ and its siblings; each answers 404
    text/html. That page read as LoginRequired froze all three logged-in accounts indefinitely (auth_death). A
    404 page is EndpointGone: `endpoint_gone` on the ladder (30 min first), never an auth hold."""
    from datetime import datetime, timedelta, timezone
    from fanops.hashtag_scrape_policy import _OUTAGE_REMEDY, _account_rec, _is_auth_hold, _load_cooldown_blob

    html = "<!DOCTYPE html><html><head><title>Page not found</title></head><body></body></html>"
    _assert_fetch_freezes(tmp_path, monkeypatch, _xhr_json(404, None, text=html), EndpointGone, "endpoint_gone")
    rec = _account_rec(_load_cooldown_blob(Config(root=tmp_path)), "u")
    assert not _is_auth_hold(rec)
    assert datetime.fromisoformat(rec["until"]) - datetime.now(timezone.utc) <= timedelta(minutes=31)
    assert "retired" in _OUTAGE_REMEDY["endpoint_gone"]


def test_safari_fetch_login_redirect_is_login_required(tmp_path, monkeypatch):
    """Instagram's own logout signal still holds: an XHR whose responseURL lands on /accounts/login is an auth
    hold, whatever the body is."""
    raw = json.dumps(
        {
            "status": 200,
            "url": "https://www.instagram.com/accounts/login/?next=%2Fapi%2Fv1%2F",
            "text": "<!DOCTYPE html><html></html>",
        }
    )
    _assert_fetch_freezes(tmp_path, monkeypatch, raw, LoginRequired, "auth_death")


def test_safari_fetch_challenge_redirect_is_challenge_required(tmp_path, monkeypatch):
    """A checkpoint is Instagram's redirect to /challenge/, not the word on a page."""
    raw = json.dumps(
        {
            "status": 200,
            "url": "https://www.instagram.com/challenge/?next=%2Fapi%2Fv1%2F",
            "text": "<!DOCTYPE html><html></html>",
        }
    )
    _assert_fetch_freezes(tmp_path, monkeypatch, raw, ChallengeRequired, "auth_death")


def test_safari_fetch_200_page_saying_checkpoint_is_a_throttle(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. Instagram's pages carry "checkpoint" in inline script; a word match froze logged-in
    accounts as auth_death."""
    _assert_fetch_freezes(
        tmp_path,
        monkeypatch,
        _xhr_json(200, None, text="<html><script>checkpoint challenge_required</script></html>"),
        WebThrottled,
        "WebThrottled",
    )


def test_safari_fetch_403_without_a_login_signal_is_a_throttle(tmp_path, monkeypatch):
    """401/403 is a login only with Instagram's login body; a bare 403 rides the ladder."""
    _assert_fetch_freezes(
        tmp_path, monkeypatch, _xhr_json(403, {"status": "fail", "message": "forbidden"}), WebThrottled, "WebThrottled"
    )


def test_safari_fetch_200_non_json_freezes(tmp_path, monkeypatch):
    _assert_fetch_freezes(tmp_path, monkeypatch, _xhr_json(200, None, text="not-json"), WebThrottled, "WebThrottled")


def test_safari_fetch_400_unclassified_freezes(tmp_path, monkeypatch):
    """Unclassified 4xx was RuntimeError — lock search fail-opened and kept walking."""
    _assert_fetch_freezes(
        tmp_path,
        monkeypatch,
        _xhr_json(
            400,
            {
                "status": "fail",
                "message": "counter get error",
            },
        ),
        WebThrottled,
        "WebThrottled",
    )


def test_safari_fetch_skips_when_day_budget_exhausted(tmp_path, monkeypatch):
    """HT3: scrape_user_blocked must gate day budget — no XHR when used >= day budget."""
    from fanops.hashtag_scrape_policy import _SCRAPE_DAY_BUDGET, _cooldown_path, _utc_day, scrape_user_blocked
    from fanops.controlio import write_json_atomic
    from datetime import datetime, timezone

    cfg = Config(root=tmp_path)
    now = datetime.now(timezone.utc)
    write_json_atomic(_cooldown_path(cfg), {"accounts": {"u": {"day": _utc_day(now), "used": _SCRAPE_DAY_BUDGET}}})
    assert scrape_user_blocked(cfg, "u", now) is True
    hit = []

    def fake_co(cmd, *a, **k):
        hit.append(1)
        return _ok_xhr_text() + "\n"

    monkeypatch.setattr("subprocess.check_output", fake_co)
    try:
        safari_fetch("GET", "https://www.instagram.com/api/v1/tags/music/info/", user="u", cfg=cfg)
        raise AssertionError("expected ScrapeUnavailable")
    except ScrapeUnavailable as e:
        assert "budget" in str(e).lower() or "frozen" in str(e).lower()
    assert hit == []


# --- Instagram keyword search (Unit: ig-activity-keyword-source) ---------------------------------------------
# Every REST tag endpoint answers 404 HTML (Dec 20). The measure is Instagram's own keyword-search page: a
# recorder hook keeps the answer to its PolarisKeywordSearchExplorePageRelayQuery, read back from the tab.

KW_NOW = datetime(2026, 12, 20, 17, 40, tzinfo=timezone.utc)


def _item(product_type, likes, age, *, hidden=False):
    """One anonymised XDTMediaDict item, `age` before KW_NOW."""
    return {
        "pk": "1",
        "code": "x",
        "taken_at": int((KW_NOW - age).timestamp()),
        "product_type": product_type,
        "like_count": likes,
        "comment_count": 3,
        "view_count": None,
        "like_and_view_counts_disabled": hidden,
        "caption": {"text": "#hiphop #rap"},
    }


def _serp(items, *, status=200, url="https://www.instagram.com/api/graphql"):
    """The recorder's {status, url, text} for one answered keyword query: one media-grid unit holding `items`."""
    body = {
        "data": {
            "xdt_fbsearch__top_serp_graphql": {
                "edges": [{"node": {"__typename": "XDTTopSerpMediaGridUnit", "items": items}}],
                "page_info": {"has_next_page": False, "end_cursor": None},
            }
        }
    }
    return {"status": status, "url": url, "text": json.dumps(body)}


class _KeywordTab:
    """Stands in for `ig_hashtag_scrape.safari_eval` on an account's Instagram tab. The open script installs the
    recorder and routes Instagram's app to the keyword page; a read returns the recorded answer for its query
    (`answers[query]`, a dict or a raw string), and nothing for the first `empty_reads` reads."""

    def __init__(self, answers=None, *, empty_reads=0):
        self.answers = dict(answers or {})
        self.empty_reads = empty_reads
        self.opened: list[str] = []
        self.scripts: list[str] = []
        self.reads = 0

    def __call__(self, expr, user=None):
        self.scripts.append(expr)
        if "history.pushState" in expr:
            self.opened.append(json.loads(expr.split("delete window.__fkw[", 1)[1].split("];", 1)[0]))
            return "ok"
        query = json.loads(expr.split("window.__fkw[", 1)[1].split("];", 1)[0])
        self.reads += 1
        if self.reads <= self.empty_reads or self.answers.get(query) is None:
            return ""
        a = self.answers[query]
        return a if isinstance(a, str) else json.dumps(a)


def _kw_session(tmp_path, monkeypatch, tab):
    import fanops.ig_hashtag_scrape as igs
    from fanops import ig_safari_shell

    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "0")
    monkeypatch.setattr(ig_safari_shell, "_KEYWORD_POLL_S", 0)
    ig_safari_shell._LAST_REQUEST_MONO.clear()
    monkeypatch.setattr(igs, "safari_eval", tab)
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg = Config(root=tmp_path)
    return cfg, IgWebSession("u", safari=True, cfg=cfg)


def _account(cfg):
    from fanops.hashtag_scrape_policy import _account_rec, _load_cooldown_blob

    return _account_rec(_load_cooldown_blob(cfg), "u")


def test_keyword_measure_is_the_7_day_reel_like_max(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. The posted-line number is the highest like_count of a `clips` item dated inside 7 days.
    A max over every item reads 9000 (a 10-day-old Reel); feed and carousel items would read 7000; the
    hidden-likes Reel would read 99999. Hidden likes leave the like median too, and there is no play count."""
    items = [
        _item("clips", 300, timedelta(days=2)),
        _item("clips", 99999, timedelta(hours=1), hidden=True),
        _item("clips", 9000, timedelta(days=10)),
        _item("feed", 5000, timedelta(hours=1)),
        _item("carousel_container", 7000, timedelta(hours=1)),
        _item("clips", 120, timedelta(days=6)),
    ]
    _cfg, sess = _kw_session(tmp_path, monkeypatch, _KeywordTab({"#hiphop": _serp(items)}))
    metrics, cotags = measure_and_harvest_scrape(sess, "#hiphop", now=KW_NOW)
    assert metrics["current_top_reel_like_max_7d"] == 300.0
    assert metrics["like_count"] == 5000.0  # median of 120, 300, 5000, 7000, 9000
    assert "play_count" not in metrics and "current_top_reel_play_max_7d" not in metrics
    assert cotags["#rap"] == 6  # every item's caption, hidden likes too
    old_only = [_item("clips", 9000, timedelta(days=8)), _item("feed", 40, timedelta(hours=1))]
    _cfg, sess = _kw_session(tmp_path, monkeypatch, _KeywordTab({"#mohflow": _serp(old_only)}))
    metrics, _ = measure_and_harvest_scrape(sess, "#mohflow", now=KW_NOW)
    assert "current_top_reel_like_max_7d" not in metrics and metrics["like_count"] > 0


def test_keyword_search_lets_instagram_send_the_query_once_per_tag(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. FanOps never builds the request: a hand-built one is refused (error 1357054) because it
    needs Instagram's rotating form fields and headers. The open script installs the recorder once
    (`if(!window.__fkw)`) and routes Instagram's own app with pushState + popstate. Resolve and measure of one tag
    share ONE search and ONE charge; a second tag is a second search."""
    tab = _KeywordTab(
        {
            "#hiphop": _serp([_item("clips", 10, timedelta(hours=1))]),
            "#rap": _serp([_item("clips", 4, timedelta(hours=1))]),
        }
    )
    cfg, sess = _kw_session(tmp_path, monkeypatch, tab)
    assert resolve_hashtag_scrape(sess, "#hiphop") == ("#hiphop", None)
    assert [h["name"] for h in search_hashtags_scrape(sess, "hiphop")] == ["hiphop"]
    assert len(sess.hashtag_medias_top("hiphop", amount=27)) == 1
    assert tab.opened == ["#hiphop"] and _account(cfg)["used"] == 1
    sess.hashtag_info("rap")
    assert tab.opened == ["#hiphop", "#rap"] and _account(cfg)["used"] == 2
    opener = next(s for s in tab.scripts if "history.pushState" in s)
    for needle in (
        "if(!window.__fkw)",
        "fb_api_req_friendly_name=PolarisKeywordSearchExplorePageRelayQuery",
        "/explore/search/keyword/?q=",
        "new PopStateEvent('popstate'",
    ):
        assert needle in opener
    blob = "".join(tab.scripts)
    for built in ("doc_id", "fb_dtsg", "X-FB-", "X-ASBD-ID", "new XMLHttpRequest", "setRequestHeader"):
        assert built not in blob


def test_keyword_search_without_items_is_unresolved_not_an_error(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. No item: the tag is unresolved, the account is charged and not frozen. A tag with one
    item resolves, its hit id being its own name (the search serves no tag id)."""
    from fanops.hashtag_scrape_policy import _is_frozen

    tab = _KeywordTab({"#nothing": _serp([]), "#hiphop": _serp([_item("feed", 2, timedelta(hours=1))])})
    cfg, sess = _kw_session(tmp_path, monkeypatch, tab)
    assert resolve_hashtag_scrape(sess, "#nothing") == (None, None)
    assert search_hashtags_scrape(sess, "nothing") == []
    assert sess.hashtag_medias_top("nothing") == []
    assert sess.hashtag_info("hiphop").id == "#hiphop"
    rec = _account(cfg)
    assert rec["used"] == 2 and not _is_frozen(rec, datetime.now(timezone.utc))


def _assert_keyword_stop(tmp_path, monkeypatch, answer, exc_cls, reason, *, text=None):
    from fanops.hashtag_scrape_policy import _is_frozen

    cfg, sess = _kw_session(tmp_path, monkeypatch, _KeywordTab({"#hiphop": answer}))
    try:
        sess.hashtag_info("hiphop")
        raise AssertionError(f"expected {exc_cls.__name__}")
    except exc_cls as e:
        if text is not None:
            assert text in str(e)
        exc = e
    rec = _account(cfg)
    assert _is_frozen(rec, datetime.now(timezone.utc)) and rec["reason"] == reason and rec["used"] == 1
    return exc


def test_keyword_error_body_is_a_throttle_with_its_code(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. Facebook's `for (;;);{"error":1357054,...}` body rides the throttle ladder with the code
    in the message; it is never a login, so it never becomes an indefinite auth hold."""
    from fanops.hashtag_scrape_policy import _is_auth_hold

    body = 'for (;;);{"__ar":1,"error":1357054,"errorSummary":"Sorry, something went wrong"}'
    exc = _assert_keyword_stop(
        tmp_path,
        monkeypatch,
        {"status": 200, "url": "https://www.instagram.com/api/graphql", "text": body},
        WebThrottled,
        "WebThrottled",
        text="1357054",
    )
    assert not isinstance(exc, LoginRequired)
    assert not _is_auth_hold(_account(Config(root=tmp_path)))


def test_keyword_login_and_checkpoint_are_instagrams_own_signals(tmp_path, monkeypatch):
    """A login is the answer's responseURL on /accounts/login or JSON require_login; a checkpoint is /challenge/.
    NEGATIVE CONTROL: a page that merely says "login" or "checkpoint" is a throttle, never an auth hold."""
    login = {
        "status": 200,
        "url": "https://www.instagram.com/accounts/login/?next=%2Fexplore%2F",
        "text": "<!DOCTYPE html><html></html>",
    }
    _assert_keyword_stop(tmp_path / "a", monkeypatch, login, LoginRequired, "auth_death")
    body = {
        "status": 200,
        "url": "https://www.instagram.com/api/graphql",
        "text": json.dumps({"message": "login_required", "require_login": True, "status": "fail"}),
    }
    _assert_keyword_stop(tmp_path / "b", monkeypatch, body, LoginRequired, "auth_death")
    challenge = {"status": 200, "url": "https://www.instagram.com/challenge/?next=%2F", "text": "<html></html>"}
    _assert_keyword_stop(tmp_path / "c", monkeypatch, challenge, ChallengeRequired, "auth_death")
    words = {
        "status": 200,
        "url": "https://www.instagram.com/api/graphql",
        "text": "<html><script>login checkpoint</script></html>",
    }
    exc = _assert_keyword_stop(tmp_path / "d", monkeypatch, words, WebThrottled, "WebThrottled")
    assert not isinstance(exc, (LoginRequired, ChallengeRequired))


def test_keyword_no_answer_in_time_is_a_throttle(tmp_path, monkeypatch):
    """No answer within the wait is `WebThrottled("keyword no response")` on the ladder. NEGATIVE CONTROL: an
    answer that lands on the third read is measured, not a throttle."""
    from fanops import ig_safari_shell

    monkeypatch.setattr(ig_safari_shell, "_KEYWORD_WAIT_S", 0)
    _assert_keyword_stop(tmp_path / "a", monkeypatch, None, WebThrottled, "WebThrottled", text="keyword no response")
    monkeypatch.setattr(ig_safari_shell, "_KEYWORD_WAIT_S", 10.0)
    tab = _KeywordTab({"#hiphop": _serp([_item("clips", 5, timedelta(hours=1))])}, empty_reads=2)
    _cfg, sess = _kw_session(tmp_path / "b", monkeypatch, tab)
    assert sess.hashtag_info("hiphop").id == "#hiphop" and tab.reads == 3


def test_keyword_search_sends_nothing_for_a_frozen_account(tmp_path, monkeypatch):
    """The keyword search goes through the same gate as every Instagram web request: a frozen account opens
    nothing in its tab. NEGATIVE CONTROL: the same account unfrozen searches."""
    from fanops.hashtag_scrape_policy import _persist_cooldown

    tab = _KeywordTab({"#hiphop": _serp([_item("clips", 5, timedelta(hours=1))])})
    cfg, sess = _kw_session(tmp_path / "a", monkeypatch, tab)
    _persist_cooldown(
        cfg, datetime(2099, 1, 1, tzinfo=timezone.utc), reason="operator_hold", delay_s=7 * 24 * 3600, user="u"
    )
    try:
        sess.hashtag_info("hiphop")
        raise AssertionError("expected ScrapeUnavailable")
    except ScrapeUnavailable:
        pass
    assert tab.scripts == []
    _cfg, sess = _kw_session(tmp_path / "b", monkeypatch, tab)
    assert sess.hashtag_info("hiphop").id == "#hiphop" and tab.opened == ["#hiphop"]
