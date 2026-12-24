# src/fanops/hashtag_refresh.py
"""Measures the names that unsent Instagram posts can ship: the most likes of a Reel posted under the name in the last
seven days. Kept in `00_control/hashtags.json` and read by `tag_activity`.

The names go in the order of their posts' slots. Meta's Hashtag Search is asked first, for the 30 names it answers in
seven days; Instagram's own search page in each login's Safari takes what is left, one name for each login in a tick.
Meta can only add a number. That there is no recent Reel, only the search page says. Until 16 February 2027 Meta's list
holds no Reel at all, so one look at it is enough and Safari takes every name."""

from __future__ import annotations

from fanops.config import Config
from fanops.controlio import control_file_txn, write_json_atomic
from fanops.errors import redact
from fanops.hashtag_scrape_policy import _clear_cooldown, _healthy_scrape_users
from fanops.hashtags import LIKES, LIKES_AT, load_measurements
from fanops.ig_hashtag_scrape import ScrapeUnavailable, ensure_scrape_safari, safari_profile_name, scrape_users
from fanops.ig_safari_shell import InstagramStop, NoAnswer, WebThrottled, safari_logged_in
from fanops.ig_web_scrape import open_web_session
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.meta_graph import (
    GraphListsNoReels,
    GraphQuotaExhausted,
    GraphRefused,
    GraphThrottled,
    GraphUnreachable,
    recently_searched,
    resolve_hashtag,
    top_reel_likes,
)
from fanops.tag_activity import _is_due
from fanops.tag_line import demand
from fanops.timeutil import iso_z

_METAS_NAMES = 30  # names Meta answers for one login in any seven days
_NO_SUCH_NAME = 100  # Meta's code for a name it does not have; every other refusal is the login's


def measure_instagram(cfg: Config) -> None:
    """The run loop's Instagram step: every name that is due, the next post's first."""
    known, now = load_measurements(cfg), cfg.host.now()
    due = [name for name in demand(cfg, Ledger.load(cfg), "instagram") if _is_due(known.get(name), now)]
    if not due:
        return
    if cfg.meta_graph_token and cfg.meta_ig_user_id:
        due = _ask_meta(cfg, due)
    _ask_safari(cfg, due)


def _ask_meta(cfg: Config, names: list[str]) -> list[str]:
    """Store the numbers Meta has and return the rest. A name that counts this week is asked again for nothing. A name
    without a number is part of the rest; a list without Reels, a refused login, a spent week or an outage leaves all
    that follow."""
    left: list[str] = []
    try:
        counted = recently_searched(cfg)
        for name in names:
            if name not in counted and len(counted) >= _METAS_NAMES:
                left.append(name)
                continue
            try:
                node = counted.get(name) or resolve_hashtag(cfg, name)
                likes = top_reel_likes(cfg, node, now=cfg.host.now()) if node else None
            except GraphRefused as exc:
                if exc.code != _NO_SUCH_NAME:
                    raise
                left.append(name)
                continue
            if node:
                counted[name] = node
            if likes:
                _store(cfg, name, likes, "graph")
            else:
                left.append(name)
    except (GraphListsNoReels, GraphQuotaExhausted, GraphRefused, GraphThrottled, GraphUnreachable) as exc:
        code, said = getattr(exc, "code", None), redact(str(exc), cfg.meta_graph_token)
        level = {GraphRefused: "error", GraphListsNoReels: "info"}.get(type(exc), "warning")  # only a refusal stays
        get_logger(cfg)("tags", "meta", "meta_stopped", level=level, reason=type(exc).__name__, code=code, err=said)
        known, now = load_measurements(cfg), cfg.host.now()
        return [name for name in names if _is_due(known.get(name), now)]
    return left


def _ask_safari(cfg: Config, names: list[str]) -> None:
    """One search for each login that may be asked. A login that is stopped leaves its name to the next one; a name whose
    search went out and got no answer steps aside for a day, so that it cannot hold up the names behind it."""
    waiting = list(names)
    for login in _healthy_scrape_users(cfg, cfg.host.now()):
        if not waiting:
            return
        try:
            likes = open_web_session(cfg, login).top_reel_likes(waiting[0])
        except (ScrapeUnavailable, InstagramStop) as exc:
            passing = isinstance(exc, (ScrapeUnavailable, NoAnswer, WebThrottled))
            kind, level = type(exc).__name__, "warning" if passing else "error"
            get_logger(cfg)("tags", login, "login_stopped", level=level, reason=kind, tag=waiting[0], err=str(exc))
            if isinstance(exc, NoAnswer):
                _note(cfg, waiting.pop(0), source="safari", failed={"reason": kind, "at": iso_z(cfg.host.now())})
            continue
        _store(cfg, waiting.pop(0), likes, "safari")


def _store(cfg: Config, name: str, likes: float | None, source: str) -> None:
    """Keep one answer at once. Without a recent Reel the older number stays with its own date, and stops counting when
    that is seven days old."""
    at = iso_z(cfg.host.now())
    _note(cfg, name, source=source, measured_at=at, failed=None, **({LIKES: likes, LIKES_AT: at} if likes else {}))
    number = int(likes) if likes else "no recent Reel"
    get_logger(cfg)("tags", name, "measured", platform="instagram", number=number, source=source)


def _note(cfg: Config, name: str, **fields: object) -> None:
    with control_file_txn(cfg.control / "hashtags.lock", mkdir_parent=True):
        table = load_measurements(cfg)
        table[name] = {k: v for k, v in {**table.get(name, {}), **fields}.items() if v is not None}
        write_json_atomic(cfg.hashtags_path, table)


def ask_unsourced_again(cfg: Config) -> None:
    """Once, beside the ledger's own migration: a row without a number that names no source goes, so its name is asked
    again. Until 24 December 2026 Meta's list without Reels was stored as "no recent Reel"."""
    with control_file_txn(cfg.control / "hashtags.lock", mkdir_parent=True):
        table = load_measurements(cfg)
        kept = {name: rec for name, rec in table.items() if LIKES in rec or "source" in rec}
        if len(kept) < len(table):
            write_json_atomic(cfg.hashtags_path, kept)
            get_logger(cfg)("tags", "-", "asked_again", names=len(table) - len(kept))


def cmd_hashtags_scrape_login(cfg: Config) -> int:
    """`fanops hashtags scrape-login` — the Safari seat check, run after the operator logs in.

    For every FANOPS_IG_SCRAPE_USER: seat the account's Safari profile on Instagram (`ensure_scrape_safari`
    reopens a closed profile window) and read whether the tab is a login wall (`safari_logged_in` reads
    the tab's location and DOM — no Instagram API request). Logged in → clear THAT user's cooldown,
    auth hold included (MOL-858: peers keep their own). Exit 0 when at least one user cleared, else 2."""
    log, cleared = get_logger(cfg), 0
    users = scrape_users(cfg)
    if not users:
        log("hashtags", "-", "scrape_login_failed", level="error", reason="FANOPS_IG_SCRAPE_USER unset")
    for user in users:
        why = f'log in to Instagram in Safari\'s "{safari_profile_name(user)}" window'
        try:
            seated = ensure_scrape_safari(cfg, user) and safari_logged_in(cfg, user)
        except ScrapeUnavailable as e:
            seated, why = False, str(e)[:200]
        if not seated:
            log("hashtags", "-", "scrape_login_failed", level="error", user=user, reason=why)
            continue
        _clear_cooldown(cfg, user)
        cleared += 1
        log("hashtags", "-", "scrape_login_ok", user=user, cooldown="cleared")
    return 0 if cleared else 2
