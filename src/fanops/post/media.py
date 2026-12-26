"""A post's file is its clip's file. `ensure_clip_media` uploads it once per clip and keeps the address on the Clip.
The upload itself is the provider's (`providers.PROVIDERS`)."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.media_probe import resolve_media_path
from fanops.post.providers import get_provider, is_direct


def _media_cache_hit(url: str, backend: str) -> bool:
    """True when a clip's cached media_url is safe to reuse for THIS publish backend."""
    if not url:
        return False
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


def ensure_clip_media(led: Ledger, cfg: Config, clip_id: str, backend: str, *, cap: int | None = None) -> str:
    """Upload the clip's file once; cache the public URL on the Clip and reuse it. `cap` is the post's upload ceiling
    (`compress.upload_cap_bytes`), None for none: under it a larger file goes out as a smaller copy. The address of a
    copy is not cached, because the next post may take the whole file."""
    clip = led.clips[clip_id]
    path = resolve_media_path(cfg, clip.path)
    whole = cap is None or (path is not None and path.stat().st_size <= cap)
    if whole and clip.media_url and _media_cache_hit(clip.media_url, backend):
        return clip.media_url
    if path is None:
        raise ValueError(f"clip {clip_id} has no video file to upload")
    url = get_provider(backend).upload(cfg, path, cap=cap)
    if whole and _media_cache_hit(url, backend):
        clip.media_url = url
    return url
