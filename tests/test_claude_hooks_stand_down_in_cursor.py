"""The Claude Code hook `.claude/settings.json` wires stands down in Cursor sessions.

Cursor also runs a workspace's Claude Code hooks, with its own payload: lowercase event names and a `cursor_version`
field Claude Code never sends. hookify denies only on `PreToolUse`, `PostToolUse` or `Stop`, so in Cursor its block
rules would print BLOCKED and let the call run. ~/.cursor/contract guards Cursor sessions, so on a Cursor payload the
hook exits 0 and prints nothing.

The control is a payload the hook acts on in Claude Code; the same payload with Cursor's field added must leave no output.
"""

import json
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_HOOK = _ROOT / ".claude" / "hooks" / "hookify-run.py"
_CURSOR = {"cursor_version": "3.20.10", "workspace_roots": [str(_ROOT)]}
# The repo's hookify rules are machine-local and gitignored, so the control brings its own block rule.
_RULE = """---
name: stand-down-probe
enabled: true
event: file
action: block
conditions:
  - field: file_path
    operator: regex_match
    pattern: probe\\.py$
---
BLOCKED: probe rule.
"""


def _payload(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "hookify.stand-down-probe.local.md").write_text(_RULE, encoding="utf-8")
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Write",
        "tool_input": {"file_path": "src/probe.py", "content": "x = 1\n"},
    }


def _run(payload, cwd):
    return subprocess.run(
        [sys.executable, str(_HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=20,
        cwd=cwd,
    )


def test_a_cursor_payload_leaves_no_output(tmp_path):
    payload = _payload(tmp_path)
    claude = _run(payload, tmp_path)
    assert claude.returncode == 0, claude.stderr
    assert claude.stdout.strip(), (
        f"the control printed nothing, so the Cursor case proves nothing: {claude.stderr[-300:]!r}"
    )
    cursor = _run({**payload, **_CURSOR}, tmp_path)
    assert cursor.returncode == 0, cursor.stderr
    assert not cursor.stdout.strip(), f"hookify-run.py acted on a Cursor payload: {cursor.stdout[:200]!r}"
