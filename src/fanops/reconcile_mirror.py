"""Which posts `reconcile` asks about, and at which provider."""

from __future__ import annotations

from collections.abc import Callable

from fanops.accounts import load_accounts_safe
from fanops.config import Config
from fanops.errors import NoStatusBackendError
from fanops.ledger import Ledger
from fanops.log import Logger, get_logger
from fanops.models import Platform, Post, PostState, PostStatus, is_real_submission_id
from fanops.post.providers import get_provider

# Such a post was sent, or may have been, and nobody knows yet what became of it.
RECONCILABLE = (PostState.submitting, PostState.submitted, PostState.needs_reconcile)
# A post is asked about by its `submission_id` and by nothing else. `Post.reconcile_candidate_id` names another post at
# the provider: asked about, it would be found live, and this one would be published with the other one's link.
GetStatus = Callable[[str], PostStatus]


def reconcilable_routing(cfg: Config, led: Ledger) -> dict[str, str]:
    """{submission id: provider of the post's channel} for every post reconcile may ask about: the pending ones, and the
    failed ones, because a failed TikTok post is asked about too. A post without a submission id stands under its own
    id, so that it is still visited.

    A post whose channel has no provider is left out, never asked of the wrong one. So is every post while
    accounts.json cannot be read, which is logged."""
    accounts, err = load_accounts_safe(cfg)
    if err:
        get_logger(cfg)("backend_route", "accounts", "load_failed", err=err)
    return {
        p.submission_id or p.id: prov
        for p in led.posts.values()
        if p.state in (*RECONCILABLE, PostState.failed) and (prov := accounts.effective_provider(p.account, p.platform))
    }


def _poll_backend_for_sid(routing: dict[str, str], sid: str) -> str:
    """The provider that knows this submission. Without one nobody is asked."""
    if sid not in routing:
        raise NoStatusBackendError("reconcile: no live status backend (the channel has no provider)")
    return routing[sid]


def default_get_status(cfg: Config, led: Ledger) -> GetStatus:
    """Asks about a submission at its channel's provider. Each provider's client is made when it is first needed."""
    routing = reconcilable_routing(cfg, led)
    clients: dict[str, GetStatus] = {}

    def poll(sid: str) -> PostStatus:
        backend = _poll_backend_for_sid(routing, sid)
        if backend not in clients:
            clients[backend] = get_provider(backend).status(cfg, led)
        return clients[backend](sid)

    return poll


def reconcile_reads(cfg: Config, snapshot: Ledger, log: Logger) -> tuple[list[Post], list[Post]]:
    """The posts of a pass, as (without a provider's id, to be asked about). Nobody can be asked about the first ones,
    but they are visited: their age still moves them (`reconcile._apply_age_terminal`). A post whose channel has no
    provider is in neither, which is logged."""
    routing = reconcilable_routing(cfg, snapshot)
    token_only: list[Post] = []
    polled: list[Post] = []
    for p in snapshot.posts.values():
        tiktok_failed = p.platform is Platform.tiktok and p.state is PostState.failed
        if not (p.state in RECONCILABLE or (tiktok_failed and p.submission_id)):
            continue
        try:
            _poll_backend_for_sid(routing, p.submission_id or p.id)
        except NoStatusBackendError:
            log("reconcile", p.id, "skipped: no live provider")
            continue
        if not is_real_submission_id(p.submission_id):
            token_only.append(p)
        else:
            polled.append(p)
    return token_only, polled
