"""Caption ingest helpers: brand-risk, language, request parsing."""

from __future__ import annotations

import json
import re

from fanops.agentstep import request_path
from fanops.config import Config
from fanops.hashtags import CAPTION_TAG_RE
from fanops.models import CaptionRequest, CaptionSet

# DEFAULT English off-brand / begging / main-brand-linkage anti-patterns. Operator-overridable
# via 00_control/tuning.json -> "offbrand_en" (audit b); when that key is present it REPLACES this
# list. These stay the in-code fallback used whenever no override is supplied.
_OFFBRAND_EN = [
    r"\bsorry\b",
    r"\bpls\b",
    r"\bplease stream\b",
    r"🥺",
    r"\bbeg(ging)?\b",
    r"\bofficial (drop|release)\b",
    r"\bfrom the label\b",
    r"\blink in bio\b",
]
# DEFAULT Arabic equivalents (FIX F33): please / please listen / link in bio / begging / sorry.
# Operator-overridable via tuning.json -> "offbrand_ar".
_OFFBRAND_AR = [r"من فضلك", r"رجاء", r"أرجوكم?", r"اسمعوا", r"لينك في البايو", r"الرابط في البايو", r"آسف", r"بليز"]
# Precompiled DEFAULT matcher (compiled once at import — the no-override hot path stays fast).
_RE = re.compile("|".join(_OFFBRAND_EN + _OFFBRAND_AR), re.IGNORECASE)


def _risk_re(cfg: Config | None) -> re.Pattern[str]:
    """Effective brand-risk matcher. With no cfg (or no tuning override) returns the precompiled
    DEFAULT _RE. When tuning.json supplies "offbrand_en"/"offbrand_ar", those lists REPLACE the
    corresponding default (clearest contract: the operator sees exactly the set they wrote) and we
    compile at CALL TIME. A present-but-empty list disables that language's patterns. A bad regex
    in the override falls back to the default matcher rather than crashing an autonomous run."""
    if cfg is None:
        return _RE
    t = cfg.tuning()
    if "offbrand_en" not in t and "offbrand_ar" not in t:
        return _RE  # no override -> default fast path
    en = t.get("offbrand_en", _OFFBRAND_EN)
    ar = t.get("offbrand_ar", _OFFBRAND_AR)
    pats = [p for p in list(en) + list(ar) if p]  # drop empties so "" can't match-all
    if not pats:
        return re.compile(r"(?!)")  # an operator who cleared both lists -> never flags
    try:
        return re.compile("|".join(pats), re.IGNORECASE)
    except re.error:
        return _RE  # malformed override regex -> safe default


def brand_risk_flag(caption: str, cfg: Config | None = None) -> str | None:
    m = _risk_re(cfg).search(caption or "")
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


def _lang_base(tag: str | None) -> str | None:
    """Normalise an IETF-ish language tag to its base subtag for comparison (AUDIT H5 hardening).
    A Phase-C skeptic proved the naive exact-string compare HELD legitimate same-language captions
    whose tag carried a region subtag or different casing — `en-US`, `EN`, `en-GB`, `"en "` were all
    wrongly held against an `en` source (a harmful false-positive that, for an autonomous run,
    silently wedges the clip). Real LLM/Whisper language tags routinely use those variants. We
    therefore compare BASE language only: lowercase, strip surrounding whitespace, and take the
    primary subtag before the first '-' or '_'. None/empty stays None (callers treat unknown as
    'not a declared mismatch' — see ingest_captions)."""
    if not tag:
        return None
    base = tag.strip().lower().replace("_", "-").split("-", 1)[0]
    return base or None


def _request_surfaces(cfg: Config, clip_id: str) -> dict[str, str | None]:
    """The caption request is the source of truth for completeness: the surfaces ASKED for, each with its platform.
    Pure read."""
    req = json.loads(request_path(cfg, "captions", clip_id).read_text())
    return {s["surface"]: s.get("platform") for s in req.get("surfaces", [])}
