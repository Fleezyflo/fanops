# src/fanops/meta_graph.py
"""A thin, READ-ONLY Meta Graph client: the check of the token, and the measuring of Instagram's hashtags
(`hashtag_refresh`: `recently_searched`, `resolve_hashtag`, `top_reel_likes`). Never on the publish path.
Design rules:

  Hashtag LOOKUPS never swallow Meta's answer. Throttle codes (4/17/32/613) raise `GraphThrottled`
  after backoff. code 18 / subcode 2207034 raises `GraphQuotaExhausted` (Hashtag Search unique-ID
  quota — durable, not a throttle, not retried). Any other Meta error object raises `GraphRefused`.
  Transport failure raises `GraphUnreachable`. `resolve_hashtag` returns None ONLY when Meta answered
  HTTP 200 with an empty match list — that is the unambiguous "no such hashtag". The token is sent as
  the Graph `access_token` param and is NEVER logged/echoed (METRICS_CLIENT_AUTH_DISCIPLINE — mirrors
  post/metrics.py).

  This module does not meter a local allowance (a previous hard-capped local meter was deleted for
  cause — it starved the store while Meta was still serving searches). Meta itself names the hashtags that
  count now (`recently_searched`), and its own 18/2207034 is classified here so callers stop
  instead of hammering. Throttle codes are absorbed with a jittered backoff and, if they persist, end
  the pass with whatever evidence accrued.

  The hashtag REACH datum is Meta's own `like_count`, taken verbatim off one `top_media` item. Probed
  live 2026-07-26: the IG Hashtag node serves only `id` and `name` — `media_count` answers
  "(#100) Tried accessing nonexisting field" — so post volume is genuinely unavailable, and the earlier
  likes+comments SUM was a number we invented rather than one the platform published."""

from __future__ import annotations

from datetime import datetime, timedelta

import requests

from fanops.config import Config
from fanops.errors import redact
from fanops.hashtags import _num, norm_tag


class GraphThrottled(Exception):
    """Meta answered with a THROTTLE code and kept answering with one after the backoff ladder. The
    caller ends its pass and keeps the evidence it already accrued. Distinct from quota exhaustion."""


class GraphQuotaExhausted(Exception):
    """Meta Hashtag Search unique-ID quota: code 18 / subcode 2207034. Durable — not a throttle.
    Do not retry this tick."""

    def __init__(self, path: str, *, code=None, subcode=None, type=None, message: str = ""):
        self.path = path
        self.code = code if isinstance(code, int) and not isinstance(code, bool) else None
        self.subcode = subcode if isinstance(subcode, int) and not isinstance(subcode, bool) else None
        self.type = type if isinstance(type, str) else None
        self.message = (message or "")[:160]
        super().__init__(
            f"Meta hashtag quota {path}: code={self.code} subcode={self.subcode} type={self.type} msg={self.message}"
        )


class GraphListsNoReels(Exception):
    """Meta's list for a hashtag holds photos and carousels alone. That says nothing about its Reels: Meta lists them
    from 16 February 2027 on (reference/ig-hashtag/top-media)."""


class GraphRefused(Exception):
    """Meta answered with a non-throttle, non-quota error object. Carries Meta's own fields so a
    caller can tell 'refused' from 'no such hashtag' — never collapse either into a bare None."""

    def __init__(self, path: str, *, code=None, subcode=None, type=None, message: str = ""):
        self.path = path
        self.code = code if isinstance(code, int) and not isinstance(code, bool) else None
        self.subcode = subcode if isinstance(subcode, int) and not isinstance(subcode, bool) else None
        self.type = type if isinstance(type, str) else None
        self.message = (message or "")[:160]  # never carry a long body / token echo
        super().__init__(
            f"Meta refused {path}: code={self.code} subcode={self.subcode} type={self.type} msg={self.message}"
        )


class GraphUnreachable(Exception):
    """The request never reached Meta (transport / non-JSON). Carries a short reason; never the token."""

    def __init__(self, path: str, *, reason: str = ""):
        self.path = path
        self.reason = (reason or "")[:160]
        super().__init__(f"Meta unreachable {path}: {self.reason}")


