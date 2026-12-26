"""Who publishes a channel: one entry per provider of `accounts.SERVES`, with each function that talks to it. Sending,
reconciling and counting all look here, so a new provider is a new entry and nothing else.

`kind`: 'hosted' = the provider holds the login at the platform, and FanOps sends it a key and an account id (Zernio);
'direct' = FanOps holds the grant and uploads the file itself (YouTube)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from fanops.config import Config
from fanops.errors import PosterConfigError
from fanops.ledger import Ledger
from fanops.models import NumbersRow, Post, PostStatus
from fanops.post.metrics.youtube_read import YouTubeMetricsClient, YouTubeStatusClient
from fanops.post.metrics.zernio_read import ZernioStatusClient, zernio_numbers
from fanops.post.youtube import YouTubePoster
from fanops.post.zernio import ZernioPoster, zernio_upload_media


class Poster(Protocol):
    def publish(self, led: Ledger, post_id: str) -> Ledger:
        """Send a post that `post.run` has claimed: its `sent_content` is the text, its `media_urls` the file."""
        ...


def _local_file(cfg: Config, path: Path, *, cap: int | None = None) -> str:
    """The address of a file that is not put anywhere: a direct poster uploads it itself."""
    return f"file://{path.resolve()}"


@dataclass(frozen=True)
class Provider:
    kind: Literal["hosted", "direct"]
    poster: Callable[[Config], Poster]
    upload: Callable[..., str]  # (cfg, file, cap=) -> its address
    status: Callable[[Config, Ledger], Callable[[str], PostStatus]]  # -> submission id -> how the post stands
    numbers: Callable[[Config, list[Post]], list[NumbersRow]]  # one row per post


PROVIDERS: dict[str, Provider] = {
    "zernio": Provider(
        "hosted",
        ZernioPoster,
        zernio_upload_media,
        lambda cfg, led: ZernioStatusClient(cfg).get_status,
        zernio_numbers,
    ),
    "youtube": Provider(
        "direct",
        YouTubePoster,
        _local_file,
        lambda cfg, led: YouTubeStatusClient(cfg, led).get_status,  # with the grant of each video's own channel
        lambda cfg, posts: YouTubeMetricsClient(cfg, posts).list_posts(),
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


def get_poster(cfg: Config, name: str) -> Poster:
    """The poster that sends for this provider. While publishing is off none is built: `publish_due` and `publish_post` stop
    earlier, and this is the second door."""
    if not cfg.settings.FANOPS_LIVE:
        raise PosterConfigError(f"publishing is off (FANOPS_LIVE): no poster is built for {name}")
    return get_provider(name).poster(cfg)
