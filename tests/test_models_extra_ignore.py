# tests/test_models_extra_ignore.py — WS7 (audit x-f4): the ledger models rely on pydantic v2's DEFAULT
# extra="ignore" (they set no extra=...), so an OLDER binary can load a ledger written by a NEWER schema —
# unknown fields are silently dropped, never a crash. This pins that forward-compat contract: a regression to
# extra="forbid" (or a pydantic-default change) would turn a forward-rolled ledger into a hard load error and
# this test would catch it. Covers a plain model AND one with a frozen field (frozen must not drop the default).
from fanops.models import Clip, Source


def test_unknown_field_is_ignored(tmp_path):
    s = Source(id="s1", source_path="/x.mp4", future_field_from_a_newer_schema="whatever")
    assert not hasattr(s, "future_field_from_a_newer_schema")  # silently dropped, not stored
    assert "future_field_from_a_newer_schema" not in s.model_dump()
    assert s.id == "s1" and s.source_path == "/x.mp4"  # the known fields still parse


def test_a_model_with_a_frozen_field_also_ignores_unknown_fields():
    # Clip.state is frozen; the default must hold there too. `render_id` is a field that rows from 2026 still carry.
    c = Clip(id="c1", parent_id="m1", path="/c.mp4", render_id="r1")
    assert not hasattr(c, "render_id")
    assert c.parent_id == "m1" and c.path == "/c.mp4"
