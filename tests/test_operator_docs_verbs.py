"""Operator docs must name verbs the CLI actually accepts."""

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_DOCS = ("README.md", "docs/RUNBOOK.md", "docs/GOLIVE.md")
_BARE_STUDIO = re.compile(r"fanops studio(?!\s+--(?:install|uninstall|dev-reload|app)\b)")
_BARE_DAEMON = re.compile(r"fanops daemon(?!\s+(?:install|status|ensure|stop|logs)\b)")


def test_operator_docs_do_not_prescribe_bare_studio_or_daemon():
    for rel in _DOCS:
        text = (_ROOT / rel).read_text(encoding="utf-8")
        assert _BARE_STUDIO.search(text) is None, rel
        assert _BARE_DAEMON.search(text) is None, rel
