"""Every setting, once: its name in the environment, its type, its default, and what it does. `Config.settings` holds the
values, the table in docs/CONFIG.md is printed from here, and `fanops config` says what each one is and who set it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, model_validator


@dataclass(frozen=True)
class Secret:
    """Marks a value that no page, report or log line shows."""

    keychain: bool = False  # this Mac's keychain holds it, over what `.env` says


def _names(said: str) -> tuple[str, ...]:
    return tuple(name for part in said.split(",") if (name := part.strip()))


def _without_slash(url: str) -> str:
    return url.rstrip("/")


def _pause(said: str) -> tuple[float, float]:
    shortest, _, longest = said.partition(",")
    pause = float(shortest), float(longest or shortest)
    if not 0 <= pause[0] <= pause[1]:
        raise ValueError("want two numbers of seconds, the smaller one first")
    return pause


Key = Annotated[str, Secret(keychain=True)]
Token = Annotated[str, Secret()]
Url = Annotated[str, AfterValidator(_without_slash)]


class Settings(BaseModel):
    """A value that does not fit its type is refused by name (`Config.settings`); no default takes its place."""

    model_config = ConfigDict(frozen=True, use_attribute_docstrings=True)

    # ---- publishing ----
    FANOPS_LIVE: bool = False
    """Whether anything is published. Only the Go Live page turns it on."""
    ZERNIO_API_KEY: Key = ""
    """The key of your Zernio account, which sends to Instagram and TikTok. The Go Live page takes a new one."""
    ZERNIO_API_URL: Url = "https://api.zernio.com/v2"
    """The address of Zernio."""
    FANOPS_ZERNIO_MAX_UPLOAD_MB: Annotated[int, Field(ge=1)] = 4
    """The largest file, in MB, that Zernio takes for TikTok. A larger clip is made smaller first."""
    YOUTUBE_CLIENT_ID: Key = ""
    """The Google client through which `fanops youtube connect` connects a YouTube channel."""
    YOUTUBE_CLIENT_SECRET: Key = ""
    """The secret of that client."""
    FANOPS_ARTIST_NAME: str = "Moh Flow"
    """The artist. It is the title of a YouTube video without a hook, and never a hashtag."""
    FANOPS_OPERATOR_TZ: ZoneInfo = ZoneInfo("UTC")
    """Your time zone, such as `Europe/Berlin`. The pages show times in it, and the schedule counts days in it."""
    FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY: Annotated[int, Field(ge=0)] = 2
    """The most posts of one account on one day, sent and waiting together. `0`: as many as fit, 8 to 12 a day."""

    # ---- hashtags ----
    META_GRAPH_TOKEN: Key = ""
    """The token for Meta's hashtag search, which is asked first about Instagram."""
    META_IG_USER_ID: str = ""
    """The id of the Instagram business account in whose name Meta is asked."""
    META_GRAPH_URL: Url = "https://graph.facebook.com/v21.0"
    """The address of Meta's API."""
    FANOPS_IG_SCRAPE_USER: Annotated[tuple[str, ...], BeforeValidator(_names)] = ()
    """The Instagram logins, with commas between them, each signed in to its own Safari profile. They measure the hashtags
    that Meta has no number for, and correct the captions of live posts."""
    FANOPS_HASHTAG_SCRAPE_DELAY: Annotated[tuple[float, float], BeforeValidator(_pause)] = (1.0, 3.0)
    """The shortest and the longest pause, in seconds, between two requests of one Instagram login. `0`: none."""
    YOUTUBE_API_KEY: Token = ""
    """The key of YouTube's Data API, which measures hashtags on YouTube."""

    # ---- making clips ----
    CLAUDE_CODE_OAUTH_TOKEN: Token = ""
    """What `claude setup-token` printed. It keeps the pump signed in to your Claude plan."""
    FANOPS_LLM_MODEL: Annotated[str, Field(pattern=r"^(opus|sonnet|haiku|claude-.+)$")] = ""
    """One Claude model for every question: `opus`, `sonnet`, `haiku`, or an id that begins with `claude-`. Unset: `opus`,
    and `sonnet` for captions."""
    FANOPS_ASR_LANGUAGE: str = "en,ar"
    """The language that is sung. One: every line is heard as that one. Several: Whisper tells the language of each line."""
    FANOPS_ISOLATE_VOCALS: bool = True
    """Whether the music is taken out before the words are recognised."""
    FANOPS_ACCOUNT_CASTING: bool = True
    """Whether a clip goes only to the accounts whose persona it was picked for. Off: to every account."""
    FANOPS_SMART_FRAMING: bool = True
    """Whether the crop of a wide video follows the people in it. Off: it shows the middle."""
    FANOPS_SUBTITLE_FONT: str = "Arial Unicode MS"
    """The typeface of the hook. It needs Arabic letters."""

    # ---- the programs ----
    FANOPS_UPLOAD_MAX_MB: Annotated[int, Field(ge=1)] = 2048
    """The largest file, in MB, that the Make page takes. Copy a larger one into `01_inbox`."""
    FANOPS_AUTO_ADOPT: bool = True
    """Whether the keeper takes over what was merged: it brings this checkout to it and restarts the pump."""
    SENTRY_DSN: Token = ""
    """The Sentry project that unhandled errors are reported to. Unset: they are only in the logs."""
    FANOPS_ROOT: str = ""
    """The folder that holds `.env` and `MohFlow-FanOps/`. Set it in the shell: `.env` is found through it."""
    FANOPS_DAEMON_INTERVAL: Annotated[int, Field(ge=60)] = 600
    """Seconds between two turns of the pump. `fanops daemon install` sets it."""
    FANOPS_STUDIO_GENERATION: str = ""
    """Which installation of the Studio a process belongs to. `fanops studio --install` sets it."""

    @model_validator(mode="before")
    @classmethod
    def _blank_is_unset(cls, given: Mapping[str, str]) -> dict[str, str]:
        return {name: said for name, value in given.items() if (said := value.strip())}


SECRETS = {
    name: mark for name, field in Settings.model_fields.items() for mark in field.metadata if isinstance(mark, Secret)
}
KEYCHAIN = tuple(name for name, mark in SECRETS.items() if mark.keychain)
