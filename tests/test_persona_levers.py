"""What the questions to the model say about an account (`persona_directives`), and the list of its fields."""

import pytest

from fanops import persona_levers
from fanops.accounts import Account
from fanops.persona_directives import caption_directive, casting_directive, lever_catalog


@pytest.mark.parametrize(
    ("fields", "rule", "scope"),
    [
        pytest.param({}, "bold fan", "", id="a_voice_alone"),
        pytest.param({"content_focus": "lines about home"}, "Clip for this account: lines about home", "", id="focus"),
        pytest.param(
            {"cut_policy": ["punchlines", "hype"]},
            "Clip for this account: moments that land a verbal punchline — a bar with a clear setup and payoff, a quotable, "
            "rewatchable line; the highest-energy hype moments — the hardest delivery, the beat drop, the room going up.",
            "",
            id="kinds_of_moment",
        ),
        pytest.param(
            {"content_focus": "home", "cut_policy": ["storytelling"], "selection_scope": " nothing out of context "},
            "Clip for this account: home moments that tell a story or reveal something — an origin, a turn, a payoff.",
            "nothing out of context",
            id="all",
        ),
    ],
)
def test_what_the_pick_is_told(fields, rule, scope):
    a = Account(handle="a", persona="bold fan", **fields)
    assert casting_directive(a) == (rule, scope)
    assert caption_directive(a) == "bold fan"


def test_the_list_names_four_fields_and_only_two_have_options():
    options = {lv["key"]: [o["value"] for o in lv["options"]] for lv in lever_catalog()}
    assert options == {
        "content_focus": [],
        "cut_policy": ["punchlines", "emotional", "hype", "storytelling", "visual", "bold-statement"],
        "selection_scope": [],
        "intensity": ["high", "medium", "low"],
    }
    assert persona_levers.vocab("cut_policy") == set(options["cut_policy"])
    assert all(o["effect"] for lv in lever_catalog() for o in lv["options"])
