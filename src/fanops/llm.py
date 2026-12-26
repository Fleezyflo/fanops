# src/fanops/llm.py
"""Wire an LLM via the Claude Code CLI in headless print mode (`claude -p`), not an SDK.

Every call, text or vision, is one invocation from a fresh temp dir: `claude -p --safe-mode --input-format
stream-json --output-format stream-json --verbose --json-schema <schema> --tools "" --no-session-persistence
--model <m>`. stdin carries ONE stream-json user message: the frames as base64 image blocks, then the prompt.
`--json-schema` is the structured path (the result line's `structured_output`); a CLI that rejects the flag
gets one prompt-side schema retry. `--tools ""` keeps the call a pure generator, and `--safe-mode` loads no
CLAUDE.md, hooks, skills, plugins or MCP servers.

AUTH: the operator's Claude plan, never an API key: a `claude auth login` (claude.ai) or a `claude setup-token`
token in CLAUDE_CODE_OAUTH_TOKEN. `--bare` cannot be used: it reads only ANTHROPIC_API_KEY or an apiKeyHelper,
never OAuth. `_claude_env` drops every ANTHROPIC_* variable, so billing never moves to the API or a proxy, and
every CLAUDE* variable but the plan token and the config dir. `claude_json_meta` asks for the login before every
question and asks nothing on another one (`claude_login_problem`); doctor shows the same problem.

REFUSALS: a rate, quota or login refusal raises LlmRateLimitError (a quota refusal, any use of paid overage, or a
login failure — LlmAuthError — on the first response; a per-minute one after the in-call backoff) and trips ONE
breaker, 00_control/llm_breaker.json. Until it runs out, every call raises LlmCallHeldError without spawning
claude; then one call probes. `claude_json_meta` is the only door, so every gate, the tag nominator, the relevance
judge and Studio Regenerate wait on the same breaker, across processes and ticks.
"""

from __future__ import annotations

import base64
import copy
import errno
import json
import logging
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple, TypedDict

from pydantic import BaseModel, ValidationError

from fanops.config import Config
from fanops.controlio import file_lock, read_json, write_json_atomic
from fanops.errors import ControlFileError, ToolchainMissingError, reason
from fanops.llm_errors import (
    LlmAuthError,
    LlmCallHeldError,
    LlmContextLimitError,
    LlmError,
    LlmRateLimitError,
    LlmSchemaError,
    LlmTimeoutError,
    LlmToolchainError,
    is_context_limit,
    is_toolchain_error,
)
from fanops.log import get_logger
from fanops.shapes import Object, as_object, is_list, is_object, objects
from fanops.timeutil import aware_utc, iso_z

logger = logging.getLogger("fanops.llm")


# A quota refusal: the plan's usage limit, which resets in hours, so no in-call retry can outlast it and it
# raises on the first refusal. claude streams a rate_limit_event whose status is "rejected" for it, and words
# it "Usage limit reached" / "You've hit your weekly limit" (https://code.claude.com/docs/en/errors). Overage
# (paid extra usage) is held the same way: never spent silently. A per-minute refusal can clear in seconds, so it
# keeps the in-call backoff.
_QUOTA_MARKERS = ("usage limit", "limit reached", "hit your")
_RATE_LIMIT_MARKERS = ("rate limit", "too many requests", "429", "503", "529", "overloaded")
# A login failure: claude's wording for a missing, ended, revoked or rejected login
# (https://code.claude.com/docs/en/errors), besides an expired or revoked OAuth token and a 401.
_LOGIN_MARKERS = (
    "not logged in",
    "run /login",
    "failed to authenticate",
    "login expired",
    "authentication required",
    "session token",
    "please login again",
    "invalid api key",
    "invalid authentication credentials",
    "authentication_error",
    "api error: 401",
)
_PLAN_LOGINS = frozenset({"claude.ai", "oauth_token"})  # `claude auth login`, and a `claude setup-token` token
_BILLS = {"api_key": "the Anthropic API", "api_key_helper": "the Anthropic API", "third_party": "a cloud provider"}
# The only CLAUDE* variables a call keeps (https://code.claude.com/docs/en/env-vars): the plan token
# `claude setup-token` makes, and the configuration directory that holds the operator's login.
_KEPT_CLAUDE_ENV = frozenset({"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"})

# HTTP statuses claude -p surfaces (in the result line's api_error_status) when the request is
# rejected pre-processing and is therefore SAFE to retry. A 429 is the common one (usage spike).
_RATELIMIT_STATUSES = {429, 503, 529}
_MAX_RL_RETRIES = 4  # total attempts = retries + 1
_RL_BASE_DELAY = 2.0  # seconds; doubled per attempt + jittered


