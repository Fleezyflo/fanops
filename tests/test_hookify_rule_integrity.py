"""The rules for coding agents (`.claude/hookify.*.md`), each through the hook as Claude Code starts it."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DATA = "/Users/op/FanOps/MohFlow-FanOps/00_control"

# rule: (a call it refuses, a call beside it that passes)
CALLS = {
    "block-commit-control-files": (
        ("Bash", {"command": "git add 00_control/accounts.json"}),
        ("Bash", {"command": "git commit -m 'untrack 00_control/accounts.json and ignore it'"}),
    ),
    "block-git-reset-hard": (
        ("Bash", {"command": "git -C /repo reset --hard origin/main"}),
        ("Bash", {"command": "git reset HEAD~1 && git clean -n"}),
    ),
    "block-live-control-files": (
        ("Write", {"file_path": f"{DATA}/personas.json", "content": '{"personas": [1]}'}),
        ("Write", {"file_path": "/tmp/x/00_control/personas.json", "content": '{"personas": [1]}'}),
    ),
    "block-reset-state-files": (
        ("Write", {"file_path": f"{DATA}/tag_activity.json", "content": "{}"}),
        ("Write", {"file_path": f"{DATA}/tag_activity.json", "content": '{"tiktok": {"#rap": {"views": 1}}}'}),
    ),
    "block-speculative-live-cli": (
        ("Bash", {"command": "cd /repo && .venv/bin/fanops daemon ensure"}),
        ("Bash", {"command": "grep -rn 'fanops run' docs/; fanops reconcile --help"}),
    ),
    "block-test-defeating": (
        ("Edit", {"file_path": "tests/test_x.py", "old_string": "a", "new_string": "def test_x():\n    assert True\n"}),
        ("Edit", {"file_path": "tests/test_x.py", "old_string": "a", "new_string": "assert True in found\n"}),
    ),
    "block-wipe-ledger": (
        ("Bash", {"command": f"rm {DATA}/ledger.sqlite"}),
        ("Bash", {"command": f"sqlite3 {DATA}/ledger.sqlite .tables"}),
    ),
}
ROUTINE = [
    ("Bash", {"command": "ls -la"}),
    ("Bash", {"command": "make test"}),
    ("Write", {"file_path": "src/fanops/example.py", "content": "def add(a, b):\n    return a + b\n"}),
    ("Edit", {"file_path": "tests/test_x.py", "old_string": "a", "new_string": "assert add(2, 3) == 5\n"}),
    (
        "MultiEdit",
        {"file_path": "docs/x.md", "edits": [{"old_string": "a", "new_string": "The ledger is never wiped."}]},
    ),
    ("Write", {"file_path": "docs/x.json", "content": "{}"}),
]


@pytest.fixture(scope="module")
def checkout(tmp_path_factory):
    """What git has of the hook and its rules, as a new worktree has them."""
    fresh = tmp_path_factory.mktemp("checkout")
    listed = ["git", "ls-files", ".claude/hooks", ".claude/hookify.*"]
    for name in subprocess.run(listed, cwd=ROOT, capture_output=True, text=True, check=True).stdout.split():
        (fresh / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, fresh / name)
    return fresh


def _ask(checkout, tool, given, **more):
    done = subprocess.run(
        [sys.executable, str(checkout / ".claude/hooks/hookify-run.py")],
        input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": given, **more}),
        capture_output=True,
        text=True,
        check=True,
        cwd=checkout.parent,  # the rules are found beside the hook, wherever the session is
    )
    return json.loads(done.stdout or "{}")


def test_every_rule_has_its_calls(checkout):
    assert {p.name.split(".")[1] for p in (checkout / ".claude").glob("hookify.*")} == set(CALLS)


@pytest.mark.parametrize("rule", CALLS)
def test_a_rule_refuses_its_call_and_names_itself(checkout, rule):
    refused, passed = CALLS[rule]
    decision = _ask(checkout, *refused)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert f"[hookify.{rule}.md]" in decision["permissionDecisionReason"]
    assert _ask(checkout, *passed) == {}


@pytest.mark.parametrize(("tool", "given"), ROUTINE)
def test_routine_work_passes_every_rule(checkout, tool, given):
    assert _ask(checkout, tool, given) == {}


def test_cursor_is_left_to_its_own_guard(checkout):
    assert _ask(checkout, *CALLS["block-wipe-ledger"][0], cursor_version="3.20.10") == {}


def test_a_folder_without_rules_says_so(checkout, tmp_path):
    shutil.copytree(checkout / ".claude/hooks", tmp_path / ".claude/hooks")
    assert "no rules found" in _ask(tmp_path, "Bash", {"command": "ls"})["systemMessage"]


@pytest.mark.parametrize("line", ["pattern: rm", "tool: Bash", "command: ("])
def test_a_rule_that_cannot_be_read_is_named_and_the_others_still_hold(checkout, tmp_path, line):
    shutil.copytree(checkout / ".claude", tmp_path / ".claude")
    (tmp_path / ".claude/hookify.broken.md").write_text(f"---\ntool: Bash\n{line}\n---\nNo.\n", encoding="utf-8")
    answer = _ask(tmp_path, *CALLS["block-wipe-ledger"][0])
    assert "hookify.broken.md is not applied" in answer["systemMessage"]
    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"
