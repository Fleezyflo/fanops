"""The voice of a video without its music, separated by Demucs on this Mac: over a beat, speech recognition hears words
that nobody sang. The caller never falls back to the mix. When the voice cannot be separated, the video stops
(ToolchainMissingError).

The voice is written as MP3, because torchaudio writes any other kind through torchcodec, which is not installed."""

from __future__ import annotations

import logging
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from fanops.config import Config, certifi_ssl_env
from fanops.errors import ToolchainMissingError

logger = logging.getLogger(__name__)

# Seconds. It takes about 30 for a clip, so this only ends one that hangs.
_DEMUCS_TIMEOUT = 1800.0
_DEFAULT_MODEL = "htdemucs"  # Demucs' own default


def _demucs_env(cfg: Config) -> Mapping[str, str]:
    """Demucs downloads its model at first, from a server that Python on a Mac may not trust without this."""
    return certifi_ssl_env(dict(cfg.env))


def demucs_cmd(audio_path: str, out_dir: str, *, model: str = _DEFAULT_MODEL) -> list[str]:
    """Run by the Python that runs FanOps, because launchd's PATH does not have the programs of the environment. It
    splits the voice from the rest, which is faster than into four parts, and writes
    `<out>/<model>/<name>/vocals.mp3`."""
    return [sys.executable, "-m", "demucs", "--two-stems=vocals", "--mp3", "-n", model, "-o", out_dir, audio_path]


def isolate_vocals(cfg: Config, audio_path: str, out_dir: str, *, model: str = _DEFAULT_MODEL) -> str:
    """Separate the voice of `audio_path` and return its file. Raises ToolchainMissingError when that does not work."""
    try:
        r = cfg.host.run(demucs_cmd(audio_path, out_dir, model=model), timeout=_DEMUCS_TIMEOUT, env=_demucs_env(cfg))
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        logger.warning(
            "isolate_vocals fail-closed (%s): %s: %s — refusing to transcribe the mix",
            audio_path,
            type(exc).__name__,
            str(exc)[:160],
        )
        raise ToolchainMissingError(f"demucs unavailable ({type(exc).__name__}: {str(exc)[:160]})") from exc
    if r.returncode != 0:
        tail = (r.stderr or "")[-300:].strip()
        logger.warning(
            "isolate_vocals fail-closed (%s): demucs rc=%s: %s — refusing to transcribe the mix",
            audio_path,
            r.returncode,
            tail,
        )
        raise ToolchainMissingError(f"demucs rc={r.returncode}: {tail}")
    vocals = Path(out_dir) / model / Path(audio_path).stem / "vocals.mp3"
    if not vocals.exists():
        logger.warning(
            "isolate_vocals fail-closed (%s): demucs rc=0 but %s missing — refusing to transcribe the mix",
            audio_path,
            vocals,
        )
        raise ToolchainMissingError(f"demucs rc=0 but {vocals} missing")
    return str(vocals)
