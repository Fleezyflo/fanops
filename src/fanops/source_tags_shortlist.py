# src/fanops/source_tags_shortlist.py
"""Names a video: which hashtags say what it is about. Asked of the model once per video, from its title and transcript."""

from __future__ import annotations

from fanops.config import Config
from fanops.errors import ToolchainMissingError
from fanops.hashtags import _dedupe_norm
from fanops.ledger import Ledger
from fanops.llm_errors import LlmCallHeldError, LlmError, LlmRateLimitError
from fanops.log import get_logger
from fanops.models import Source
from fanops.source_tags_sidecar import (
    _has_catalog,
    clear_catalog_at,
    load_catalog,
    note_catalog_failed,
    retry_due,
    store_names,
)

_RESEARCH_CAP = 12
_RESEARCH_SCHEMA = {
    "type": "object",
    "properties": {"names": {"type": "array", "items": {"type": "string"}}},
    "required": ["names"],
}


def _prose(source: Source) -> str:
    """The transcript as running text."""
    return " ".join(t for seg in source.transcript or [] if (t := str(seg.get("text") or "").strip()))


def shortlist_source_tags(source: Source, excerpt: str, *, cfg: Config) -> list[str]:
    """One LLM pass: hashtag names for what THIS video is about, from its title and transcript.

    Inner whitespace is removed: a hashtag holds none, and nobody finds a spaced name.
    A reply with no names list raises LlmSchemaError: it is not an answer, so nothing is recorded.
    `cfg` is the root whose rate-limit breaker the call waits on.
    """
    from fanops.llm import claude_json_meta
    from fanops.llm_errors import LlmSchemaError

    title_line = f"title: {source.title.strip()}\n" if source.title and source.title.strip() else ""
    prompt = (
        "You name hashtags for THIS video for a fan account that reposts it.\n"
        "Every name must name something in THIS video: a person it shows or talks about, "
        "the event or case, the topic, or the genre.\n"
        "Each name is a hashtag a stranger already searches on Instagram, TikTok or YouTube "
        "to find a video like this.\n"
        "Write each as one word with no spaces, spelled the way people already tag it.\n"
        "No slogans, no sentence or thesis glued into one tag, no made-up compounds, "
        "no #fyp or #viral padding.\n"
        f"{title_line}"
        f"language: {source.language or ''}\n"
        f"transcript: {excerpt}\n"
        f"Return at most {_RESEARCH_CAP} names, most specific first."
    )
    data, _model, _unread = claude_json_meta(prompt, _RESEARCH_SCHEMA, cfg=cfg)
    names = data.get("names") if isinstance(data, dict) else None
    if not isinstance(names, list):
        raise LlmSchemaError(f"shortlist reply has no names list ({type(names).__name__})")
    return _dedupe_norm(["".join(n.split()) for n in names if isinstance(n, str)])[:_RESEARCH_CAP]


def name_next_source(cfg: Config) -> None:
    """The run loop's naming step: one question per tick, for the newest video that is transcribed and has no names. A
    video whose question failed waits until `retry_due`, and the next tick names another one. A refusal for rate, quota
    or login is not the video's, so nothing is noted against it."""
    now, table = cfg.host.now(), load_catalog(cfg)
    videos = Ledger.load(cfg).sources.values()
    for source in sorted(videos, key=lambda s: (s.created_at or "", s.id), reverse=True):
        row = table.get(source.id) or {}
        if source.transcript is not None and not _has_catalog(row) and retry_due(row.get("catalog_failed_at"), now):
            break
    else:
        return
    log = get_logger(cfg)
    try:
        names = shortlist_source_tags(source, _prose(source), cfg=cfg)
    except LlmCallHeldError:  # the breaker holds every call; it logged its trip
        return
    except (LlmError, ToolchainMissingError, OSError, ValueError, TypeError) as exc:
        if not isinstance(exc, LlmRateLimitError):
            note_catalog_failed(cfg, source.id, now)
        log("tags", source.id, "naming_failed", level="error", err=type(exc).__name__, detail=str(exc)[:160])
        return
    store_names(cfg, source.id, names, now)
    log("tags", source.id, "named", names=len(names), tags=" ".join(names))


def cmd_hashtags_renominate(cfg: Config, source_id: str) -> int:
    """`fanops hashtags renominate <source_id>` — re-open one source's catalogue. The next tick names the
    source again from its transcript and judges its clips against the new names; its posts are held
    until three qualify. Exit 1 when there is nothing to re-open."""
    log = get_logger(cfg)
    if not clear_catalog_at(cfg, source_id):
        why = "unknown id, or not named yet (it is named on its own)"
        log("tags", source_id, "renominate_skipped", level="warning", reason=why)
        return 1
    log("tags", source_id, "renominate_queued", hint="the next tick names this source again")
    return 0
