# src/fanops/settings.py — MOL-292: every env name with its type; Config, doctor and `fanops config` parse through it
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, field_validator

from fanops.secret_provider import SECRET_KEYS

# The words of a switch, for the check of `.env` and for every read of it.
_ON_WORDS = frozenset({"1", "true", "yes", "on"})
_OFF_WORDS = frozenset({"0", "false", "no", "off"})


def bool_word(raw: str | None) -> bool | None:
    """Parse one env boolean word: an on-word -> True, an off-word -> False, anything else -> None.
    None means "no recognized word", which is not the same fact as "unset": a caller that warns about a misspelled word
    (`Config.is_live`) looks for blankness itself."""
    s = (raw or "").strip().lower()
    if s in _ON_WORDS:
        return True
    if s in _OFF_WORDS:
        return False
    return None


def env_bool(raw: str | None, *, default: bool) -> bool:
    """A FANOPS_* flag read: on-word -> True, off-word -> False, unset/blank -> `default`.
    An unrecognized word is a refuse — a typo must not silently keep the documented default.
    Every boolean Config property is one call to this, so `default` is the only thing a
    property body still has to state, and it states it as a value rather than as a re-spelled rule."""
    if not (raw or "").strip():
        return default
    parsed = bool_word(raw)
    if parsed is None:
        raise ValueError(f"unrecognized bool value {raw!r}; valid: 1/0, true/false, yes/no, on/off")
    return parsed


_SCRAPE_DELAY_DEFAULT = (1.0, 3.0)  # seconds between two requests of one Instagram login; survives a typo


def parse_scrape_delay(raw: str | None) -> list[float] | None:
    """FANOPS_HASHTAG_SCRAPE_DELAY -> the pause between two requests as [lo, hi] seconds, or None to DISABLE
    pacing ("0"). Unset/blank -> the default pair. RAISES ValueError on any malformed value (wrong
    arity, non-numeric, negative, inverted) so the strict boundary (Settings.strict_validate) surfaces
    it in doctor — the runtime reader catches that and keeps the default so a fat-fingered env can never
    silently remove the pacing that earned the 2026-07-29 account lock when it was absent."""
    s = (raw or "").strip()
    if not s:
        return list(_SCRAPE_DELAY_DEFAULT)
    if s == "0":
        return None
    try:
        vals = [float(p) for p in s.replace(" ", "").split(",")]
    except ValueError as e:
        raise ValueError(f'malformed FANOPS_HASHTAG_SCRAPE_DELAY={raw!r}; want "lo,hi" seconds, or 0 to disable') from e
    if len(vals) != 2 or vals[0] < 0 or vals[1] < vals[0]:
        raise ValueError(f'invalid FANOPS_HASHTAG_SCRAPE_DELAY={raw!r}; want "lo,hi" with 0<=lo<=hi, or 0 to disable')
    return vals


_STRIP_STR_FIELDS = (
    "FANOPS_LIVE",
    "FANOPS_LLM_MODEL",
    "FANOPS_ARTIST_NAME",
    "FANOPS_ASR_LANGUAGE",
    "FANOPS_SUBTITLE_FONT",
    "ZERNIO_API_URL",
    "META_GRAPH_URL",
    "FANOPS_OPERATOR_TZ",
)


def _strip_opt(v: object) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _validate_bool_word(v: object) -> str:
    if v is None:
        return ""
    s = str(v).strip()
    if not s:
        return ""
    if bool_word(s) is None:
        raise ValueError(f"unrecognized bool value {s!r}; valid: 1/0, true/false, yes/no, on/off")
    return s


@dataclass(frozen=True)
class EnvVar:
    """What is registered with a setting: whether its value is a boolean word, whether `fanops config` shows it as one that
    the Studio can set, and who gives it. The sets at the end of this module are read off these records."""

    bool_word: bool = False  # value is a boolean word (1/0, true/false, yes/no, on/off) -> BOOL_ENV_FIELDS
    studio: bool = False  # shown as operator-settable in `fanops config` / Studio -> STUDIO_SETTABLE
    kind: str = "env"  # env | bootstrap | process — bootstrap/process are not operator .env rows


BoolEnv = Annotated[str, BeforeValidator(_validate_bool_word), EnvVar(bool_word=True)]
LiveSwitch = Annotated[str, BeforeValidator(_validate_bool_word), EnvVar(bool_word=True, studio=True)]
StudioOpt = Annotated[str | None, EnvVar(studio=True)]
BootstrapOpt = Annotated[str | None, EnvVar(kind="bootstrap")]
ProcessOpt = Annotated[str | None, EnvVar(kind="process")]


def _validate_scrape_delay(v: object) -> str:
    if v is None:
        return ""
    s = str(v).strip()
    if not s:
        return ""
    parse_scrape_delay(s)  # raises ValueError on malformed/inverted/negative/wrong-arity
    return s


def _parse_int_failopen(v: object, default: int) -> int:
    if v is None or (isinstance(v, str) and not str(v).strip()):
        return default
    try:
        return int(v)
    except (ValueError, TypeError):
        return default


