"""The operator's brief, `00_control/context.md`: it goes into every question for picks, hooks and captions. A brief
that is missing, empty or too long is a warning in the log and stops nothing. The doctor names it as well."""

from __future__ import annotations

import hashlib
import logging

from fanops.config import Config

logger = logging.getLogger("fanops.control")

# A longer text is no brief, and every question would carry it.
_MAX_GUIDANCE_BYTES = 32_768


def load_guidance(cfg: Config) -> str:
    """The brief, as it goes into the questions. "" when there is none or it cannot be read."""
    p = cfg.context_path
    if not p.exists():
        logger.warning("no brand brief: %s is missing — clips/captions will be UNGROUNDED (run `fanops doctor`)", p)
        return ""
    try:
        text = p.read_text()
    except OSError as e:
        logger.warning("could not read %s (%s) — proceeding UNGROUNDED", p, e)
        return ""
    if not text.strip():
        logger.warning("empty brand brief: %s has no content — clips/captions will be UNGROUNDED", p)
        return ""
    raw = text.encode("utf-8")
    if len(raw) > _MAX_GUIDANCE_BYTES:
        # The cut may fall into the middle of a letter.
        text = raw[:_MAX_GUIDANCE_BYTES].decode("utf-8", "ignore")
        logger.warning("brand brief %s exceeds %d bytes — truncating the injected guidance", p, _MAX_GUIDANCE_BYTES)
    return text


def guidance_sha(cfg: Config) -> str:
    """A short fingerprint of the brief as the questions carry it, 'absent' without one. The log has it with every
    question, so a clip can be traced to the brief it was made from."""
    text = load_guidance(cfg)
    if not text:
        return "absent"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
