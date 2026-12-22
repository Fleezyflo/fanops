"""Safari browser shell: XHR plumbing, pacing, login probe, tick-slot gate.

AppleScript window/tab management lives in ``ig_hashtag_scrape``; this module is
the in-tab XHR layer and per-tick Safari opener coordination.
"""

from __future__ import annotations

import json
import random
import sys
import time
from datetime import UTC, datetime
from urllib.parse import urlsplit

from fanops.config import Config
from fanops.ig_hashtag_scrape import ScrapeUnavailable, scrape_session_dead

_WEB_APP_ID = "936619743392459"

_LAST_REQUEST_MONO: dict[str, float] = {}

_SAFARI_TICK_SLOT: str | None = None  # HT5: one Safari opener per daemon tick (lock OR remesure); `demand` =
# reserved at tick start for the remesure (hashtag_refresh, U3c)


class InstagramStop(Exception):
    """Instagram refused the request. The class below names how, and scrape_session_dead matches those names."""


class LoginRequired(InstagramStop):
    """Named so scrape_session_dead matches the MRO. Page fetch hit login/401/403."""


class WebThrottled(InstagramStop):
    """HTTP 429. instagrapi: stop the burst, freeze, do not retry in a tight loop."""


class PleaseWaitFewMinutes(WebThrottled):
    """Named for scrape_session_dead. Instagram 200-body wait — same freeze as 429."""


class FeedbackRequired(WebThrottled):
    """Named for scrape_session_dead. Instagram 200-body action block."""


class RateLimitError(WebThrottled):
    """Named for scrape_session_dead. Instagram error_type rate_limit_error on HTTP 200."""


class SentryBlock(WebThrottled):
    """Named for scrape_session_dead. Instagram sentry_block — IP/session rejected."""


class ChallengeRequired(InstagramStop):
    """Named for scrape_session_dead. Checkpoint in JSON."""


class EndpointGone(InstagramStop):
    """Named for scrape_session_dead. HTTP 404 with an HTML page: Instagram retired the endpoint. Not a logout."""


def scrape_errors() -> tuple[type[Exception], ...]:
    """What a scrape call raises: no seat, a refusal, Safari or the network failing, or an answer of a shape we do not
    read. An injected instagrapi client adds that library's own base, which exists only once it is imported."""
    own = (ScrapeUnavailable, InstagramStop, RuntimeError, OSError, ValueError, TypeError, LookupError, AttributeError)
    instagrapi = sys.modules.get("instagrapi.exceptions")
    return (*own, instagrapi.ClientError) if instagrapi else own


def reset_safari_tick_slot() -> None:
    """Clear the per-tick Safari slot. ``_cmd_run_pass`` calls this at tick start."""
    global _SAFARI_TICK_SLOT
    _SAFARI_TICK_SLOT = None


def mark_safari_tick_slot(consumer: str) -> None:
    """Record which path opened Safari this tick (``lock`` or ``remesure``), or ``demand``: the slot
    reserved at tick start for the remesure, so the lock walk does not open it."""
    global _SAFARI_TICK_SLOT
    _SAFARI_TICK_SLOT = consumer


def safari_tick_slot_claimed() -> str | None:
    """Return the tick's Safari consumer, or None if the slot is still free."""
    return _SAFARI_TICK_SLOT


def pace_since_last(cfg: Config | None, user: str | None) -> None:
    """instagrapi delay_range: wait until [lo,hi] seconds have passed since THIS user's last XHR.

    First request has no wait. Shared clock (cooldown last_request_at + process monotonic)
    so opening a new IgWebSession cannot start a burst."""
    src = cfg if cfg is not None else Config()
    delay = src.hashtag_scrape_delay
    if not delay:
        return
    key = user or ""
    elapsed = None
    last_m = _LAST_REQUEST_MONO.get(key)
    if last_m is not None:
        elapsed = time.monotonic() - last_m
    elif cfg is not None and user:
        from fanops.hashtag_scrape_policy import _account_rec, _load_cooldown_blob
        from fanops.timeutil import parse_iso

        raw = _account_rec(_load_cooldown_blob(cfg), user).get("last_request_at")
        if isinstance(raw, str) and raw:
            try:
                last = parse_iso(raw)
            except (ValueError, TypeError):
                last = None
            if last is not None:
                if last.tzinfo is None:
                    last = last.replace(tzinfo=UTC)
                elapsed = (datetime.now(UTC) - last).total_seconds()
    if elapsed is None:
        return
    lo, hi = float(delay[0]), float(delay[-1])
    need = lo if hi <= lo else random.uniform(lo, hi)
    wait = need - elapsed
    if wait > 0:
        time.sleep(wait)


