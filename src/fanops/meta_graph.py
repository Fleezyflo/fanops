"""What FanOps asks Meta's Graph API: whether its token works, and how much a hashtag is liked on Instagram
(`hashtag_refresh`). It only reads, and no post depends on it.

Every refusal has its type, so that None only ever means that Meta knows no such hashtag. The token goes along as a
parameter, and stands in no log line and no error.

Meta answers for 30 different hashtags in seven days, and says itself which ones count now (`recently_searched`), so
nothing is counted here. It does not say how many posts a hashtag has, so the likes of its top Reel are the number
(`top_reel_likes`)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TypedDict

import requests

from fanops.config import Config
from fanops.errors import redact
from fanops.hashtags import norm_tag, platform_number
from fanops.shapes import Object, as_object, is_object, objects


class GraphThrottled(Exception):
    """Meta still says after several waits that it is asked too often. The pass ends and keeps what it has."""


class GraphQuotaExhausted(Exception):
    """The hashtags of this week are used up. Asking again today does not help."""

    def __init__(
        self,
        path: str,
        *,
        code: int | None = None,
        subcode: int | None = None,
        type: str | None = None,
        message: str = "",
    ) -> None:
        self.path = path
        self.code, self.subcode, self.type = code, subcode, type
        self.message = message[:160]
        super().__init__(
            f"Meta hashtag quota {path}: code={self.code} subcode={self.subcode} type={self.type} msg={self.message}"
        )


class GraphListsNoReels(Exception):
    """Meta's list for a hashtag holds photos and carousels alone. That says nothing about its Reels: Meta lists them
    from 16 February 2027 on (reference/ig-hashtag/top-media)."""


class GraphRefused(Exception):
    """Meta answered with any other error, and these are its own words."""

    def __init__(
        self,
        path: str,
        *,
        code: int | None = None,
        subcode: int | None = None,
        type: str | None = None,
        message: str = "",
    ) -> None:
        self.path = path
        self.code, self.subcode, self.type = code, subcode, type
        self.message = message[:160]
        super().__init__(
            f"Meta refused {path}: code={self.code} subcode={self.subcode} type={self.type} msg={self.message}"
        )


class GraphUnreachable(Exception):
    """Meta did not answer, or not with JSON."""

    def __init__(self, path: str, *, reason: str = "") -> None:
        self.path = path
        self.reason = reason[:160]
        super().__init__(f"Meta unreachable {path}: {self.reason}")


_THROTTLE_CODES = frozenset({4, 17, 32, 613})  # too many calls: by the app, a user, a page, or in short time
_QUOTA_CODE = 18  # with _QUOTA_SUBCODE: this week's hashtags are used up
_QUOTA_SUBCODE = 2207034
_MAX_RL_RETRIES = 3
_RL_BASE_DELAY = 2.0  # seconds, twice as many after each try


class _Said(TypedDict):
    code: int | None
    subcode: int | None
    type: str | None
    message: str


def _said(body: object) -> _Said:
    """Meta's error object, without the fields that it does not carry."""
    err = as_object(as_object(body).get("error"))
    code, subcode, kind, message = (err.get(k) for k in ("code", "error_subcode", "type", "message"))
    return {
        "code": code if isinstance(code, int) else None,
        "subcode": subcode if isinstance(subcode, int) else None,
        "type": kind if isinstance(kind, str) else None,
        "message": message if isinstance(message, str) else "",
    }


