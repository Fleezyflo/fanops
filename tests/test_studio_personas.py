"""The Personas page: six fields, each of which reaches a question to the model, and the questions' own words."""

import json

import pytest

from fanops import persona_store
from fanops.accounts import Accounts
from fanops.agentstep import request_path
from fanops.caption import request_captions
from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.ledger import Ledger
from fanops.models import (
    CaptionRequest,
    Clip,
    ClipState,
    Moment,
    MomentHookRequest,
    MomentRequest,
    MomentState,
    Platform,
    Source,
    SourceState,
)
from fanops.moments import _hook_gate_key, request_moment_hooks, request_moments
from fanops.personas import Personas
from fanops.prompts import moment_hook_prompt, moment_pick_prompt
from fanops.prompts_caption import caption_prompt
from fanops.studio import views
from fanops.studio.app import create_app
from tests.fakes import FakeHost

FORM = {
    "name": "Curator",
    "voice": "a VOICEMARK fan",
    "content_focus": "lines about FOCUSMARK",
    "selection_scope": "nothing without SCOPEMARK",
    "cut_policy": ["punchlines", "visual"],
    "intensity": "high",
}


@pytest.fixture
def cfg(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_ACCOUNT_CASTING": "1"}, host=FakeHost())
    cfg.control.mkdir(parents=True)
    rows = [{"handle": h, "platforms": ["instagram"], "status": "active"} for h in ("a", "free")]
    cfg.accounts_path.write_text(json.dumps({"accounts": rows}))
    return cfg


def _press(cfg, route, **form):
    html = create_app(cfg).test_client().post(f"/personas/{route}", data=form)
    assert html.status_code == 200
    return html.get_data(as_text=True)


def _page(cfg):
    return create_app(cfg).test_client().get("/personas").get_data(as_text=True)


def _questions(cfg):
    """The request files for one video, moment and clip of account `a`, and the three questions built from them."""
    said = {"avg_logprob": -0.2, "compression_ratio": 1.0}
    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="src_1",
            source_path="/s.mp4",
            state=SourceState.signalled,
            duration=60.0,
            language="en",
            transcript=[{"start": 0, "end": 8, "text": "they slept on me", **said}],
            signal_peaks=[{"t": float(t), "kind": "loud", "score": t / 10} for t in range(1, 10)],
            meta={"transcribed": True},
        )
    )
    accounts = Accounts.load(cfg)
    led = request_moments(led, cfg, "src_1", accounts=accounts)
    window = {"content_token": "0-8", "start": 0, "end": 8, "reason": "r", "state": MomentState.picked}
    m = Moment(id="m1", parent_id="src_1", affinities=["a"], **window)
    led.add_moment(m)
    led.set_source_state("src_1", SourceState.picks_decided)
    led = request_moment_hooks(led, cfg, "src_1", accounts=accounts)
    led.add_clip(Clip(id="c1", parent_id="m1", path="/c.mp4", state=ClipState.rendered))
    request_captions(led, cfg, "c1", [("a", Platform.instagram)], accounts=accounts)
    asked = {
        "pick": json.loads(request_path(cfg, "moments", "src_1.a").read_text()),
        "hook": json.loads(request_path(cfg, "moment_hooks", _hook_gate_key("src_1", m)).read_text()),
        "caption": json.loads(request_path(cfg, "captions", "c1").read_text()),
    }
    return asked, [
        moment_pick_prompt(MomentRequest(**asked["pick"])),
        moment_hook_prompt(MomentHookRequest(**asked["hook"])),
        caption_prompt(CaptionRequest(**asked["caption"])),
    ]


def test_every_field_on_the_page_reaches_a_prompt(cfg):
    assert "created persona curator" in _press(cfg, "add", **FORM)
    _press(cfg, "connect", handle="a", persona_id="curator")
    asked, (pick, hook, caption) = _questions(cfg)
    marks = ("VOICEMARK", "FOCUSMARK", "SCOPEMARK", "a verbal punchline", "visually arresting")
    assert all(mark in pick for mark in marks)
    assert "VOICEMARK" in hook and "VOICEMARK" in caption
    assert [p["score"] for p in asked["pick"]["signal_peaks"]] == [0.7, 0.8, 0.9]  # intensity: the loudest third


def test_the_page_quotes_the_prompt(cfg):
    _press(cfg, "add", **FORM)
    _press(cfg, "connect", handle="a", persona_id="curator")
    _asked, prompts = _questions(cfg)
    (card,) = views.personas_page(cfg).personas
    assert [question for question, _words in card.quotes] == ["Which moments to pick", "The hook", "The caption"]
    for (_question, words), prompt in zip(card.quotes, prompts, strict=True):
        assert prompt.count(words) == 1
    shown = _page(cfg)
    assert "nothing without SCOPEMARK</code>" in shown and "* a: a VOICEMARK fan</code>" in shown


def test_a_persona_without_an_account_quotes_nothing(cfg):
    assert "no account is linked" in _press(cfg, "add", **FORM)


def test_an_edit_saves_the_whole_form(cfg):
    _press(cfg, "add", **FORM)
    shown = _press(cfg, "edit", id="curator", name="Curator 2", voice="new voice", cut_policy="hype")
    p = Personas.load(cfg).get("curator")
    assert (p.name, p.voice, p.cut_policy) == ("Curator 2", "new voice", ["hype"])
    assert (p.content_focus, p.selection_scope, p.intensity) == (None, None, None)  # left blank = cleared
    assert "saved curator" in shown


def test_a_linked_persona_is_not_deleted(cfg):
    _press(cfg, "add", **FORM)
    _press(cfg, "connect", handle="a", persona_id="curator")
    assert "a still uses it: link the account to another persona first" in _press(cfg, "delete", id="curator")
    assert Personas.load(cfg).get("curator")
    _press(cfg, "connect", handle="a", persona_id="")
    assert "deleted curator" in _press(cfg, "delete", id="curator")
    assert Personas.load(cfg).get("curator") is None


@pytest.mark.parametrize(
    ("route", "form", "says"),
    [
        ("add", {"name": "   "}, "persona name is required"),
        ("add", {"name": "X", "cut_policy": "not-a-kind"}, "unknown cut_policy"),
        ("edit", {"id": "ghost", "name": "X"}, "no such persona: ghost"),
        ("delete", {"id": "ghost"}, "no such persona: ghost"),
        ("connect", {"handle": "a", "persona_id": "ghost"}, "no such persona: ghost"),
        ("connect", {"handle": "nope", "persona_id": ""}, "no such account: nope"),
        ("connect", {"handle": "", "persona_id": ""}, "no account selected"),
    ],
)
def test_a_refusal_is_one_line_on_the_page(cfg, route, form, says):
    assert says in _press(cfg, route, **form)


def test_the_card_shows_its_accounts_and_offers_the_others(cfg):
    pid = persona_store.add_persona(cfg, name="P", voice="v")
    shown = _press(cfg, "connect", handle="@a", persona_id=pid)
    assert Accounts.load(cfg).accounts[0].persona_id == pid
    assert 'title="unlink a"' in shown and '<option value="free">free</option>' in shown
    links = {link.handle: link.persona_id for link in views.personas_page(cfg).accounts}
    assert links == {"a": pid, "free": None}


def test_an_unreadable_file_is_an_error_not_an_empty_page(cfg):
    cfg.personas_path.write_text("{ not json")
    with pytest.raises(ControlFileError):
        views.personas_page(cfg)
    assert "Control file unreadable" in _page(cfg)
