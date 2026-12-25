"""One reconcile pass over a ledger in memory, for the tests of what an answer does to a post."""

from datetime import datetime

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Platform, PostState, is_real_submission_id
from fanops.reconcile import Reads, read_states, reconcile_posts
from fanops.reconcile_mirror import _RECONCILABLE, GetStatus, _default_get_status


def one_pass(led: Ledger, cfg: Config, get_status: GetStatus | None = None, *, now: datetime | None = None) -> Ledger:
    """`get_status(submission id)` is what the providers say; without it they are asked. Nobody looks for a post that lost
    its id: `reconcile_due` does that."""
    asked = [
        p
        for p in led.posts.values()
        if is_real_submission_id(p.submission_id)
        and (p.state in _RECONCILABLE or (p.platform is Platform.tiktok and p.state is PostState.failed))
    ]
    reads = Reads(under={p.id: p.submission_id for p in led.posts.values()})
    read_states(cfg, led, asked, get_status or _default_get_status(cfg, led), reads)
    return reconcile_posts(led, cfg, reads, now=now)
