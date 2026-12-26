"""What Zernio says of our posts: their state, their numbers, and whether TikTok shows them as ours."""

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
from fanops.models import NumbersRow, Post, PostStatus, TikTokLeg, canonical_handle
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
    """Why a post failed, from its row, in a few words."""
    return _reason_in(list(sources))


def _json_or_raise(resp: Response, label: str, cfg: Config) -> object:
    # An answer that is no JSON, such as the page of a proxy, is an error of Zernio's like any other.
    try:
        return resp.json()
    except ValueError as err:
        raise ZernioApiError(f"{label}: non-JSON {resp.status_code} response: {_safe(cfg, resp.text)}") from err


# The shapes were read from the live API (v2, `docs/design/zernio-switchover.md`). The names of the version before it
# are read as well.

# Zernio's and TikTok's words for a count -> its name in `Post.metrics`. `impressions` is left out on purpose, since it
# is not reach. Unknown words are dropped.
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
            continue  # two words name one count, and our own name wins
        if (num := _zernio_num(v)) is not None:
            out[key] = num
    return out


class ZernioMetricsClient:
    """The numbers of the posts, in one sweep over GET /metrics/posts, page by page
    (docs.zernio.com/v2/metrics/get-post-metrics). A row belongs to the post that has its `postId` as `submission_id`
    or its `platformPostId` as `media_id`. By the second an Instagram post is found that Zernio did not publish.

    A row counts once Zernio has it `synced`: before that all its numbers are 0. A refused login raises
    ZernioAuthError. Any other failure is logged and ends the sweep with the rows read so far, and a post without a
    row keeps its last numbers."""

    _PAGE = 100  # the most that Zernio gives at once
    _MAX_PAGES = 50  # a bound, should `hasMore` never end

    def __init__(self, cfg: Config, *, keys: list[str] | None = None, since: str | None = None) -> None:
        self.cfg = cfg
        self.base = cfg.settings.ZERNIO_API_URL
        self.key = zernio_key(cfg)
        self.keys = {k for k in (keys or []) if k}
        self.since = since  # a day, YYYY-MM-DD. None: Zernio's own 90 days

    def _page(self, cursor: str | None) -> Object:
        params: Object = {"syncStatus": "synced", "limit": self._PAGE}  # Zernio requires `syncStatus`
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
            return None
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
        except (ZernioApiError, requests.exceptions.RequestException) as e:  # a refused login passes through
            get_logger(self.cfg)("zernio_metrics", "-", "sweep_failed", page=page, read=len(rows), err=str(e)[:120])
        return rows


def zernio_numbers(cfg: Config, posts: list[Post]) -> list[NumbersRow]:
    """What Zernio counts for these posts, one row per post, in one sweep from the oldest post's day. A post that Zernio did
    not publish (a reel from before the account moved there) is found by the platform's own id."""
    keys = [key for p in posts for key in (p.submission_id, p.media_id) if key]
    days = [p.published_at[:10] for p in posts if p.published_at]
    floor = (cfg.host.now() - timedelta(days=365)).date().isoformat()  # Zernio takes a year at most
    since = max(min(days), floor) if days else None
    return ZernioMetricsClient(cfg, keys=keys, since=since).list_posts()


# The states that decide something. Any other one (queued, processing, unknown) leaves the post as it is: read as
# failed, it would be sent again although it may be live.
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


# Zernio sends a post again that Instagram did not confirm (docs.zernio.com/platforms/instagram). Until then its outcome
# is open, so this is not read as failed.
_UNCONFIRMED_PREFIX = "instagram did not confirm"


def _leg_error_text(leg: Object) -> str:
    """Why the platform refused the post, as its row says it."""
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


# ---- whose video is behind a TikTok link ----
_TIKTOK_OEMBED = "https://www.tiktok.com/oembed"
_TIKTOK_VIDEO_RE = re.compile(r"/video/(\d+)")