_THROTTLE_CODES = frozenset({4, 17, 32, 613})  # Meta's own rate-limit codes: app / user / page / custom
_QUOTA_CODE = 18  # Hashtag Search unique-ID quota (with _QUOTA_SUBCODE)
_QUOTA_SUBCODE = 2207034
_MAX_RL_RETRIES = 3  # total attempts = retries + 1 (mirrors llm.py's ladder)
_RL_BASE_DELAY = 2.0  # seconds; doubled per attempt + jittered


def _error_code(body) -> int | None:
    """Meta's numeric error code from a response body, or None when the body carries no error object."""
    if not isinstance(body, dict):
        return None
    err = body.get("error")
    code = err.get("code") if isinstance(err, dict) else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _error_subcode(body) -> int | None:
    """Meta's numeric error_subcode from a response body, or None when absent."""
    if not isinstance(body, dict):
        return None
    err = body.get("error")
    sc = err.get("error_subcode") if isinstance(err, dict) else None
    return sc if isinstance(sc, int) and not isinstance(sc, bool) else None


def _is_hashtag_quota(body) -> bool:
    """True iff Meta named the Hashtag Search unique-ID quota (code 18 / subcode 2207034)."""
    return _error_code(body) == _QUOTA_CODE and _error_subcode(body) == _QUOTA_SUBCODE


def _refused_from_body(path: str, body) -> GraphRefused:
    """Build GraphRefused from Meta's error object (or an empty shell when the body carried none)."""
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict):
        return GraphRefused(path)
    msg = err.get("message")
    typ = err.get("type")
    return GraphRefused(
        path,
        code=err.get("code"),
        subcode=err.get("error_subcode"),
        type=typ if isinstance(typ, str) else None,
        message=msg if isinstance(msg, str) else "",
    )


def _quota_from_body(path: str, body) -> GraphQuotaExhausted:
    """Build GraphQuotaExhausted from Meta's 18/2207034 error object."""
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict):
        return GraphQuotaExhausted(path, code=_QUOTA_CODE, subcode=_QUOTA_SUBCODE)
    msg = err.get("message")
    typ = err.get("type")
    return GraphQuotaExhausted(
        path,
        code=err.get("code"),
        subcode=err.get("error_subcode"),
        type=typ if isinstance(typ, str) else None,
        message=msg if isinstance(msg, str) else "",
    )


def _hashtag_get(cfg: Config, path: str, params: dict):
    """One hashtag-endpoint GET, with Meta's own refusals as the only control loop.

    Returns the parsed body on HTTP 200. Raises GraphThrottled when a throttle code survives the
    jittered-backoff ladder (end the pass). Raises GraphQuotaExhausted for code 18 / subcode 2207034
    (no retry). Raises GraphRefused for any other Meta error object — the caller MUST see Meta's
    code/subcode/message. Raises GraphUnreachable on transport / non-JSON. The token rides the
    `access_token` param and never enters a logged or exception string."""
    delay = _RL_BASE_DELAY
    for attempt in range(_MAX_RL_RETRIES + 1):
        try:
            resp = cfg.host.http.get(
                f"{cfg.settings.META_GRAPH_URL}/{path}",
                params={**params, "access_token": cfg.settings.META_GRAPH_TOKEN},
                timeout=20,
            )
        except requests.exceptions.RequestException as exc:  # its text carries the URL, access_token included
            raise GraphUnreachable(
                path, reason=redact(f"{type(exc).__name__}: {exc}", cfg.settings.META_GRAPH_TOKEN)
            ) from None
        if getattr(resp, "status_code", None) == 200:
            try:
                body = resp.json()
            except ValueError as exc:
                raise GraphUnreachable(path, reason=f"non_json: {exc}") from exc
            if not isinstance(body, dict):
                raise GraphUnreachable(path, reason="non_object_body")
            return body
        try:
            body = resp.json()
        except (ValueError, AttributeError):
            body = None
        if _is_hashtag_quota(body):
            raise _quota_from_body(path, body)  # durable quota — never the retry ladder
        if _error_code(body) not in _THROTTLE_CODES:
            raise _refused_from_body(path, body)  # Meta's own words — never swallow to None
        if attempt < _MAX_RL_RETRIES:
            cfg.host.sleep(delay + cfg.host.jitter(0, delay))  # jitter so retries don't land in lockstep
            delay *= 2
    raise GraphThrottled(f"Meta throttled {path} after {_MAX_RL_RETRIES} retries")