def safari_logged_in(user: str) -> bool:
    """True when THIS account's Safari Instagram tab is not a login wall.

    sessionid is HttpOnly — document.cookie cannot see it. Do not call
    /api/v1/tags/... here; that private-API probe ran once per unfinished
    source and is what Instagram treated as a session kill. A dead session
    still on instagram.com/ fails on the first real tag XHR."""
    from fanops.ig_hashtag_scrape import safari_eval

    try:
        raw = safari_eval(
            "(function(){"
            "var u=location.href||'';"
            "if(u.indexOf('accounts/login')>=0)return 'login';"
            'if(document.querySelector(\'input[name="username"], input[name="password"]\'))'
            "return 'login';"
            "return 'ok';"
            "})()",
            user,
        )
    except (ScrapeUnavailable, RuntimeError, OSError, TimeoutError):
        return False
    return (raw or "").strip() == "ok"


def _body_stop(payload: dict) -> BaseException | None:
    """instagrapi stop classes from Instagram JSON. HTTP 200 still carries these.

    Generic `status: fail` (missing tag) is not a freeze — only named anti-abuse signals.
    """
    if not isinstance(payload, dict):
        return None
    msg = str(payload.get("message") or "")
    err = str(payload.get("error_type") or payload.get("error_title") or "")
    challenge = payload.get("challenge") if isinstance(payload.get("challenge"), dict) else {}
    blob = " ".join(
        (
            msg,
            err,
            str(payload.get("feedback_message") or ""),
            str(payload.get("feedback_title") or ""),
            str(payload.get("checkpoint_url") or ""),
            str(challenge.get("url") or ""),
        )
    ).lower()
    if (
        payload.get("require_login") is True
        or payload.get("login_required") is True
        or payload.get("logout_reason") is not None
        or "login_required" in blob
    ):
        return LoginRequired("web login_required")
    if (
        payload.get("two_factor_info")
        or "checkpoint" in blob
        or "challenge_required" in blob
        or payload.get("checkpoint_url")
        or challenge.get("url")
    ):
        return ChallengeRequired("web checkpoint")
    if payload.get("feedback_required") or payload.get("spam") is True or "feedback_required" in blob:
        return FeedbackRequired("web feedback_required")
    if "please wait" in blob or "few minutes" in blob or "please_wait" in blob:
        return PleaseWaitFewMinutes("web please_wait")
    if err.lower() == "rate_limit_error" or "rate_limit" in blob:
        return RateLimitError("web rate_limit")
    if err.lower() == "sentry_block" or "sentry_block" in blob:
        return SentryBlock("web sentry_block")
    return None


def _text_stop(text: str) -> BaseException:
    """Tag XHR that is not JSON is a wall (empty / garbage / an HTML page), not a missing tag. It is never a
    login and never a checkpoint: Instagram says those only by redirecting to /accounts/login or /challenge/, or in
    JSON (`_body_stop`). Its pages carry those words in inline script, so a word match froze logged-in accounts."""
    blob = (text or "").lower()
    if "feedback_required" in blob:
        return FeedbackRequired("web html feedback")
    if "please wait" in blob or "few minutes" in blob or "rate_limit" in blob:
        return PleaseWaitFewMinutes("web text wait")
    return WebThrottled("web non-json")


def safari_xhr(method: str, url: str, body: str | None = None, user: str | None = None) -> str:
    """AppleScript XHR only. No delay, no charge. Callers go through safari_fetch."""
    from fanops.ig_hashtag_scrape import safari_eval

    headers = [
        f"xhr.setRequestHeader('X-IG-App-ID', {_WEB_APP_ID!r});",
        "xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');",
        "var m = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);",
        "if (m) xhr.setRequestHeader('X-CSRFToken', m[1]);",
        "var c = sessionStorage.getItem('www-claim-v2');",
        "xhr.setRequestHeader('X-IG-WWW-Claim', c || '0');",
    ]
    if method == "POST":
        headers.append("xhr.setRequestHeader('Content-Type', 'application/x-www-form-urlencoded');")
    send = json.dumps(body) if body is not None else "null"
    expr = (
        "(function(){"
        "var xhr=new XMLHttpRequest();"
        f"xhr.open({json.dumps(method)}, {json.dumps(url)}, false);" + "".join(headers) + f"xhr.send({send});"
        "return JSON.stringify({status:xhr.status,url:xhr.responseURL||'',text:xhr.responseText||''});"
        "})()"
    )
    try:
        return safari_eval(expr, user)
    except (OSError, TimeoutError, RuntimeError) as exc:
        raise ScrapeUnavailable("safari scrape not ready — run fanops hashtags scrape-login") from exc


