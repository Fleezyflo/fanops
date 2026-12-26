"""Makes a clip's file small enough for the provider that uploads it."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.errors import CONTROL_FILE_ERRORS
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.media_probe import resolve_media_path
from fanops.models import Platform, Post


def maybe_shrink_for_cap(cfg: Config, path: Path, cap: int, *, label: str = "upload") -> Path:
    """`path` when it is small enough, else a smaller copy of it, or `path` when none gets under `cap`. The copy stays in
    04_agent_io for the next send of the clip, until none of its posts is left to send (`retention.RULES`). It is made in a
    folder of its own that goes with this call, and moved out when it is whole."""
    try:
        size = path.stat().st_size
    except OSError:
        return path
    if size <= cap:
        return path
    log = get_logger(cfg)
    shrink_root = cfg.agent_io
    for made in sorted(shrink_root.glob(f"{path.stem}.crf*.mp4")):
        if made.stat().st_size <= cap and made.stat().st_mtime >= path.stat().st_mtime:  # since the clip was last cut
            return made
    shrink_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="fanops-shrink-", dir=str(shrink_root)))
    try:
        for crf in (28, 32, 36, 40):
            out = tmp / f"{path.stem}.crf{crf}.mp4"
            cmd = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(path),
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                str(crf),
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                str(out),
            ]
            try:
                r = cfg.host.run(cmd, timeout=600)
            except (OSError, subprocess.SubprocessError) as exc:
                get_logger(cfg)(label, path.stem, "shrink_failed", err=str(exc)[:120])
                return path
            if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
                continue
            if out.stat().st_size <= cap:
                dest = shrink_root / out.name
                out.replace(dest)
                log(label, path.stem, "shrink_ok", was=size, now=dest.stat().st_size, crf=crf)
                return dest
        log(label, path.stem, "shrink_still_oversize", was=size, cap=cap)
        return path
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def media_path_for_post(cfg: Config, led: Ledger, post: Post) -> Path | None:
    """The file a post sends: its clip's. None when it is not on disk."""
    clip = led.clips.get(post.parent_id)
    return resolve_media_path(cfg, clip.path) if clip is not None else None


def publish_backend_for_post(cfg: Config, post: Post) -> str | None:
    """The provider of the post's channel. None when it has none, or when accounts.json cannot be read (logged)."""
    try:
        return Accounts.load(cfg).effective_provider(post.account, post.platform)
    except CONTROL_FILE_ERRORS as e:
        get_logger(cfg)("publish", getattr(post, "id", "-"), "backend_unknown", err=str(e)[:120])
        return None


def upload_cap_bytes(cfg: Config, post: Post, backend: str | None) -> int | None:
    if post.platform is Platform.tiktok and backend == "zernio":
        return cfg.settings.FANOPS_ZERNIO_MAX_UPLOAD_MB * 2**20
    return None


def fits_cap(cfg: Config, led: Ledger, post: Post, *, backend: str | None = None) -> bool:
    """True when the post's file can go out under its service's limit, if need be as a smaller copy."""
    backend = backend or publish_backend_for_post(cfg, post)
    cap = upload_cap_bytes(cfg, post, backend)
    if cap is None:
        return True
    path = media_path_for_post(cfg, led, post)
    if path is None:
        return False
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size <= cap:
        return True
    shrunk = maybe_shrink_for_cap(cfg, path, cap, label="shrink_post")
    try:
        new_size = shrunk.stat().st_size
    except OSError:
        return False
    return new_size <= cap
