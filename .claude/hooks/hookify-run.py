#!/usr/bin/env python3
"""Refuses a tool call that a rule forbids. Claude Code starts it before every command and every edit
(`.claude/settings.json`), with the call as JSON on standard input.

A rule is a file `.claude/hookify.<name>.md`. Its head names the tools it is for (`tool: Edit|Write`) and a pattern for
each field that it looks at: `command`, `file_path`, or `content`, which is the new text of an edit. A call in which all
of them are found is refused with the text under the head.

A rule that cannot be read is named in the session, and so is a folder without rules. That stops no call, and neither
does an error of this script: Claude Code goes on after a hook that fails."""

import json
import re
import sys
from pathlib import Path
from typing import Any

RULES = Path(__file__).resolve().parents[1]
FIELDS = ("command", "file_path", "content")


def read(path: Path) -> tuple[list[str], dict[str, re.Pattern[str]], str]:
    """The tools, the patterns and the text of a rule. Raises ValueError for one that names no field, or an unknown one."""
    head, _, text = path.read_text(encoding="utf-8").partition("\n---\n")
    said = dict(line.split(": ", 1) for line in head.splitlines()[1:] if not line.startswith("#"))
    tools = said.pop("tool", "").split("|")
    if not said or not set(said) <= set(FIELDS):
        raise ValueError(f"a rule looks at {', '.join(FIELDS)}, this one at {', '.join(said) or 'nothing'}")
    return tools, {field: re.compile(pattern, re.IGNORECASE) for field, pattern in said.items()}, text.strip()


def fields_of(given: dict[str, Any]) -> dict[str, str]:
    """What a call holds, by the names that the rules use."""
    edits: list[dict[str, str]] = given.get("edits", [])
    texts = [given.get("content", ""), given.get("new_string", ""), *(edit.get("new_string", "") for edit in edits)]
    return {
        "command": given.get("command", ""),
        "file_path": given.get("file_path", ""),
        "content": "\n".join(filter(None, texts)),
    }


def main() -> None:
    call: dict[str, Any] = json.load(sys.stdin)
    if call.get("cursor_version"):  # Cursor starts this hook too, and has a guard of its own (~/.cursor/contract)
        return
    here = fields_of(call.get("tool_input", {}))
    refused: list[str] = []
    broken: list[str] = []
    paths = [p for p in sorted(RULES.glob("hookify.*.md")) if not p.name.endswith(".local.md")]
    for path in paths:
        try:
            tools, patterns, text = read(path)
        except (OSError, ValueError, re.error) as exc:
            broken.append(f"{path.name} is not applied: {exc}")
            continue
        if call.get("tool_name") in tools and all(p.search(here[field]) for field, p in patterns.items()):
            refused.append(f"[{path.name}] {text}")
    if not paths:
        broken.append(f"no rules found in {RULES}")
    answer: dict[str, Any] = {}
    if broken:
        answer["systemMessage"] = "\n".join(broken)
    if refused:
        answer["hookSpecificOutput"] = {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "\n\n".join(refused),
        }
    if answer:
        print(json.dumps(answer))


if __name__ == "__main__":
    main()
