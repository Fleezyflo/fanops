"""The files a page shows: a post's video, a clip, a source, a still and a thumbnail."""

from __future__ import annotations

import os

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
    src = Ledger.load(cfg).sources.get(source_id)
    raw = src.source_path if src else None
    resolved = resolve_media_path(cfg, raw) if raw else None
    path = servable(cfg, str(resolved) if resolved else None)
    if not path or not os.path.exists(path):
        abort(404)
    return send_file(path)


def keyframe(cfg: Config, name: str) -> Response:
    """One still, by its place under `04_agent_io/keyframes`."""
    stills = (cfg.agent_io / "keyframes").resolve()
    still = (stills / name).resolve()
    if not still.is_relative_to(stills) or still.suffix != ".jpg" or not still.exists():
        abort(404)
    return send_file(still)


def clip_thumb(cfg: Config, clip_id: str) -> Response:
    return resolve_clip_thumb(cfg, clip_id)


ROUTES: Routes = (
    ("GET", "/media/<post_id>", media),
    ("GET", "/clips/<clip_id>", clip_media),
    ("GET", "/source-media/<source_id>", source_media),
    ("GET", "/keyframe/<path:name>", keyframe),
    ("GET", "/clip-thumb/<clip_id>", clip_thumb),
)