def _gate(cfg: Config | None, user: str | None, now: datetime) -> None:
    """Every Instagram web request (`safari_fetch`, `safari_keyword`) passes this before it is sent."""
    from fanops.hashtag_scrape_policy import _day_room, scrape_user_blocked

    if cfg is not None and user:
        # scrape_user_blocked includes day-budget exhaustion (HT3); _day_room is belt-and-suspenders.
        if scrape_user_blocked(cfg, user, now):
            raise ScrapeUnavailable("scrape account frozen or day budget exhausted")
        if _day_room(cfg, user, now) <= 0:
            raise ScrapeUnavailable("scrape day budget exhausted")


def safari_fetch(
    method: str, url: str, body: str | None = None, user: str | None = None, cfg: Config | None = None
) -> dict:
    """THE Instagram web request. Delay, count, freeze, then XHR. No bypass."""
    from fanops.hashtag_scrape_policy import _charge_scrape_user

    now = datetime.now(UTC)
    _gate(cfg, user, now)
    pace_since_last(cfg, user)
    raw = safari_xhr(method, url, body, user=user)
    _LAST_REQUEST_MONO[user or ""] = time.monotonic()
    stop_exc: BaseException | None = None
    status = None
    loc = ""
    try:
        wrapped = json.loads(raw)
    except json.JSONDecodeError as exc:
        stop_exc = WebThrottled("web wrapper")
        if cfg is not None and user:
            _charge_scrape_user(cfg, user, 1, now=now, stop_exc=stop_exc)
        raise stop_exc from exc
    if not isinstance(wrapped, dict):
        stop_exc = WebThrottled("web wrapper")
        if cfg is not None and user:
            _charge_scrape_user(cfg, user, 1, now=now, stop_exc=stop_exc)
        raise stop_exc
    status = wrapped.get("status")
    loc = str(wrapped.get("url") or "")
    text = str(wrapped.get("text") or "")
    payload: dict | None = None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        payload = None
    if "/accounts/login" in loc:
        stop_exc = LoginRequired(f"web {status or 'login'}")
    elif "/challenge/" in loc:
        stop_exc = ChallengeRequired(f"web {status or 'challenge'}")
    elif status == 404 and payload is None:
        stop_exc = EndpointGone(f"web 404 {urlsplit(url).path}")
    elif status == 429:
        stop_exc = WebThrottled("web 429")
    elif payload is not None:
        stop_exc = _body_stop(payload)
        if stop_exc is None and status is not None:
            try:
                if int(status) >= 400:
                    stop_exc = WebThrottled(f"web {status}")
            except (TypeError, ValueError):
                pass
    else:
        stop_exc = _text_stop(text)
    if cfg is not None and user:
        freeze = stop_exc if stop_exc is not None and scrape_session_dead(stop_exc) else None
        _charge_scrape_user(cfg, user, 1, now=now, stop_exc=freeze)
    if stop_exc is not None:
        raise stop_exc
    if payload is None:
        raise WebThrottled("web non-json")
    return payload


# Instagram's keyword-search page asks its own GraphQL query; FanOps never builds that request (a hand-built one is
# refused, error 1357054: it needs Instagram's rotating form fields and headers). The hook only records the answer.
_KEYWORD_QUERY = "PolarisKeywordSearchExplorePageRelayQuery"
_KEYWORD_WAIT_S = 10.0  # live: the answer lands in about 3 s
_KEYWORD_POLL_S = 0.5
_FB_GUARD = "for (;;);"  # Facebook's JSON-hijack prefix on an error body


