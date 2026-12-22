"""Instagram *web* scrape via Safari.

A web login is not an instagrapi private-API session. Exporting cookies into
Python redirects to /accounts/login — Instagram accepts the session only from
the browser that holds it.

Google Chrome is the operator's daily / DevTools browser. Lock scrape must
never launch it (a custom --user-data-dir instance hijacks the Dock icon).
Search + measure run as Instagram's own keyword search inside Safari's Instagram tab.

Never dump_settings. Never 9222/9223. Never system Chrome.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import urlencode

from fanops.config import Config
from fanops.hashtags import _norm
from fanops.ig_hashtag_scrape import ScrapeUnavailable, scrape_users
from fanops.ig_safari_shell import safari_fetch, safari_keyword, safari_logged_in

_CODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
_POST_LINK = re.compile(r"instagram\.com/(?:reels?|p|tv)/([A-Za-z0-9_-]+)")


def media_pk_from_url(url: str | None) -> str | None:
    """The media pk behind an instagram.com /reel/ or /p/ link: the shortcode's first 11 characters read as a
    base-64 number. The web API addresses a post by pk; the Graph media id a post carries is another id."""
    m = _POST_LINK.search(url or "")
    if m is None:
        return None
    pk = 0
    for ch in m.group(1)[:11]:
        pk = pk * 64 + _CODE_ALPHABET.index(ch)
    return str(pk)


class IgWebSession:
    """Duck-types instagrapi search_hashtags / hashtag_info / hashtag_medias_top over Instagram's keyword search
    (`safari_keyword`). Instagram retired every REST tag endpoint (404 HTML, Dec 20). The keyword search serves no
    tag id and no volume: a tag resolves when the search returns at least one item, and its hit id is the tag's
    own name. No item is unresolved, not an error."""

    def __init__(self, user: str, *, fetch=None, safari: bool = False, cfg=None):
        if not user or (fetch is None and not safari):
            raise ScrapeUnavailable("no scrape profile session — run fanops hashtags scrape-login")
        self._fanops_scrape_user = user
        self._fetch = fetch
        self._safari = safari
        self._cfg = cfg
        self._searched: dict[str, list[_Media]] = {}

    def _keyword(self, tag: str) -> list[_Media]:
        """One keyword search per tag per session: resolve and measure of one tag share it, one charge."""
        if tag not in self._searched:
            items = safari_keyword("#" + tag, user=self._fanops_scrape_user, cfg=self._cfg)
            self._searched[tag] = [_Media(raw) for raw in items]
        return self._searched[tag]

    def search_hashtags(self, query: str):
        """Exact-name resolve: the hit is the query's own name, only when its keyword search found items."""
        tag = _norm(query or "").lstrip("#")
        if not tag or not self._keyword(tag):
            return []
        return [_Hit(name=tag, hid="#" + tag)]

    def hashtag_info(self, name: str):
        """Duck-type instagrapi hashtag_info so resolve_hashtag_scrape runs on Safari. No items -> id None."""
        tag = _norm(name or "").lstrip("#")
        if not tag:
            return _Hit(name="", hid=None)
        return _Hit(name=tag, hid=("#" + tag) if self._keyword(tag) else None)

    def hashtag_medias_top(self, name: str, amount: int = 9):
        tag = _norm(name or "").lstrip("#")
        if not tag:
            return []
        return self._keyword(tag)[: max(int(amount), 0)]

    def edit_caption(self, media_pk: str, caption: str) -> None:
        """POST /api/v1/media/{pk}/edit_media/: replace a published post's caption in place, through the
        account's own session (the Instagram API can't edit a published caption). A reply without status ok
        raises."""
        data = self._json(
            "POST",
            f"https://www.instagram.com/api/v1/media/{media_pk}/edit_media/",
            body=urlencode({"caption_text": caption}),
        )
        if data.get("status") != "ok":
            raise RuntimeError(f"caption edit not ok: {str(data.get('message') or data.get('status'))[:80]}")

    def _json(self, method: str, url: str, *, body: str | None = None) -> dict:
        if self._fetch is not None:
            payload = self._fetch(method, url, body)
        else:
            payload = safari_fetch(
                method,
                url,
                body,
                user=self._fanops_scrape_user,
                cfg=self._cfg,
            )
        if not isinstance(payload, dict):
            raise RuntimeError("instagram web bad payload")
        return payload


class _Hit:
    def __init__(self, name: str, hid=None, media_count=None):
        self.name = name
        self.id = hid
        self.media_count = media_count


class _Media:
    """One keyword-search item (Instagram's XDTMediaDict). It carries no play count. Hidden likes
    (`like_and_view_counts_disabled`) read as no `like_count`, never as the number shown."""

    def __init__(self, raw: dict):
        hidden = raw.get("like_and_view_counts_disabled") is True
        self.like_count = None if hidden else raw.get("like_count")
        self.product_type = raw.get("product_type")
        cap = raw.get("caption")
        if isinstance(cap, dict):
            self.caption_text = cap.get("text") or ""
        elif isinstance(cap, str):
            self.caption_text = cap
        else:
            self.caption_text = ""
        taken = raw.get("taken_at")
        if isinstance(taken, (int, float)):
            self.taken_at = datetime.fromtimestamp(taken, tz=timezone.utc)
        else:
            self.taken_at = None


def open_web_session(cfg: Config, user: str | None = None, *, fetch=None) -> IgWebSession:
    """Open a web scrape session on THIS account's logged-in Safari profile. Reopens a closed profile window
    (`ensure_scrape_safari`). A Safari / System Events refusal keeps its own text. Never Chrome."""
    from fanops.ig_hashtag_scrape import ensure_scrape_safari

    users = scrape_users(cfg)
    if not users:
        raise ScrapeUnavailable("FANOPS_IG_SCRAPE_USER unset")
    if user is None:
        now = datetime.now(timezone.utc)
        last: ScrapeUnavailable | None = None
        for cand in _lock_web_users(cfg, now):
            try:
                return open_web_session(cfg, cand, fetch=fetch)
            except ScrapeUnavailable as e:
                last = e
        if last is not None:
            raise last
        raise ScrapeUnavailable("no scrape profile session — run fanops hashtags scrape-login")
    if user not in users:
        raise ScrapeUnavailable(f"scrape user {user!r} not in FANOPS_IG_SCRAPE_USER")
    if fetch is not None:
        return IgWebSession(user, fetch=fetch, cfg=cfg)
    if not ensure_scrape_safari(cfg, user):
        raise ScrapeUnavailable("no scrape profile session — run fanops hashtags scrape-login")
    if not safari_logged_in(user):
        raise ScrapeUnavailable("no scrape profile session — run fanops hashtags scrape-login")
    return IgWebSession(user, safari=True, cfg=cfg)


def _lock_web_users(cfg: Config, now) -> list[str]:
    """LRU scrape users that are not held and have day-budget room."""
    from fanops.hashtag_scrape_policy import _healthy_scrape_users

    return _healthy_scrape_users(cfg, now, require_budget_room=True)


__all__ = ["IgWebSession", "open_web_session"]
