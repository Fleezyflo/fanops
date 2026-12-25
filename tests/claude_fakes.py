"""A claude that answers or refuses the way Claude Code 2.1.339 does under `--output-format stream-json`. No real
claude ever runs.

Shaped as measured on 2026-12-17 under the launchd-like env: an answered call streamed system/init, assistant,
user, rate_limit_event, then result; the result carried `structured_output` and `modelUsage` keyed by the model
that answered (`claude-sonnet-5-5` for `--model sonnet`); the rate_limit_event read status "allowed",
rateLimitType "seven_day", overageStatus "rejected", isUsingOverage false. A refused call's event carries status
"rejected", and the binary words that refusal "Usage limit reached"."""

from __future__ import annotations

import json
import subprocess

from tests.fakes import _answer

# `claude auth status --json` as measured from claude 2.1.339 logged in with claude.ai, its personal fields left out.
# It exits 0 when logged in, 1 when not (https://code.claude.com/docs/en/cli-reference).
AUTH_STATUS = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max"}

INIT = {
    "type": "system",
    "subtype": "init",
    "tools": ["StructuredOutput"],
    "mcp_servers": [],
    "apiKeySource": "none",
    "model": "claude-sonnet-5-5",
}


def rate_limit_event(status: str = "allowed", *, overage: bool = False) -> dict:
    """claude's rate_limit_event as measured, with the plan's `status` and whether overage is in use."""
    return {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": status,
            "resetsAt": 1766400000,
            "rateLimitType": "seven_day",
            "overageStatus": "rejected",
            "overageDisabledReason": "org_level_disabled",
            "isUsingOverage": overage,
        },
    }


def result_line(
    obj: dict | None = None,
    *,
    model: str = "claude-sonnet-5-5",
    text: str | None = None,
    is_error: bool = False,
    api_error_status: int | None = None,
) -> dict:
    """The stream's last line. An answer carries `obj` as structured_output and the answering model as
    modelUsage's first key; a failure carries is_error, its text as `result`, and maybe an api_error_status."""
    line = {
        "type": "result",
        "subtype": "success",
        "is_error": is_error,
        "num_turns": 2,
        "result": text if text is not None else json.dumps(obj),
        "modelUsage": {model: {"inputTokens": 3214}},
    }
    if obj is not None:
        line["structured_output"] = obj
    if api_error_status is not None:
        line["api_error_status"] = api_error_status
    return line


def stream(*events: dict) -> str:
    """stream-json stdout: one JSON object per line."""
    return "".join(json.dumps(ev) + "\n" for ev in events)


def answer(obj: dict, *, model: str = "claude-sonnet-5-5", limit: dict | None = None) -> str:
    """A whole answered call's stdout, its rate_limit_event `limit` (allowed when not given)."""
    return stream(
        INIT,
        {"type": "assistant", "message": {"role": "assistant", "content": []}},
        limit or rate_limit_event(),
        result_line(obj, model=model),
    )


QUOTA_TEXT = "Usage limit reached"
# The plan refused the call: a rejected rate_limit_event, then a failed result. claude exits 1.
QUOTA_REFUSAL = stream(INIT, rate_limit_event("rejected"), result_line(text=QUOTA_TEXT, is_error=True))
# A per-minute refusal: the API's 429 on the result line, no plan window rejected.
RPM_REFUSAL = stream(
    INIT,
    result_line(
        text="API Error: 429 rate_limit_error: too many requests per minute", is_error=True, api_error_status=429
    ),
)
# A logged-out claude (https://code.claude.com/docs/en/errors words it so). claude exits 1.
LOGIN_REFUSAL = stream(INIT, result_line(text="Not logged in · Please run /login", is_error=True))


def claude(spawns: list, state: dict, reply: dict | None = None, refusal: str = QUOTA_REFUSAL):
    """A `subprocess.run` for fanops.llm: refuses with `refusal` (quota unless given) while state["refuse"],
    else answers `reply`. Every claude argv it is handed lands in `spawns`."""

    def run(cmd, **_kw):
        spawns.append(cmd)
        if state["refuse"]:
            return type("R", (), {"returncode": 1, "stdout": refusal, "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": answer(reply or {"x": 1}), "stderr": ""})()

    return run


class Claude:
    """A `claude` for `FakeHost(run={"claude": Claude(…)})`. It reports its login, AUTH_STATUS updated by `login`, before
    every question. `answers` answers the questions as a FakeHost's table answers a program: one value for all of them, or a
    list that is used up in its order. `asked` holds the text of every question."""

    def __init__(self, answers, **login) -> None:
        self.answers = {"a question to claude": answers}
        self.login = {**AUTH_STATUS, **login}
        self.asked: list[str] = []

    def __call__(self, argv, *, input=None, **call):
        if list(argv[1:3]) == ["auth", "status"]:
            out = json.dumps(self.login)
            return subprocess.CompletedProcess(argv, 0 if self.login["loggedIn"] else 1, stdout=out, stderr="")
        self.asked.append(json.loads(input)["message"]["content"][-1]["text"])
        return _answer(self.answers, "a question to claude", argv, input=input, **call)


PICKS, HOOK, CAPTIONS = "choose the scenes", "ON-SCREEN TEXT HOOK", "You write captions"  # words of each question


def editor(*picks: tuple[float, float], hook: str | None = None, surface: str = "a/tiktok"):
    """The `answers` of a `Claude` that a whole pass can ask: these picks for a video, this hook for each of them, a sentence
    for `surface`, and no names of hashtags."""

    def says(argv, input, **_):
        if PICKS in input:
            return answer({"picks": [{"start": s, "end": e, "reason": "the bar lands"} for s, e in picks]})
        if HOOK in input:
            return answer({"hook": hook})
        if CAPTIONS in input:
            return answer({"items": [{"surface": surface, "caption": "the bar lands", "language": "en"}]})
        return answer({"names": []})

    return says


def auth_status(**status):
    """A `subprocess.run` for fanops.llm: `claude auth status --json` reports AUTH_STATUS updated by `status` (exit 1
    when that is not logged in), and anything else runs for real. Build it before patching: it holds the real
    subprocess.run."""
    real = subprocess.run

    def run(cmd, *a, **kw):
        if list(cmd[:3]) == ["claude", "auth", "status"]:
            reported = {**AUTH_STATUS, **status}
            return type(
                "R", (), {"returncode": 0 if reported["loggedIn"] else 1, "stdout": json.dumps(reported), "stderr": ""}
            )()
        return real(cmd, *a, **kw)

    return run


def breaker_file(cfg):
    """Where the rate-limit breaker persists: the root's 00_control/."""
    return cfg.control / "llm_breaker.json"


def expire(cfg) -> None:
    """Run the breaker's window out: its record's `until` moves into the past. No record: nothing to run out."""
    p = breaker_file(cfg)
    if p.exists():
        rec = json.loads(p.read_text())
        rec["until"] = "2000-01-01T00:00:00Z"
        p.write_text(json.dumps(rec))


def outcomes(cfg, stage: str) -> list[str]:
    """The run.log outcomes `stage` logged, in order."""
    if not cfg.log_path.exists():
        return []
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]
    return [r["outcome"] for r in rows if r.get("stage") == stage]
