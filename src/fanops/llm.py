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
import errno
import json
import logging
import os
import random
import subprocess
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fanops.config import resolve_llm_model
from fanops.controlio import control_file_txn, write_json_atomic
from fanops.errors import ToolchainMissingError
from fanops.host import Host
from fanops.llm_errors import (
    LlmAuthError,
    LlmCallHeldError,
    LlmContextLimitError,
    LlmError,
    LlmRateLimitError,
    LlmSchemaError,
    LlmTimeoutError,
    LlmToolchainError,
    _is_context_limit,
    _is_toolchain_error,
)
from fanops.llm_json import _extract_json_object
from fanops.log import get_logger
from fanops.timeutil import iso_z, parse_iso

logger = logging.getLogger("fanops.llm")
_sleep = time.sleep  # indirection so tests can stub the backoff wait


def _missing_required_keys(obj, schema) -> list[str]:
    """Top-level JSON-schema `required` keys absent from `obj`. Non-dict obj → ['<object>']."""
    req = schema.get("required") if isinstance(schema, dict) else None
    if not isinstance(obj, dict):
        return ["<object>"]
    if not isinstance(req, list):
        return []
    return [k for k in req if isinstance(k, str) and k not in obj]


def _salvage_json(raw: str, schema: dict) -> dict | None:
    """Extract a JSON object from prose. Missing schema required keys → LlmSchemaError, not a pass."""
    salvaged = _extract_json_object(raw)
    if salvaged is None:
        return None
    missing = _missing_required_keys(salvaged, schema)
    if missing:
        raise LlmSchemaError(f"salvaged object missing schema required keys: {', '.join(missing)}")
    return salvaged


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


def _claude_strict_schema(schema: dict) -> dict:
    """Rewrite a pydantic JSON schema for Claude Code `--json-schema` strict mode.

    Pydantic emits draft-2020-12 `prefixItems` for `tuple[...]` fields (notably
    `MomentPick.segments: list[tuple[float, float]]`). Claude Code ≥2.1.x validates the flag payload
    in strict mode and rejects `prefixItems` as an unknown keyword — that mass-failed every `moments`
    gate while `captions` (no tuples) kept working. Map each fixed-length prefix array to
    `minItems`/`maxItems` + a homogeneous `items` schema so shape intent survives without the keyword.
    Deep-copies; caller's dict is untouched."""
    import copy

    out = copy.deepcopy(schema) if isinstance(schema, dict) else schema
    if not isinstance(out, dict):
        return out

    def walk(node):
        if isinstance(node, dict):
            prefs = node.get("prefixItems")
            if isinstance(prefs, list):
                node.pop("prefixItems", None)
                n = len(prefs)
                node.setdefault("minItems", n)
                node.setdefault("maxItems", n)
                types = [p.get("type") for p in prefs if isinstance(p, dict)]
                if types and all(t == types[0] for t in types) and types[0] is not None:
                    node.setdefault("items", {"type": types[0]})
                else:
                    node.setdefault("items", True)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(out)
    return out


def _prompt_side_schema(schema: dict, base: str) -> str:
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
    return returncode != 0 and "--json-schema" in (body or "") and _is_toolchain_error(body)


_BREAKER_NAME = "llm_breaker.json"  # 00_control/: the LLM refused for rate, quota or login; calls wait until `until`
_BREAKER_COOLDOWN = timedelta(minutes=15)  # one probe per window


def breaker_path(cfg) -> Path:
    """The breaker's record."""
    return cfg.control / _BREAKER_NAME


def _breaker_record(p: Path) -> dict:
    """The record; {} when unreadable, which holds nothing: the next call probes and rewrites it."""
    try:
        rec = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


def _held_until(rec: dict, now: datetime) -> datetime | None:
    """When the record stops holding calls, if it still holds them at `now`."""
    try:
        until = parse_iso(rec["until"])
        return until if until > now else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def breaker_hold(cfg, now: datetime | None = None) -> dict | None:
    """The breaker's record while it holds calls ({until, reason, tripped_at}, and login: True for a login
    failure), else None. Never raises."""
    p = breaker_path(cfg)
    if not p.exists():
        return None
    rec = _breaker_record(p)
    return rec if _held_until(rec, now or datetime.now(UTC)) else None