def _hashtag_get(cfg: Config, path: str, params: dict[str, str]) -> Object:
    """Ask one of the hashtag addresses. When Meta says that it is asked too often, it waits and tries again. Whatever
    keeps Meta from answering is raised: GraphThrottled, GraphQuotaExhausted, GraphRefused or GraphUnreachable."""
    delay = _RL_BASE_DELAY
    for attempt in range(_MAX_RL_RETRIES + 1):
        try:
            resp = cfg.host.http.get(
                f"{cfg.settings.META_GRAPH_URL}/{path}",
                params={**params, "access_token": cfg.settings.META_GRAPH_TOKEN},
                timeout=20,
            )
        except requests.exceptions.RequestException as exc:  # its text holds the address with the token
            raise GraphUnreachable(
                path, reason=redact(f"{type(exc).__name__}: {exc}", cfg.settings.META_GRAPH_TOKEN)
            ) from None
        if resp.status_code == 200:
            try:
                body = resp.json()
            except ValueError as exc:
                raise GraphUnreachable(path, reason=f"non_json: {exc}") from exc
            if not is_object(body):
                raise GraphUnreachable(path, reason="non_object_body")
            return body
        try:
            said = _said(resp.json())
        except ValueError:
            said = _said(None)
        if (said["code"], said["subcode"]) == (_QUOTA_CODE, _QUOTA_SUBCODE):
            raise GraphQuotaExhausted(path, **said)
        if said["code"] not in _THROTTLE_CODES:
            raise GraphRefused(path, **said)
        if attempt < _MAX_RL_RETRIES:
            cfg.host.sleep(delay + cfg.host.jitter(0, delay))
            delay *= 2
    raise GraphThrottled(f"Meta throttled {path} after {_MAX_RL_RETRIES} retries")


def recently_searched(cfg: Config) -> dict[str, str]:
    """The hashtags that count now, {'#tag': its id}: Meta answers for 30 different ones in any seven days, and asking
    again about one of these neither counts nor prolongs its week. Raises what `_hashtag_get` raises."""
    path = f"{cfg.settings.META_IG_USER_ID}/recently_searched_hashtags"
    body = _hashtag_get(cfg, path, {"fields": "id,name", "limit": "30"})
    return {norm_tag(row["name"]): row["id"] for row in objects(body.get("data")) if row.get("name")}


def resolve_hashtag(cfg: Config, tag: str) -> str | None:
    """Meta's id of a hashtag. None only when Meta says that there is none. Raises what `_hashtag_get` raises.

    The app needs the permission `instagram_basic` and also the feature "Instagram Public Content Access", which Meta
    reviews apart from it."""
    query = {"user_id": cfg.settings.META_IG_USER_ID, "q": norm_tag(tag).lstrip("#")}
    data = objects(_hashtag_get(cfg, "ig_hashtag_search", query).get("data"))
    return data[0]["id"] if data else None


_REEL_DAYS = 7  # a Reel that is older says nothing about now


def _graph_time(raw: object) -> datetime | None:
    """Meta's `timestamp` ("2026-12-18T10:00:00+0000") as an aware datetime, or None."""
    try:
        return datetime.strptime(str(raw), "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None


def top_reel_likes(cfg: Config, hid: str, *, now: datetime) -> float | None:
    """The most likes of a Reel of the last seven days among the hashtag's top posts, or None. That proves no absence:
    the list holds only the most popular posts. A post that hides its likes is left out. Raises GraphListsNoReels
    when the list has no Reel at all, and what `_hashtag_get` raises."""
    fields = {"user_id": cfg.settings.META_IG_USER_ID, "fields": "like_count,media_product_type,timestamp"}
    listed = objects(_hashtag_get(cfg, f"{hid}/top_media", fields).get("data"))
    reels = [m for m in listed if m.get("media_product_type") == "REELS"]
    if not reels:
        raise GraphListsNoReels(f"none among {len(listed)} posts")
    cutoff = now - timedelta(days=_REEL_DAYS)
    recent = [m for m in reels if (at := _graph_time(m.get("timestamp"))) is not None and at >= cutoff]
    return max((platform_number(m.get("like_count")) or 0.0 for m in recent), default=0) or None


def check_graph_token(cfg: Config) -> None:
    """Ask Meta whether META_GRAPH_TOKEN works now. Returns when it does. Raises GraphRefused with code 190 when it has
    expired or was revoked, and GraphUnreachable or GraphThrottled. It costs none of the week's hashtags."""
    _hashtag_get(cfg, "me", {"fields": "id"})
