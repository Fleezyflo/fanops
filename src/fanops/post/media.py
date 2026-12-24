"""A post's file is its clip's file. `ensure_clip_media` uploads it once per clip and keeps the address on the Clip.
dryrun returns file:// so the pipeline runs offline. The upload itself is the backend's, via get_media_uploader."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fanops.config import Config
from fanops.ledger import Ledger


def resolve_media_path(cfg: Config, stored: str | None) -> Path | None:
    """Resolve a ledger-stored media path after FANOPS_ROOT move."""
    if not stored:
        return None
    base = cfg.base.resolve()
    p = Path(stored)
    if p.exists():
        return p.resolve()
    name = p.name
    if not name:
        return None
    for root in (cfg.clips, cfg.sources):
        cand = root / name
        if cand.exists():
            r = cand.resolve()
            if r.is_relative_to(base):
                return r
    return None


def dryrun_media_url(path: Path) -> str:
    return f"file://{Path(path).resolve()}"


def _media_cache_hit(url: str, backend: str) -> bool:
    """True when a clip's cached media_url is safe to reuse for THIS publish backend."""
    if not url:
        return False
    from fanops.post.providers import is_direct  # lazy: the post/__init__ <-> media import cycle

    if backend == "dryrun":
        return url.startswith("file://")
    if is_direct(backend):
        return url.startswith("file://") and Path(url.removeprefix("file://")).is_file()
    if url.startswith("file://"):
        return False
    if backend == "zernio":
        if "|" in url:
            return False
        low = url.lower()
        if not low.startswith("https://"):
            return False
        if "localhost" in low or "127.0.0.1" in low:
            return False
        if urlparse(low).path.startswith("/temp/"):
            return False
        query = parse_qs(urlparse(url).query, keep_blank_values=True)
        return not any(k.lower() == "x-amz-signature" for k in query)
    return url.startswith("http")


def ensure_clip_media(
    led: Ledger, cfg: Config, clip_id: str, backend: str | None = None, *, cap: int | None = None
) -> str:
    """Upload the clip's file once; cache the public URL on the Clip and reuse it. `cap` is the post's upload ceiling
    (`compress.upload_cap_bytes`), None for none: under it a larger file goes out as a smaller copy. The address of a
    copy is not cached, because the next post may take the whole file."""
    clip = led.clips[clip_id]
    b = backend or cfg.poster_backend
    path = resolve_media_path(cfg, clip.path)
    whole = cap is None or (path is not None and path.stat().st_size <= cap)
    if whole and clip.media_url and _media_cache_hit(clip.media_url, b):
        return clip.media_url
    if path is None:
        raise ValueError(f"clip {clip_id} has no video file to upload")
    # Backend-dispatched (dryrun -> file://, zernio -> Zernio upload).
    # Lazy import avoids a post/__init__ <-> media import cycle.
    from fanops.post import get_media_uploader

    url = get_media_uploader(cfg, b)(cfg, path, cap=cap)
    if whole and _media_cache_hit(url, b):
        clip.media_url = url
    return url
