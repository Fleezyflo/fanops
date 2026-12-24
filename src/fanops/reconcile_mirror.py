"""Reconcile read-phase routing (Zernio poll keys).

Splits the network READ shape from reconcile_posts' in-lock APPLY: Zernio per-post status pollers keyed by
submission_id routing, and the (_reconcile_reads) partition into token_only / polled surfaces."""

from __future__ import annotations

import re
from collections.abc import Callable

from fanops.config import Config
from fanops.errors import NoStatusBackendError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Platform, PostState, is_real_submission_id

# A Postiz cuid2 left on a post whose channel now routes to Zernio (the retired backend's ids persist on the
# rows it published). GET /posts/{id} 400s Invalid post ID format, so it is visited, never polled.
_POSTIZ_CUID = re.compile(r"^c[a-z0-9]{24}$")

# States whose true outcome is unknown and pollable: a publish was (or may have been) sent.
_RECONCILABLE = (PostState.submitting, PostState.submitted, PostState.needs_reconcile)
# INVARIANT (report 11 §5, I-7) — `Post.reconcile_candidate_id` is NEVER a poll key here, and this set is
# exactly why. A candidate is an UNPROVEN pointer a backend handed back on a duplicate signal (a Zernio 409's
# details.existingPostId): it names a record the BACKEND holds, which is not evidence that OUR post is that
# record. `needs_reconcile` is deliberately IN _RECONCILABLE, so if a candidate were ever parked in
# `submission_id` (or joined the poll keys below), this module would poll it, find it live — OF COURSE it is
# live, that is WHY the backend rejected us as a duplicate — and promote OUR row to `published` carrying
# ANOTHER post's permalink. Silent misattribution, indistinguishable from a real publish.
# Therefore: poll keys are `submission_id` ONLY (_reconcilable_routing / reconcile_posts below); a candidate
# is operator-facing evidence, cleared only when an explicit identity decision resolves the record. Pinned by
# the never-polls / never-promotes negative controls in tests/test_zernio_idempotency.py.
GetStatus = Callable[[str], dict]


def _status_client_for(cfg: Config, backend: str, led: Ledger) -> GetStatus:
    # One backend's per-post status poller. Zernio has a TRUE per-post status endpoint (a bound
    # get_status, no date window). An unknown backend FAILS CLOSED + legibly. Lazy imports keep deps off the
    # core path. YouTube reads each video with its own channel's grant, which `led` names.
    if backend == "zernio":
        from fanops.post.metrics.zernio_read import ZernioStatusClient

        return ZernioStatusClient(cfg).get_status
    if backend == "youtube":
        from fanops.post.metrics.youtube_read import YouTubeStatusClient

        return YouTubeStatusClient(cfg, led).get_status
    raise ValueError(f"unknown backend {backend!r}: no status client (expected zernio or youtube)")


def _reconcilable_routing(cfg: Config, led: Ledger) -> dict[str, str]:
    """{submission id: provider of the post's channel} for every post reconcile may ask about: the pending ones, and the
    failed ones, because a failed TikTok post is asked about too. A post without a submission id stands under its own id,
    so the read split can still visit it. A post whose channel has no provider (a retired backend included) is left out,
    never asked of the wrong client. So is every post while accounts.json cannot be read: that is logged here, and
    publish surfaces it loudly."""
    from fanops.accounts import load_accounts_safe

    accounts, err = load_accounts_safe(cfg)
    if err:
        get_logger(cfg)("backend_route", "accounts", "load_failed", err=err)
    return {
        p.submission_id or p.id: prov
        for p in led.posts.values()
        if p.state in (*_RECONCILABLE, PostState.failed)
        and (prov := accounts.effective_provider(p.account, p.platform))
    }


def _poll_backend_for_sid(routing: dict[str, str], sid: str) -> str:
    """The provider that knows this submission. Without one nobody is asked."""
    if sid not in routing:
        raise NoStatusBackendError("reconcile: no live status backend (the channel has no provider)")
    return routing[sid]


def _default_get_status(cfg: Config, led: Ledger) -> GetStatus:
    """Asks about a submission at its channel's provider. Each provider's client is made when it is first needed."""
    routing = _reconcilable_routing(cfg, led)
    clients: dict[str, GetStatus] = {}

    def poll(sid: str) -> dict:
        backend = _poll_backend_for_sid(routing, sid)
        if backend not in clients:
            clients[backend] = _status_client_for(cfg, backend, led)
        return clients[backend](sid)

    return poll


def _reconcile_reads(cfg: Config, snapshot: Ledger, log) -> tuple[list, list]:
    """Split the reconcile surface into what is READ and what is only VISITED. Returns (token_only, polled).

    Fetch = polled. Network. Visit = token_only + local apply. No network. Age ladder and husk reject run
    even when fetch is empty. Unpollable is not invisible: a leftover Postiz cuid on a Zernio channel is the
    same miss as `fanops_` — do not GET it; still visit it.

      token_only — unpollable, still visited. A `fanops_` client token, a pending post with no id (a re-queue
                   clears the token), OR a leftover Postiz cuid on a Zernio channel. There is nothing to poll — but
                   the post is still VISITED, because the (state, age) escalation is what un-strands it.
      polled     — pending or TikTok `failed` with a REAL submission id that is not a leftover Postiz cuid:
                   the per-post GET /posts/{id}. A resting (published/analyzed) post is out of the surface
                   entirely, and so is any other held post (`queued`/`error`, non-TikTok `failed`).

    A post whose channel resolves to no live provider (a retired backend included) is skipped and logged:
    it is work not done."""
    routing = _reconcilable_routing(cfg, snapshot)
    token_only, polled = [], []
    for p in snapshot.posts.values():
        tiktok_failed = p.platform is Platform.tiktok and p.state is PostState.failed
        if not (p.state in _RECONCILABLE or (tiktok_failed and p.submission_id)):
            continue
        try:
            _poll_backend_for_sid(routing, p.submission_id or p.id)
        except NoStatusBackendError:
            log("reconcile", p.id, "skipped: no live provider")
            continue
        if not is_real_submission_id(p.submission_id):
            token_only.append(p)  # neither a fanops_ birth token nor a missing id is a GET key (I4)
        elif _POSTIZ_CUID.match(p.submission_id):
            log("reconcile", p.id, "skipped: postiz id on zernio channel")
            token_only.append(p)  # unpollable, still visited
        else:
            polled.append(p)  # Zernio: per-post GET of a real backend id
    return token_only, polled