def _breaker_admit(cfg, now: datetime) -> None:
    """Raise LlmCallHeldError while the breaker holds. Once the window runs out this call is its one
    probe: the record holds every other call for one more window while the probe runs."""
    p = breaker_path(cfg)
    if not p.exists():
        return
    with control_file_txn(p.with_name(_BREAKER_NAME + ".lock")):
        if not p.exists():
            return
        rec = _breaker_record(p)
        until = _held_until(rec, now)
        if until is not None:
            raise LlmCallHeldError(f"LLM calls held until {iso_z(until)}: {rec.get('reason') or 'rate limit'}"[:300])
        write_json_atomic(p, {**rec, "until": iso_z(now + _BREAKER_COOLDOWN), "probe_at": iso_z(now)})


def _hold_cause(rec: dict | None) -> str:
    """What a breaker record holds calls for, as its run.log outcomes name it."""
    return "login_required" if rec and rec.get("login") is True else "rate_limit"


def _breaker_trip(cfg, now: datetime, reason: str, *, login: bool = False) -> None:
    """Hold every call for one window; `login` marks a login failure rather than a rate or quota refusal.
    Logs a trip from closed or from a refused probe, never a refusal that lands while the breaker already holds."""
    p = breaker_path(cfg)
    until = now + _BREAKER_COOLDOWN
    rec = {
        "until": iso_z(until),
        "reason": reason[:300],
        "tripped_at": iso_z(now),
        **({"login": True} if login else {}),
    }
    with control_file_txn(p.with_name(_BREAKER_NAME + ".lock"), mkdir_parent=True):
        prev = _breaker_record(p) if p.exists() else None
        write_json_atomic(p, rec)
    if prev is None or "probe_at" in prev or _held_until(prev, now) is None:
        get_logger(cfg)("llm", "-", f"{_hold_cause(rec)}_tripped", level="error", until=iso_z(until), err=reason[:160])


def _breaker_clear(cfg) -> None:
    """A call ended in anything but a rate, quota or login refusal, so every call may spawn the LLM again. Logs
    once."""
    p = breaker_path(cfg)
    if not p.exists():
        return
    with control_file_txn(p.with_name(_BREAKER_NAME + ".lock")):
        if not p.exists():
            return
        cause = _hold_cause(_breaker_record(p))
        p.unlink()
    get_logger(cfg)("llm", "-", f"{cause}_cleared")


def claude_json_meta(prompt, schema, *, cfg, timeout=300.0, images=None, model=None, read_root=None):
    """The one door every LLM call goes through. While the breaker in cfg.control holds, raise
    LlmCallHeldError and spawn nothing. A rate, quota or login refusal trips it; any other outcome clears it.
    A login off the operator's Claude plan is refused here, before the question: another one would be billed for it."""
    _breaker_admit(cfg, datetime.now(UTC))
    if isinstance(schema, dict):
        schema = _claude_strict_schema(schema)
    pin = resolve_llm_model(cfg.env, model)
    refused = False
    try:
        # Without a claude on the PATH the call itself says so.
        if cfg.host.which("claude") and (problem := claude_login_problem(claude_login_status(cfg), cfg.root / ".env")):
            raise LlmAuthError(problem)
        return _claude_json_meta(
            cfg.host, prompt, schema, timeout=timeout, images=images, model=pin, read_root=read_root
        )
    except LlmRateLimitError as e:
        refused = True
        _breaker_trip(cfg, datetime.now(UTC), str(e), login=isinstance(e, LlmAuthError))
        raise
    finally:
        if not refused:
            _breaker_clear(cfg)


def _claude_env() -> dict:
    """This process's env minus every ANTHROPIC_* variable (each can move billing off the operator's Claude plan,
    to the API or a proxy) and every CLAUDE* variable but `_KEPT_CLAUDE_ENV`, so an enclosing Claude Code session's
    wiring (CLAUDECODE, CLAUDE_CODE_*, CLAUDE_EFFORT, CLAUDE_AGENT_SDK_*) never reaches the call."""
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("ANTHROPIC_") and (not k.startswith("CLAUDE") or k in _KEPT_CLAUDE_ENV)
    }


def claude_login_status(cfg) -> dict | None:
    """The operator's claude login as `claude auth status --json` reports it (no tokens spent;
    https://code.claude.com/docs/en/cli-reference), run in the calls' own env, reduced to loggedIn, authMethod
    and loginExpiresAt — a stored login's latest expected end, as an aware datetime, or None. Never the email, org
    or ids. None when claude gave no such answer. Never raises."""
    try:
        status = json.loads(
            cfg.host.run(["claude", "auth", "status", "--json"], timeout=15, env=_claude_env()).stdout
        )  # it exits 1 when it is not logged in
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if not isinstance(status, dict):
        return None
    ends = status.get("loginExpiresAt")
    try:
        ends = parse_iso(ends) if ends else None
    except (AttributeError, TypeError, ValueError):
        logger.warning("claude auth status: unreadable loginExpiresAt %r", ends)
        ends = None
    if ends is not None and ends.tzinfo is None:
        ends = ends.replace(tzinfo=UTC)
    return {"loggedIn": status.get("loggedIn"), "authMethod": status.get("authMethod"), "loginExpiresAt": ends}


