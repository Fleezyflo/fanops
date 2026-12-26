"""How many followers each account has, counted once a day. Zernio knows it for the channels that are connected there."""

from __future__ import annotations

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.post.zernio import ZERNIO_ERRORS, zernio_account_followers
from fanops.timeutil import operator_local_day


def refresh_account_stats_if_due(cfg: Config) -> None:
    """Write down today's followers of every active account, the sum over its channels. The first pass of a day asks, and the
    next one again when Zernio did not answer. An account that Zernio does not count gets no row."""
    today = operator_local_day(cfg.host.now(), cfg.settings.FANOPS_OPERATOR_TZ)
    if today is None or not cfg.backend_has_creds("zernio"):
        return
    if any(today in days for days in Ledger.followers(cfg).values()):
        return
    log = get_logger(cfg)
    try:
        found = zernio_account_followers(cfg)
    except ZERNIO_ERRORS as exc:
        log("followers", "-", "not_counted", level="warning", err=str(exc)[:160])
        return
    counts: dict[str, int] = {}
    for a in Accounts.load(cfg).active():
        if mine := [found[i] for i in set(a.integrations.values()) if i in found]:
            counts[a.handle] = sum(mine)
    Ledger.record_followers(cfg, today, counts)
    log("followers", "-", "recorded", accounts=len(counts), total=sum(counts.values()))