def _claude_strict_schema(schema: Object) -> Object:
    """A pydantic JSON schema as Claude Code's `--json-schema` takes it: its strict mode refuses `prefixItems`, which pydantic
    writes for a `tuple[...]` field (`MomentPick.segments`). A list with that many items of that type says the same. The
    caller's schema is left alone."""
    out = copy.deepcopy(schema)

    def walk(node: object) -> None:
        if is_list(node):
            for v in node:
                walk(v)
        if not is_object(node):
            return
        if "prefixItems" in node:
            kinds = [p.get("type") for p in objects(node.pop("prefixItems"))]
            node.update({"minItems": len(kinds), "maxItems": len(kinds), "items": True})
            if len(set(kinds)) == 1 and kinds[0]:
                node["items"] = {"type": kinds[0]}
        for v in node.values():
            walk(v)

    walk(out)
    return out


def _prompt_side_schema(schema: Object, base: str) -> str:
    """Prompt-side schema constraint — the transport-agnostic fallback when the CLI can't take the
    schema as a flag (cursor-agent always; claude CLIs predating --json-schema). The envelope then
    has no structured_output, so the caller's `result`-parse path does the extraction."""
    return (
        "Respond with ONLY a single JSON object conforming to this schema — no prose, no markdown:\n"
        + json.dumps(schema)
        + "\n\n"
        + base
    )


def _json_schema_flag_rejected(returncode: int, body: str) -> bool:
    """True iff this failure is specifically the claude CLI not KNOWING --json-schema (an outdated
    install — 2026-07-12: a stale daemon PATH pinned claude 2.0.30 and every gate call died on
    `error: unknown option '--json-schema'`). Keyed on the flag name so no other usage error is
    mistaken for it."""
    return returncode != 0 and "--json-schema" in (body or "") and is_toolchain_error(body)


_BREAKER_NAME = "llm_breaker.json"  # 00_control/: the LLM refused for rate, quota or login; calls wait until `until`
_BREAKER_COOLDOWN = timedelta(minutes=15)  # one probe per window


class Breaker(TypedDict, total=False):
    until: str
    reason: str
    tripped_at: str
    login: bool  # for a login failure, not a rate or quota refusal
    probe_at: str


def breaker_path(cfg: Config) -> Path:
    """The breaker's record."""
    return cfg.control / _BREAKER_NAME


def _breaker_record(p: Path) -> Breaker:
    """The record; {} when unreadable, which holds nothing: the next call probes and rewrites it."""
    try:
        return read_json(p, Breaker)
    except ControlFileError:
        return {}


def _held_until(rec: Breaker, now: datetime) -> datetime | None:
    """When the record stops holding calls, if it still holds them at `now`."""
    until = aware_utc(rec.get("until"))
    return until if until and until > now else None


def breaker_hold(cfg: Config, now: datetime | None = None) -> Breaker | None:
    """The breaker's record while it holds calls, else None. Never raises."""
    p = breaker_path(cfg)
    if not p.exists():
        return None
    rec = _breaker_record(p)
    return rec if _held_until(rec, now or cfg.host.now()) else None


def _breaker_admit(cfg: Config, now: datetime) -> None:
    """Raise LlmCallHeldError while the breaker holds. Once the window runs out this call is its one
    probe: the record holds every other call for one more window while the probe runs."""
    p = breaker_path(cfg)
    if not p.exists():
        return
    with file_lock(cfg, p.with_name(_BREAKER_NAME + ".lock")):
        if not p.exists():
            return
        rec = _breaker_record(p)
        until = _held_until(rec, now)
        if until is not None:
            raise LlmCallHeldError(f"LLM calls held until {iso_z(until)}: {rec.get('reason') or 'rate limit'}"[:300])
        write_json_atomic(p, {**rec, "until": iso_z(now + _BREAKER_COOLDOWN), "probe_at": iso_z(now)})


def _hold_cause(rec: Breaker) -> str:
    """What a breaker record holds calls for, as its run.log outcomes name it."""
    return "login_required" if rec.get("login") else "rate_limit"


def _breaker_trip(cfg: Config, now: datetime, reason: str, *, login: bool = False) -> None:
    """Hold every call for one window; `login` marks a login failure rather than a rate or quota refusal.
    Logs a trip from closed or from a refused probe, never a refusal that lands while the breaker already holds."""
    p = breaker_path(cfg)
    until = now + _BREAKER_COOLDOWN
    rec: Breaker = {"until": iso_z(until), "reason": reason[:300], "tripped_at": iso_z(now), "login": login}
    with file_lock(cfg, p.with_name(_BREAKER_NAME + ".lock")):
        prev = _breaker_record(p) if p.exists() else None
        write_json_atomic(p, rec)
    if prev is None or "probe_at" in prev or _held_until(prev, now) is None:
        get_logger(cfg)("llm", "-", f"{_hold_cause(rec)}_tripped", level="error", until=iso_z(until), err=reason[:160])