def claude_login_problem(status: dict | None, env_file) -> str | None:
    """Why claude cannot answer on the operator's Claude plan, else None. A `claude auth login` (claude.ai) and a
    `claude setup-token` token (oauth_token) are the plan; an API key or apiKeyHelper bills the Anthropic API and a
    third-party login a cloud provider (the authMethod values: https://code.claude.com/docs/en/cli-reference).
    `env_file` is the .env every tick re-reads, where an unattended token goes."""
    method = (status or {}).get("authMethod")
    if not status or status.get("loggedIn") is not True or method in (None, "none"):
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


def _build_claude_cmd(schema: dict | None, model: str) -> list[str]:
    """Every call's argv, text or vision. No `--bare`: it reads only an API key, never the operator's login."""
    return (
        ["claude", "-p", "--safe-mode", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        + (["--json-schema", json.dumps(schema)] if schema is not None else [])
        + ["--tools", "", "--no-session-persistence", "--model", model]
    )


def _user_message(text: str, images: list[str] | None) -> str:
    """The one stream-json user message stdin carries: each frame as a base64 image block, then the prompt."""
    content = []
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


def _stream(stdout) -> tuple[list[dict], str]:
    """claude's stream-json stdout split into its events and whatever else it printed. A timeout's
    partial stdout arrives as bytes even under text=True."""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    events, other = [], []
    for line in (stdout or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            ev = None
        if isinstance(ev, dict):
            events.append(ev)
        elif line.strip():
            other.append(line)
    return events, "\n".join(other)


def _quota_refusal(events: list[dict]) -> str | None:
    """Why the plan refused this call for quota, from its rate_limit_events, else None: the usage limit
    (status "rejected"), or overage in use (paid extra usage)."""
    for ev in events:
        info = ev.get("rate_limit_info") if ev.get("type") == "rate_limit_event" else None
        if not isinstance(info, dict):
            continue
        if info.get("status") == "rejected":
            return f"usage limit reached ({info.get('rateLimitType') or 'plan'})"
        if info.get("isUsingOverage") is True:
            return "overage in use (paid extra usage)"
    return None


def _login_refused(said: str, status) -> bool:
    """True when a failed call (`said` lowercased, the result line's api_error_status) says claude is not signed
    in: its login wording, an expired or revoked OAuth token, or a 401."""
    return (
        status == 401
        or any(m in said for m in _LOGIN_MARKERS)
        or ("oauth token" in said and ("expired" in said or "revoked" in said))
    )


def _claude_json_meta(
    host: Host,
    prompt: str,
    schema: dict,
    *,
    timeout: float = 300.0,
    images: list[str] | None = None,
    model: str,
    read_root: str | None = None,
) -> tuple[dict, str, bool]:
    """Call `claude -p` with a JSON schema; return (object, the model that answered, frames_unread=False)."""
    with tempfile.TemporaryDirectory(prefix="fanops-claude-") as tmpdir:

        def _attempt(schema_flag: bool) -> tuple[subprocess.CompletedProcess, dict | None, str | None]:
            """One call, backed off on a per-minute refusal: (process, its result line, what it said if it
            failed, else None). A call fails on a nonzero exit, no result line, or is_error. What it said is
            the result line's text, stdout that is not an event, and stderr; event lines are left out, since
            their ids, durations and token counts can spell a status code."""
            cmd = _build_claude_cmd(schema if schema_flag else None, model)
            if sum(len(a) + 1 for a in cmd) > 900_000:  # the prompt rides stdin: only the schema grows argv
                raise LlmContextLimitError("claude argv exceeded ARG_MAX")
            message = _user_message(prompt if schema_flag else _prompt_side_schema(schema, prompt), images)
            delay = _RL_BASE_DELAY
            for attempt in range(_MAX_RL_RETRIES + 1):
                try:
                    r = host.run(cmd, input=message, timeout=timeout, cwd=tmpdir, env=_claude_env())
                except FileNotFoundError as e:
                    raise ToolchainMissingError(
                        f"claude not found on PATH — install Claude Code ({type(e).__name__})"
                    ) from e
                except OSError as e:
                    if e.errno == errno.E2BIG:
                        raise LlmContextLimitError("claude argv exceeded ARG_MAX") from e
                    raise ToolchainMissingError(
                        f"claude not found on PATH — install Claude Code ({type(e).__name__})"
                    ) from e
                except subprocess.TimeoutExpired as e:
                    # claude can sit out a usage limit until it resets: that call is out of quota, not slow,
                    # so it must not count as a timeout, which is a gate attempt.
                    why = _quota_refusal(_stream(e.stdout)[0])
                    if why:
                        raise LlmRateLimitError(f"claude out of quota: {why}") from e
                    raise LlmTimeoutError(f"claude timed out after {timeout}s") from e
                events, other = _stream(r.stdout)
                result = next((ev for ev in reversed(events) if ev.get("type") == "result"), None)
                said = None
                if r.returncode != 0 or result is None or result.get("is_error") is True:
                    text = result.get("result") if result else None
                    said = "\n".join(s for s in (text if isinstance(text, str) else "", other, r.stderr or "") if s)
                low = (said or "").lower()
                status = result.get("api_error_status") if said is not None and result else None
                why = _quota_refusal(events)
                if why is None and _login_refused(low, status):
                    # the account's state, never the gate's: held like quota, no in-call retry
                    raise LlmAuthError(f"claude is not signed in (run `claude auth login`): {said.strip()[:160]}")
                if why is None and any(m in low for m in _QUOTA_MARKERS):
                    why = "usage limit"
                if why:
                    raise LlmRateLimitError(f"claude out of quota: {why}" + (f": {said.strip()[:160]}" if said else ""))
                rl = (
                    status
                    if status in _RATELIMIT_STATUSES
                    else (429 if r.returncode != 0 and any(m in low for m in _RATE_LIMIT_MARKERS) else None)
                )
                if rl is None:
                    return r, result, said
                if attempt >= _MAX_RL_RETRIES:
                    raise LlmRateLimitError(
                        f"claude rate-limited (status={rl}) after {_MAX_RL_RETRIES} retries: "
                        f"{(said or '').strip()[:160]}"
                    )
                logger.warning(
                    "claude rate-limited (status=%s) — backing off %.1fs (attempt %d/%d)",
                    rl,
                    delay,
                    attempt + 1,
                    _MAX_RL_RETRIES,
                )
                _sleep(delay + random.uniform(0, delay))
                delay *= 2
            return r, result, said

        r, result, said = _attempt(True)
        if _json_schema_flag_rejected(r.returncode, r.stderr or r.stdout):
            logger.warning("claude CLI rejected --json-schema (outdated install?) — retrying with prompt-side schema")
            r, result, said = _attempt(False)
    if r.returncode == 0 and result is None:
        raise LlmSchemaError(f"claude output could not parse as stream-json (no result line): {(r.stdout or '')[:300]}")
    if said is not None:
        body = said[:300]
        if _is_context_limit(body):
            raise LlmContextLimitError(f"claude context limit (rc={r.returncode}): {body}")
        if _is_toolchain_error(body):
            raise LlmToolchainError(f"claude toolchain error (rc={r.returncode}): {body}")
        raise LlmError(f"claude failed (rc={r.returncode}): {body}")
    usage = result.get("modelUsage")
    first = next(iter(usage), None) if isinstance(usage, dict) else None
    answered = first if isinstance(first, str) and first.strip() else model
    so = result.get("structured_output")
    if isinstance(so, dict):
        return so, answered, False
    text = result.get("result")
    if isinstance(text, str):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed, answered, False
        salvaged = _salvage_json(text, schema)
        if salvaged is not None:
            logger.warning("claude result salvaged via JSON-repair (prose-wrapped reply)")
            return salvaged, answered, False
    raise LlmSchemaError(f"claude result had no structured_output or JSON result: {result}")


def claude_json(
    prompt: str,
    schema: dict,
    *,
    cfg,
    timeout: float = 300.0,
    images: list[str] | None = None,
    model: str | None = None,
    read_root: str | None = None,
) -> dict:
    """Bare-dict contract preserved for every caller that doesn't need provenance — including
    studio/actions_edit.py, which binds `model = partial(claude_json, cfg=cfg)` and calls it expecting a
    dict (audit C2: a tuple-return there would TypeError). The model-aware path is claude_json_meta."""
    return claude_json_meta(prompt, schema, cfg=cfg, timeout=timeout, images=images, model=model, read_root=read_root)[
        0
    ]
