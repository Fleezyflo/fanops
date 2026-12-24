# tests/test_studio_bulk_disabled.py — MOL-52: bulk-action buttons must reflect selection state.
# Review: the server-rendered action dock ships Approve/Reject `disabled` (0 selected
# on first paint, before review.js runs) — the JS re-enables on the first tick.
import re

import pytest

pytest.importorskip("flask")  # Studio is the optional [studio] extra
from fanops.config import Config


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _btn(html, label):
    # the <button ...>label</button> whose text is `label` — return its opening tag for attribute checks
    m = re.search(r"<button\b([^>]*)>\s*" + re.escape(label), html)
    assert m, f"button labelled {label!r} not found in html"
    return m.group(1)


# ── Review: server-rendered dock ships Approve/Reject disabled (0 selected on load) ─────────────────
def test_review_dock_bulk_buttons_disabled_on_first_paint(tmp_path):
    h = _client(Config(root=tmp_path)).get("/review").data.decode()
    assert "disabled" in _btn(h, "Approve selected"), "Review Approve must render disabled (0 selected on load)"
    assert "disabled" in _btn(h, "Reject selected"), "Review Reject must render disabled (0 selected on load)"
    # the select helpers (Select page / Clear) must NOT be disabled — they act on the list, not selection
    assert "disabled" not in _btn(h, "Select page"), "Select page helper must stay enabled"
