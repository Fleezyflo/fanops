"""Duration is the picked window — no owner band, no ingest floor."""

from __future__ import annotations

import inspect

from fanops.accounts import Account
from fanops.models import MomentPick, MomentRequest
from fanops.moments import _pick_account, validate_pick
from fanops.persona_directives import casting_directive
from fanops.personas import Persona
from fanops.prompts import moment_pick_prompt
from fanops.window_math import fit_window


def test_fit_window_default_has_no_talk_floor():
    assert fit_window(10.0, 13.0, 120.0) == (10.0, 13.0)
    assert fit_window(10.0, 40.0, 120.0) == (10.0, 40.0)


def test_moment_pick_prompt_has_no_seconds_target():
    p = moment_pick_prompt(MomentRequest(duration=90.0, language="en"))
    low = p.lower()
    for forbidden in (
        "12-22",
        "18-35",
        "8-15",
        "16-26",
        "28-45",
        "target ",
        "band=",
        "short source",
        "whole source",
        "6 seconds",
        "no fixed duration",
        "8s",
        "30s",
        "stingy",
        "up to",
        "align with a transcript line",
    ):
        assert forbidden not in low
    assert "verse" in low and "chorus" in low and "exchange" in low and "consecutive" in low
    # Empty transcript: forbidden-string loop above. One-segment payload must surface CUES,
    # not the old vertical-clips prior.
    p2 = moment_pick_prompt(MomentRequest(duration=90.0, transcript=[{"start": 1.0, "end": 3.0, "text": "x"}]))
    low2 = p2.lower()
    assert "vertical clips" not in low2
    assert "cues" in low2


def test_moment_pick_prompt_keeps_lens_omits_band():
    account = Account(
        handle="trust",
        account_id="1",
        platforms=["instagram"],
        status="active",
        persona="underground fan voice",
        content_focus="bars only",
        cut_policy=["emotional"],
        selection_scope="credibility_first",
    )
    p = moment_pick_prompt(MomentRequest(duration=60.0, account=_pick_account(account)))
    assert "select_rule=" in p
    assert "band=" not in p
    assert "16-26" not in p


def test_target_pick_count_is_ceiling_only():
    import fanops.prompts as pmod

    assert not hasattr(pmod, "_target_pick_count")
    assert not hasattr(pmod, "_MAX_TARGET_PICKS")
    assert "_target_pick_count" not in inspect.getsource(moment_pick_prompt)


def test_validate_pick_admits_short_complete_window():
    assert validate_pick(MomentPick(start=10.0, end=13.0, reason="r"), duration=20.0) is None
    assert validate_pick(MomentPick(start=10.0, end=16.0, reason="r"), duration=20.0) is None
    assert validate_pick(MomentPick(start=10.0, end=10.5, reason="r"), duration=20.0) is None
    assert validate_pick(MomentPick(start=10.0, end=10.0, reason="r"), duration=20.0) is not None


def test_what_a_persona_asks_for_names_no_length():
    said = casting_directive(Persona(id="p", voice="v", cut_policy=["emotional", "storytelling"])).select_rule
    assert "emotion" in said
    for token in ("8-15", "16-26", "12-22", "28-45"):
        assert token not in said


def test_no_new_model_fields():
    from fanops.accounts import Account
    from fanops.models import Moment
    from fanops.personas import Persona

    for forbidden in ("pick_lens", "recipe", "open", "shape", "hook_burn"):
        assert forbidden not in Persona.model_fields
        assert forbidden not in Account.model_fields
        assert forbidden not in Moment.model_fields


def test_the_pick_prompt_asks_to_leave_dead_air_out():
    p = moment_pick_prompt(MomentRequest(duration=60.0))
    assert "`segments`" in p and "dead air" in p.lower()
