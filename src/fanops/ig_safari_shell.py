"""The requests FanOps makes to Instagram from inside a login's own Safari tab, and what Instagram's answer means.

Every request is spaced from the login's last one, counted against its day, and a refusal holds the login
(`hashtag_scrape_policy`)."""

from __future__ import annotations

import json
from collections.abc import Callable

from fanops.config import Config
from fanops.hashtag_scrape_policy import _account_rec, _charge_scrape_user, _load_cooldown_blob, scrape_user_blocked
from fanops.ig_hashtag_scrape import ScrapeUnavailable, safari_eval
from fanops.timeutil import parse_iso

_WEB_APP_ID = "936619743392459"


class InstagramStop(Exception):
    """Instagram refused the request or gave no usable answer. The class below says which."""


class LoginRequired(InstagramStop):
    """The login is logged out."""


class ChallengeRequired(InstagramStop):
    """Instagram wants the account's owner to confirm something."""


class WebThrottled(InstagramStop):
    """Instagram tells the login to wait: HTTP 429, or one of its messages under HTTP 200."""


class NoAnswer(InstagramStop):
    """Instagram's page gave no result for this one request: nothing in time, or a body that is not the result."""


class NotSent(InstagramStop):
    """Instagram's page never sent the search, so the name is not to blame. It was not ready, or Instagram changed it.
    Counted as a request all the same: only the page's own recorder says that it was none."""


class EndpointGone(InstagramStop):
    """HTTP 404 with an HTML page: Instagram retired the endpoint. Not a logout."""


def pace_since_last(cfg: Config, user: str) -> None:
    """Wait until [lo,hi] seconds have passed since THIS login's last request. Its first one has no wait."""
    shortest, longest = cfg.settings.FANOPS_HASHTAG_SCRAPE_DELAY
    last = _account_rec(_load_cooldown_blob(cfg), user).get("last_request_at")
    if not longest or not last:
        return
    since = max(0.0, (cfg.host.now() - parse_iso(last)).total_seconds())  # never longer, also after a clock change
    wait = cfg.host.jitter(shortest, longest) - since
    if wait > 0:
        cfg.host.sleep(wait)


def safari_logged_in(cfg: Config, user: str) -> bool:
    """True when THIS account's Safari Instagram tab is not a login wall.

    sessionid is HttpOnly — document.cookie cannot see it. Do not call
    /api/v1/tags/... here; that private-API probe ran once per unfinished
    source and is what Instagram treated as a session kill. A dead session
    still on instagram.com/ fails on the first real request."""
    script = (
        "(function(){"
        "var u=location.href||'';"
        "if(u.indexOf('accounts/login')>=0)return 'login';"
        'if(document.querySelector(\'input[name="username"], input[name="password"]\'))'
        "return 'login';"
        "return 'ok';"
        "})()"
    )
    try:
        return safari_eval(cfg, script, user) == "ok"
    except (ScrapeUnavailable, RuntimeError):
        return False


def _body_stop(payload: dict) -> InstagramStop | None:
    """The refusal in Instagram's JSON, which HTTP 200 carries too. A plain `status: fail` is none."""
    challenge = payload.get("challenge")
    confirm_at = payload.get("checkpoint_url") or (challenge.get("url") if isinstance(challenge, dict) else None)
    said = ("message", "error_type", "error_title", "feedback_message", "feedback_title")
    blob = " ".join(str(v or "") for v in (*(payload.get(k) for k in said), confirm_at)).lower()
    if (
        payload.get("require_login") is True
        or payload.get("login_required") is True
        or payload.get("logout_reason") is not None
        or "login_required" in blob
    ):
        return LoginRequired("login_required")
    if payload.get("two_factor_info") or confirm_at or "checkpoint" in blob or "challenge_required" in blob:
        return ChallengeRequired("checkpoint")
    if payload.get("feedback_required") or payload.get("spam") is True or "feedback_required" in blob:
        return WebThrottled("feedback_required")
    if "please wait" in blob or "few minutes" in blob or "please_wait" in blob:
        return WebThrottled("please wait a few minutes")
    for word in ("rate_limit", "sentry_block"):
        if word in blob:
            return WebThrottled(word)
    return None


def _object(text: str) -> dict | None:
    try:
        said = json.loads(text)
    except ValueError:
        return None
    return said if isinstance(said, dict) else None


_FB_GUARD = "for (;;);"  # Facebook's JSON-hijack prefix on an error body


