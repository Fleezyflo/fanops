# src/fanops/speech_trust.py
"""Which lines of a transcript can be trusted. Only those are used: to pick moments, to quote a clip, and to find out who
speaks in a wide video."""

from __future__ import annotations

from pathlib import Path

from fanops.controlio import read_json
from fanops.errors import ControlFileError
from fanops.models import Segment, Source, Transcript

_AVG_LOGPROB_MIN = -1.0
_COMPRESSION_RATIO_MAX = 2.4

_SCRIPT_LATIN_ON_AR = 0.70  # Latin-majority segment on an ar source -> junk transliteration
_SCRIPT_CJK_ON_EN_AR = 0.30  # CJK-majority segment on en/ar source -> junk hallucination
_SPEECH_MIN_WORDS = 2  # of a window in which somebody talks


def usable_transcript(path: Path) -> Transcript | None:
    """The transcript in this file. None when it cannot be read, or lacks what speech recognition says about its own
    certainty: then the video is transcribed again, which writes the file anew."""
    try:
        said = read_json(path, Transcript)
    except ControlFileError:
        return None
    sure = all("avg_logprob" in s and "compression_ratio" in s for s in said["segments"] if s["text"].strip())
    return said if sure else None


def lang_base(tag: str | None) -> str | None:
    if not tag:
        return None
    base = tag.strip().lower().replace("_", "-").split("-", 1)[0]
    return base or None


def _script_counts(text: str) -> tuple[int, int, int]:
    """Return (alpha, latin, cjk) char counts for script-coherence checks."""
    alpha = latin = cjk = 0
    for c in text or "":
        if not c.isalpha():
            continue
        alpha += 1
        o = ord(c)
        if "\u0600" <= c <= "\u06ff":
            pass  # Arabic — not latin
        elif o < 128 or (0x00C0 <= o <= 0x024F):
            latin += 1  # Basic Latin + Latin-1 supplement
        elif 0x4E00 <= o <= 0x9FFF or 0x3040 <= o <= 0x30FF:
            cjk += 1
    return alpha, latin, cjk


def _segment_script_coherent(text: str, *, src_lang: str | None) -> bool:
    """L2: reject obvious script flaps (Arabic-as-Latin junk, CJK on en/ar sources). Fail-open when unknown."""
    base = lang_base(src_lang)
    alpha, latin, cjk = _script_counts(text)
    if not alpha:
        return False
    if base == "ar" and latin / alpha > _SCRIPT_LATIN_ON_AR:
        return False
    return not (base in ("en", "ar") and cjk / alpha > _SCRIPT_CJK_ON_EN_AR)


def trust_tier(seg: Segment, *, src_lang: str | None = None) -> str:
    """How far a line can be trusted. `rejected` has no text, the letters of another language, or is one of which the
    decoder itself was not sure. `degraded` comes from an old file that does not say how sure it was. The rest is `full`.
    `no_speech_prob` decides nothing: it says for a whole window whether it is speech or music, so rap over a beat scores 0.8
    to 0.9 although the decoder is sure of the lyrics, and silence was left out before."""
    if not _segment_script_coherent(seg["text"], src_lang=src_lang):
        return "rejected"
    sure, repeats = seg.get("avg_logprob"), seg.get("compression_ratio")
    if sure is None or repeats is None:
        return "degraded"
    return "full" if sure >= _AVG_LOGPROB_MIN and repeats <= _COMPRESSION_RATIO_MAX else "rejected"


def finalize_segments(raw: list[Segment], src_lang: str | None) -> list[Segment]:
    """The lines as the ledger keeps them: without spaces around them, and with how far each can be trusted."""
    out: list[Segment] = []
    for s in raw:
        tier = trust_tier(s, src_lang=src_lang)
        out.append({**s, "text": s["text"].strip(), "trust_tier": tier, "trusted": tier == "full"})
    return out


def segment_trusted(seg: Segment, *, src_lang: str | None = None) -> bool:
    """True only for full-trust segments (L1 metadata pass + L2 script coherence).
    Always recomputes from quality keys — a stored trust_tier is a snapshot, not authority
    (a stale rejected stamp from a previous formula must not freeze live lyrics as junk)."""
    return trust_tier(seg, src_lang=src_lang) == "full"


def trusted_segments(transcript: list[Segment] | None, *, src_lang: str | None = None) -> list[Segment]:
    """Filter to full-trust segments only; None/[] -> []. Recomputes; ignores stored trust_tier."""
    return [s for s in (transcript or []) if segment_trusted(s, src_lang=src_lang)]


def window_has_trusted_speech(src: Source, start: float, end: float) -> bool:
    """True when trusted transcript segments overlap [start,end) with >= _SPEECH_MIN_WORDS tokens."""
    lines = trusted_segments(src.transcript, src_lang=src.language)
    said = [tok for s in lines if s["end"] > start and s["start"] < end for tok in s["text"].split()]
    return sum(any(c.isalpha() for c in tok) for tok in said) >= _SPEECH_MIN_WORDS


def excerpt_for_window(
    src: Source, start: float, end: float, *, max_chars: int = 240, spans: list[tuple[float, float]] | None = None
) -> str:
    """What is said, and can be trusted, between `start` and `end`, at most `max_chars` of it. Of a joined clip, two or more
    `spans`, only what is said in one of them, and not what lies between."""
    shown = spans if spans and len(spans) >= 2 else [(start, end)]
    lines = trusted_segments(src.transcript, src_lang=src.language)
    said = (s["text"].strip() for s in lines if any(s["end"] > a and s["start"] < b for a, b in shown))
    return " ".join(text for text in said if text)[:max_chars]
