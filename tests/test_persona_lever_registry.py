# tests/test_persona_lever_registry.py — M1 the SINGLE LEVER REGISTRY characterization + coherence guard.
from fanops.config import Config
from fanops.persona_directives import (
    _FOCUS_CLAUSE,
    casting_directive,
    compose_breakdown,
    lever_catalog,
)
from fanops.personas import CUT_POLICY, Persona

# ---------------------------------------------------------------------------------------------------------
# GOLDEN snapshots — the EXACT current literals (captured from live code, 2026-06-27). These are the frozen
# reference; the refactor must keep the live exports byte-identical to them.
# ---------------------------------------------------------------------------------------------------------
_GOLD_CONTENT_FOCUS = {"punchlines", "emotional", "hype", "storytelling", "visual", "bold-statement"}
_GOLD_FOCUS_CLAUSE = {
    "punchlines": "moments that land a verbal punchline — a bar with a clear setup and payoff, a quotable, rewatchable line",
    "emotional": "moments carrying real emotion — vulnerability, longing, devotion, a confession the viewer feels",
    "hype": "the highest-energy hype moments — the hardest delivery, the beat drop, the room going up",
    "storytelling": "moments that tell a story or reveal something — an origin, a turn, a payoff",
    "visual": "visually arresting moments — a strong scene, motion, or setting, not audio alone",
    "bold-statement": "a bold or contrarian statement that stops the scroll",
}
_GOLD_FOCUS_ORDER = ["punchlines", "emotional", "hype", "storytelling", "visual", "bold-statement"]


def test_vocabularies_byte_identical():
    # MOL-523: cut_policy now owns the tokens.
    assert set(CUT_POLICY) == _GOLD_CONTENT_FOCUS
    # MOL-521/523: free-text fields have no vocab.
    assert isinstance(CUT_POLICY, frozenset)


def test_clause_maps_byte_identical():
    assert dict(_FOCUS_CLAUSE) == _GOLD_FOCUS_CLAUSE
    assert list(_FOCUS_CLAUSE.keys()) == _GOLD_FOCUS_ORDER
    # MOL-521: selection_scope and hook_angle no longer have clause maps.


def test_lever_catalog_shape_byte_identical():
    cat = {lev["key"]: lev for lev in lever_catalog()}
    # MOL-523: content_focus (editorial) and cut_policy (deterministic) are separate.
    assert list(cat) == ["content_focus", "cut_policy", "intensity", "selection_scope", "hook_angle", "niche"]
    assert cat["content_focus"]["kind"] == "text"
    assert cat["cut_policy"]["kind"] == "multi"
    assert [(o["value"], o["effect"]) for o in cat["cut_policy"]["options"]] == list(_GOLD_FOCUS_CLAUSE.items())


def _fp(cfg, p):
    d = compose_breakdown(cfg, p)
    return (
        d["casting"]["text"],
        d["hook"]["text"],
        d["caption"]["text"],
        tuple(d["tags"]["lead"]),
    )


def test_compose_fingerprint_for_live_shaped_personas(tmp_path):
    cfg = Config(root=tmp_path)
    # MOL-523: content_focus is editorial; cut_policy is tokens.
    personas = [
        Persona(id="craft-curator", voice="", cut_policy=["punchlines", "emotional"]),
        Persona(id="underground-zine", voice="", cut_policy=["punchlines", "hype"]),
        Persona(id="burner-bold", voice="", cut_policy=["bold-statement", "hype"]),
    ]
    fps = {p.id: _fp(cfg, p) for p in personas}
    assert len(set(fps.values())) == 3
    assert len({str(casting_directive(p)) for p in personas}) == 3


def test_registry_is_a_pure_leaf():
    import fanops.persona_levers as pl

    assert isinstance(pl.LEVER_REGISTRY, list) and pl.LEVER_REGISTRY


def test_projections_derive_from_the_registry():
    import fanops.persona_levers as pl

    assert set(CUT_POLICY) == set(pl.vocab("cut_policy"))
    assert set(pl.vocab("content_focus")) == set()
    assert dict(_FOCUS_CLAUSE) == pl.clause_map("cut_policy")
    assert lever_catalog() == pl.build_catalog()
