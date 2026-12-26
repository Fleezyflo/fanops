"""Where everything lies (`Config`: the folders and files of one workspace, this Mac, and the settings), and the few choices
that are worked out from them."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from pathlib import Path

import certifi
from dotenv import dotenv_values
from pydantic import ValidationError

from fanops.errors import ControlFileError
from fanops.host import Host
from fanops.settings import KEYCHAIN, Settings


def certifi_ssl_env(env: MutableMapping[str, str]) -> MutableMapping[str, str]:
    """Point SSL_CERT_FILE and REQUESTS_CA_BUNDLE of `env` at certifi, unless they are set."""
    env.setdefault("SSL_CERT_FILE", certifi.where())
    env.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
    return env


_STAGE = {
    "control": "00_control",
    "inbox": "01_inbox",
    "sources": "02_sources",
    "clips": "03_clips",
    "agent_io": "04_agent_io",
    "published": "06_published",
    "reports": "07_reports",
}

# Expected CPU realtime factors (incident data, MOL-481) — used to reject models that cannot finish
# within the whisper subprocess timeout budget before the kill fires.
_ASR_MODEL_RTF = {"large-v3": 2.5, "medium": 1.6, "small": 1.0, "base": 0.5}
_ASR_MODEL_CHAIN = ("large-v3", "medium", "small", "base")
# Mirror transcribe._WHISPER_TIMEOUT / _PREWARM_TIMEOUT_FACTOR — config cannot import transcribe.
_ASR_WHISPER_TIMEOUT = 2700.0
_ASR_PREWARM_TIMEOUT_FACTOR = 1.5
_ASR_TIMEOUT_MARGIN = 60.0  # safety headroom before the subprocess kill


def _asr_timeout_budget(duration_seconds: float | None) -> float:
    if not duration_seconds:
        return _ASR_WHISPER_TIMEOUT
    return max(_ASR_WHISPER_TIMEOUT, float(duration_seconds) * _ASR_PREWARM_TIMEOUT_FACTOR)


def _asr_effective_duration(duration_seconds: float | None) -> float:
    return float(duration_seconds) if duration_seconds else _ASR_WHISPER_TIMEOUT / _ASR_PREWARM_TIMEOUT_FACTOR


def _pick_timeout_aware_model(
    duration_seconds: float | None,
    *,
    chain: tuple[str, ...],
    rtf: dict[str, float],
    preferred: str,
    timeout_attempts: int = 0,
) -> str:
    dur = _asr_effective_duration(duration_seconds)
    budget = _asr_timeout_budget(duration_seconds) - _ASR_TIMEOUT_MARGIN
    try:
        start = chain.index(preferred)
    except ValueError:
        start = 0
    picked = chain[-1]
    for model in chain[start:]:
        if dur * rtf.get(model, 99.0) < budget:
            picked = model
            break
    try:
        idx = chain.index(picked)
    except ValueError:
        idx = len(chain) - 1
    return chain[min(idx + max(0, timeout_attempts), len(chain) - 1)]


class Config:
    # One folder per stage: `__init__` sets them from `_STAGE`.
    control: Path
    review: Path
    inbox: Path
    sources: Path
    clips: Path
    agent_io: Path
    scheduled: Path
    published: Path
    reports: Path

    def __init__(
        self,
        root: Path | str,
        *,
        env: Mapping[str, str] | None = None,
        host: Host | None = None,
    ) -> None:
        """`env` holds the settings, and the environment of every program that is started. Without one, every setting has
        its default and no program is found. `host` is this Mac unless given."""
        self.root = Path(root)
        self.env: dict[str, str] = dict(env or {})
        self._started_with = dict(self.env)
        self.env_file: dict[str, str] = {}  # what `.env` said when it was last read
        self.host = Host(self.env) if host is None else host
        self.lock_wait_s = 30.0  # how long a write waits for another process that writes
        self.stage_wait_s = 7200.0  # and a slow step for the same step on the same video: whisper may take an hour
        self._parsed: tuple[dict[str, str], Settings] | None = None
        self.base = self.root / "MohFlow-FanOps"
        for attr, name in _STAGE.items():
            setattr(self, attr, self.base / name)
        self.ledger_path = self.control / "ledger.sqlite"
        self.lock_path = self.control / "ledger.lock"  # INV-07: fcntl domain for SqliteLedgerStore.lock()
        self.accounts_path = self.control / "accounts.json"
        self.accounts_lock_path = (
            self.control / "accounts.lock"
        )  # serializes the accounts.json read-modify-write mutators
        self.personas_path = (
            self.control / "personas.json"
        )  # A1 first-class personas (voice/corpus/niche); absent -> inline Account.persona stands
        self.personas_lock_path = (
            self.control / "personas.lock"
        )  # serializes the personas.json read-modify-write mutators
        self.context_path = self.control / "context.md"
        self.hashtags_path = (
            self.control / "hashtags.json"
        )  # what Instagram said about each name (`hashtags.load_measurements`)
        self.deps_health_path = self.control / "deps_health.json"
        self.log_path = self.reports / "run.log"

    def read_env_file(self) -> None:
        """Take over the workspace's `.env` as it is now. It is the operator's word, over what the process started with."""
        said = {name: value for name, value in dotenv_values(self.root / ".env").items() if value is not None}
        for name in self.env_file.keys() - said.keys():
            self.env.pop(name, None)  # its line is gone
        self.env.update({**self._started_with, **said})
        self.env_file = said
        self._parsed = None  # a key in the keychain may be another one by now

    @property
    def home(self) -> Path:
        """The user's folder, where launchd's jobs and the native programs are."""
        return Path(self.env.get("HOME") or self.root)

    def given(self) -> dict[str, str]:
        """What the settings are read from: `env`, and over it the keys that this Mac's keychain holds."""
        return {**self.env, **{key: held for key in KEYCHAIN if (held := self.host.secret(key))}}

    @property
    def settings(self) -> Settings:
        """The settings as `env` has them now. One that does not parse is refused by name."""
        if self._parsed is None or self._parsed[0] != self.env:
            try:
                self._parsed = (dict(self.env), Settings.model_validate(self.given()))
            except ValidationError as e:
                said = "; ".join(f"{x['loc'][0]}: {x['msg']}" for x in e.errors())
                raise ControlFileError(f"settings invalid: {said}") from e
        return self._parsed[1]

    def backend_has_creds(self, backend: str) -> bool:
        """Whether this provider's keys are set. For YouTube that is the client: each channel also has a grant of its own
        (`Accounts.channel_provider_if_ready`)."""
        s = self.settings
        if backend == "zernio":
            return bool(s.ZERNIO_API_KEY)
        return backend == "youtube" and bool(s.YOUTUBE_CLIENT_ID and s.YOUTUBE_CLIENT_SECRET)

    def llm_model_for(self, kind: str = "") -> str:
        """The model that answers a question of this kind, as `claude --model` takes it. An alias such as `opus` is always
        its newest model. The strong one, but for captions."""
        return self.settings.FANOPS_LLM_MODEL or ("sonnet" if kind == "captions" else "opus")

    def asr_model_for(self, duration_seconds: float | None, *, timeout_attempts: int = 0) -> str:
        """The best model that finishes inside the subprocess timeout on a video of this length, from large-v3 down to
        base; one step further down for every time an attempt was killed at the timeout."""
        return _pick_timeout_aware_model(
            duration_seconds,
            chain=_ASR_MODEL_CHAIN,
            rtf=_ASR_MODEL_RTF,
            preferred="large-v3",
            timeout_attempts=timeout_attempts,
        )