def _answer(raw: str) -> dict:
    """Instagram's JSON in one recorded `{status, url, text}`, or the stop it means.

    Login and checkpoint are Instagram's own signals alone: a redirect to /accounts/login or /challenge/, or its JSON.
    Its pages carry both words in inline script, so a word match on a page once held logged-in accounts."""
    seen = _object(raw)
    if not seen:
        raise NoAnswer("unreadable response" if raw and seen is None else "no response")
    status, url, text = seen.get("status"), str(seen.get("url") or ""), str(seen.get("text") or "")
    if "/accounts/login" in url:
        raise LoginRequired(f"web {status}")
    if "/challenge/" in url:
        raise ChallengeRequired(f"web {status}")
    if status == 429:
        raise WebThrottled("web 429")
    if text.startswith(_FB_GUARD):
        raise NoAnswer(f"error {(_object(text.removeprefix(_FB_GUARD)) or {}).get('error')}")
    body = _object(text)
    if body is None:
        if status == 404:
            raise EndpointGone("web 404")
        page = text.lower()
        if any(word in page for word in ("feedback_required", "please wait", "few minutes", "rate_limit")):
            raise WebThrottled("a page that says to wait")
        raise NoAnswer(f"web {status}, no JSON")
    if stop := _body_stop(body):
        raise stop
    if isinstance(status, int) and status >= 400:
        raise WebThrottled(f"web {status}")
    return body


def _request[T](cfg: Config, user: str, send: Callable[[], str], read: Callable[[str], T]) -> T:
    """THE way to Instagram from a login's tab: refused while the login has to wait, spaced, counted, and a stop holds
    the login. No bypass."""
    if scrape_user_blocked(cfg, user, cfg.host.now()):
        raise ScrapeUnavailable("scrape account frozen or day budget exhausted")
    pace_since_last(cfg, user)
    try:
        raw = send()
    except RuntimeError as exc:
        raise ScrapeUnavailable(f"safari scrape not ready — run fanops hashtags scrape-login ({exc})") from exc
    try:
        result = read(raw)
    except InstagramStop as stop:
        _charge_scrape_user(cfg, user, stop)
        raise
    _charge_scrape_user(cfg, user)
    return result


def safari_fetch(cfg: Config, user: str, method: str, url: str, body: str | None = None) -> dict:
    """One request to Instagram's web API, as its own page sends it. It needs the page's X-IG-WWW-Claim: without it a
    live login is answered `login_required`."""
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
    script = (
        "(function(){"
        "var xhr=new XMLHttpRequest();"
        f"xhr.open({json.dumps(method)}, {json.dumps(url)}, false);"
        + "".join(headers)
        + f"xhr.send({json.dumps(body)});"
        "return JSON.stringify({status:xhr.status,url:xhr.responseURL||'',text:xhr.responseText||''});"
        "})()"
    )
    return _request(cfg, user, lambda: safari_eval(cfg, script, user), _answer)


# Instagram's keyword-search page asks its own GraphQL query; FanOps never builds that request (a hand-built one is
# refused, error 1357054: it needs Instagram's rotating form fields and headers). The hook only records the answer.
_KEYWORD_QUERY = "PolarisKeywordSearchExplorePageRelayQuery"
_KEYWORD_WAIT_S = 10.0  # live: the answer lands in about 3 s
_KEYWORD_POLL_S = 0.5


def _keyword_open_js(query: str) -> str:
    """Install the recorder once per page (`window.__fkw`, keyed by the query's `variables.query`: {} once it is sent,
    then its answer), drop any old answer for `query`, then route Instagram's own app to the keyword page so it sends
    the query."""
    q = json.dumps(query)
    return (
        "(function(){"
        "if(!window.__fkw){window.__fkw={};var send=XMLHttpRequest.prototype.send;"
        "XMLHttpRequest.prototype.send=function(b){try{var t=b==null?'':String(b);"
        "if(t.indexOf('fb_api_req_friendly_name=" + _KEYWORD_QUERY + "')>=0){"
        "var k=JSON.parse(new URLSearchParams(t).get('variables')||'{}').query,x=this;window.__fkw[k]={};"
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


def _found(raw: str) -> list[dict]:
    """The items in a search's answer: `data.xdt_fbsearch__top_serp_graphql.edges[].node.items[]`."""
    if not raw:
        raise NotSent("Instagram's page did not send the search")
    answer = _answer(raw)
    try:
        edges = answer["data"]["xdt_fbsearch__top_serp_graphql"]["edges"] or []
        groups = [(edge["node"] or {}).get("items") or [] for edge in edges]
    except (KeyError, TypeError, AttributeError) as exc:
        raise NoAnswer("no search result in the answer") from exc
    return [item for group in groups for item in group if isinstance(item, dict)]


def safari_keyword(cfg: Config, user: str, query: str) -> list[dict]:
    """Instagram's own search for `query` ('#tag') in THIS account's tab: Instagram's page sends the query, the recorder
    keeps its answer, and it is read back for up to `_KEYWORD_WAIT_S`. [] when the search found nothing."""

    def send() -> str:
        safari_eval(cfg, _keyword_open_js(query), user)
        deadline = cfg.host.monotonic() + _KEYWORD_WAIT_S
        while True:
            raw = safari_eval(cfg, _keyword_read_js(query), user)
            if raw not in ("", "{}") or cfg.host.monotonic() >= deadline:
                return raw
            cfg.host.sleep(_KEYWORD_POLL_S)

    return _request(cfg, user, send, _found)
