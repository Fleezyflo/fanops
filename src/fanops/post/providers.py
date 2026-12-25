"""Who publishes a channel: one entry per provider, with the platforms it serves and each function that talks to it. Sending,
reconciling and counting all look here, so a new provider is a new entry and nothing else.

The functions import their module when they are called: the table itself needs neither `requests` nor Google's client.
`kind`: 'hosted' = the provider holds the login at the platform, and FanOps sends it a key and an account id (Zernio);
'direct' = FanOps holds the grant and uploads the file itself (YouTube)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from fanops.config import Config
from fanops.errors import PosterConfigError
from fanops.models import Platform, Post

if TYPE_CHECKING:
    from fanops.ledger import Ledger
    from fanops.post import Poster


def _zernio_poster(cfg: Config) -> Poster:
    from fanops.post.zernio import ZernioPoster

    return ZernioPoster(cfg)


def _youtube_poster(cfg: Config) -> Poster:
    from fanops.post.youtube import YouTubePoster

    return YouTubePoster(cfg)


def _zernio_uploader(cfg: Config) -> Callable[..., str]:
    from fanops.post.zernio import zernio_upload_media

    return zernio_upload_media


def _local_file(cfg: Config) -> Callable[..., str]:
    return lambda c, p, **_kw: f"file://{Path(p).resolve()}"  # a direct poster uploads the file itself


def _zernio_status(cfg: Config, led: Ledger) -> Callable[[str], dict]:
    from fanops.post.metrics.zernio_read import ZernioStatusClient

    return ZernioStatusClient(cfg).get_status


def _youtube_status(cfg: Config, led: Ledger) -> Callable[[str], dict]:
    from fanops.post.metrics.youtube_read import YouTubeStatusClient

    return YouTubeStatusClient(
        cfg, led
    ).get_status  # each video is read with its own channel's grant, which `led` names


def _zernio_numbers(cfg: Config, posts: list[Post]) -> list[dict]:
    from fanops.post.metrics.zernio_read import zernio_numbers

    return zernio_numbers(cfg, posts)


def _youtube_numbers(cfg: Config, posts: list[Post]) -> list[dict]:
    from fanops.post.metrics.youtube_read import YouTubeMetricsClient

    return YouTubeMetricsClient(cfg, posts).list_posts()


@dataclass(frozen=True)
class Provider:
    kind: str  # 'hosted' | 'direct'
    platforms: frozenset[Platform]
    make_poster: Callable[[Config], Poster]
    make_uploader: Callable[[Config], Callable[..., str]]  # cfg -> (cfg, Path) -> the file's address
    make_status: Callable[[Config, Ledger], Callable[[str], dict]]  # (cfg, ledger) -> submission id -> its state
    numbers: Callable[[Config, list[Post]], list[dict]]  # one row per post


PROVIDERS: dict[str, Provider] = {
    "zernio": Provider(
        "hosted",
        frozenset({Platform.instagram, Platform.tiktok}),
        _zernio_poster,
        _zernio_uploader,
        _zernio_status,
        _zernio_numbers,
    ),
    "youtube": Provider(
        "direct", frozenset({Platform.youtube}), _youtube_poster, _local_file, _youtube_status, _youtube_numbers
    ),
}


def is_direct(name: str) -> bool:
    """True for a provider that uploads the local file itself, so its media is a file:// URL and is never cached."""
    provider = PROVIDERS.get(name)
    return provider is not None and provider.kind == "direct"


def get_provider(name: str) -> Provider:
    """The Provider called `name`. A name nobody registered is refused, never replaced by another."""
    if name not in PROVIDERS:
        raise PosterConfigError(f"unknown provider {name!r}: fix the channel's `backends` in accounts.json")
    return PROVIDERS[name]
