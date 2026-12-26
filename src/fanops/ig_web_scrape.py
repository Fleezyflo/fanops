"""A login's Instagram session: the logged-in tab of its own Safari profile.

Instagram accepts the session only from the browser that holds it, so nothing is exported: a search and a caption edit
run inside that tab."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlencode

from fanops.config import Config
from fanops.hashtags import platform_number
from fanops.ig_hashtag_scrape import ScrapeUnavailable, ensure_scrape_safari
from fanops.ig_safari_shell import safari_fetch, safari_keyword, safari_logged_in
from fanops.shapes import Object
from fanops.text import post_link

_CODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def media_pk_from_url(url: str | None) -> str | None:
    """The media pk behind an instagram.com /reel/ or /p/ link: the shortcode's first 11 characters read as a
    base-64 number. The web API addresses a post by pk; the Graph media id a post carries is another id."""
    m = post_link("instagram", url)
    if m is None:
        return None
    pk = 0
    for ch in m["id"][:11]:
        pk = pk * 64 + _CODE_ALPHABET.index(ch)
    return str(pk)


def _shown_likes(found: Object) -> float:
    """What Instagram shows on one item of a search; hidden likes read as none."""
    return (
        0.0 if found.get("like_and_view_counts_disabled") is True else platform_number(found.get("like_count")) or 0.0
    )


class IgWebSession:
    """What FanOps does in a login's tab. Get one from `open_web_session`."""

    def __init__(self, cfg: Config, user: str) -> None:
        self._cfg, self._user = cfg, user

    def top_reel_likes(self, tag: str) -> float | None:
        """The most likes of a Reel from the last seven days among what a search for `tag` finds, or None without one.
        Instagram retired every tag endpoint of its web API in December 2026; its own search page is what is left."""
        since = (self._cfg.host.now() - timedelta(days=7)).timestamp()
        likes = [
            _shown_likes(found)
            for found in safari_keyword(self._cfg, self._user, tag)
            if found.get("product_type") == "clips"  # Instagram's word for a Reel
            and (platform_number(found.get("taken_at")) or 0) >= since
        ]
        return max(likes, default=0) or None

    def edit_caption(self, media_pk: str, caption: str) -> None:
        """POST /api/v1/media/{pk}/edit_media/: replace a published post's caption in place, through the
        account's own session (the Instagram API can't edit a published caption). A reply without status ok
        raises."""
        url = f"https://www.instagram.com/api/v1/media/{media_pk}/edit_media/"
        data = safari_fetch(self._cfg, self._user, "POST", url, urlencode({"caption_text": caption}))
        if data.get("status") != "ok":
            raise RuntimeError(f"caption edit not ok: {str(data.get('message') or data.get('status'))[:80]}")


def open_web_session(cfg: Config, user: str) -> IgWebSession:
    """Open a web session on THIS account's logged-in Safari profile. Reopens a closed profile window
    (`ensure_scrape_safari`). A Safari / System Events refusal keeps its own text. Never Chrome."""
    if user not in cfg.settings.FANOPS_IG_SCRAPE_USER:
        raise ScrapeUnavailable(f"scrape user {user!r} not in FANOPS_IG_SCRAPE_USER")
    if not ensure_scrape_safari(cfg, user) or not safari_logged_in(cfg, user):
        raise ScrapeUnavailable("no scrape profile session — run fanops hashtags scrape-login")
    return IgWebSession(cfg, user)
