"""What a persona can say about an account, apart from its name and its voice: which moments to pick.

The validation of a saved persona (`persona_store`), the pick question (`persona_directives`) and the page all read the
one list here. A free-text field declares no options: the operator's own words go into the question."""

from __future__ import annotations

from typing import TypedDict

from fanops.shapes import Object


class Option(TypedDict):
    value: str
    clause: str


class Lever(TypedDict):
    key: str
    label: str
    kind: str
    stage: str
    does: str
    options: list[Option]


# The kinds of moment, each with the sentence the pick question uses for it.
_CONTENT_FOCUS_OPTIONS: list[Option] = [
    {
        "value": "punchlines",
        "clause": "moments that land a verbal punchline — a bar with a clear setup and payoff, a quotable, rewatchable line",
    },
    {
        "value": "emotional",
        "clause": "moments carrying real emotion — vulnerability, longing, devotion, a confession the viewer feels",
    },
    {
        "value": "hype",
        "clause": "the highest-energy hype moments — the hardest delivery, the beat drop, the room going up",
    },
    {
        "value": "storytelling",
        "clause": "moments that tell a story or reveal something — an origin, a turn, a payoff",
    },
    {
        "value": "visual",
        "clause": "visually arresting moments — a strong scene, motion, or setting, not audio alone",
    },
    {"value": "bold-statement", "clause": "a bold or contrarian statement that stops the scroll"},
]
# Which of the loud and quiet moments the pick question is shown (`signals.filter_peaks_by_intensity`).
_INTENSITY_OPTIONS: list[Option] = [
    {"value": "high", "clause": "keep the loudest tercile of peak scores"},
    {"value": "medium", "clause": "no peak filter — the full set stands"},
    {"value": "low", "clause": "keep the calmest tercile of peak scores"},
]
LEVER_REGISTRY: list[Lever] = [
    {
        "key": "content_focus",
        "label": "Editorial focus",
        "kind": "text",
        "stage": "casting",
        "does": "what this account is about, in your words",
        "options": [],
    },
    {
        "key": "cut_policy",
        "label": "Cut policy",
        "kind": "multi",
        "stage": "casting",
        "does": "which kinds of moment the model picks for this account",
        "options": _CONTENT_FOCUS_OPTIONS,
    },
    {
        "key": "selection_scope",
        "label": "Selection scope",
        "kind": "text",
        "stage": "casting",
        "does": "what the model must keep to when it picks, in your words",
        "options": [],
    },
    {
        "key": "intensity",
        "label": "Peak intensity",
        "kind": "select",
        "stage": "pick",
        "does": "which third of the video's loud and quiet moments the model is shown; empty = all of them",
        "options": _INTENSITY_OPTIONS,
    },
]


def lever(key: str) -> Lever | None:
    """One field's entry, or None."""
    return next((lv for lv in LEVER_REGISTRY if lv["key"] == key), None)


def option_values(key: str) -> list[str]:
    """A field's options, in the order they are declared."""
    lv = lever(key)
    return [o["value"] for o in (lv["options"] if lv else [])]


def vocab(key: str) -> frozenset[str]:
    """What may be saved in a field that has options."""
    return frozenset(option_values(key))


def clause_map(key: str) -> dict[str, str]:
    """{option: its sentence}, in the order they are declared."""
    lv = lever(key)
    return {o["value"]: o["clause"] for o in (lv["options"] if lv else [])}


def build_catalog() -> list[Object]:
    """The list for the page: {key, label, kind, stage, does, options: [{value, effect}]}."""
    return [
        {**lv, "options": [{"value": o["value"], "effect": o["clause"]} for o in lv["options"]]}
        for lv in LEVER_REGISTRY
    ]
