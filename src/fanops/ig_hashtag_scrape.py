"""Instagram hashtag scrape: each account's own logged-in Safari profile window (AppleScript seat) and the
measure / harvest readers over the client that `ig_web_scrape.IgWebSession` duck-types."""

from __future__ import annotations
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from fanops.config import Config
from fanops.hashtags import CAPTION_TAG_RE, HARVEST_CAP, TOP_SAMPLE_N, _norm, _num

_REEL_TREND_DAYS = 7  # a Reel older than this is history, not "currently trending"
_REEL_PRODUCT_TYPE = "clips"  # Instagram's own product_type for a Reel


class ScrapeUnavailable(Exception):
    """OUR scrape state — unset user, no Safari seat, user not listed, all frozen.
    Must stay importable without [igscrape]. Platform errors are never wrapped into this."""


def scrape_users(cfg: Config) -> list[str]:
    """Parse FANOPS_IG_SCRAPE_USER — comma-separated preference order (MOL-857). Empty when unset."""
    raw = (cfg.ig_scrape_user or "").strip()
    if not raw:
        return []
    return [p.strip() for p in raw.split(",") if p.strip()]


_SESSION_DEAD_NAMES = frozenset(
    {
        "LoginRequired",
        "ClientLoginRequired",
        "ClientUnauthorizedError",
        "ChallengeError",
        "ChallengeRequired",
        "CaptchaChallengeRequired",
        "WebThrottled",
        "ClientThrottledError",
        "PleaseWaitFewMinutes",
        "FeedbackRequired",
        "RateLimitError",
        "SentryBlock",
        "EndpointGone",
    }
)


def scrape_session_dead(exc: BaseException) -> bool:
    """True when this exception (or any base) means Instagram refused the session or stopped the burst.

    Match the MRO so ChallengeRedirection / RecaptchaChallengeForm / etc. rotate
    instead of fail-opening to [].
    """
    return bool({c.__name__ for c in type(exc).__mro__} & _SESSION_DEAD_NAMES)


def scrape_chrome_profile_dir(cfg: Config, user: str) -> Path:
    """FanOps-owned Chrome profile for this scrape user. Never a system Chrome path."""
    return cfg.control / "scrape_chrome" / user


# Safari window title is "{profile} — …". Personal is cisum's daily profile.
_SAFARI_PROFILES = {
    "cisumwolfhom": "Personal",
    "markmakmouly": "mark",
    "perca.late": "perca",
}


def safari_profile_name(user: str) -> str:
    """Safari profile title for this scrape account. Never Chrome."""
    return _SAFARI_PROFILES.get(user or "", user or "")


def stop_scrape_chrome(cfg: Config, user: str) -> None:
    """Kill leftover FanOps Google Chrome on THIS profile. Never the operator's Chrome."""
    import signal
    import subprocess
    import time

    profile = str(scrape_chrome_profile_dir(cfg, user).resolve())
    needle = f"--user-data-dir={profile}"
    try:
        out = subprocess.check_output(["ps", "-axo", "pid=,command="], text=True)
    except (OSError, subprocess.CalledProcessError):
        return
    for line in out.splitlines():
        if needle not in line or "Google Chrome" not in line:
            continue
        parts = line.split(None, 1)
        if not parts or not parts[0].isdigit():
            continue
        try:
            os.kill(int(parts[0]), signal.SIGTERM)
        except ProcessLookupError:
            pass
    lock = scrape_chrome_profile_dir(cfg, user) / "SingletonLock"
    deadline = time.monotonic() + 10
    while lock.exists() and time.monotonic() < deadline:
        time.sleep(0.2)


# Safari refuses `do JavaScript` while this setting is off. Only the operator can turn it on (Safari asks
# them to confirm); FanOps never edits Safari's settings, so the refusal is a fixed reason, not a retry.
_SAFARI_JS_OFF = (
    "safari refuses do JavaScript — turn on Safari > Settings > Advanced > Show features "
    "for web developers, then Developer > Allow JavaScript from Apple Events"
)


