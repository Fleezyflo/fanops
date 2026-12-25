"""Personas: the records in personas.json, their writers, and the accounts that carry their fields once loaded."""

import json

import pytest

from fanops import persona_store
from fanops.accounts import Accounts, link_persona, set_status
from fanops.config import Config
from fanops.personas import Personas
from tests.fixtures.ffmpeg_stderr import logged

LEVERS = {
    "content_focus": "lines about home",
    "cut_policy": ["punchlines", "hype"],
    "selection_scope": "nothing taken out of context",
    "intensity": "high",
}


def _write_accounts(cfg, rows):
    cfg.control.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": rows}))


def _account(handle="a", **extra):
    return {"handle": handle, "platforms": ["instagram"], "status": "active", **extra}


def _stored(cfg, pid):
    return next(d for d in json.loads(cfg.personas_path.read_text())["personas"] if d["id"] == pid)


def test_a_persona_is_stored_with_its_six_fields(tmp_path):
    cfg = Config(tmp_path)
    pid = persona_store.add_persona(cfg, name="Music Blogger", voice="champions craft", **LEVERS)
    p = Personas.load(cfg).get(pid)
    assert (pid, p.name, p.voice) == ("music-blogger", "Music Blogger", "champions craft")
    assert {k: getattr(p, k) for k in LEVERS} == LEVERS
    assert set(_stored(cfg, pid)) == {"id", "name", "voice", *LEVERS}


def test_an_edit_changes_what_it_names_and_says_which(tmp_path):
    cfg = Config(tmp_path)
    pid = persona_store.add_persona(cfg, name="P", voice="old", **LEVERS)
    persona_store.update_persona(cfg, pid, voice="new", intensity="", content_focus=LEVERS["content_focus"])
    p = Personas.load(cfg).get(pid)
    assert (p.voice, p.intensity, p.cut_policy) == ("new", None, LEVERS["cut_policy"])
    assert [r["changed"] for r in logged(cfg, "saved")] == [
        "name,voice,content_focus,cut_policy,selection_scope,intensity",
        "intensity,voice",
    ]


@pytest.mark.parametrize(
    ("field", "value", "says"),
    [
        ("cut_policy", ["punchlines", "not-a-thing"], "unknown cut_policy: 'not-a-thing'"),
        ("intensity", "ludicrous", "unknown intensity: 'ludicrous'"),
        ("content_focus", "x" * 201, "content_focus too long"),
        ("selection_scope", "x" * 201, "selection_scope too long"),
        ("name", "   ", "name"),
    ],
)
def test_a_value_that_is_not_allowed_changes_nothing(tmp_path, field, value, says):
    cfg = Config(tmp_path)
    pid = persona_store.add_persona(cfg, name="Good", voice="v", content_focus="x" * 200)
    before = cfg.personas_path.read_text()
    with pytest.raises(ValueError, match=says):
        persona_store.add_persona(cfg, **{"name": "Other", field: value})
    with pytest.raises(ValueError, match=says):
        persona_store.update_persona(cfg, pid, **{field: value})
    assert cfg.personas_path.read_text() == before


def test_an_id_is_unique_and_an_unknown_one_is_refused(tmp_path):
    cfg = Config(tmp_path)
    persona_store.add_persona(cfg, name="Dupe")
    with pytest.raises(ValueError, match="duplicate"):
        persona_store.add_persona(cfg, name="Dupe")
    with pytest.raises(KeyError):
        persona_store.update_persona(cfg, "ghost", voice="x")
    with pytest.raises(KeyError):
        persona_store.delete_persona(cfg, "ghost")


def test_keys_of_older_versions_stay_in_the_file_and_are_not_read(tmp_path):
    cfg = Config(tmp_path)
    cfg.control.mkdir(parents=True)
    old = {
        "id": "a",
        "name": "A",
        "voice": "v",
        "niche": ["hiphop"],
        "hook_angle": "curiosity",
        "intake": {"genre": "rap"},
    }
    cfg.personas_path.write_text(json.dumps({"personas": [old]}))
    assert Personas.load(cfg).get("a").model_dump(exclude_defaults=True) == {"id": "a", "name": "A", "voice": "v"}
    persona_store.update_persona(cfg, "a", voice="w")
    assert _stored(cfg, "a") == {**old, "voice": "w"}


def test_a_persona_that_is_linked_stays(tmp_path):
    cfg = Config(tmp_path)
    pid = persona_store.add_persona(cfg, name="Used")
    _write_accounts(cfg, [_account("a", persona_id=pid), _account("b")])
    with pytest.raises(ValueError, match=r"^a still uses it"):
        persona_store.delete_persona(cfg, pid)
    link_persona(cfg, "a", "")
    persona_store.delete_persona(cfg, pid)
    assert Personas.load(cfg).get(pid) is None
    assert [r["unit_id"] for r in logged(cfg, "deleted")] == [pid]


def test_a_linked_account_carries_its_persona(tmp_path):
    cfg = Config(tmp_path)
    pid = persona_store.add_persona(cfg, name="P1", voice="curator voice", **LEVERS)
    _write_accounts(cfg, [_account("a", persona="an old text", persona_id=pid), _account("b", persona="my own voice")])
    a, b = Accounts.load(cfg).accounts
    assert a.persona == "curator voice" and {k: getattr(a, k) for k in LEVERS} == LEVERS
    assert (b.persona, b.persona_id, b.content_focus, b.cut_policy) == ("my own voice", None, None, [])
    persona_store.update_persona(cfg, pid, voice="edited")
    assert Accounts.load(cfg).accounts[0].persona == "edited"


def test_a_link_to_a_persona_that_is_gone_leaves_the_accounts_own_text(tmp_path):
    cfg = Config(tmp_path)
    _write_accounts(cfg, [_account("a", persona="inline voice", persona_id="ghost")])
    assert Accounts.load(cfg).accounts[0].persona == "inline voice"


def test_the_next_write_drops_a_linked_accounts_own_text(tmp_path):
    cfg = Config(tmp_path)
    pid = persona_store.add_persona(cfg, name="P1", voice="curator voice")
    _write_accounts(cfg, [_account("a", persona="an old text", persona_id=pid), _account("b", persona="my own voice")])
    set_status(cfg, "b", "planned")
    a, b = json.loads(cfg.accounts_path.read_text())["accounts"]
    assert "persona" not in a and a["persona_id"] == pid
    assert (b["persona"], b["status"]) == ("my own voice", "planned")


def test_an_unknown_account_cannot_be_linked(tmp_path):
    cfg = Config(tmp_path)
    _write_accounts(cfg, [_account("a")])
    with pytest.raises(KeyError):
        link_persona(cfg, "nope", "pid")


def test_the_example_personas_differ_and_can_be_stored(tmp_path):
    cfg = Config(tmp_path)
    baked = persona_store.baked_personas()
    assert len({p.voice for p in baked}) == len(baked) >= 3
    for p in baked:
        pid = persona_store.add_persona(cfg, **p.model_dump())
        assert Personas.load(cfg).get(pid) == p
