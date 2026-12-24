"""Provider registry — the SINGLE home for 'who publishes a channel'. Each backend is a `Provider`
entry: its kind, and lazy factories for its poster and media-uploader.
`get_poster`/`get_media_uploader` (post/__init__.py) resolve through here, so adding a provider is a
NEW ENTRY here — not edits scattered across the publish path.

The factories import lazily: building the registry imports no optional dep.
`kind`: 'hosted' = the scheduler holds the social OAuth, FanOps sends a key + remote id
(Zernio); 'direct' = FanOps holds the OAuth grant and uploads the local file itself (YouTube)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from fanops.config import Config
from fanops.errors import PosterConfigError

if TYPE_CHECKING:
    from fanops.post import Poster


# ── lazy factories (import the optional dep only when the provider is actually used) ──────────────────
def _zernio_poster(cfg: Config):
    from fanops.post.zernio import ZernioPoster

    return ZernioPoster(cfg)


def _youtube_poster(cfg: Config):
    from fanops.post.youtube import YouTubePoster

    return YouTubePoster(cfg)


def _zernio_uploader(cfg: Config):
    from fanops.post.zernio import zernio_upload_media

    return zernio_upload_media


def _local_file(cfg: Config):
    return lambda c, p, **_kw: f"file://{Path(p).resolve()}"  # a direct poster uploads the file itself


@dataclass(frozen=True)
class Provider:
    kind: str  # 'hosted' | 'direct'
    make_poster: Callable[[Config], Poster]
    make_uploader: Callable[[Config], Callable[[Config, Path], str]]  # cfg -> (cfg, Path) -> media URL


PROVIDERS: dict[str, Provider] = {
    "zernio": Provider("hosted", _zernio_poster, _zernio_uploader),
    "youtube": Provider("direct", _youtube_poster, _local_file),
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
