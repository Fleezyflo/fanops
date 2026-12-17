"""A grok that refuses for quota the way grok 1.0.77 did in the 2026-12-17 canary. No real grok ever runs.

`QUOTA_REFUSAL` is that refusal verbatim. The canary's run.log carries its first 160 characters as the err of
every gate call (`grok failed (rc=1): Error: You’ve reached your free Grok Build usage limit for now. Get
SuperGrok for much higher limits, or try again later: https://grok.com/s`); the rest is the message the grok
binary carries. The apostrophe is U+2019. grok's own log names the refusal `subscription:free-usage-exhausted`
(HTTP 429, a 500,000-token rolling 24-hour limit)."""
from __future__ import annotations
import json

QUOTA_MESSAGE = ("You’ve reached your free Grok Build usage limit for now. Get SuperGrok for much higher "
                 "limits, or try again later: https://grok.com/supergrok?referrer=grok-build")
QUOTA_REFUSAL = f"Error: {QUOTA_MESSAGE}\n"
# The per-minute refusal (grok's log in the canary: a `resource-exhausted` 429, Requests per Minute 23/21) as the
# binary's message table words it. Its print was not captured: the canary's run.log shows only the quota text.
RPM_REFUSAL = ("Error: You’ve hit your team’s API rate limit. Ask a team admin to purchase more credits for "
               "higher limits, or try again later. See https://docs.x.ai/developers/rate-limits#rate-limit-tiers\n")


def envelope(obj: dict) -> str:
    """grok's `--output-format json` answer carrying `obj` as its structuredOutput."""
    return json.dumps({"text": json.dumps(obj), "stopReason": "end_turn", "sessionId": "s", "requestId": "r",
                       "structuredOutput": obj, "modelUsage": {"grok-4.7": {"modelCalls": 1}}})


def grok(spawns: list, state: dict, reply: dict | None = None):
    """A `subprocess.run` for fanops.llm: refuses for quota while state["refuse"], else answers `reply`.
    Every grok argv it is handed lands in `spawns`."""
    def run(cmd, **_kw):
        spawns.append(cmd)
        if state["refuse"]:
            return type("R", (), {"returncode": 1, "stdout": "", "stderr": QUOTA_REFUSAL})()
        return type("R", (), {"returncode": 0, "stdout": envelope(reply or {"x": 1}), "stderr": ""})()
    return run


def garbage(spawns: list):
    """A `subprocess.run` for fanops.llm whose grok exits 0 with output that is not a JSON envelope, so every call
    is an LlmSchemaError: a failure of the gate's own, not a rate limit. Every grok argv lands in `spawns`."""
    def run(cmd, **_kw):
        spawns.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "not json at all", "stderr": ""})()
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
