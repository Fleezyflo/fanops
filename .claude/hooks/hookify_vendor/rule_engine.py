#!/usr/bin/env python3
"""Rule evaluation engine for hookify plugin."""

import re
import sys
from functools import lru_cache
from typing import Any, Optional

# Import from local module
from config_loader import Condition, Rule


# Cache compiled regexes (max 128 patterns)
@lru_cache(maxsize=128)
def compile_regex(pattern: str) -> re.Pattern:
    """Compile regex pattern with caching.

    Args:
        pattern: Regex pattern string

    Returns:
        Compiled regex pattern
    """
    return re.compile(pattern, re.IGNORECASE)


class RuleEngine:
    """Evaluates rules against hook input data."""

    def __init__(self):
        """Initialize rule engine."""
        # No need for instance cache anymore - using global lru_cache
        pass

    def evaluate_rules(self, rules: list[Rule], input_data: dict[str, Any]) -> dict[str, Any]:
        """Evaluate all rules and return combined results.

        Checks all rules and accumulates matches. Blocking rules take priority
        over warning rules. All matching rule messages are combined.

        Args:
            rules: List of Rule objects to evaluate
            input_data: Hook input JSON (tool_name, tool_input, etc.)

        Returns:
            Response dict with systemMessage, hookSpecificOutput, etc.
            Empty dict {} if no rules match.
        """
        hook_event = input_data.get("hook_event_name", "")
        blocking_rules = []
        warning_rules = []

        for rule in rules:
            if self._rule_matches(rule, input_data):
                if rule.action == "block":
                    blocking_rules.append(rule)
                else:
                    warning_rules.append(rule)

        # If any blocking rules matched, block the operation
        if blocking_rules:
            messages = [f"**[{r.name}]**\n{r.message}" for r in blocking_rules]
            combined_message = "\n\n".join(messages)

            # Use appropriate blocking format based on event type
            if hook_event == "Stop":
                return {"decision": "block", "reason": combined_message, "systemMessage": combined_message}
            if hook_event in ["PreToolUse", "PostToolUse"]:
                return {
                    "hookSpecificOutput": {"hookEventName": hook_event, "permissionDecision": "deny"},
                    "systemMessage": combined_message,
                }
            # For other events, just show message
            return {"systemMessage": combined_message}

        # If only warnings, show them but allow operation
        if warning_rules:
            messages = [f"**[{r.name}]**\n{r.message}" for r in warning_rules]
            return {"systemMessage": "\n\n".join(messages)}

        # No matches - allow operation
        return {}

    def _rule_matches(self, rule: Rule, input_data: dict[str, Any]) -> bool:
        """Check if rule matches input data.

        Args:
            rule: Rule to evaluate
            input_data: Hook input data

        Returns:
            True if rule matches, False otherwise
        """
        # Extract tool information
        tool_name = input_data.get("tool_name", "")
        tool_input = input_data.get("tool_input", {})

        # Check tool matcher if specified
        if rule.tool_matcher and not self._matches_tool(rule.tool_matcher, tool_name):
            return False

        # If no conditions, don't match
        # (Rules must have at least one condition to be valid)
        if not rule.conditions:
            return False

        # All conditions must match
        return all(self._check_condition(c, tool_name, tool_input, input_data) for c in rule.conditions)

    def _matches_tool(self, matcher: str, tool_name: str) -> bool:
        """Check if tool_name matches the matcher pattern.

        Args:
            matcher: Pattern like "Bash", "Edit|Write", "*"
            tool_name: Actual tool name

        Returns:
            True if matches
        """
        if matcher == "*":
            return True

        # Split on | for OR matching
        patterns = matcher.split("|")
        return tool_name in patterns

    def _check_condition(
        self,
        condition: Condition,
        tool_name: str,
        tool_input: dict[str, Any],
        input_data: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Check if a single condition matches.

        Args:
            condition: Condition to check
            tool_name: Tool being used
            tool_input: Tool input dict
            input_data: Full hook input data (for Stop events, etc.)

        Returns:
            True if condition matches
        """
        # Extract the field value to check
        field_value = self._extract_field(condition.field, tool_name, tool_input, input_data)
        if field_value is None:
            return False

        # Apply operator
        operator = condition.operator
        pattern = condition.pattern

        if operator == "regex_match":
            return self._regex_match(pattern, field_value)
        if operator == "contains":
            return pattern in field_value
        if operator == "equals":
            return pattern == field_value
        if operator == "not_contains":
            return pattern not in field_value
        if operator == "starts_with":
            return field_value.startswith(pattern)
        if operator == "ends_with":
            return field_value.endswith(pattern)
        # Unknown operator
        return False

    def _extract_field(
        self, field: str, tool_name: str, tool_input: dict[str, Any], input_data: Optional[dict[str, Any]] = None
    ) -> Optional[str]:
        """Extract field value from tool input or hook input data.

        Args:
            field: Field name like "command", "new_text", "file_path", "reason", "transcript"
            tool_name: Tool being used (may be empty for Stop events)
            tool_input: Tool input dict
            input_data: Full hook input (for accessing transcript_path, reason, etc.)

        Returns:
            Field value as string, or None if not found
        """
        if field in tool_input:
            return str(tool_input[field])
        if input_data and field in ("reason", "user_prompt"):
            return input_data.get(field, "")
        if input_data and field == "transcript" and input_data.get("transcript_path"):
            return self._read_transcript(input_data["transcript_path"])
        if tool_name == "Bash" and field == "command":
            return tool_input.get("command", "")
        if tool_name in ("Write", "Edit", "MultiEdit"):
            return self._edit_field(field, tool_name, tool_input)
        return None

    def _read_transcript(self, path: str) -> str:
        try:
            with open(path) as f:
                return f.read()
        except (OSError, UnicodeDecodeError) as e:
            print(f"Warning: Error reading transcript {path}: {e}", file=sys.stderr)
            return ""

    def _edit_field(self, field: str, tool_name: str, tool_input: dict[str, Any]) -> Optional[str]:
        """A field of an edit under the name that Write, Edit or MultiEdit does not use itself."""
        if field == "file_path":
            return tool_input.get("file_path", "")
        if tool_name == "MultiEdit":
            if field in ("new_text", "content"):
                return " ".join(e.get("new_string", "") for e in tool_input.get("edits", []))
            return None
        if field == "content":  # Write uses 'content', Edit has 'new_string'
            return tool_input.get("content") or tool_input.get("new_string", "")
        if field in ("new_text", "new_string"):
            return tool_input.get("new_string", "")
        if field in ("old_text", "old_string"):
            return tool_input.get("old_string", "")
        return None

    def _regex_match(self, pattern: str, text: str) -> bool:
        """Check if pattern matches text using regex.

        Args:
            pattern: Regex pattern
            text: Text to match against

        Returns:
            True if pattern matches
        """
        try:
            # Use cached compiled regex (LRU cache with max 128 patterns)
            regex = compile_regex(pattern)
            return bool(regex.search(text))

        except re.error as e:
            print(f"Invalid regex pattern '{pattern}': {e}", file=sys.stderr)
            return False


# For testing
if __name__ == "__main__":
    from config_loader import Condition, Rule

    # Test rule evaluation
    rule = Rule(
        name="test-rm",
        enabled=True,
        event="bash",
        conditions=[Condition(field="command", operator="regex_match", pattern=r"rm\s+-rf")],
        message="Dangerous rm command!",
    )

    engine = RuleEngine()

    # Test matching input
    test_input = {"tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/test"}}

    result = engine.evaluate_rules([rule], test_input)
    print("Match result:", result)

    # Test non-matching input
    test_input2 = {"tool_name": "Bash", "tool_input": {"command": "ls -la"}}

    result2 = engine.evaluate_rules([rule], test_input2)
    print("Non-match result:", result2)
