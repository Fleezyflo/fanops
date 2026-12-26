# src/fanops/hashtag_scrape_policy.py
"""When an Instagram login may be asked: its count for the day, and how long it waits after Instagram refused it.

One file holds both, `00_control/.hashtag_scrape_cooldown.json`: {accounts: {login: {day, used, last_request_at,
updated_at, and after a refusal reason, streak, until}}}. Nothing here sleeps."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypedDict

from fanops.config import Config
from fanops.controlio import file_lock, read_json, write_json_atomic
from fanops.timeutil import parse_iso

_COOLDOWN_NAME = ".hashtag_scrape_cooldown.json"
_COOLDOWN_DELAYS_S = (30 * 60, 60 * 60, 2 * 60 * 60, 6 * 60 * 60)  # streak 1..N → 30m, 1h, 2h, 6h cap
SCRAPE_DAY_BUDGET = 40  # requests per login and UTC day
# Logged out, or asked to confirm something: only the operator ends it, with `fanops hashtags scrape-login`.
_AUTH_DEATH_REASON = "auth_death"

OUTAGE_REMEDY = {  # by the record's reason, for the doctor
    _AUTH_DEATH_REASON: (
        "Instagram refused the account in Safari — log in to Instagram in that account's Safari "
        "profile window, then run fanops hashtags scrape-login"
    ),
    "WebThrottled": "Instagram is rate-limiting; it ends on its own, no operator action does",
    "NoAnswer": "Instagram's search page gave no result; the next try follows on its own",
    "NotSent": (
        "Instagram's page did not send the search; the next try follows on its own. If it stays, Instagram changed its "
        "page and `ig_safari_shell` has to follow"
    ),
    "EndpointGone": (
        "Instagram retired this web endpoint (HTTP 404 page) — the account is still logged in; "
        "logging in again changes nothing"
    ),
    "budget": "today's requests for this login are used up; the next UTC day has new ones",
}
# A torn file makes every read here raise ControlFileError: no login is asked, and no wait clears it.
COOLDOWN_UNREADABLE_REMEDY = (
    "repair 00_control/" + _COOLDOWN_NAME + " to a JSON object (only the account records "
    "you restore survive) or delete it (every scrape account's auth hold, backoff and "
    "UTC-day request count is forgotten); fanops hashtags scrape-login does not clear it"
)


def _cooldown_path(cfg: Config) -> Path:
    return cfg.control / _COOLDOWN_NAME


class Login(TypedDict, total=False):
    """One login: its requests of the day, and after a refusal why it waits."""

    day: str
    used: int
    last_request_at: str
    updated_at: str
    reason: str
    streak: int
    until: str


class _Logins(TypedDict, total=False):
    accounts: dict[str, Login]


class Wait(TypedDict):
    """Why a login cannot be asked now. `until` is None where no time ends it."""

    reason: str
    until: str | None


def read_logins(cfg: Config) -> dict[str, Login]:
    """What is known of each login that was asked."""
    p = _cooldown_path(cfg)
    return read_json(p, _Logins).get("accounts", {}) if p.exists() else {}


def is_auth_hold(rec: Login) -> bool:
    return rec.get("reason") == _AUTH_DEATH_REASON


def _day_used(rec: Login, now: datetime) -> int:
    return rec.get("used", 0) if rec.get("day") == now.astimezone(UTC).date().isoformat() else 0


def _wait(rec: Login, now: datetime) -> Wait | None:
    if is_auth_hold(rec):
        return {"reason": _AUTH_DEATH_REASON, "until": None}
    until = rec.get("until")
    if until and now < parse_iso(until):
        return {"reason": rec.get("reason", ""), "until": until}
    if _day_used(rec, now) >= SCRAPE_DAY_BUDGET:
        tomorrow = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        return {"reason": "budget", "until": tomorrow.isoformat()}
    return None


def scrape_user_blocked(cfg: Config, user: str, now: datetime) -> bool:
    """True while this login has to wait. An unreadable cooldown file raises ControlFileError."""
    return _wait(read_logins(cfg).get(user, {}), now) is not None


def healthy_scrape_users(cfg: Config, now: datetime) -> list[str]:
    """The logins that may be asked now, the one that waited longest first; the order of the setting breaks a tie."""
    logins = read_logins(cfg)
    free = [u for u in cfg.settings.FANOPS_IG_SCRAPE_USER if _wait(logins.get(u, {}), now) is None]
    return sorted(free, key=lambda u: logins.get(u, {}).get("updated_at", ""))


def read_active_cooldown(cfg: Config, now: datetime) -> Wait | None:
    """Why no login can be asked, or None while one can. The login that is free soonest speaks for all."""
    logins, users = read_logins(cfg), cfg.settings.FANOPS_IG_SCRAPE_USER
    held = [wait for u in users if (wait := _wait(logins.get(u, {}), now)) is not None]
    return min(held, key=lambda wait: wait["until"] or "~") if held and len(held) == len(users) else None


def _free(rec: Login) -> None:
    """The login waits for nothing any more."""
    rec.pop("reason", None)
    rec.pop("until", None)
    rec.pop("streak", None)


@contextmanager
def _edit(cfg: Config, user: str) -> Generator[Login]:
    """Read-modify-write one login's record under the file's lock."""
    with file_lock(cfg, cfg.control / (_COOLDOWN_NAME + ".lock")):
        logins = read_logins(cfg)
        yield logins.setdefault(user, {})
        write_json_atomic(_cooldown_path(cfg), {"accounts": logins})


def charge_scrape_user(cfg: Config, user: str, stop: Exception | None = None) -> None:
    """Count one request that was just answered. A refusal (`stop`) also makes the login wait: until the operator logs in
    again after `LoginRequired` or `ChallengeRequired`, else 30 min, 1 h, 2 h, then 6 h for each one in a row."""
    now = cfg.host.now()
    with _edit(cfg, user) as rec:
        rec["used"], rec["day"] = _day_used(rec, now) + 1, now.astimezone(UTC).date().isoformat()
        rec["last_request_at"] = rec["updated_at"] = now.isoformat()
        streak = rec.get("streak", 0)
        _free(rec)
        if stop is None:
            return
        kind = type(stop).__name__
        rec["streak"] = streak + 1
        if kind in ("LoginRequired", "ChallengeRequired"):
            rec["reason"] = _AUTH_DEATH_REASON
        else:
            wait = _COOLDOWN_DELAYS_S[min(streak, len(_COOLDOWN_DELAYS_S) - 1)]
            rec["reason"], rec["until"] = kind, (now + timedelta(seconds=wait)).isoformat()


def clear_cooldown(cfg: Config, user: str) -> None:
    """The operator logged in again: this login may be asked, and its count for the day stays."""
    with _edit(cfg, user) as rec:
        _free(rec)
