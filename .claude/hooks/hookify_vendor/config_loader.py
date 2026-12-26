#!/usr/bin/env python3
"""Configuration loader for hookify plugin.

Loads and parses .claude/hookify.*.local.md files.
"""

import glob
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class Condition:
    """A single condition for matching."""

    field: str  # "command", "new_text", "old_text", "file_path", etc.
    operator: str  # "regex_match", "contains", "equals", etc.
    pattern: str  # Pattern to match

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Condition":
        """Create Condition from dict."""
        return cls(
            field=data.get("field", ""), operator=data.get("operator", "regex_match"), pattern=data.get("pattern", "")
        )


@dataclass
class Rule:
    """A hookify rule."""

    name: str
    enabled: bool
    event: str  # "bash", "file", "stop", "all", etc.
    pattern: Optional[str] = None  # Simple pattern (legacy)
    conditions: list[Condition] = field(default_factory=list)
    action: str = "warn"  # "warn" or "block" (future)
    tool_matcher: Optional[str] = None  # Override tool matching
    message: str = ""  # Message body from markdown

    @classmethod
    def from_dict(cls, frontmatter: dict[str, Any], message: str) -> "Rule":
        """Create Rule from frontmatter dict and message body."""
        # Handle both simple pattern and complex conditions
        conditions = []

        # New style: explicit conditions list
        if "conditions" in frontmatter:
            cond_list = frontmatter["conditions"]
            if isinstance(cond_list, list):
                conditions = [Condition.from_dict(c) for c in cond_list]

        # Legacy style: simple pattern field
        simple_pattern = frontmatter.get("pattern")
        if simple_pattern and not conditions:
            # Convert simple pattern to condition
            # Infer field from event
            event = frontmatter.get("event", "all")
            if event == "bash":
                field = "command"
            elif event == "file":
                field = "new_text"
            else:
                field = "content"

            conditions = [Condition(field=field, operator="regex_match", pattern=simple_pattern)]

        return cls(
            name=frontmatter.get("name", "unnamed"),
            enabled=frontmatter.get("enabled", True),
            event=frontmatter.get("event", "all"),
            pattern=simple_pattern,
            conditions=conditions,
            action=frontmatter.get("action", "warn"),
            tool_matcher=frontmatter.get("tool_matcher"),
            message=message.strip(),
        )


def _plain(text: str) -> str:
    return text.strip().strip('"').strip("'")


def _pair(text: str) -> tuple[str, str]:
    key, value = text.split(":", 1)
    return key.strip(), _plain(value)


def _scalar(text: str) -> Any:
    value = _plain(text)
    return {"true": True, "false": False}.get(value.lower(), value)


def _list_item(text: str) -> tuple[Any, bool]:
    """One `- …` entry, and whether the lines under it may add to it."""
    if ":" in text and "," in text:  # "- field: command, operator: regex_match"
        return dict(_pair(part) for part in text.split(",") if ":" in part), False
    if ":" in text:  # "- field: command", with the other fields under it
        return dict([_pair(text)]), True
    return _plain(text), False


def extract_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Extract YAML frontmatter and message body from markdown.

    Returns (frontmatter_dict, message_body). Reads plain values, lists, and lists of dictionaries whose fields are
    indented under their first one.
    """
    parts = content.split("---", 2)
    if not content.startswith("---") or len(parts) < 3:
        return {}, content

    frontmatter: dict[str, Any] = {}
    items: Optional[list[Any]] = None  # the list that a bare `key:` has opened
    item: Any = None  # its last entry, while the lines under it may add to it
    for line in parts[1].split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0 and ":" in line and not stripped.startswith("-"):
            key, value = line.split(":", 1)
            items = item = None
            if value.strip():
                frontmatter[key.strip()] = _scalar(value)
            else:
                items = frontmatter[key.strip()] = []
        elif stripped.startswith("-") and items is not None:
            entry, goes_on = _list_item(stripped[1:].strip())
            items.append(entry)
            item = entry if goes_on else None
        elif indent > 2 and item is not None and ":" in line:
            key, value = _pair(stripped)
            item[key] = value

    return frontmatter, parts[2].strip()


def load_rules(event: Optional[str] = None) -> list[Rule]:
    """Load all hookify rules from .claude directory.

    Args:
        event: Optional event filter ("bash", "file", "stop", etc.)

    Returns:
        List of enabled Rule objects matching the event.
    """
    rules = []

    # Find all hookify.*.local.md files
    pattern = os.path.join(".claude", "hookify.*.local.md")
    files = glob.glob(pattern)

    for file_path in files:
        try:
            rule = load_rule_file(file_path)
            if not rule:
                continue

            # Filter by event if specified
            if event and rule.event not in ("all", event):
                continue

            # Only include enabled rules
            if rule.enabled:
                rules.append(rule)

        except (OSError, PermissionError) as e:
            # File I/O errors - log and continue
            print(f"Warning: Failed to read {file_path}: {e}", file=sys.stderr)
            continue
        except (ValueError, KeyError, AttributeError, TypeError) as e:
            # Parsing errors - log and continue
            print(f"Warning: Failed to parse {file_path}: {e}", file=sys.stderr)
            continue
        except Exception as e:  # noqa: BLE001  one rule file failing must not stop the rest
            # Unexpected errors - log with type details
            print(f"Warning: Unexpected error loading {file_path} ({type(e).__name__}): {e}", file=sys.stderr)
            continue

    return rules


def load_rule_file(file_path: str) -> Optional[Rule]:
    """Load a single rule file.

    Returns:
        Rule object or None if file is invalid.
    """
    try:
        with open(file_path) as f:
            content = f.read()

        frontmatter, message = extract_frontmatter(content)

        if not frontmatter:
            print(f"Warning: {file_path} missing YAML frontmatter (must start with ---)", file=sys.stderr)
            return None

        return Rule.from_dict(frontmatter, message)

    except (OSError, PermissionError) as e:
        print(f"Error: Cannot read {file_path}: {e}", file=sys.stderr)
        return None
    except (ValueError, KeyError, AttributeError, TypeError) as e:
        print(f"Error: Malformed rule file {file_path}: {e}", file=sys.stderr)
        return None
    except UnicodeDecodeError as e:
        print(f"Error: Invalid encoding in {file_path}: {e}", file=sys.stderr)
        return None
    except Exception as e:  # noqa: BLE001  one rule file failing must not stop the rest
        print(f"Error: Unexpected error parsing {file_path} ({type(e).__name__}): {e}", file=sys.stderr)
        return None


# For testing
if __name__ == "__main__":
    import sys

    # Test frontmatter parsing
    test_content = """---
name: test-rule
enabled: true
event: bash
pattern: "rm -rf"
---

⚠️ Dangerous command detected!
"""

    fm, msg = extract_frontmatter(test_content)
    print("Frontmatter:", fm)
    print("Message:", msg)

    rule = Rule.from_dict(fm, msg)
    print("Rule:", rule)