def recently_searched(cfg: Config) -> dict[str, str]:
    """The hashtags that count now, {'#tag': its id}: Meta answers for 30 different ones in any seven days, and asking
    again about one of these neither counts nor prolongs its week. Raises what `_hashtag_get` raises."""
    path = f"{cfg.settings.META_IG_USER_ID}/recently_searched_hashtags"
    body = _hashtag_get(cfg, path, {"fields": "id,name", "limit": "30"})
    return {norm_tag(row["name"]): row["id"] for row in body.get("data") or [] if row.get("name")}


def resolve_hashtag(cfg: Config, tag: str) -> str | None:
    """Resolve '#tag' to its Graph hashtag-node id via ig_hashtag_search (`q` carries no leading '#').

    Returns None ONLY when Meta answered and there is no such hashtag (HTTP 200, empty `data`).
    Raises GraphQuotaExhausted / GraphRefused / GraphUnreachable / GraphThrottled for every other
    failure — a bare None must never mean "Meta errored" or "the socket dropped".

    Meta permissions (docs/instagram-platform/.../hashtag-search): instagram_basic is REQUIRED but NOT
    sufficient on its own — the separate 'Instagram Public Content Access' FEATURE (its OWN App Review
    submission, distinct from the permission) is ALSO mandatory. An operator granting only instagram_basic
    hits an opaque rejection; the missing piece is that App Review feature, not another scope."""
    query = {"user_id": cfg.settings.META_IG_USER_ID, "q": norm_tag(tag).lstrip("#")}
    data = _hashtag_get(cfg, "ig_hashtag_search", query).get("data")
    return data[0]["id"] if data else None


_REEL_DAYS = 7  # a Reel older than this is history, not current activity


def _graph_time(raw) -> datetime | None:
    """Meta's `timestamp` ("2026-12-18T10:00:00+0000") as an aware datetime, or None."""
    try:
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S%z") if isinstance(raw, str) else None
    except ValueError:
        return None


def top_reel_likes(cfg: Config, hid: str, *, now: datetime) -> float | None:
    """ONE `{hid}/top_media` fetch -> the highest `like_count` among the items Meta types `REELS` and dates inside
    7 days of `now`, or None. None is no proof that there is no such Reel: the list holds the most popular posts. An
    item with likes hidden carries no `like_count` and is skipped, never read as 0. Raises GraphListsNoReels when there
    is no Reel in the list at all, and what `_hashtag_get` raises."""
    fields = {"user_id": cfg.settings.META_IG_USER_ID, "fields": "like_count,media_product_type,timestamp"}
    listed = _hashtag_get(cfg, f"{hid}/top_media", fields).get("data") or []
    reels = [m for m in listed if m.get("media_product_type") == "REELS"]
    if not reels:
        raise GraphListsNoReels(f"none among {len(listed)} posts")
    cutoff = now - timedelta(days=_REEL_DAYS)
    recent = [m for m in reels if (at := _graph_time(m.get("timestamp"))) is not None and at >= cutoff]
    return max((_num(m.get("like_count")) or 0.0 for m in recent), default=0) or None


def check_graph_token(cfg: Config) -> None:
    """Meta's own word on the CURRENT META_GRAPH_TOKEN: one GET /me, read when asked and never stored (a stored
    verdict outlives the token it judged). Returns when Meta answers; raises GraphRefused (code 190: expired or
    revoked), GraphUnreachable or GraphThrottled, as the hashtag reads do. Spends no Hashtag Search quota."""
    _hashtag_get(cfg, "me", {"fields": "id"})