class Settings(BaseModel):
    """Every FANOPS_* / credential env key with explicit type + default, and — via the `EnvVar` marker
    each field's annotation carries — THE single registration point for the var: `BOOL_ENV_FIELDS`
    and `STUDIO_SETTABLE` are derived from these declarations, never restated.
    It holds what it is given and never reads the process environment for a name the caller left out:
    `Config.settings` is one of these, parsed from `Config.env`."""

    model_config = ConfigDict(extra="ignore")

    FANOPS_LIVE: LiveSwitch = ""
    ZERNIO_API_URL: str = ""
    ZERNIO_API_KEY: StudioOpt = None
    META_GRAPH_TOKEN: Annotated[str | None, EnvVar(studio=True)] = None
    META_IG_USER_ID: str | None = None
    META_GRAPH_URL: str = ""
    YOUTUBE_API_KEY: str | None = None
    YOUTUBE_CLIENT_ID: str | None = None
    YOUTUBE_CLIENT_SECRET: str | None = None
    FANOPS_HASHTAG_SCRAPE_DELAY: Annotated[str, BeforeValidator(_validate_scrape_delay)] = ""
    # Comma-separated usernames OK (MOL-857); _opt_str strips edges, keeps commas.
    FANOPS_IG_SCRAPE_USER: str | None = None
    FANOPS_LLM_MODEL: str = ""
    FANOPS_ARTIST_NAME: str = ""
    FANOPS_SMART_FRAMING: BoolEnv = ""
    FANOPS_ASR_LANGUAGE: str = ""
    FANOPS_ISOLATE_VOCALS: BoolEnv = ""
    FANOPS_SUBTITLE_FONT: str = ""
    FANOPS_ACCOUNT_CASTING: BoolEnv = ""
    FANOPS_UPLOAD_MAX_MB: int = 2048
    FANOPS_OPERATOR_TZ: str = ""
    FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY: int = 2
    FANOPS_ZERNIO_MAX_UPLOAD_MB: int = 4
    FANOPS_AUTO_ADOPT: BoolEnv = ""
    SENTRY_DSN: str | None = None
    FANOPS_ROOT: BootstrapOpt = None
    FANOPS_STUDIO_GENERATION: ProcessOpt = None

    @field_validator(
        "ZERNIO_API_KEY",
        "META_GRAPH_TOKEN",
        "META_IG_USER_ID",
        "YOUTUBE_API_KEY",
        "YOUTUBE_CLIENT_ID",
        "YOUTUBE_CLIENT_SECRET",
        "FANOPS_IG_SCRAPE_USER",
        "SENTRY_DSN",
        "FANOPS_ROOT",
        "FANOPS_STUDIO_GENERATION",
        mode="before",
    )
    @classmethod
    def _opt_str(cls, v):
        return _strip_opt(v)

    @field_validator("FANOPS_UPLOAD_MAX_MB", mode="before")
    @classmethod
    def _upload_mb(cls, v):
        return _parse_int_failopen(v, 2048)

    @field_validator("FANOPS_ZERNIO_MAX_UPLOAD_MB", mode="before")
    @classmethod
    def _zernio_mb(cls, v):
        return _parse_int_failopen(v, 4)

    @field_validator("FANOPS_UPLOAD_MAX_MB", "FANOPS_ZERNIO_MAX_UPLOAD_MB", mode="after")
    @classmethod
    def _mb_clamp(cls, v):
        return max(1, v)

    @field_validator(*_STRIP_STR_FIELDS, mode="before")
    @classmethod
    def _strip_str(cls, v):
        if v is None:
            return ""
        return str(v).strip()

    # The bool-word check that used to live here as `@field_validator(*_BOOL_ENV_FIELDS)` now rides on
    # the `BoolEnv`/`LiveSwitch` annotations themselves, so declaring a field bool and
    # validating it bool are the same act — a name can no longer be in one and missing from the other.

    def opt_on(self, raw: str, *, default: bool) -> bool:
        # Delegates to the shared parser. The local copy this replaced read an UNRECOGNIZED word as
        # `raw in _ON` — i.e. False even when `default` was True — so `opt_on(x, default=True)`
        # silently contradicted its own default for a typo. The shared rule falls back to `default`
        # for every unrecognized word, which is what every Config boolean property already does.
        return env_bool(raw, default=default)

    @classmethod
    def strict_validate(cls, env: Mapping[str, str], secret: Callable[[str], str | None]) -> Settings:
        """The settings in `env`, and the keys that the keychain holds (`secret`, i.e. `Host.secret`) over it. One error
        names every value that does not parse."""
        return cls.model_validate({**env, **{key: held for key in SECRET_KEYS if (held := secret(key))}})


def env_registry(model: type[BaseModel] = Settings) -> dict[str, EnvVar]:
    """{field name -> its `EnvVar` record} for every field of `model` that carries one. THE reader the
    three sets below are projected through; parameterised by model so a test can register a synthetic
    var on a Settings subclass and prove each projection picks it up (and, removed, drops it) without
    reaching into pydantic internals. A field with no marker is simply absent — unregistered."""
    out: dict[str, EnvVar] = {}
    for name, field in model.model_fields.items():
        for m in field.metadata:
            if isinstance(m, EnvVar):
                out[name] = m
                break
    return out


def _project(pred, registry: dict[str, EnvVar]) -> tuple[str, ...]:
    return tuple(n for n, m in registry.items() if pred(m))


# The derived surfaces. Each was a hand-maintained literal in a different module; each is now a
# projection of the field declarations above, so a newly registered var lands in all of them at once
# and a removed one leaves all of them at once. Order is declaration order (every consumer treats
# them as sets).
_REGISTRY = env_registry()
BOOL_ENV_FIELDS = _project(lambda m: m.bool_word, _REGISTRY)
STUDIO_SETTABLE = frozenset(_project(lambda m: m.studio, _REGISTRY))  # config_introspect: the STUDIO column
