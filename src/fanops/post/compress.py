"""Fail-open video shrink for upload caps (Zernio TikTok 413)."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from fanops.config import Config
from fanops.errors import CONTROL_FILE_ERRORS
from fanops.log import get_logger


def maybe_shrink_for_cap(cfg: Config, path: Path, cap: int, *, label: str = "upload") -> Path:
    """Return `path` if within cap, else a re-encoded file under cap. Fail-open to `path` on error.

    RC-10: the per-call scratch dir lives in a try/finally so it NEVER outlives the call (it used to
    leak a `fanops-shrink-*` dir into 04_agent_io on every over-cap attempt). The winning encode is
    promoted OUT of the scratch — an atomic same-fs `replace` to a DETERMINISTIC 04_agent_io path, so a
    retry OVERWRITES rather than proliferating — before the scratch is removed."""
    try:
        size = path.stat().st_size
    except OSError:
        return path
    if size <= cap:
        return path
    log = get_logger(cfg)
    shrink_root = cfg.base / "04_agent_io"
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
                dest = shrink_root / out.name  # promote the winner OUT of the per-call scratch
                out.replace(dest)  # atomic same-fs move; deterministic name (retry overwrites)
                log(label, path.stem, "shrink_ok", was=size, now=dest.stat().st_size, crf=crf)
                return dest
        log(label, path.stem, "shrink_still_oversize", was=size, cap=cap)
        return path
    finally:
        shutil.rmtree(tmp, ignore_errors=True)  # the scratch NEVER outlives the call (RC-10)


def media_path_for_post(cfg: Config, led, post) -> Path | None:
    """The file a post sends: its clip's. None when it is not on disk."""
    from fanops.post.media import resolve_media_path

    clip = led.clips.get(post.parent_id)
    return resolve_media_path(cfg, clip.path) if clip is not None else None


def publish_backend_for_post(cfg, post) -> str:
    from fanops.accounts import Accounts

    try:
        return Accounts.load(cfg).effective_provider(post.account, post.platform) or cfg.poster_backend or "dryrun"
    except CONTROL_FILE_ERRORS as e:
        safe = (
            cfg.poster_backend or "dryrun"
        )  # #10: SAFE fallback unchanged — but breadcrumb when the resolve fails so the fallback isn't silent
        get_logger(cfg)("publish", getattr(post, "id", "-"), "backend_fallback", backend=safe, err=str(e)[:120])
        return safe


def upload_cap_bytes(cfg, post, backend: str) -> int | None:
    from fanops.models import Platform

    if post.platform is Platform.tiktok and backend == "zernio":
        return cfg.zernio_max_upload_bytes
    return None


def fits_cap(cfg, led, post, *, backend: str | None = None) -> bool:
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
