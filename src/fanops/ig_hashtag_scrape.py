"""Each Instagram login's own Safari profile window, opened and spoken to through AppleScript."""

from __future__ import annotations

import subprocess

from fanops.config import Config


class ScrapeUnavailable(Exception):
    """This login cannot be used from here: it is not listed, its Safari window does not answer, or it has to wait."""


def scrape_users(cfg: Config) -> list[str]:
    """Parse FANOPS_IG_SCRAPE_USER — comma-separated preference order (MOL-857). Empty when unset."""
    return [p.strip() for p in (cfg.ig_scrape_user or "").split(",") if p.strip()]


# Safari window title is "{profile} — …". Personal is cisum's daily profile.
_SAFARI_PROFILES = {
    "cisumwolfhom": "Personal",
    "markmakmouly": "mark",
    "perca.late": "perca",
}


def safari_profile_name(user: str) -> str:
    """Safari profile title for this scrape account. Never Chrome."""
    return _SAFARI_PROFILES.get(user, user)


# Safari refuses `do JavaScript` while this setting is off. Only the operator can turn it on (Safari asks
# them to confirm); FanOps never edits Safari's settings, so the refusal is a fixed reason, not a retry.
_SAFARI_JS_OFF = (
    "safari refuses do JavaScript — turn on Safari > Settings > Advanced > Show features "
    "for web developers, then Developer > Allow JavaScript from Apple Events"
)


def _safari_osascript(cfg: Config, script: str, *args: str) -> str:
    try:
        done = cfg.host.run(["osascript", "-", *args], input=script, timeout=45)
    except (OSError, subprocess.TimeoutExpired) as exc:  # osascript missing or hung: a refusal too
        raise RuntimeError(str(exc)[:160]) from exc
    if done.returncode != 0:
        if "allow javascript from apple events" in done.stderr.lower():
            raise ScrapeUnavailable(_SAFARI_JS_OFF)
        raise RuntimeError(done.stderr.strip()[:160] or f"osascript exited with {done.returncode}")
    return done.stdout.strip()


# A profile's window: Safari titles it "{profile} — {page}".
_IF_THIS_PROFILE = (
    "      set wn to name of w as string\n"
    '      if wn starts with (prefix & " —") or wn starts with (prefix & " -") or wn is prefix then\n'
)


def _safari_set_instagram_if_missing(cfg: Config, user: str) -> None:
    """Point the profile window at Instagram only when it has no instagram.com tab."""
    script = (
        "on run argv\n"
        "  set prefix to item 1 of argv\n"
        '  tell application "Safari"\n'
        "    repeat with w in windows\n" + _IF_THIS_PROFILE + "        repeat with t in tabs of w\n"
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
    _safari_osascript(cfg, script, safari_profile_name(user))


def safari_open_profile_window(cfg: Config, user: str) -> None:
    """Open THIS account's Safari profile window when none is open: Safari > File > New Window >
    "New {profile} Window" through System Events. An open window is left as it is. Never sets a URL."""
    script = (
        "on run argv\n"
        "  set prefix to item 1 of argv\n"
        '  tell application "Safari"\n'
        "    repeat with w in windows\n" + _IF_THIS_PROFILE + '        return "have"\n'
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
    _safari_osascript(cfg, script, safari_profile_name(user))


def safari_eval(cfg: Config, expr: str, user: str) -> str:
    """Run JS in THIS account's Safari Instagram tab. Never another profile's tab."""
    script = (
        "on run argv\n"
        "  set expr to item 1 of argv\n"
        "  set prefix to item 2 of argv\n"
        '  tell application "Safari"\n'
        "    repeat with w in windows\n" + _IF_THIS_PROFILE + "        repeat with t in tabs of w\n"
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
    return _safari_osascript(cfg, script, expr, safari_profile_name(user))


# Instagram's own page stands in the tab, loaded to the end. The tab's address says less: right after a window opens it is
# Instagram's already, while the old page still answers, and what runs in that page is gone with it.
_PAGE_READY = "document.readyState==='complete'&&/(^|\\.)instagram\\.com$/.test(location.hostname)?'ready':''"


def _ready(cfg: Config, user: str) -> bool:
    try:
        return safari_eval(cfg, _PAGE_READY, user) == "ready"
    except RuntimeError:
        return False


def ensure_scrape_safari(cfg: Config, user: str) -> bool:
    """Seat THIS account's Safari profile on Instagram, unattended: True once Instagram's page is loaded in its tab.

    A live instagram.com tab is left alone — setting its URL or reloading it is a session-kill.
    A closed profile window is reopened from Safari's File menu (`safari_open_profile_window`);
    only a profile window with no instagram.com tab gets the URL set. Safari refusing `do JavaScript` raises
    ScrapeUnavailable(`_SAFARI_JS_OFF`) without polling. When osascript or System Events refuses (no
    Accessibility / Automation permission, Safari missing), ScrapeUnavailable carries osascript's own text."""
    if _ready(cfg, user):
        return True
    try:
        safari_open_profile_window(cfg, user)
        _safari_set_instagram_if_missing(cfg, user)
    except RuntimeError as exc:
        raise ScrapeUnavailable(
            f'safari could not open Instagram in the "{safari_profile_name(user)}" profile window: {exc}'
        ) from exc
    deadline = cfg.host.monotonic() + 20
    while not _ready(cfg, user):
        if cfg.host.monotonic() >= deadline:
            return False
        cfg.host.sleep(0.25)
    return True
