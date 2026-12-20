# src/fanops/source_tags_shortlist.py
"""LLM shortlist, transcript prose, and hydrate-from-known lock repair."""
from __future__ import annotations
import json
from pathlib import Path

from fanops.hashtags import (_dedupe_norm, _norm, _scrape_number, load_measurements,
                             lock_from_pile, like_rank_key)
from fanops.source_tags_sidecar import (_LOCK_N, _hydrate_stamp, _researched,
                                        _union_lock_meters, load_source_tag_locks)

_RESEARCH_CAP = 12
_CATALOG_CAP = 30
_RESEARCH_SCHEMA = {
    "type": "object",
    "properties": {"names": {"type": "array", "items": {"type": "string"}}},
    "required": ["names"],
}


def _prose(source, excerpt=None) -> str:
    """Title/language stay on the source; this is transcript as PROSE — not ASR tokens."""
    if isinstance(excerpt, str) and excerpt.strip():
        return excerpt.strip()
    raw = getattr(source, "transcript", None)
    if isinstance(raw, str):
        return raw.strip()
    if not isinstance(raw, list):
        return ""
    parts: list[str] = []
    for seg in raw:
        t = seg.get("text") if isinstance(seg, dict) else None
        if isinstance(t, str) and t.strip():
            parts.append(t.strip())
    return " ".join(parts)


def _transcript_json_path(cfg, source):
    raw = getattr(source, "source_path", None) or ""
    if not raw:
        return None
    return cfg.agent_io / "transcripts" / f"{Path(raw).stem}.json"


def _transcript_file_prose(cfg, source) -> str:
    """Whisper JSON when the ledger transcript is not adopted yet."""
    p = _transcript_json_path(cfg, source)
    if p is None or not p.exists():
        return ""
    try:
        data = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return ""
    segs = data.get("segments") if isinstance(data, dict) else None
    if not isinstance(segs, list):
        return ""
    parts: list[str] = []
    for seg in segs:
        t = seg.get("text") if isinstance(seg, dict) else None
        if isinstance(t, str) and t.strip():
            parts.append(t.strip())
    return " ".join(parts)


def shortlist_source_tags(source, excerpt, *, cfg) -> list[str]:
    """One LLM pass: hashtag names for what THIS video is about, from its title and transcript.

    Names only. Safari exact search admits them; a name it cannot find never reaches the lock.
    Inner whitespace is removed: a hashtag holds none, and a spaced name is a permanent exact_miss.
    A reply with no names list raises LlmSchemaError: it is not an answer, so nothing is recorded.
    `cfg` is the root whose rate-limit breaker the call waits on (the walk's research_fn binds it).
    """
    from fanops.llm import claude_json_meta
    from fanops.llm_errors import LlmSchemaError
    raw_title = getattr(source, "title", None)
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else ""
    title_line = f"title: {title}\n" if title else ""
    language = getattr(source, "language", None) or ""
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
        f"language: {language}\n"
        f"transcript: {excerpt or ''}\n"
        "Return at most 12 names, most specific first."
    )
    data, _model, _unread = claude_json_meta(prompt, _RESEARCH_SCHEMA, cfg=cfg)
    names = data.get("names") if isinstance(data, dict) else None
    if not isinstance(names, list):
        raise LlmSchemaError(f"shortlist reply has no names list ({type(names).__name__})")
    return _dedupe_norm(["".join(n.split()) for n in names if isinstance(n, str)])[:_RESEARCH_CAP]


def used_tags_for_source(led, sid: str) -> list[str]:
    """Hashtags already on THIS source's clips/posts. Not the global store."""
    counts: dict[str, int] = {}
    if led is None or not sid:
        return []
    clip_ids: set[str] = set()
    for clip in getattr(led, "clips", {}).values():
        mom = getattr(led, "moments", {}).get(getattr(clip, "parent_id", None))
        if mom is None or str(getattr(mom, "parent_id", "") or "") != sid:
            continue
        cid = str(getattr(clip, "id", "") or "")
        if cid:
            clip_ids.add(cid)
        meta = getattr(clip, "meta_captions", None)
        if not isinstance(meta, dict):
            continue
        for rec in meta.values():
            if not isinstance(rec, dict):
                continue
            for raw in rec.get("hashtags") or []:
                n = _norm(raw) if isinstance(raw, str) else ""
                if n:
                    counts[n] = counts.get(n, 0) + 1
    for post in getattr(led, "posts", {}).values():
        if str(getattr(post, "parent_id", "") or "") not in clip_ids:
            continue
        for raw in getattr(post, "hashtags", None) or []:
            n = _norm(raw) if isinstance(raw, str) else ""
            if n:
                counts[n] = counts.get(n, 0) + 1
    return sorted(counts, key=lambda t: (-counts[t], t))


def known_lock(names, measurements, used, n=12, keep=None) -> list[str]:
    """This-source used tags (measured first, 7d reel likes then likes), then keep, then like-ranked pile.

    Unmeasured used tags still belong — they already shipped on this video. Cap at n (12).
    The global store does not belong.
    """
    seen: set[str] = set()
    out: list[str] = []
    recs = measurements if isinstance(measurements, dict) else {}
    used_n = _dedupe_norm(used)
    used_n.sort(key=lambda t: (0 if _scrape_number(recs.get(t)) is not None else 1,
                               like_rank_key(t, recs.get(t))))
    for t in used_n:
        if t not in seen:
            seen.add(t)
            out.append(t)
        if len(out) >= n:
            return out[:n]
    for t in _dedupe_norm(keep):
        if t not in seen:
            seen.add(t)
            out.append(t)
        if len(out) >= n:
            return out[:n]
    for t in lock_from_pile(names, recs, n):
        if t not in seen:
            seen.add(t)
            out.append(t)
        if len(out) >= n:
            return out[:n]
    return out[:n]


def hydrate_locks_from_known(cfg, led) -> int:
    """Merge locks from tags this source already used. Zero network. Never researched_at.

    Does not open the caption gate. Does not recaption. Returns rows written.
    Not called from lock_ready_sources — optional / repair only.
    """
    if cfg is None or led is None:
        return 0
    table = load_source_tag_locks(cfg)
    measurements = dict(load_measurements(cfg))
    _union_lock_meters(table, measurements)
    n = 0
    for source in getattr(led, "sources", {}).values():
        if getattr(source, "origin_kind", "native") == "third_party":
            continue
        sid = str(getattr(source, "id", "") or "")
        if not sid:
            continue
        if _researched(table, sid):
            continue
        used = used_tags_for_source(led, sid)
        if not used:
            continue
        prior = table.get(sid) if isinstance(table.get(sid), dict) else {}
        pile = _dedupe_norm(prior.get("pile") if isinstance(prior.get("pile"), list) else [])
        verified = prior.get("verified") if isinstance(prior.get("verified"), list) else None
        names = _dedupe_norm(verified if verified else (prior.get("lock") or pile))
        keep = prior.get("lock") if _researched(table, sid) else []
        lock = known_lock(names, measurements, used, _LOCK_N, keep=keep)
        if not lock:
            continue
        if list(prior.get("lock") or []) == lock and (
            _researched(table, sid) or isinstance(prior.get("hydrated_at"), str)
        ):
            continue
        _hydrate_stamp(cfg, table, sid, pile, lock, measurements, prior=prior)
        n += 1
    return n