def _breaker_clear(cfg: Config) -> None:
    """A call ended in anything but a rate, quota or login refusal, so every call may spawn the LLM again. Logs
    once."""
    p = breaker_path(cfg)
    if not p.exists():
        return
    with file_lock(cfg, p.with_name(_BREAKER_NAME + ".lock")):
        if not p.exists():
            return
        cause = _hold_cause(_breaker_record(p))
        p.unlink()
    get_logger(cfg)("llm", "-", f"{cause}_cleared")


def claude_json_meta(
    prompt: str,
    schema: Object,
    *,
    cfg: Config,
    timeout: float = 300.0,
    images: list[str] | None = None,
    model: str | None = None,
) -> tuple[Object, str]:
    """The one door every LLM call goes through. While the breaker in cfg.control holds, raise
    LlmCallHeldError and spawn nothing. A rate, quota or login refusal trips it; any other outcome clears it.
    A login off the operator's Claude plan is refused here, before the question: another one would be billed for it."""
    _breaker_admit(cfg, cfg.host.now())
    schema = _claude_strict_schema(schema)
    refused = False
    try:
        # Without a claude on the PATH the call itself says so.
        if cfg.host.which("claude") and (problem := claude_login_problem(claude_login_status(cfg), cfg.root / ".env")):
            raise LlmAuthError(problem)
        return _claude_json_meta(
            cfg, prompt, schema, timeout=timeout, images=images, model=model or cfg.llm_model_for()
        )
    except LlmRateLimitError as e:
        refused = True
        _breaker_trip(cfg, cfg.host.now(), str(e), login=isinstance(e, LlmAuthError))
        raise
    finally:
        if not refused:
            _breaker_clear(cfg)


def _claude_env(cfg: Config) -> dict[str, str]:
    """`cfg.env` minus every ANTHROPIC_* variable (each can move billing off the operator's Claude plan,
    to the API or a proxy) and every CLAUDE* variable but `_KEPT_CLAUDE_ENV`, so an enclosing Claude Code session's
    wiring (CLAUDECODE, CLAUDE_CODE_*, CLAUDE_EFFORT, CLAUDE_AGENT_SDK_*) never reaches the call."""
    return {
        k: v
        for k, v in cfg.env.items()
        if not k.startswith("ANTHROPIC_") and (not k.startswith("CLAUDE") or k in _KEPT_CLAUDE_ENV)
    }


class Login(TypedDict):
    loggedIn: bool
    authMethod: str | None
    loginExpiresAt: datetime | None  # the latest expected end of a stored login


def claude_login_status(cfg: Config) -> Login | None:
    """The operator's claude login as `claude auth status --json` reports it (no tokens spent;
    https://code.claude.com/docs/en/cli-reference), run in the calls' own env, never with the email, org or ids. None when
    claude gave no such answer. Never raises."""
    try:
        said: object = json.loads(
            cfg.host.run(["claude", "auth", "status", "--json"], timeout=15, env=_claude_env(cfg)).stdout
        )  # it exits 1 when it is not logged in
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if not is_object(said):
        return None
    ends = aware_utc(said.get("loginExpiresAt"))
    if ends is None and said.get("loginExpiresAt"):
        logger.warning("claude auth status: unreadable loginExpiresAt %r", said["loginExpiresAt"])
    return {"loggedIn": said.get("loggedIn") is True, "authMethod": said.get("authMethod"), "loginExpiresAt": ends}


def claude_login_problem(status: Login | None, env_file: Path | str) -> str | None:
    """Why claude cannot answer on the operator's Claude plan, else None. A `claude auth login` (claude.ai) and a
    `claude setup-token` token (oauth_token) are the plan; an API key or apiKeyHelper bills the Anthropic API and a
    third-party login a cloud provider (the authMethod values: https://code.claude.com/docs/en/cli-reference).
    `env_file` is the .env every tick re-reads, where an unattended token goes."""
    method = status["authMethod"] if status and status["loggedIn"] else None
    if method in (None, "none"):
        what = "`claude auth status` gave no answer" if status is None else "claude is not logged in"
        return (
            f"{what}. Run `claude auth login`; for unattended runs, `claude setup-token` and "
            f"set CLAUDE_CODE_OAUTH_TOKEN in {env_file}."
        )
    if method in _PLAN_LOGINS:
        return None
    bills = _BILLS.get(method)
    return (
        f"claude is signed in with {method}"
        + (f", which bills {bills}" if bills else "")
        + ", not your Claude plan. Run `claude auth login` with your Claude account."
    )


