"""Poster interface + factory: `get_poster` and `get_media_uploader` resolve a channel's provider through the registry in
`post/providers.py`."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from fanops.config import Config
from fanops.errors import PosterConfigError
from fanops.ledger import Ledger


class Poster(Protocol):
    def publish(self, led: Ledger, post_id: str) -> Ledger: ...


def get_poster(cfg: Config, backend: str) -> Poster:
    """The poster that sends for `backend`. While publishing is off none is built: `publish_due` and `publish_post` stop
    earlier, and this is the second door."""
    if not cfg.is_live:
        raise PosterConfigError(f"publishing is off (FANOPS_LIVE): no poster is built for {backend}")
    from fanops.post.providers import get_provider

    return get_provider(backend).make_poster(cfg)


def get_media_uploader(cfg: Config, backend: str) -> Callable[..., str]:
    """The function that puts a file where `backend` can fetch it, and returns its address."""
    from fanops.post.providers import get_provider

    return get_provider(backend).make_uploader(cfg)
