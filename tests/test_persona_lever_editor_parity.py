# tests/test_persona_lever_editor_parity.py — M2: NO LYING REGISTRY. The coherence guard trusts the registry's
# `editable` declaration; this proves that declaration is BEHAVIORALLY true — every field the registry marks
# editable actually persists through the persona save route (create/update), and every non-exempt, non-
# quarantine model field is in the editable set. This is the bridge the PRD's "editor save is test-reconciled
# (not registry-derived in M1)" rests on: if a future field is declared editable but the save route drops it,
# this reds; if a field is added to the model with no editor wire and no quarantine, the coverage assertion reds.
import fanops.persona_levers as pl
from fanops.config import Config
from fanops.persona_store import add_persona, update_persona
from fanops.personas import Persona, Personas

# the guard's quarantine is now EMPTY (M3 resolved all six incoherent fields end-to-end). Every model field is
# editable or exempt — nothing grandfathered.
_QUARANTINE = set()


def test_every_editable_field_persists_through_the_save_route(tmp_path):
    # behavioral proof, field by field: set it via the real writer, reload from disk, assert it stuck.
    # `hashtag_corpus` is DERIVED (exempt). `niche` owns the hashtags channel — niche_terms returns it
    # (B-6), saved by the /personas/niche route.
    cfg = Config(root=tmp_path)
    # MOL-523: content_focus/selection_scope/hook_angle are FREE TEXT; cut_policy carries the tokens.
    add_persona(
        cfg,
        name="P",
        voice="champions craft",
        niche=["hiphop"],
        content_focus="punchlines that rewatch",
        cut_policy=["punchlines", "hype"],
        intensity="high",
        selection_scope="seek controversy",
        hook_angle="open a curiosity gap",
    )
    p = Personas.load(cfg).get("p")
    persisted = {
        "voice": p.voice == "champions craft",
        "content_focus": p.content_focus == "punchlines that rewatch",
        "cut_policy": p.cut_policy == ["punchlines", "hype"],
        "intensity": p.intensity == "high",
        "selection_scope": p.selection_scope == "seek controversy",
        "hook_angle": p.hook_angle == "open a curiosity gap",
        "niche": p.niche == ["hiphop"],
    }
    for field in pl.editable_fields():
        assert persisted.get(field), f"registry marks {field!r} editable but it did NOT persist through the save route"


def test_update_route_also_persists_each_editable_field(tmp_path):
    cfg = Config(root=tmp_path)
    add_persona(cfg, name="P", voice="v", niche=["hiphop"])
    update_persona(
        cfg,
        "p",
        voice="changed",
        content_focus="story turns",
        cut_policy=["storytelling"],
        selection_scope="lock to the subject",
        hook_angle="name the payoff",
        intensity="low",
    )
    p = Personas.load(cfg).get("p")
    assert p.voice == "changed" and p.content_focus == "story turns" and p.cut_policy == ["storytelling"]
    assert p.selection_scope == "lock to the subject" and p.hook_angle == "name the payoff" and p.intensity == "low"


def test_no_model_field_escapes_the_editable_exempt_or_quarantine_partition():
    # the partition is total: every model field is editable, exempt, or quarantined — nothing falls through.
    for f in Persona.model_fields:
        assert f in pl.editable_fields() or f in pl.PERSONA_FIELD_EXEMPT or f in _QUARANTINE, (
            f"{f!r} is in none of editable/exempt/quarantine — the coherence partition has a hole"
        )


def test_quarantined_fields_are_not_in_the_editable_set():
    # freeze the empty quarantine as a literal; each remaining key must not claim editability
    assert set() == _QUARANTINE
    editable = pl.editable_fields()
    for k in _QUARANTINE:
        assert k not in editable


def test_editable_set_is_exactly_the_clean_levers():
    # pin the editable set so an accidental widening (e.g. re-admitting tag_lean as "editable") reds here.
    # MOL-523 split content_focus (free-text editorial) from cut_policy (the tokens that derive the cut).
    assert set(pl.editable_fields()) == {
        "voice",
        "content_focus",
        "cut_policy",
        "intensity",
        "selection_scope",
        "hook_angle",
        "niche",
    }
