"""What did well, and what to do with it. `classify_outcomes` names the best measured posts. `amplify` re-opens a moment
request on the source of each one that somebody saved or shared, with that moment as guidance, at most
MAX_AMPLIFY_PER_SOURCE times per source."""

from __future__ import annotations

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import LIFT_SCORE, Post, PostState, was_kept
from fanops.moments import request_moments

MAX_AMPLIFY_PER_SOURCE = 3


def classify_outcomes(led: Ledger, *, winner_pct: float = 0.3, per_surface: bool = False) -> list[str]:
    """The ids of the best `winner_pct` of the measured posts, at least one of each pool: all of them together, or with
    `per_surface` each account and platform for itself. A post whose score misses a primary count never wins."""
    pools: dict[tuple[str, str], list[Post]] = {}
    for p in led.posts.values():
        if p.state is PostState.analyzed and LIFT_SCORE in p.metrics:
            pools.setdefault((p.account, p.platform.value) if per_surface else ("", ""), []).append(p)
    winners: list[str] = []
    for key in sorted(pools):
        ranked = sorted(pools[key], key=lambda p: p.metrics[LIFT_SCORE], reverse=True)
        best = ranked[: max(1, round(len(ranked) * winner_pct))]
        winners.extend(p.id for p in best if not p.metrics.get("lift_degraded"))
    return winners


def amplify(
    led: Ledger,
    cfg: Config,
    winner_post_ids: list[str],
    *,
    max_amplify_per_source: int = MAX_AMPLIFY_PER_SOURCE,
    extra_guidance: str = "",
) -> Ledger:
    for pid in winner_post_ids:
        post = led.posts.get(pid)
        if post is None or not was_kept(post.metrics):
            continue  # nobody saved or shared it: its source is not mined for more
        clip = led.clips.get(post.parent_id)
        moment = led.moments.get(clip.parent_id) if clip else None
        src = led.sources.get(moment.parent_id) if moment else None
        if not src:
            continue
        # E1: per-source amplification budget. A MISSING key defaults to 0 (sources without the
        # count keep amplifying until they hit the cap). At/over the cap, skip the source entirely
        # — no write_request, no state flip — so an autonomous LLM can't grow one source endlessly.
        used = int(src.meta.get("amplify_count", 0))
        if used >= max_amplify_per_source:
            continue
        guidance = (
            f"AMPLIFY: a moment like '{moment.transcript_excerpt}' ({moment.reason}) "
            f"hit hard (lift={post.metrics.get(LIFT_SCORE)}). Find MORE moments in that "
            f"vein in this source — do not repeat the same timestamps."
        )
        if extra_guidance:
            guidance += f" {extra_guidance}"
        accts = Accounts.load(cfg)
        # T2.3: label the re-open as MACHINE work. This is the back door FANOPS_QUEUE_GATE never saw —
        # request_moments parks a non-operator origin under the gate instead of serving it.
        # MOL-840: spend budget only when the re-open was actually served. A park mints nothing
        # (pending_reopen is a new/replaced dict); charging parks silenced amplify after MAX ticks.
        before_park = src.meta.get("pending_reopen")
        led = request_moments(led, cfg, src.id, accounts=accts, guidance=guidance, origin="amplify")
        src = led.sources[src.id]
        after_park = src.meta.get("pending_reopen")
        if after_park is not None and after_park is not before_park:
            continue
        src.meta["amplify_count"] = used + 1
    return led
