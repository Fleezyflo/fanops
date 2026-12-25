"""One still per clip, made the first time a page asks for it."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from flask import Response, make_response, send_file

from fanops.config import Config
from fanops.errors import RENDER_ERRORS, ControlFileError
from fanops.host import Host
from fanops.ledger import Ledger
from fanops.log import get_logger

_THUMB_TIMEOUT = 30.0


def make_thumbnail(host: Host, video: Path, picture: Path) -> str:
    """Write the first frame of `video`, 320 pixels wide, to `picture`. Answers "" when it is there, else what went wrong."""
    try:
        r = host.run(
            ["ffmpeg", "-y", "-i", video, "-frames:v", "1", "-vf", "scale=320:-1", picture], timeout=_THUMB_TIMEOUT
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        said = f"{type(exc).__name__}: {exc}"
    else:
        if r.returncode == 0 and picture.exists() and picture.stat().st_size:
            return ""
        said = r.stderr.strip()[-300:] or "ffmpeg wrote no picture"
    picture.unlink(missing_ok=True)
    return said


def _bounded(cfg, candidate) -> Path | None:
    if not candidate:
        return None
    p = Path(candidate).resolve()
    return p if p.is_relative_to(cfg.base.resolve()) else None


def _fallback_response(cfg: Config, unit_id: str, reason: str) -> Response:
    get_logger(cfg)("thumb", unit_id, "failed", level="warning", err=reason)
    return make_response("no picture", 404)


def _serve_cached_jpg(cache: Path) -> Response:
    return send_file(cache, mimetype="image/jpeg")


def resolve_clip_thumb(cfg, clip_id: str) -> Response:
    if "/" in clip_id or "\\" in clip_id or ".." in clip_id:
        return _fallback_response(cfg, clip_id, "bad clip id")
    try:
        clip = Ledger.load(cfg).clips.get(clip_id)
        src = _bounded(cfg, clip.path if clip else None)
        if not src or not os.path.exists(src):
            return _fallback_response(cfg, clip_id, "no clip file")
        cache = _bounded(cfg, cfg.clips / f"{clip_id}.jpg")
        if cache is None:
            return _fallback_response(cfg, clip_id, "cache path escapes base")
        fresh = cache.exists() and cache.stat().st_size > 0 and cache.stat().st_mtime >= os.path.getmtime(src)
        if fresh:
            return _serve_cached_jpg(cache)
        if wrong := make_thumbnail(cfg.host, src, cache):
            return _fallback_response(cfg, clip_id, wrong)
        return _serve_cached_jpg(cache)
    except (ControlFileError, *RENDER_ERRORS) as exc:
        return _fallback_response(cfg, clip_id, f"{type(exc).__name__}: {exc}"[:300])
