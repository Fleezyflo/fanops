"""Duration is the picked window — no owner band, no ingest floor."""

from __future__ import annotations

import contextlib
import inspect
import json

import pytest

from fanops.accounts import Account, Accounts, _hydrate_from_personas
from fanops.clip import render_moment
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import MomentPick
from fanops.moments import _persona_entry, _pick_personas, request_moment_hooks, validate_pick
from fanops.persona_directives import compose_breakdown, produces_summary
from fanops.persona_store import add_persona
from fanops.personas import Persona
from fanops.prompts import moment_pick_prompt
from fanops.window_math import fit_window
from tests.test_moments import _src


def _write_accounts(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


def test_hydrate_does_not_stamp_length_from_cut_policy(tmp_path):
    cfg = Config(root=tmp_path)
    pid = add_persona(cfg, name="Emo", voice="v", cut_policy=["emotional"], niche=["hiphop"])
    _write_accounts(
        cfg,
        [
            {
                "handle": "a",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
                "persona_id": pid,
                "clip_profile": "talk",
            }
        ],
    )
    src = inspect.getsource(_hydrate_from_personas)
    assert "acc.clip_profile" not in src
    accts = Accounts.load(cfg)
    a = accts.accounts[0]
    assert a.cut_policy == ["emotional"]
    assert a.clip_profile == "talk"
    assert a.framing == "top"


def test_fit_window_default_has_no_talk_floor():
    assert fit_window(10.0, 13.0, 120.0) == (10.0, 13.0)
    assert fit_window(10.0, 40.0, 120.0) == (10.0, 40.0)


def test_fit_window_never_pads_to_lo():
    assert fit_window(10.0, 13.0, 120.0, lo=12.0, hi=22.0) == (10.0, 13.0)


@pytest.mark.parametrize("site", ["render_moment", "render_account_cut", "request_moment_hooks"])
def test_fit_window_sites_eof_clamp_only(tmp_path, mocker, site):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _src(led, cfg, dur=60.0)
    (cfg.sources / "src_1.mp4").parent.mkdir(parents=True, exist_ok=True)
    (cfg.sources / "src_1.mp4").write_bytes(b"\x00")
    led.add_moment(
        __import__("fanops.models", fromlist=["Moment"]).Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="14.00-18.00",
            start=14.0,
            end=18.0,
            reason="r",
            state=__import__("fanops.models", fromlist=["MomentState"]).MomentState.picked,
        )
    )
    spy = mocker.patch("fanops.clip.fit_window", wraps=fit_window)
    if site == "render_moment":
        mocker.patch(
            "fanops.clip.subprocess.run", return_value=type("R", (), {"returncode": 0, "stderr": "", "stdout": ""})()
        )
        mocker.patch("fanops.clip.render_reframed", return_value=type("R", (), {"returncode": 0})())
        from fanops.models import Fmt, MomentState

        led.moments["mom_1"] = led.moments["mom_1"].model_copy(update={"state": MomentState.decided})
        with contextlib.suppress(Exception):
            render_moment(led, cfg, "mom_1", aspect=Fmt.r9x16)
        assert spy.called
        kw = spy.call_args.kwargs
        assert kw.get("lo") == 0.0 and kw.get("hi") == 60.0
    elif site == "render_account_cut":
        from fanops.clip import render_account_cut
        from fanops.models import Fmt

        mocker.patch("fanops.clip.render_reframed", return_value=type("R", (), {"returncode": 0})())
        render_account_cut(
            led, cfg, "mom_1", aspect=Fmt.r9x16, profile="talk", hook="H", out_path=str(tmp_path / "out.mp4")
        )
        kw = spy.call_args.kwargs
        assert kw.get("lo") == 0.0 and kw.get("hi") == 60.0
    else:
        spy_m = mocker.patch("fanops.moments.fit_window", wraps=fit_window)
        mocker.patch("fanops.moments.extract_keyframes", return_value=[])
        mocker.patch("fanops.moments.latest_request_id", return_value=None)
        mocker.patch("fanops.moments.write_request")
        mocker.patch("fanops.speech_trust.window_has_trusted_speech", return_value=True)
        led.moments["mom_1"] = led.moments["mom_1"].model_copy(update={"start": 14.0, "end": 22.0})
        request_moment_hooks(led, cfg, "src_1")
        kw = spy_m.call_args.kwargs
        assert kw.get("lo") == 0.0 and kw.get("hi") == 60.0


def test_moment_pick_prompt_has_no_seconds_target():
    p = moment_pick_prompt(
        {
            "duration": 90.0,
            "transcript": [],
            "signal_peaks": [],
            "language": "en",
            "guidance": "",
            "clip_profile": "song",
        }
    )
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
    p2 = moment_pick_prompt(
        {
            "duration": 90.0,
            "transcript": [{"start": 1.0, "end": 3.0, "text": "x"}],
            "signal_peaks": [],
            "language": "en",
            "guidance": "",
            "clip_profile": "song",
        }
    )
    low2 = p2.lower()
    assert "vertical clips" not in low2
    assert "cues" in low2


def test_moment_pick_prompt_keeps_lens_omits_band(tmp_path):
    cfg = Config(root=tmp_path)
    accts = Accounts.load(cfg)
    accts.accounts = [
        Account(
            handle="trust",
            account_id="1",
            platforms=["instagram"],
            status="active",
            persona="underground fan voice",
            content_focus="bars only",
            cut_policy=["emotional"],
            selection_scope="credibility_first",
            hook_angle="curiosity",
        )
    ]
    entry = _persona_entry(cfg, accts.accounts[0])
    assert "band" not in entry
    assert entry["directive"]
    p = moment_pick_prompt(
        {"duration": 60.0, "transcript": [], "signal_peaks": [], "language": "en", "guidance": "", "personas": [entry]}
    )
    assert "select_rule=" in p
    assert "band=" not in p
    assert "16-26" not in p
    assert "owning persona" in p.lower()


def test_pick_personas_opens_gates_without_directive(tmp_path):
    cfg = Config(root=tmp_path)
    accts = Accounts.load(cfg)
    accts.accounts = [
        Account(handle="a", account_id="1", platforms=["instagram"], status="active", persona="voice only")
    ]
    assert len(_pick_personas(cfg, accts)) == 1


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


def test_compose_and_produces_summary_no_length_tokens(tmp_path):
    cfg = Config(root=tmp_path)
    p = Persona(
        id="p", voice="v", cut_policy=["emotional", "storytelling"], hook_angle="curiosity", hashtag_corpus=["#tag"]
    )
    d = compose_breakdown(cfg, p)
    blob = json.dumps(d) + " ".join(produces_summary(d))
    for token in ("8-15", "16-26", "12-22", "28-45"):
        assert token not in blob
    assert d["cut"]["band"] == ""


def test_no_new_model_fields():
    from fanops.accounts import Account
    from fanops.models import Moment
    from fanops.personas import Persona

    for forbidden in ("pick_lens", "recipe", "open", "shape", "hook_burn"):
        assert forbidden not in Persona.model_fields
        assert forbidden not in Account.model_fields
        assert forbidden not in Moment.model_fields


def test_visual_start_global_and_segments_rule_remain(tmp_path, monkeypatch):
    monkeypatch.delenv("FANOPS_VISUAL_START", raising=False)
    cfg = Config(root=tmp_path)
    assert cfg.visual_start is True
    p = moment_pick_prompt({"duration": 60.0, "transcript": [], "signal_peaks": [], "language": "en", "guidance": ""})
    assert "`segments`" in p and "dead air" in p.lower()