def _oembed_author_key(body: Object) -> str | None:
    """The author's username in an oEmbed answer: author_unique_id, else the last part of author_url (…/@mark -> mark)."""
    uid, url = body.get("author_unique_id"), body.get("author_url")
    if isinstance(uid, str) and uid.strip():
        return canonical_handle(uid)
    return canonical_handle(url.rstrip("/").rsplit("/", 1)[-1]) or None if isinstance(url, str) else None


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
    """Whether this account's row is this video. None when the account has no row, or its row names no video."""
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
    """The account and its name on each TikTok row of a post's state."""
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
    """The name of the TikTok account that a post went to, as Zernio says it: from the row of the account
    `integration_id`, or without one from the only TikTok row there is. TikTok's author is compared with it. Alone it
    proves nothing."""
    tt_rows = _tiktok_platform_rows(body)
    if not tt_rows:
        return None
    if integration_id is not None:
        want = str(integration_id).strip()
        if not want:
            return None
        for row in tt_rows:
            if _account_id_of(row) == want:
                return _tiktok_row_username(row)
        return None  # the other rows are other accounts'
    if len(tt_rows) == 1:
        return _tiktok_row_username(tt_rows[0])
    return None


def tiktok_permalink_verdict(
    cfg: Config,
    url: str | None,
    expected_username: str | None,
    *,
    account_id: str | None = None,
    analytics_body: object = None,
    submission_id: str | None = None,
) -> str:
    """Why the video at `url` is not shown to be this account's, or '' when it is.

    TikTok's oEmbed answer names the video's author, and that name decides. When it names none, Zernio's numbers of
    the post decide: they must have this very video under `account_id`. They are read here with `submission_id`,
    unless `analytics_body` holds them.

    The reasons: bad_url, no_username, oembed_transport, oembed_status:<code> (the video is not up), author_mismatch,
    video_id_mismatch, and oembed_no_author when nothing shows whose it is."""
    ok = safe_public_url(url)
    if not ok:
        return "bad_url"
    want = canonical_handle(expected_username)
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
        return "oembed_no_author"  # and no video to compare with Zernio's numbers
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
    """Zernio's numbers of one post. None when they cannot be read, or are not ready."""
    try:
        resp = _zernio_http_get(
            cfg, f"{cfg.settings.ZERNIO_API_URL}/metrics/posts", params={"postId": str(submission_id)}
        )
    except requests.exceptions.RequestException:
        return None
    if resp.status_code != 200:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


def zernio_analytics_url_and_username(
    cfg: Config, submission_id: str, integration_id: str | None
) -> tuple[str | None, str | None]:
    """The link of a post whose state came without one, and the name of its account, both from its numbers. None for
    what they do not say."""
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
    """GET /posts takes a time with seconds and a zone: a day becomes its first or its last second."""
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
    """One page of an account's posts, for those that lost their id (`reconcile._find_lost`), and what it says about the
    next: send its `nextCursor` back as `cursor` while it has `hasMore`. A page can be empty although more follow."""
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
    """The state of one post: GET /posts/{id}. A refused login raises ZernioAuthError, any other refusal ZernioApiError.
    A state that nobody knows is `scheduled`, which decides nothing."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.base = cfg.settings.ZERNIO_API_URL
        self.key = zernio_key(cfg)

    def fetch_body(self, submission_id: str) -> Object:
        """The whole answer, for whoever compares its rows with an account."""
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
            status = "scheduled"  # the outcome is open: see _UNCONFIRMED_PREFIX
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
                out["releaseId"] = platform_id  # becomes `Post.media_id` (`reconcile._MEDIA_ID_PLATFORMS`)
            # No account is known here, so only a single TikTok row gives a name. Among several, `tiktokAccounts` has
            # the one of the post's account.
            uname = zernio_reported_tiktok_username(body, None)
            if uname:
                out["tiktokUsername"] = uname
        accounts = _tiktok_status_accounts(body)
        if accounts:
            out["tiktokAccounts"] = accounts
        return out
