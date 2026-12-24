# src/fanops/hashtag_scrape_policy.py
"""When an Instagram login may be asked: its count for the day, and how long it waits after Instagram refused it.

One file holds both, `00_control/.hashtag_scrape_cooldown.json`: {accounts: {login: {day, used, last_request_at,
updated_at, and after a refusal reason, streak, until}}}. Nothing here sleeps."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from fanops.config import Config
from fanops.controlio import control_file_txn, write_json_atomic
from fanops.errors import ControlFileError
from fanops.errors import reason as _reason
from fanops.ig_hashtag_scrape import scrape_users
from fanops.timeutil import parse_iso

_COOLDOWN_NAME = ".hashtag_scrape_cooldown.json"
_COOLDOWN_DELAYS_S = (30 * 60, 60 * 60, 2 * 60 * 60, 6 * 60 * 60)  # streak 1..N → 30m, 1h, 2h, 6h cap
_SCRAPE_DAY_BUDGET = 40  # requests per login and UTC day
# Logged out, or asked to confirm something: only the operator ends it, with `fanops hashtags scrape-login`.
_AUTH_DEATH_REASON = "auth_death"

_OUTAGE_REMEDY = {  # by the record's reason, for the doctor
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
_COOLDOWN_UNREADABLE_REMEDY = (
    "repair 00_control/" + _COOLDOWN_NAME + " to a JSON object (only the account records "
    "you restore survive) or delete it (every scrape account's auth hold, backoff and "
    "UTC-day request count is forgotten); fanops hashtags scrape-login does not clear it"
)


def _cooldown_path(cfg: Config):
    return cfg.control / _COOLDOWN_NAME


def _load_cooldown_blob(cfg: Config) -> dict:
    """Raw cooldown JSON. Missing → {} (no freeze yet). Corrupt / non-object → ControlFileError."""
    p = _cooldown_path(cfg)
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise ControlFileError(f"{p.name} invalid: {_reason(e)}") from e
    if not isinstance(raw, dict):
        raise ControlFileError(f"{p.name} invalid: top-level must be an object, got {type(raw).__name__}")
    if not isinstance(raw.get("accounts", {}), dict):
        raise ControlFileError(f"{p.name} invalid: accounts must be an object")
    return raw


def _account_rec(blob: dict, user: str) -> dict:
    rec = blob.get("accounts", {}).get(user)
    return rec if isinstance(rec, dict) else {}


def _is_auth_hold(rec: dict) -> bool:
    return rec.get("reason") == _AUTH_DEATH_REASON


def _day_used(rec: dict, now: datetime) -> int:
    return int(rec.get("used") or 0) if rec.get("day") == now.astimezone(UTC).date().isoformat() else 0


def _block_view_for_rec(rec: dict, now: datetime) -> dict | None:
    """Why this login cannot be asked now, {reason, until}, or None. `until` is None where no time ends it."""
    if _is_auth_hold(rec):
        return {"reason": _AUTH_DEATH_REASON, "until": None}
    until = rec.get("until")
    if until and now < parse_iso(until):
        return {"reason": rec.get("reason"), "until": until}
    if _day_used(rec, now) >= _SCRAPE_DAY_BUDGET:
        tomorrow = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        return {"reason": "budget", "until": tomorrow.isoformat()}
    return None


def scrape_user_blocked(cfg: Config, user: str, now: datetime) -> bool:
    """True while this login has to wait. An unreadable cooldown file raises ControlFileError."""
    return _block_view_for_rec(_account_rec(_load_cooldown_blob(cfg), user), now) is not None


def _healthy_scrape_users(cfg: Config, now: datetime) -> list[str]:
    """The logins that may be asked now, the one that waited longest first; the order of the setting breaks a tie."""
    blob = _load_cooldown_blob(cfg)
    free = [u for u in scrape_users(cfg) if _block_view_for_rec(_account_rec(blob, u), now) is None]
    return sorted(free, key=lambda u: _account_rec(blob, u).get("updated_at") or "")


def _read_active_cooldown(cfg: Config, now: datetime) -> dict | None:
    """Why no login can be asked, {reason, until}, or None while one can. The login that is free soonest speaks for all."""
    blob = _load_cooldown_blob(cfg)
    views = [_block_view_for_rec(_account_rec(blob, u), now) for u in scrape_users(cfg)]
    held = [v for v in views if v is not None]
    if not held or len(held) < len(views):
        return None
    return min(held, key=lambda v: v["until"] or "~")


@contextmanager
def _edit(cfg: Config, user: str):
    """Read-modify-write one login's record under the file's lock."""
    with control_file_txn(cfg.control / (_COOLDOWN_NAME + ".lock"), mkdir_parent=True):
        blob = _load_cooldown_blob(cfg)
        rec = dict(_account_rec(blob, user))
        yield rec
        write_json_atomic(_cooldown_path(cfg), {"accounts": {**blob.get("accounts", {}), user: rec}})


def _charge_scrape_user(cfg: Config, user: str, stop: Exception | None = None) -> None:
    """Count one request that was just answered. A refusal (`stop`) also makes the login wait: until the operator logs in
    again after `LoginRequired` or `ChallengeRequired`, else 30 min, 1 h, 2 h, then 6 h for each one in a row."""
    now = cfg.host.now()
    with _edit(cfg, user) as rec:
        rec.update(used=_day_used(rec, now) + 1, day=now.astimezone(UTC).date().isoformat())
        rec.update(last_request_at=now.isoformat(), updated_at=now.isoformat())
        streak = int(rec.pop("streak", 0) or 0)
        for key in ("reason", "until"):
            rec.pop(key, None)
        if stop is None:
            return
        kind = type(stop).__name__
        rec["streak"] = streak + 1
        if kind in ("LoginRequired", "ChallengeRequired"):
            rec["reason"] = _AUTH_DEATH_REASON
        else:
            wait = _COOLDOWN_DELAYS_S[min(streak, len(_COOLDOWN_DELAYS_S) - 1)]
            rec.update(reason=kind, until=(now + timedelta(seconds=wait)).isoformat())


def _clear_cooldown(cfg: Config, user: str) -> None:
    """The operator logged in again: this login may be asked, and its count for the day stays."""
    with _edit(cfg, user) as rec:
        for key in ("reason", "until", "streak"):
            rec.pop(key, None)
