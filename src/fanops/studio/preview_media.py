"""The local file the Studio serves for a post."""

from __future__ import annotations

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.post import compress


def media_path_for_post(cfg: Config, led: Ledger, post_id: str) -> str | None:
    """The clip's file, or None when the post, the clip or the file is missing: the route answers 404. The id is a key
    in the ledger and the path comes from there, so nothing in the address reaches the file system."""
    post = led.posts.get(post_id)
    path = compress.media_path_for_post(cfg, led, post) if post is not None else None
    return str(path) if path is not None else None
