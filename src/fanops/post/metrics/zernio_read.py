"""Zernio metrics + status read clients and TikTok oEmbed permalink verification."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import timedelta
from typing import Literal
from urllib.parse import quote

import requests
from requests import Response

from fanops.config import Config
from fanops.errors import ZernioApiError, redact
from fanops.log import get_logger
from fanops.models import NumbersRow, Post, PostStatus, TikTokLeg
from fanops.post.zernio import (
    WRAPS,
    extract_zernio_permalink,
    login_refusal,
    next_cursor,
    zernio_key,
    zernio_platform_post_id,
    zernio_platform_rows,
)
from fanops.shapes import Object, as_object, is_list, is_object, objects
from fanops.text import safe_public_url


def _safe(cfg: Config, text: str) -> str:
    """A body as it may be shown: a page from a proxy can hold the key it was sent."""
    return redact(text, cfg.settings.ZERNIO_API_KEY, limit=200)


def _parsed(text: str) -> object:
    """What the text holds as JSON, or the text itself."""
    try:
        return json.loads(text)
    except ValueError:
        return text


def _reason_in(v: object) -> str | None:
    if isinstance(v, str):
        text = v.strip()
        if text[:1] in ("{", "[") and (inner := _parsed(text)) != text:
            return _reason_in(inner)
        if "    at " in text and len(text) > 200:  # a stack dump: its first line says it
            text = text.split("\n", 1)[0].strip() or text
        return text[:200] or None
    if is_object(v):
        parts = [v[k] for k in ("message", "errorMessage", "error", "reason", "type") if k in v]
        cause = as_object(v.get("cause"))
        parts += [cause.get("failure") or cause, as_object(v.get("applicationFailureInfo")).get("type")]
    else:
        parts = v if is_list(v) else []
    return next((said for part in parts if (said := _reason_in(part))), None)


def poster_fail_reason(*sources: object) -> str | None:
    """Short human reason from a Zernio row. Never a stack dump. Never a secret."""
    return _reason_in(list(sources))


def _json_or_raise(resp: Response, label: str, cfg: Config) -> object:
    # ECC fix #4: a 200 with a non-JSON body (HTML error page from a misconfigured proxy) made
    # resp.json() raise a raw JSONDecodeError that propagated out of pull_metrics and aborted the
    # WHOLE pass — every post lost its metrics. Convert it to a diagnosable ZernioApiError the callers
    # already handle as a per-step failure. requests' JSONDecodeError subclasses ValueError.
    try:
        return resp.json()
    except ValueError as err:
        raise ZernioApiError(f"{label}: non-JSON {resp.status_code} response: {_safe(cfg, resp.text)}") from err


# ---- Zernio metrics + status — the read clients (Zernio API v2, docs/design/zernio-switchover.md). Post metrics come
# from GET /metrics/posts (one row per publication: the workspace sweep, or ?postId= for one post) and a post's state
# from the single-post lookup GET /posts/{id}. Shapes verified live 2026-12-20 with read-only calls; the maps below
# still accept the documented aliases. The ZERNIO_API_KEY rides the Bearer header and is NEVER logged/echoed. ----

# Zernio/TikTok analytics label (case-insensitive) -> the name in `Post.metrics`. Includes TikTok's own field names
# (diggCount=likes, playCount=views, collectCount=saves, shareCount, commentCount). `impressions` is
# DELIBERATELY unmapped (the documented {"impressions":"reach"} mistake that once froze learning — for
# TikTok reach != impressions). Unknown labels are dropped.
_ZERNIO_LABEL_MAP = {
    "likes": "likes",
    "like": "likes",
    "likecount": "likes",
    "like_count": "likes",
    "diggcount": "likes",
    "digg_count": "likes",
    "comments": "comments",
    "comment": "comments",
    "commentcount": "comments",
    "comment_count": "comments",
    "shares": "shares",
    "share": "shares",
    "sharecount": "shares",
    "share_count": "shares",
    "reposts": "shares",
    "saves": "saves",
    "save": "saves",
    "saved": "saves",
    "bookmarks": "saves",
    "favorites": "saves",
    "collectcount": "saves",
    "collect_count": "saves",
    "reach": "reach",
    "reachcount": "reach",
    "accountsreached": "reach",
    "accounts_reached": "reach",
    "views": "views",
    "view": "views",
    "viewcount": "views",
    "view_count": "views",
    "plays": "views",
    "playcount": "views",
    "play_count": "views",
    "videoviews": "views",
    "video_views": "views",
}
_ZERNIO_WRAPS = ("metrics", "insights", "analytics", "stats", "data")
# Recorded beside the counts, never weighted: milliseconds and percent (GET /metrics/catalog, 2026-12-22). Zernio sends
# 0 when the platform shares no watch data, so a 0 is no reading.
_WATCH_KEYS = ("averageWatchTime", "completionRate")


def _zernio_num(v: object) -> float | None:
    """A count, given as it is or as {value|count|total: …}. None for anything else."""
    if is_object(v):
        v = v.get("value", v.get("count", v.get("total")))
    try:
        return float(v) if isinstance(v, (int, float, str)) else None
    except ValueError:
        return None


def _map_zernio_analytics(body: object) -> dict[str, float]:
    """The counts in a FLAT metric dict, a LABELED array, or ONE nesting level under metrics/insights/analytics/stats/data,
    under our names. What is unknown or no number is dropped."""
    if is_object(body):
        if out := _counts(body.items()):
            return out
        inner = next(
            (body[wrap] for wrap in _ZERNIO_WRAPS if is_object(body.get(wrap)) or is_list(body.get(wrap))), None
        )
        return _map_zernio_analytics(inner)
    return _counts((item.get("label") or item.get("metric") or item.get("name"), item) for item in objects(body))


def _counts(said: Iterable[tuple[object, object]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for label, v in said:
        name = str(label or "").strip().lower()
        key = _ZERNIO_LABEL_MAP.get(name)
        if not key or (key in out and name != key):
            continue  # the canonical name wins: v1 sends `shares` AND `reposts`
        if (num := _zernio_num(v)) is not None:
            out[key] = num
    return out


class ZernioMetricsClient:
    """Reads Zernio post metrics with ONE cursor-paged sweep of the workspace
    (GET /metrics/posts?syncStatus=synced from the oldest post's day; one row per publication), not a request per
    post: the per-post reads timed out 300 times a day. Each row is matched to a FanOps post by Zernio's own post id
    (`postId`, the post's submission_id) or by the platform's post id (`platformPostId`, Post.media_id). The second
    key covers posts Zernio did not publish (external posts: Instagram reels published before the account moved to
    Zernio), read once their account is connected in Zernio.

    Emits the {postSubmissionId: <the matched key>, metrics} rows pull_metrics consumes. Only a `synced`
    row counts: a pending or unavailable one reads 0 for every metric, and recording it would zero the post. A null
    metric is no reading and is dropped. No keys -> [] (no network). A refused login raises ZernioAuthError; any other
    failure ends the sweep with the rows already read, logged, and the next pass reads again. Contract:
    Zernio API v2 `getPostMetrics` (docs.zernio.com/v2/metrics/get-post-metrics, Dec 2026)."""

    _PAGE = 100  # the endpoint's maximum `limit`
    _MAX_PAGES = 50  # a bound on the sweep if `hasMore` never clears

    def __init__(self, cfg: Config, *, keys: list[str] | None = None, since: str | None = None) -> None:
        self.cfg = cfg
        self.base = cfg.settings.ZERNIO_API_URL
        self.key = zernio_key(cfg)  # zernio_key raises ZernioAuthError if missing
        self.keys = {k for k in (keys or []) if k}
        self.since = since  # YYYY-MM-DD, the oldest post's day; None -> Zernio's 90 days

    def _page(self, cursor: str | None) -> Object:
        params: Object = {"syncStatus": "synced", "limit": self._PAGE}  # every profile: v2 requires syncStatus=synced
        if self.since:
            params["fromDate"] = self.since
        if cursor:
            params["cursor"] = cursor
        resp = _zernio_http_get(self.cfg, f"{self.base}/metrics/posts", params=params)
        if (refusal := login_refusal(resp, "post metrics")) is not None:
            raise refusal
        if resp.status_code >= 300:
            raise ZernioApiError(f"zernio post metrics {resp.status_code}: {_safe(self.cfg, resp.text)}")
        body = as_object(_json_or_raise(resp, "zernio post metrics", self.cfg))
        if not is_list(body.get("data")):
            raise ZernioApiError("zernio post metrics: the answer holds no list of posts")
        return body

    def _matched(self, row: Object, seen: set[str]) -> NumbersRow | None:
        if row.get("syncStatus") not in (None, "synced"):
            return None  # reads 0 everywhere until synced: never record it
        key = next(
            (
                k
                for k in (row.get("postId"), row.get("platformPostId"))
                if isinstance(k, str) and k in self.keys and k not in seen
            ),
            None,
        )
        payload = {k: v for k, v in as_object(row.get("metrics")).items() if v is not None}
        if key is None or not (metrics := _map_zernio_analytics(payload)):
            return None
        seen.add(key)
        metrics.update({k: payload[k] for k in _WATCH_KEYS if payload.get(k)})
        return {"postSubmissionId": key, "metrics": metrics}

    def list_posts(self) -> list[NumbersRow]:
        if not self.keys:
            return []
        rows: list[NumbersRow] = []
        seen: set[str] = set()
        cursor: str | None = None
        page = 0
        try:
            while page < self._MAX_PAGES:
                page += 1
                body = self._page(cursor)
                rows += [hit for row in objects(body.get("data")) if (hit := self._matched(row, seen))]
                if (cursor := next_cursor(body.get("pagination"))) is None:
                    break
        except (ZernioApiError, requests.exceptions.RequestException) as e:  # a 401 is FATAL and passes through
            # The rows already read stand (a partial sweep never zeroes a post: an unread post simply has no row,
            # so its prior snapshot survives) and the next pass sweeps again.
            get_logger(self.cfg)("zernio_metrics", "-", "sweep_failed", page=page, read=len(rows), err=str(e)[:120])
        return rows


def zernio_numbers(cfg: Config, posts: list[Post]) -> list[NumbersRow]:
    """What Zernio counts for these posts, one row per post, in one sweep from the oldest post's day. A post that Zernio did
    not publish (a reel from before the account moved there) is found by the platform's own id."""
    keys = [key for p in posts for key in (p.submission_id, p.media_id) if key]
    days = [p.published_at[:10] for p in posts if p.published_at]
    floor = (cfg.host.now() - timedelta(days=365)).date().isoformat()  # Zernio's range is <= 366 days
    since = max(min(days), floor) if days else None
    return ZernioMetricsClient(cfg, keys=keys, since=since).list_posts()


# Zernio post status (GET /posts/{id}) -> reconcile's backend-agnostic status. Case-insensitive. Known
# terminal states -> published/failed; EVERYTHING ELSE (queued/processing/unknown) -> scheduled (parked) so
# reconcile_posts leaves it alone — NEVER guess failed for an unknown state (re-queues a possibly-live post,
# the double-post hazard). The status + permalink keys are INTEGRATION CHECKPOINTS.
ZERNIO_STATE_MAP: dict[str, Literal["published", "failed"]] = {
    "published": "published",
    "posted": "published",
    "live": "published",
    "complete": "published",
    "completed": "published",
    "success": "published",
    "succeeded": "published",
    "done": "published",
    "failed": "failed",
    "error": "failed",
    "errored": "failed",
    "rejected": "failed",
    "cancelled": "failed",
    "canceled": "failed",
}


def zernio_published_at(body: object) -> str | None:
    """When the platform published the post, as its leg says it."""
    return next((v for p in zernio_platform_rows(body) if isinstance(v := p.get("publishedAt"), str)), None)


# An Instagram publish Zernio could not confirm is not a failure: Zernio re-sends it (30 min, 2 h, 6 h) and the
# outcome stays open (docs.zernio.com/platforms/instagram, Dec 2026). Read as failed, the post would turn
# re-queueable and could post twice.
_UNCONFIRMED_PREFIX = "instagram did not confirm"


def _leg_error_text(leg: Object) -> str:
    """A leg's failure text: v2 `error.message`, else v1 `errorMessage`."""
    msg = as_object(leg.get("error")).get("message") or leg.get("errorMessage")
    return msg.strip() if isinstance(msg, str) else ""


def extract_zernio_state(body: object) -> str:
    """The state of a platform's row, else of the post itself."""
    post = as_object(body)
    for node in (*zernio_platform_rows(post), post):
        for key in ("status", "state", "postStatus", "publishStatus"):
            if isinstance(v := node.get(key), str) and v:
                return v
    return next((s for wrap in WRAPS if is_object(post.get(wrap)) and (s := extract_zernio_state(post[wrap]))), "")


# ---- TikTok permalink liveness ------------------------------------------------------------------------
# tiktok_permalink_verdict returns "" only when the URL is proven, else a reason. Two proofs, both fail
# closed: (1) oEmbed author_unique_id / author_url matches expected_username, and embed_product_id, if
# present, equals the URL's /video/<id>. (2) oEmbed 200 with no author (TikTok dropped
# author_unique_id, author_url, and author_name): embed_product_id equals that video id AND the
# GET /metrics/posts?postId= row (v2; v1 platformAnalytics) whose accountId == account_id carries the same id.
# A status-row username is not authorship. verify_tiktok_permalink is `not verdict` and does not pass
# analytics, so oembed_no_author stays False for current callers. A mismatched author and any non-200 do too.
_TIKTOK_OEMBED = "https://www.tiktok.com/oembed"
_TIKTOK_VIDEO_RE = re.compile(r"/video/(\d+)")


def _handle_key(handle: str | None) -> str:
    # normalize a handle for comparison: strip a leading @, lowercase, trim. accounts.json stores "@mark";
    # TikTok oEmbed returns the bare "mark" — normalizing both sides makes the compare exact, case-insensitive.
    return (handle or "").strip().lstrip("@").lower()


def _oembed_author_key(body: Object) -> str | None:
    """The author's username in an oEmbed answer: author_unique_id, else the last part of author_url (…/@mark -> mark)."""
    uid, url = body.get("author_unique_id"), body.get("author_url")
    if isinstance(uid, str) and uid.strip():
        return _handle_key(uid)
    return _handle_key(url.rstrip("/").rsplit("/", 1)[-1]) or None if isinstance(url, str) else None


def _id_str(v: object) -> str | None:
    """An id as its digits: a TikTok video's exceeds 2^53."""
    return str(v).strip() or None if isinstance(v, (int, str)) and not isinstance(v, bool) else None


def _tiktok_video_id(url: object) -> str | None:
    m = _TIKTOK_VIDEO_RE.search(url) if isinstance(url, str) else None
    return m.group(1) if m else None


def _account_id_of(row: Object) -> str | None:
    account = row.get("accountId")
    return _id_str(account.get("_id") if is_object(account) else account)


def _tiktok_row_username(row: Object) -> str | None:
    account, data = as_object(row.get("accountId")), as_object(row.get("platformSpecificData"))
    names = (
        row.get("username"),
        account.get("username"),
        data.get("__usernameSnapshot"),
        data.get("tiktokUsername"),
        account.get("displayName"),
    )
    return next((name.strip() for name in names if isinstance(name, str) and name.strip()), None)


def _is_tiktok(row: Object) -> bool:
    return str(row.get("platform", "")).strip().lower() == "tiktok"


def _tiktok_platform_rows(body: object) -> list[Object]:
    return [row for row in zernio_platform_rows(body) if _is_tiktok(row)]


def _analytics_tiktok_rows(body: object) -> list[Object]:
    """The rows that may prove a video's author: those of the numbers (v2 `data[]`, v1 platformAnalytics). A GET /posts/{id}
    status body carries platforms[] and must not: its username alone is not authorship."""
    post = as_object(body)
    nodes = [post, *(as_object(post.get(wrap)) for wrap in WRAPS)]
    rows = [row for node in nodes for row in objects(node.get("platformAnalytics"))] + objects(post.get("data"))
    return [row for row in rows if _is_tiktok(row)]


def _row_video_id(row: Object) -> str | None:
    links = (row.get(key) for key in ("platformPostUrl", "shareUrl", "postUrl", "url", "permalink"))
    return _id_str(row.get("platformPostId")) or next((vid for u in links if (vid := _tiktok_video_id(u))), None)


def _analytics_video_match(body: object, account_id: str | None, embed_id: str) -> bool | None:
    """True when this account's analytics row is this video. False when that row names a different video.
    None when there is no row for the account (or it carries no video id) — not authorship."""
    want = str(account_id or "").strip()
    if not want or not embed_id:
        return None
    saw_other = False
    for row in _analytics_tiktok_rows(body):
        if _account_id_of(row) != want:
            continue
        vid = _row_video_id(row)
        if not vid:
            continue
        if vid == embed_id:
            return True
        saw_other = True
    return False if saw_other else None


def _tiktok_status_accounts(body: object) -> list[TikTokLeg]:
    """Each TikTok status row's identity. Omitted by get_status when there is no TikTok row."""
    return [
        {
            "accountId": _account_id_of(row),
            "username": _tiktok_row_username(row),
            "platformPostId": _id_str(row.get("platformPostId")),
            "publishedAt": _id_str(row.get("publishedAt")),
        }
        for row in _tiktok_platform_rows(body)
    ]


def zernio_reported_tiktok_username(body: object, integration_id: str | None) -> str | None:
    """TikTok username on a Zernio status or analytics body.

    The row whose accountId._id == integration_id wins. A passed integration_id that matches no row
    returns None — never the sole TikTok row, which can belong to another account. When integration_id
    is None and there is exactly one TikTok row, that row is used (get_status has no post in scope).
    Username order: accountId.username, platformSpecificData.__usernameSnapshot, tiktokUsername,
    accountId.displayName. None when nothing usable is present.

    This is the username verify compares to an oEmbed author. It is not authorship by itself."""
    tt_rows = _tiktok_platform_rows(body)
    if not tt_rows:
        return None
    if integration_id is not None:
        want = str(integration_id).strip()
        if not want:
            return None
        for row in tt_rows:
            if _account_id_of(row) == want:
                return _tiktok_row_username(row)  # exact account; no username -> None, not another row
        return None  # passed id matched nothing — do not bind the sole row
    if len(tt_rows) == 1:
        return _tiktok_row_username(tt_rows[0])
    return None  # >1 row and no id -> can't disambiguate


def tiktok_permalink_verdict(
    cfg: Config,
    url: str | None,
    expected_username: str | None,
    *,
    account_id: str | None = None,
    analytics_body: object = None,
    submission_id: str | None = None,
) -> str:
    """'' when `url` is a live TikTok video this post authored, else a reason string.

    Reasons: bad_url, no_username, oembed_transport, oembed_status:<code>, oembed_no_author,
    video_id_mismatch, author_mismatch.

    Proven when the oEmbed author matches `expected_username` (embed_product_id, if present, must equal
    the URL video id), OR when oEmbed has no author and the analytics row proves it: pass `analytics_body`
    from GET /metrics/posts?postId= (its rows, not the status body) whose accountId ==
    `account_id` and whose video id == embed_product_id == the URL video id. When `analytics_body` is
    omitted and both `account_id` and `submission_id` are set, this fetches that body.
    A present mismatched author is author_mismatch and is never overridden by analytics. A non-200
    (dead video) is oembed_status:<code>.

    Next unit, from `_tiktok_url_confirmed` (do not treat a reason as success):

        from fanops.post.metrics.zernio_read import tiktok_permalink_verdict
        reason = tiktok_permalink_verdict(
            cfg, url, reported_username, account_id=post.account_id, submission_id=sub)
        proven = reason == ""
    """
    ok = safe_public_url(url)
    if not ok:
        return "bad_url"
    want = _handle_key(expected_username)
    if not want:
        return "no_username"
    try:
        resp = cfg.host.http.get(_TIKTOK_OEMBED, params={"url": ok}, timeout=20)
    except requests.exceptions.RequestException:
        return "oembed_transport"
    if resp.status_code != 200:
        return f"oembed_status:{resp.status_code}"
    try:
        body = resp.json()
    except ValueError:
        return "oembed_transport"
    if not is_object(body):
        return "oembed_no_author"
    embed_id = _id_str(body.get("embed_product_id"))
    url_id = _tiktok_video_id(ok)
    if embed_id is not None and embed_id != url_id:
        return "video_id_mismatch"
    got = _oembed_author_key(body)
    if got is not None:
        return "" if got == want else "author_mismatch"
    if embed_id is None or url_id is None:
        return "oembed_no_author"  # no author and no video id to match against analytics
    evidence = analytics_body
    acct = str(account_id).strip() if account_id is not None else ""
    if evidence is None and submission_id and acct:
        evidence = _fetch_zernio_analytics_body(cfg, str(submission_id))
    matched = _analytics_video_match(evidence, acct, embed_id)
    if matched is True:
        return ""
    if matched is False:
        return "video_id_mismatch"
    return "oembed_no_author"


def _fetch_zernio_analytics_body(cfg: Config, submission_id: str) -> object:
    """The shared single-fetch core for the two GET /metrics/posts?postId= fallback readers: returns the parsed body,
    or None on any 401/202/5xx/transport/JSON error (best-effort, FAIL-SOFT). One request; both the permalink
    and the reported-username readers below extract from what it returns, so the fallback never double-fetches."""
    try:
        resp = _zernio_http_get(
            cfg, f"{cfg.settings.ZERNIO_API_URL}/metrics/posts", params={"postId": str(submission_id)}
        )
    except requests.exceptions.RequestException:
        return None
    if resp.status_code != 200:
        return None  # 202 sync-pending / 5xx / 401 -> nothing to extract
    try:
        return resp.json()
    except ValueError:
        return None


def zernio_analytics_url_and_username(
    cfg: Config, submission_id: str, integration_id: str | None
) -> tuple[str | None, str | None]:
    """The url-less-status fallback that reconcile needs: from ONE GET /metrics/posts?postId= fetch return the
    permalink and, where the row carries one, the Zernio-reported tiktok username (keyed by integration_id ==
    post.account_id). v2 metric rows carry no username, so the username comes from the status leg (`username`)
    and this returns None for it. FAIL-SOFT: (None, None) on any error / absent field — the caller then keeps the
    post parked."""
    body = _fetch_zernio_analytics_body(cfg, submission_id)
    if body is None:
        return None, None
    return safe_public_url(extract_zernio_permalink(body)), zernio_reported_tiktok_username(body, integration_id)


def _zernio_http_get(cfg: Config, url: str, *, params: Object | None = None) -> Response:
    """The one authenticated GET of the Zernio readers. No key: ZernioAuthError."""
    return cfg.host.http.get(url, headers={"Authorization": f"Bearer {zernio_key(cfg)}"}, params=params, timeout=30)


def _zernio_extract_list_page(body: object) -> tuple[list[Object], Object]:
    """The posts of a page and what it says about the next one. The posts stand alone, or under one of a few names, there
    perhaps once more under `posts`."""
    if is_list(body):
        return objects(body), {}
    page = as_object(body)
    said = as_object(page.get("pagination")) or as_object(page.get("meta"))
    for key in ("posts", "items", "results", "data"):
        items = page.get(key)
        if is_object(items):
            items = items.get("posts") or items.get("items") or items.get("results")
        if is_list(items):
            return objects(items), said
    return [], said


def _list_bound(day: str | None, *, end: bool) -> str | None:
    """v2 GET /posts takes date-times with seconds and a zone: a bare YYYY-MM-DD widens to its day's first or last second."""
    if not day:
        return None
    if len(day) == 10:
        return f"{day}T23:59:59Z" if end else f"{day}T00:00:00Z"
    return day


def zernio_list_posts(
    cfg: Config,
    *,
    account_id: str,
    date_from: str | None = None,
    date_to: str | None = None,
    status: str = "published",
    cursor: str | None = None,
    limit: int = 50,
) -> tuple[list[Object], Object]:
    """GET /posts list (v2): one account's posts, for the ones that lost their id (`reconcile._find_lost`). Returns
    (posts, pagination) where pagination carries `nextCursor` and `hasMore`: send `nextCursor` back as `cursor` while
    `hasMore` holds. A page can be short or empty while `hasMore` is true."""
    params: Object = {"accountId": account_id, "status": status, "limit": min(int(limit), 100)}
    bounds = {
        "fromDate": _list_bound(date_from, end=False),
        "toDate": _list_bound(date_to, end=True),
        "cursor": cursor,
    }
    params |= {name: value for name, value in bounds.items() if value}
    resp = _zernio_http_get(cfg, f"{cfg.settings.ZERNIO_API_URL}/posts", params=params)
    if (refusal := login_refusal(resp, "posts list")) is not None:
        raise refusal
    if resp.status_code >= 300:
        raise ZernioApiError(f"zernio posts list {resp.status_code}: {_safe(cfg, resp.text)}")
    return _zernio_extract_list_page(_json_or_raise(resp, "zernio posts list", cfg))


class ZernioStatusClient:
    """Reconcile READ for the Zernio backend. GET /posts/{id} -> a per-post status + TikTok permalink.
    Zernio HAS a real single-post lookup, so this is a bound single-post get_status (a bound
    get_status, no date window). Emits the SAME {status, publicUrl} dict reconcile_posts consumes. A refused
    login -> ZernioAuthError; 5xx -> ZernioApiError (per-post-isolated by reconcile_posts -> parked, never
    failed). An unrecognized state -> {"status":"scheduled"} (parked, never guessed failed)."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.base = cfg.settings.ZERNIO_API_URL
        self.key = zernio_key(cfg)  # zernio_key raises ZernioAuthError if missing

    def fetch_body(self, submission_id: str) -> Object:
        """GET /posts/{id} raw body — used when integration-scoped identity checks need platform rows."""
        url = f"{self.base}/posts/{quote(str(submission_id), safe='')}"
        resp = _zernio_http_get(self.cfg, url)
        if (refusal := login_refusal(resp, "post status")) is not None:
            raise refusal
        if resp.status_code >= 300:
            raise ZernioApiError(f"zernio status {resp.status_code}: {_safe(self.cfg, resp.text)}")
        return as_object(_json_or_raise(resp, "zernio status", self.cfg))

    def get_status(self, submission_id: str) -> PostStatus:
        body = self.fetch_body(submission_id)
        status: Literal["published", "failed", "scheduled"] = "scheduled"
        status = ZERNIO_STATE_MAP.get(extract_zernio_state(body).strip().lower(), status)
        if status == "failed" and any(
            _leg_error_text(p).lower().startswith(_UNCONFIRMED_PREFIX) for p in zernio_platform_rows(body)
        ):
            status = "scheduled"  # open outcome: parked, never failed (see _UNCONFIRMED_PREFIX)
        out: PostStatus = {"status": status}
        if status == "failed":
            plat = zernio_platform_rows(body)
            msg = poster_fail_reason(
                body.get("errorMessage"),
                body.get("error"),
                body.get("message"),
                *[p.get(k) for p in plat for k in ("errorMessage", "error", "message")],
            )
            if msg:
                out["errorMessage"] = msg
        if status == "published":
            out["publicUrl"] = extract_zernio_permalink(body) or None
            if at := zernio_published_at(body):
                out["publishedAt"] = at
            platform_id = zernio_platform_post_id(body)
            if platform_id:
                out["releaseId"] = platform_id  # -> Post.media_id at promotion (reconcile._MEDIA_ID_PLATFORMS)
            # integration_id is None here (bound get_status): sole TikTok row only. A multi-row body adds
            # no tiktokUsername; callers disambiguate with tiktokAccounts[].accountId == post.account_id.
            # Key stays absent when no username is derivable, so bodies with no TikTok row keep the old shape.
            uname = zernio_reported_tiktok_username(body, None)
            if uname:
                out["tiktokUsername"] = uname
        accounts = _tiktok_status_accounts(body)
        if accounts:
            out["tiktokAccounts"] = accounts
        return out
