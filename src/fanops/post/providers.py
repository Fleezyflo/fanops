"""Provider registry — the SINGLE home for 'who publishes a channel'. Each backend is a `Provider`
entry: metadata (name, kind, creds_env, available) + lazy factories for its poster and media-uploader.
`get_poster`/`get_media_uploader` (post/__init__.py) resolve through here, so adding a provider is a
NEW ENTRY here — not edits scattered across the publish path.

These factories return the exact poster classes / uploader functions the hand-written dispatch
returned, and the lazy imports are preserved (building the registry imports no optional dep).
`kind`: 'hosted' = the scheduler holds the social OAuth, FanOps sends a key + remote id
(Zernio); 'local' = dryrun; 'direct' = FanOps holds the OAuth grant and uploads the local file
itself (YouTube). `available=False` = registered-but-not-built."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fanops.config import Config


# ── lazy factories (import the optional dep only when the provider is actually used) ──────────────────
def _zernio_poster(cfg: Config):
    from fanops.post.zernio import ZernioPoster

    return ZernioPoster(cfg)


def _youtube_poster(cfg: Config):
    from fanops.post.youtube import YouTubePoster

    return YouTubePoster(cfg)


def _dryrun_poster(cfg: Config):
    from fanops.post.dryrun import DryRunPoster

    return DryRunPoster(cfg)


def _zernio_uploader(cfg: Config):
    from fanops.post.zernio import zernio_upload_media

    return zernio_upload_media


def _dryrun_uploader(cfg: Config):
    from fanops.post.media import dryrun_media_url

    return lambda c, p, **_kw: dryrun_media_url(p)  # file:// — no network; **_kw absorbs the upload cap


def _local_file(cfg: Config):
    return _dryrun_uploader(cfg)  # a direct poster uploads the file itself, so its media URL is the file


@dataclass(frozen=True)
class Provider:
    name: str
    kind: str  # 'hosted' | 'local' | 'direct'
    creds_env: str  # the credential env var ('' = none, e.g. dryrun)
    available: bool  # False = registered but not built
    make_poster: Callable[[Config], object]  # cfg -> Poster (has .publish)
    make_uploader: Callable[[Config], Callable[[Config, Path], str]]  # cfg -> (cfg, Path) -> media URL

    def has_creds(self, cfg: Config) -> bool:
        # live-capable == this provider has its credential. dryrun (no creds_env) is never live. Delegates
        # to the one cfg home so the backend key checks stay single-sourced.
        return bool(self.creds_env) and cfg.backend_has_creds(self.name)


PROVIDERS: dict[str, Provider] = {
    "zernio": Provider("zernio", "hosted", "ZERNIO_API_KEY", True, _zernio_poster, _zernio_uploader),
    "youtube": Provider("youtube", "direct", "YOUTUBE_CLIENT_ID", True, _youtube_poster, _local_file),
    "dryrun": Provider("dryrun", "local", "", True, _dryrun_poster, _dryrun_uploader),
}


def is_direct(name: str) -> bool:
    """True for a provider that uploads the local file itself, so its media is a file:// URL and is never cached."""
    provider = PROVIDERS.get(name)
    return provider is not None and provider.kind == "direct"


def get_provider(cfg: Config, name: str) -> Provider | None:
    """The Provider for `name`, or None when unrecognized — the CALLER picks the fallback.
    get_poster falls back to DryRunPoster when not refused by its live+dryrun guard; get_media_uploader
    falls back to the dryrun file:// uploader only when not live, and RAISES when live+unknown."""
    return PROVIDERS.get(name)
