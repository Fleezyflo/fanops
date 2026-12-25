"""The stamp of a clip: which ffmpeg command made its file. A clip is cut again when, and only when, that command has changed."""

from __future__ import annotations

import hashlib


def stamp_of(command: list[str]) -> str:
    """The hash of a command in which the video is named by its own hash and the hook's file by what is in it, so that nothing
    but the clip itself can change the stamp."""
    return hashlib.sha256("\0".join(command).encode()).hexdigest()