def _build_claude_cmd(schema: Object | None, model: str) -> list[str]:
    """Every call's argv, text or vision. No `--bare`: it reads only an API key, never the operator's login."""
    return (
        ["claude", "-p", "--safe-mode", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        + (["--json-schema", json.dumps(schema)] if schema is not None else [])
        + ["--tools", "", "--no-session-persistence", "--model", model]
    )


def _user_message(text: str, images: list[str] | None) -> str:
    """The one stream-json user message stdin carries: each frame as a base64 image block, then the prompt."""
    content: list[Object] = []
    for path in images or ():
        try:
            raw = Path(path).read_bytes()
        except OSError as e:
            raise LlmToolchainError(f"claude vision frame unreadable {path}: {e}") from e
        mime = "image/jpeg" if path.lower().endswith((".jpg", ".jpeg")) else "image/png"
        content.append(
            {
                "type": "image",
                "source": {"type": "base64", "media_type": mime, "data": base64.b64encode(raw).decode("ascii")},
            }
        )
    content.append({"type": "text", "text": text})
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


def _stream(stdout: bytes | str | None) -> tuple[list[Object], str]:
    """claude's stream-json stdout split into its events and whatever else it printed. A timeout's
    partial stdout arrives as bytes even under text=True."""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    events: list[Object] = []
    other: list[str] = []
    for line in (stdout or "").splitlines():
        try:
            ev: object = json.loads(line)
        except ValueError:
            ev = None
        if is_object(ev):
            events.append(ev)
        elif line.strip():
            other.append(line)
    return events, "\n".join(other)


def _quota_refusal(events: list[Object]) -> str | None:
    """Why the plan refused this call for quota, from its rate_limit_events, else None: the usage limit
    (status "rejected"), or overage in use (paid extra usage)."""
    for ev in events:
        info = as_object(ev.get("rate_limit_info")) if ev.get("type") == "rate_limit_event" else {}
        if info.get("status") == "rejected":
            return f"usage limit reached ({info.get('rateLimitType') or 'plan'})"
        if info.get("isUsingOverage") is True:
            return "overage in use (paid extra usage)"
    return None


def _login_refused(said: str, status: int | None) -> bool:
    """True when a failed call (`said` lowercased, the result line's api_error_status) says claude is not signed
    in: its login wording, an expired or revoked OAuth token, or a 401."""
    return (
        status == 401
        or any(m in said for m in _LOGIN_MARKERS)
        or ("oauth token" in said and ("expired" in said or "revoked" in said))
    )


def _run_claude(
    cfg: Config, cmd: list[str], message: str, *, timeout: float, cwd: str
) -> subprocess.CompletedProcess[str]:
    """One run of claude. Whatever kept it from answering is raised as what it means for the question."""
    try:
        return cfg.host.run(cmd, input=message, timeout=timeout, cwd=cwd, env=_claude_env(cfg))
    except OSError as e:
        if e.errno == errno.E2BIG:
            raise LlmContextLimitError("claude argv exceeded ARG_MAX") from e
        raise ToolchainMissingError(f"claude not found on PATH — install Claude Code ({type(e).__name__})") from e
    except subprocess.TimeoutExpired as e:
        # claude can sit out a usage limit until it resets: that call is out of quota, not slow, so it must not count as
        # a timeout, which is one of the question's tries.
        if why := _quota_refusal(_stream(e.stdout)[0]):
            raise LlmRateLimitError(f"claude out of quota: {why}") from e
        raise LlmTimeoutError(f"claude timed out after {timeout}s") from e


class _Said(NamedTuple):
    """A finished call: the process, its result line, and what it said when it failed, else None."""

    run: subprocess.CompletedProcess[str]
    result: Object | None
    failure: str | None


def _hear(run: subprocess.CompletedProcess[str]) -> tuple[_Said, int | None]:
    """What claude said, and the status of a per-minute refusal, which a wait gets past. A plan that is used up and a
    refused login are raised: no wait in here helps, and the question itself is not to blame.

    A call fails on a nonzero exit, no result line, or is_error. What it said is the result line's text, stdout that is
    not an event, and stderr; event lines are left out, since their ids, durations and token counts can spell a status."""
    events, other = _stream(run.stdout)
    result = next((ev for ev in reversed(events) if ev.get("type") == "result"), None)
    failure = status = None
    if run.returncode != 0 or result is None or result.get("is_error") is True:
        text = result.get("result") if result else None
        failure = "\n".join(s for s in (text if isinstance(text, str) else "", other, run.stderr or "") if s)
        status = result.get("api_error_status") if result else None
    low = (failure or "").lower()
    why = _quota_refusal(events)
    if why is None and _login_refused(low, status):
        raise LlmAuthError(f"claude is not signed in (run `claude auth login`): {(failure or '').strip()[:160]}")
    if why is None and any(m in low for m in _QUOTA_MARKERS):
        why = "usage limit"
    if why:
        raise LlmRateLimitError(f"claude out of quota: {why}" + (f": {failure.strip()[:160]}" if failure else ""))
    if status not in _RATELIMIT_STATUSES:
        status = 429 if run.returncode != 0 and any(m in low for m in _RATE_LIMIT_MARKERS) else None
    return _Said(run, result, failure), status


def _ask_claude(cfg: Config, cmd: list[str], message: str, *, timeout: float, cwd: str) -> _Said:
    """Ask, and ask again after a wait when claude refuses by the minute."""
    if sum(len(a) + 1 for a in cmd) > 900_000:  # the prompt rides stdin: only the schema grows argv
        raise LlmContextLimitError("claude argv exceeded ARG_MAX")
    delay, attempt = _RL_BASE_DELAY, 0
    while True:
        said, refused = _hear(_run_claude(cfg, cmd, message, timeout=timeout, cwd=cwd))
        if refused is None:
            return said
        if attempt >= _MAX_RL_RETRIES:
            raise LlmRateLimitError(
                f"claude rate-limited (status={refused}) after {_MAX_RL_RETRIES} retries: "
                f"{(said.failure or '').strip()[:160]}"
            )
        logger.warning(
            "claude rate-limited (status=%s) — backing off %.1fs (attempt %d/%d)",
            refused,
            delay,
            attempt + 1,
            _MAX_RL_RETRIES,
        )
        cfg.host.sleep(delay + cfg.host.jitter(0, delay))
        delay, attempt = delay * 2, attempt + 1


def _result_of(said: _Said) -> Object:
    """The result line of a call that worked."""
    code = said.run.returncode
    if code == 0 and said.result is None:
        shown = (said.run.stdout or "")[:300]
        raise LlmSchemaError(f"claude output could not parse as stream-json (no result line): {shown}")
    if said.failure is None and said.result is not None:
        return said.result
    body = (said.failure or "")[:300]
    if is_context_limit(body):
        raise LlmContextLimitError(f"claude context limit (rc={code}): {body}")
    if is_toolchain_error(body):
        raise LlmToolchainError(f"claude toolchain error (rc={code}): {body}")
    raise LlmError(f"claude failed (rc={code}): {body}")


def _claude_json_meta(
    cfg: Config,
    prompt: str,
    schema: Object,
    *,
    timeout: float = 300.0,
    images: list[str] | None = None,
    model: str,
) -> tuple[Object, str]:
    """Call `claude -p` with a JSON schema; return (object, the model that answered)."""
    with tempfile.TemporaryDirectory(prefix="fanops-claude-") as cwd:
        cmd, message = _build_claude_cmd(schema, model), _user_message(prompt, images)
        said = _ask_claude(cfg, cmd, message, timeout=timeout, cwd=cwd)
        if _json_schema_flag_rejected(said.run.returncode, said.run.stderr or said.run.stdout):
            logger.warning("claude CLI rejected --json-schema (outdated install?) — retrying with prompt-side schema")
            cmd, message = _build_claude_cmd(None, model), _user_message(_prompt_side_schema(schema, prompt), images)
            said = _ask_claude(cfg, cmd, message, timeout=timeout, cwd=cwd)
    result = _result_of(said)
    answered = next(iter(as_object(result.get("modelUsage"))), "").strip() or model
    answer: object = result.get("structured_output")
    if not is_object(answer):
        try:
            answer = json.loads(result.get("result") or "")
        except (TypeError, ValueError):
            answer = None
    if not is_object(answer):
        raise LlmSchemaError(f"claude result had no structured_output or JSON result: {result}")
    return answer, answered


def answer_as[T: BaseModel](shape: type[T], said: Object) -> T:
    """An answer of claude's as this model. One that does not fit it is no answer."""
    try:
        return shape.model_validate(said)
    except ValidationError as e:
        raise LlmSchemaError(f"the answer does not fit: {reason(e)}") from e