def _safari_osascript(script: str, *args: str) -> str:
    import subprocess

    try:
        out = subprocess.check_output(
            ["osascript", "-", *args],
            input=script,
            text=True,
            timeout=45,
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as exc:
        if "allow javascript from apple events" in (exc.stderr or "").lower():
            raise ScrapeUnavailable(_SAFARI_JS_OFF) from exc
        err = (exc.stderr or str(exc))[:160]
        raise RuntimeError(err) from exc
    except (OSError, subprocess.TimeoutExpired) as exc:  # osascript missing or hung: a refusal too
        raise RuntimeError(str(exc)[:160]) from exc
    return (out or "").strip()


def _safari_window_matches_script() -> str:
    return (
        "      set wn to name of w as string\n"
        '      if wn starts with (prefix & " —") or wn starts with (prefix & " -") '
        "or wn is prefix then\n"
    )


def _safari_set_instagram_if_missing(user: str) -> None:
    """Point the profile window at Instagram only when it has no instagram.com tab."""
    prefix = safari_profile_name(user)
    if not prefix:
        raise RuntimeError("no safari profile")
    script = (
        "on run argv\n"
        "  set prefix to item 1 of argv\n"
        '  tell application "Safari"\n'
        "    repeat with w in windows\n" + _safari_window_matches_script() + "        repeat with t in tabs of w\n"
        '          if (URL of t as string) contains "instagram.com" then\n'
        '            return "have"\n'
        "          end if\n"
        "        end repeat\n"
        '        set URL of current tab of w to "https://www.instagram.com/"\n'
        '        return "set"\n'
        "      end if\n"
        "    end repeat\n"
        "  end tell\n"
        '  return "none"\n'
        "end run\n"
    )
    _safari_osascript(script, prefix)


def safari_open_profile_window(user: str) -> None:
    """Open THIS account's Safari profile window when none is open: Safari > File > New Window >
    "New {profile} Window" through System Events. An open window is left as it is. Never sets a URL."""
    script = (
        "on run argv\n"
        "  set prefix to item 1 of argv\n"
        '  tell application "Safari"\n'
        "    repeat with w in windows\n" + _safari_window_matches_script() + '        return "have"\n'
        "      end if\n"
        "    end repeat\n"
        "    activate\n"
        "  end tell\n"
        '  tell application "System Events"\n'
        '    tell process "Safari"\n'
        '      click menu item ("New " & prefix & " Window") of menu 1 of '
        'menu item "New Window" of menu 1 of menu bar item "File" of menu bar 1\n'
        "    end tell\n"
        "  end tell\n"
        "  delay 1\n"
        '  return "opened"\n'
        "end run\n"
    )
    _safari_osascript(script, safari_profile_name(user))


def safari_open_instagram(user: str) -> None:
    """Seat THIS account's Safari profile on Instagram, unattended.

    A live instagram.com tab is left alone — setting its URL or reloading it is a session-kill.
    A closed profile window is reopened from Safari's File menu (`safari_open_profile_window`);
    only a profile window with no instagram.com tab gets the URL set. When osascript or System
    Events refuses (no Accessibility / Automation permission, Safari missing), raises
    ScrapeUnavailable carrying osascript's own error text."""
    try:
        if safari_eval("1+1", user) in {"2", "2.0"}:
            return
    except RuntimeError:
        pass
    try:
        safari_open_profile_window(user)
        _safari_set_instagram_if_missing(user)
    except RuntimeError as exc:
        raise ScrapeUnavailable(
            f'safari could not open Instagram in the "{safari_profile_name(user)}" profile window: {exc}'
        ) from exc


def safari_eval(expr: str, user: str | None = None) -> str:
    """Run JS in THIS account's Safari Instagram tab. Never another profile's tab."""
    prefix = safari_profile_name(user) if user else ""
    script = (
        "on run argv\n"
        "  set expr to item 1 of argv\n"
        "  set prefix to item 2 of argv\n"
        '  tell application "Safari"\n'
        "    repeat with w in windows\n"
        "      set wn to name of w as string\n"
        "      set ok to true\n"
        '      if prefix is not "" then\n'
        '        set ok to (wn starts with (prefix & " —") or '
        'wn starts with (prefix & " -") or wn is prefix)\n'
        "      end if\n"
        "      if ok then\n"
        "        repeat with t in tabs of w\n"
        '          if (URL of t as string) contains "instagram.com" then\n'
        "            return do JavaScript expr in t\n"
        "          end if\n"
        "        end repeat\n"
        "      end if\n"
        "    end repeat\n"
        "  end tell\n"
        '  error "no instagram tab"\n'
        "end run\n"
    )
    return _safari_osascript(script, expr, prefix)


def ensure_scrape_safari(cfg: Config, user: str | None = None, *, restart: bool = False) -> bool:
    """THIS account's Safari Instagram tab. Kills leftover FanOps Chrome. Never Chrome.

    A live Instagram tab is used as-is. A closed profile window is reopened (`safari_open_instagram`):
    the unattended seat. Reloading a tab that already contains instagram.com is the session-kill
    and is not done. Safari refusing `do JavaScript` raises ScrapeUnavailable(`_SAFARI_JS_OFF`)
    without polling; osascript / System Events refusing the window open raises ScrapeUnavailable
    with osascript's own text.
    """
    import time

    for u in scrape_users(cfg) or ((user,) if user else ()):
        stop_scrape_chrome(cfg, u)
    if not user:
        return False
    if not restart:
        try:
            if safari_eval("1+1", user) in {"2", "2.0"}:
                return True
        except RuntimeError:
            pass
    safari_open_instagram(user)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            if safari_eval("1+1", user) in {"2", "2.0"}:
                return True
        except RuntimeError:
            pass
        time.sleep(0.25)
    try:
        return safari_eval("1+1", user) in {"2", "2.0"}
    except RuntimeError:
        return False


# `session_client` — a Client cloned from the dumped session, no login — lived here until MOL-698.
# It existed ONLY to fan Layer A out to _SCRAPE_PARALLEL workers, which meant N clients presenting the
# SAME device fingerprint in simultaneous private-API calls: the emission profile that earned the
# 2026-07-29 account lock. Layer A is single-client now, so the helper has no caller. Do not restore
# it to add concurrency; raise FANOPS_HASHTAG_SCRAPE_DELAY-paced throughput instead.


def _median(vals: list[float]) -> Optional[float]:
    """Median of a non-empty float list; None when empty. Platform numbers only — no invented blend."""
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    return float(s[mid]) if n % 2 else (s[mid - 1] + s[mid]) / 2.0


def _is_recent_reel(m, cutoff: datetime) -> bool:
    """True when this Top row is a Reel Instagram says was posted after `cutoff`. Missing / unparseable
    `taken_at` reads NOT recent: an undated row must not claim to be current evidence."""
    if getattr(m, "product_type", None) != _REEL_PRODUCT_TYPE:
        return False
    at = getattr(m, "taken_at", None)
    if not isinstance(at, datetime):
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at >= cutoff


def resolve_hashtag_scrape(client, tag: str) -> tuple[Optional[str], Optional[float]]:
    """Resolve '#tag' via instagrapi hashtag_info -> (id, media_count).
    `media_count` is Instagram's own tag volume when the private API serves it (None if absent)."""
    name = _norm(tag).lstrip("#")
    if not name:
        return None, None
    info = client.hashtag_info(name)
    hid = getattr(info, "id", None)
    if hid is None:
        return None, None
    s = str(hid).strip()
    if not s:
        return None, None
    return s, _num(getattr(info, "media_count", None))


def measure_and_harvest_scrape(client, tag: str, *, now=None) -> tuple[Optional[dict], dict[str, int]]:
    """ONE hashtag_medias_top fetch → platform metrics + caption co-tag harvest.

    Metrics (only fields Instagram put on the medias — never a blended 'reach'):
      like_count  = median of like_count across top medias that carry one
      play_count  = median of play_count across top medias that carry one (Reels/views when present)
      current_top_reel_play_max_7d = MAX play_count among rows Instagram marks `product_type=clips`
                                     and dates inside the last 7 days (MOL-691)
      top_reel_sample_n            = how many such rows carried a usable play_count — the honest
                                     denominator of that maximum, so a 1-Reel max is not read as a trend
      current_top_reel_like_max_7d = MAX like_count among those same recent Reels — Instagram's posted-line
                                     activity (`tag_activity._instagram`), the unit Meta Graph also serves

    A tag with neither likes nor plays anywhere in the top grid is UNMEASURED (None, cotags)."""
    name = _norm(tag).lstrip("#")
    if not name:
        return None, {}
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=_REEL_TREND_DAYS)
    medias = client.hashtag_medias_top(name, amount=TOP_SAMPLE_N)
    if not medias:
        return None, {}
    likes: list[float] = []
    plays: list[float] = []
    reel_plays: list[float] = []
    reel_likes: list[float] = []
    cotags: dict[str, int] = {}
    for m in medias:
        lv = _num(getattr(m, "like_count", None))
        if lv is not None:
            likes.append(lv)
            if lv > 0 and _is_recent_reel(m, cutoff):
                reel_likes.append(lv)
        pv = _num(getattr(m, "play_count", None))
        if pv is not None:
            plays.append(pv)
            if pv > 0 and _is_recent_reel(m, cutoff):
                reel_plays.append(pv)
        caption = getattr(m, "caption_text", None) or ""
        for raw in CAPTION_TAG_RE.findall(caption):
            t = _norm(raw)
            if not t:
                continue
            if t not in cotags and len(cotags) >= HARVEST_CAP:
                continue
            cotags[t] = cotags.get(t, 0) + 1
    like_m = _median(likes)
    play_m = _median(plays)
    if like_m is None and play_m is None:
        return None, cotags
    metrics: dict = {}
    if like_m is not None:
        metrics["like_count"] = like_m
    if play_m is not None:
        metrics["play_count"] = play_m
    if reel_plays:
        metrics["current_top_reel_play_max_7d"] = float(max(reel_plays))
        metrics["top_reel_sample_n"] = float(len(reel_plays))
    if reel_likes:
        metrics["current_top_reel_like_max_7d"] = float(max(reel_likes))
    return metrics, cotags


def search_hashtags_scrape(client, name) -> list[dict]:
    """One instagrapi search_hashtags page. Incomplete hits stay; never invent play_count.

    A generic client error raises; session-dead and ScrapeUnavailable raise; a real empty
    page still returns []. Nameless hits are skipped. Cap is the search page.
    """
    query = _norm(name).lstrip("#") if isinstance(name, str) else ""
    if not query:
        return []
    hits = client.search_hashtags(query)
    out: list[dict] = []
    for h in hits or []:
        raw = getattr(h, "name", None)
        if not isinstance(raw, str) or not raw.strip():
            continue
        row: dict = {"name": raw}
        hid = getattr(h, "id", None)
        if hid is not None and hid != "":
            row["id"] = hid
        mc = getattr(h, "media_count", None)
        if mc is not None:
            row["media_count"] = mc
        out.append(row)
    return out
