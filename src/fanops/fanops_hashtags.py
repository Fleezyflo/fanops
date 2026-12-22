# src/fanops/fanops_hashtags.py
"""The `fanops hashtags discover` / `renominate` commands.

The measurement cache writer lives in `hashtag_scrape_policy` (cooldown/budget), `ig_safari_shell`
(Safari tick slot), and `hashtag_refresh` (refresh/remesure orchestration)."""

from __future__ import annotations

from fanops.config import Config
from fanops.log import get_logger


def cmd_hashtags_discover(cfg: Config) -> int:
    """`fanops hashtags discover` — each native source's lock. READ-ONLY, ZERO NETWORK."""
    from fanops.ledger import Ledger
    from fanops.source_tags_sidecar import load_source_tag_locks

    log = get_logger(cfg)
    try:
        led = Ledger.load(cfg)
    except Exception as exc:  # noqa: BLE001 — log the load failure, then exit non-zero
        get_logger(cfg)("hashtags", "-", "discover_skipped", level="warning", err=str(exc)[:160])
        return 1
    table = load_source_tag_locks(cfg)
    n = 0
    for src in led.sources.values():
        if getattr(src, "origin_kind", "native") == "third_party":
            continue
        sid = str(getattr(src, "id", "") or "")
        if not sid:
            continue
        rec = table.get(sid) if isinstance(table.get(sid), dict) else {}
        lock = [t for t in (rec.get("lock") or []) if isinstance(t, str)]
        at = rec.get("researched_at")
        if isinstance(at, str) and at.strip():
            state = "empty" if not lock else "ready"
        elif rec:
            state = "in_progress"
        else:
            state = "missing"
        log("hashtags", sid, "lock", state=state, n=len(lock), tags=", ".join(lock[:12]))
        n += 1
    if not n:
        log("hashtags", "-", "no_sources", level="warning", hint="ingest a native source first")
        return 0
    log(
        "hashtags",
        "-",
        "discover_done",
        sources=n,
        hint="posted tags = exactly 3 catalog names this clip names, active on the post's platform; "
        "fewer and the post is held",
    )
    return 0


def cmd_hashtags_renominate(cfg: Config, source_id: str) -> int:
    """`fanops hashtags renominate <source_id>` — re-open one source's catalog. The next tick names the
    source again from its transcript and judges its clips against the new names; its posts are held
    until three qualify. Writes only the sidecar row's `catalog_at`. Exit 1 when there is nothing to re-open."""
    from fanops.source_tags_sidecar import clear_catalog_at

    log = get_logger(cfg)
    if not clear_catalog_at(cfg, source_id):
        log(
            "hashtags",
            source_id,
            "renominate_skipped",
            level="warning",
            reason="no catalog on this source: unknown id, or not named yet (it is named on its own)",
        )
        return 1
    log("hashtags", source_id, "renominate_queued", hint="the next tick names this source again")
    return 0
