"""Caption ingest helpers: brand-risk, language, request parsing."""

from __future__ import annotations

import json
import re

from fanops.agentstep import request_path
from fanops.config import Config
from fanops.hashtags import CAPTION_TAG_RE
from fanops.models import CaptionRequest, CaptionSet

# Begging, and what gives a fan account away as the label's own. In English and in Arabic (please, please listen, link in
# bio, sorry).
_OFFBRAND = re.compile(
    r"\bsorry\b|\bpls\b|\bplease stream\b|🥺|\bbeg(ging)?\b|\bofficial (drop|release)\b|\bfrom the label\b|\blink in bio\b"
    r"|من فضلك|رجاء|أرجوكم?|اسمعوا|لينك في البايو|الرابط في البايو|آسف|بليز",
    re.IGNORECASE,
)


def brand_risk_flag(caption: str) -> str | None:
    m = _OFFBRAND.search(caption or "")
    return (f"off-brand / breaks bravado guardrail: matched '{m.group(0)}'") if m else None


def is_tags_only_caption(caption: str) -> bool:
    """True when `caption` is empty/whitespace, or only hashtags + leftover punctuation.

    After stripping `hashtags.CAPTION_TAG_RE` matches plus leftover punctuation/whitespace, nothing
    remains → True. A sentence plus tags → False."""
    text = caption or ""
    if not text.strip():
        return True
    text = CAPTION_TAG_RE.sub("", text)
    return re.sub(r"[\s\W_]+", "", text, flags=re.UNICODE) == ""


def unanswered(question: CaptionRequest, answer: CaptionSet) -> list[str]:
    """The channels of a caption question for which the answer has no sentence. A line of hashtags is none."""
    said = {item.surface for item in answer.items if not is_tags_only_caption(item.caption)}
    return [s.surface for s in question.surfaces if s.surface not in said]


def request_surfaces(cfg: Config, clip_id: str) -> dict[str, str | None]:
    """The caption request is the source of truth for completeness: the surfaces ASKED for, each with its platform.
    Pure read."""
    req = json.loads(request_path(cfg, "captions", clip_id).read_text())
    return {s["surface"]: s.get("platform") for s in req.get("surfaces", [])}
