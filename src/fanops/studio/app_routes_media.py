"""The files a page shows: a post's video, a clip, a source, a still and a thumbnail."""

from __future__ import annotations

import os
import re

from flask import Response, abort, send_file

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.media_probe import resolve_media_path
from fanops.studio.app_request import Routes, servable
from fanops.studio.preview_media import media_path_for_post
from fanops.studio.thumb_media import resolve_clip_thumb


def media(cfg: Config, post_id: str) -> Response:
    path = servable(cfg, media_path_for_post(cfg, Ledger.load(cfg), post_id))
    if not path or not os.path.exists(path):
        abort(404)
    return send_file(path)


def clip_media(cfg: Config, clip_id: str) -> Response:
    clip = Ledger.load(cfg).clips.get(clip_id)
    raw = clip.path if clip else None
    resolved = resolve_media_path(cfg, raw) if raw else None
    path = servable(cfg, str(resolved) if resolved else None)
    if not path or not os.path.exists(path):
        abort(404)
    return send_file(path)


def source_media(cfg: Config, source_id: str) -> Response:
    if "/" in source_id or "\\" in source_id or ".." in source_id or not re.fullmatch(r"[\w.-]+", source_id):
        abort(404)
    src = Ledger.load(cfg).sources.get(source_id)
    raw = src.source_path if src else None
    resolved = resolve_media_path(cfg, raw) if raw else None
    path = servable(cfg, str(resolved) if resolved else None)
    if not path or not os.path.exists(path):
        abort(404)
    return send_file(path)


def keyframe(cfg: Config, source_id: str, name: str, whash: str | None = None) -> Response:
    if "/" in source_id or "\\" in source_id or ".." in source_id or not re.fullmatch(r"[\w.-]+", source_id):
        abort(404)
    if not re.fullmatch(r"(grid|kf)_[\w-]+\.jpg", name):
        abort(404)
    if whash is not None and not re.fullmatch(r"[0-9a-f]{64}", whash):
        abort(404)
    base = cfg.agent_io / "keyframes" / source_id
    candidate = base / whash / name if whash else base / name
    path = servable(cfg, candidate)
    if not path or not path.exists():
        abort(404)
    return send_file(path, mimetype="image/jpeg")


def clip_thumb(cfg: Config, clip_id: str) -> Response:
    return resolve_clip_thumb(cfg, clip_id)


ROUTES: Routes = (
    ("GET", "/media/<post_id>", media),
    ("GET", "/clips/<clip_id>", clip_media),
    ("GET", "/source-media/<source_id>", source_media),
    ("GET", "/keyframe/<source_id>/<name>", keyframe),
    ("GET", "/keyframe/<source_id>/<whash>/<name>", keyframe),
    ("GET", "/clip-thumb/<clip_id>", clip_thumb),
)