def _keyword_open_js(query: str) -> str:
    """Install the recorder once per page (`window.__fkw`, keyed by the query's `variables.query`), drop any old
    answer for `query`, then route Instagram's own app to the keyword page so it sends the query."""
    q = json.dumps(query)
    return (
        "(function(){"
        "if(!window.__fkw){window.__fkw={};var send=XMLHttpRequest.prototype.send;"
        "XMLHttpRequest.prototype.send=function(b){try{var t=b==null?'':String(b);"
        "if(t.indexOf('fb_api_req_friendly_name=" + _KEYWORD_QUERY + "')>=0){"
        "var k=JSON.parse(new URLSearchParams(t).get('variables')||'{}').query,x=this;"
        "x.addEventListener('loadend',function(){"
        "window.__fkw[k]={status:x.status,url:x.responseURL||'',text:x.responseText||''};});}"
        "}catch(e){}return send.apply(this,arguments);};}"
        "delete window.__fkw[" + q + "];"
        "history.pushState({},'','/explore/search/keyword/?q='+encodeURIComponent(" + q + "));"
        "dispatchEvent(new PopStateEvent('popstate',{state:{}}));"
        "return 'ok';})()"
    )


def _keyword_read_js(query: str) -> str:
    return "(function(){var r=window.__fkw&&window.__fkw[" + json.dumps(query) + "];return r?JSON.stringify(r):'';})()"


def _keyword_answer(raw: str) -> tuple[BaseException | None, list[dict]]:
    """(stop, items) for one recorded answer. Login and checkpoint are Instagram's redirects or JSON
    `require_login` (`_body_stop`); a `for (;;);` error body, a non-JSON body, an HTTP error, a missing result and
    no answer at all ride the throttle ladder. Items are `data.xdt_fbsearch__top_serp_graphql.edges[].node.items[]`."""
    if not raw:
        return WebThrottled("keyword no response"), []
    try:
        wrapped = json.loads(raw)
    except json.JSONDecodeError:
        wrapped = None
    if not isinstance(wrapped, dict):
        return WebThrottled("web wrapper"), []
    status = wrapped.get("status")
    loc = str(wrapped.get("url") or "")
    text = str(wrapped.get("text") or "")
    if "/accounts/login" in loc:
        return LoginRequired(f"keyword {status or 'login'}"), []
    if "/challenge/" in loc:
        return ChallengeRequired(f"keyword {status or 'challenge'}"), []
    if text.startswith(_FB_GUARD):
        try:
            err = json.loads(text[len(_FB_GUARD) :]).get("error")
        except (json.JSONDecodeError, AttributeError):
            err = None
        return WebThrottled(f"keyword error {err}"), []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return _text_stop(text), []
    if not isinstance(payload, dict):
        return WebThrottled("web non-json"), []
    stop = _body_stop(payload)
    if stop is not None:
        return stop, []
    if isinstance(status, int) and status >= 400:
        return WebThrottled(f"web {status}"), []
    data = payload.get("data")
    serp = data.get("xdt_fbsearch__top_serp_graphql") if isinstance(data, dict) else None
    if not isinstance(serp, dict):
        return WebThrottled("keyword no result"), []
    items: list[dict] = []
    for edge in serp.get("edges") or []:
        node = edge.get("node") if isinstance(edge, dict) else None
        found = (node.get("items") if isinstance(node, dict) else None) or []
        items.extend(item for item in found if isinstance(item, dict))
    return None, items


def safari_keyword(query: str, user: str | None = None, cfg: Config | None = None) -> list[dict]:
    """THE Instagram keyword search ('#tag'), in THIS account's tab: Instagram's own client sends the query and
    the recorder keeps its answer, read back for up to `_KEYWORD_WAIT_S`. Returns the result items; [] when the
    search found none. Same gate, pace, one charge per query, and stop classes as `safari_fetch`. No bypass."""
    from fanops.hashtag_scrape_policy import _charge_scrape_user
    from fanops.ig_hashtag_scrape import safari_eval

    now = datetime.now(UTC)
    _gate(cfg, user, now)
    pace_since_last(cfg, user)
    try:
        safari_eval(_keyword_open_js(query), user)
        _LAST_REQUEST_MONO[user or ""] = time.monotonic()
        deadline = time.monotonic() + _KEYWORD_WAIT_S
        raw = safari_eval(_keyword_read_js(query), user)
        while not raw and time.monotonic() < deadline:
            time.sleep(_KEYWORD_POLL_S)
            raw = safari_eval(_keyword_read_js(query), user)
    except (OSError, TimeoutError, RuntimeError) as exc:
        raise ScrapeUnavailable("safari scrape not ready — run fanops hashtags scrape-login") from exc
    stop_exc, items = _keyword_answer(raw)
    if cfg is not None and user:
        freeze = stop_exc if stop_exc is not None and scrape_session_dead(stop_exc) else None
        _charge_scrape_user(cfg, user, 1, now=now, stop_exc=freeze)
    if stop_exc is not None:
        raise stop_exc
    return items
