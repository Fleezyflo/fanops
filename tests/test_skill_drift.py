"""Drift guard: the fanops-hook-hashtag SKILL.md is DOCUMENTATION; the source of truth is the code
(tag_line for the posted line; prompts._hook_spec engagement brief for hooks)."""
import re
from pathlib import Path
from fanops.hashtags import (
    INT32_MEDIA_COUNT,
    MEGA_MEDIA_FLOOR,
    MID_MEDIA_FLOOR,
)
from fanops.prompts import _hook_spec
from fanops.tag_activity import MAX_AGE
from fanops.tag_line import TAGS_INCOMPLETE, TAGS_PER_POST

_SKILL = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "fanops-hook-hashtag" / "SKILL.md"

# Load-bearing phrases of prompts._hook_spec. The skill DRIFT-GUARD:patterns
# block must list exactly these, and each must appear lowercased in _hook_spec.
_PATTERNS = ["keep the viewer watching"]

_COMPOSITION = {
    "MEGA_MEDIA_FLOOR": int(MEGA_MEDIA_FLOOR),
    "MID_MEDIA_FLOOR": int(MID_MEDIA_FLOOR),
    "INT32_MEDIA_COUNT": int(INT32_MEDIA_COUNT),
}

_SHIP = {
    "TAGS_PER_POST": str(TAGS_PER_POST),
    "TAGS_INCOMPLETE": TAGS_INCOMPLETE,
    "RECENT_DAYS": str(MAX_AGE.days),
}

# Old Part 2 4-slot recipe — any of these in Part 2 means the skill is teaching deleted composition.
_STALE_PART2 = (
    "#fyp", "#foryou", "#viral",
    "one mega genre", "one relevance tag", "platform-discovery",
)


def _skill_text() -> str:
    return _SKILL.read_text()


def _guard_block(name: str) -> str:
    text = _skill_text()
    m = re.search(rf"<!-- DRIFT-GUARD:{name}\b.*?-->\s*```[a-z]*\n(.*?)```", text, re.S)
    assert m, f"SKILL.md is missing the machine-readable DRIFT-GUARD:{name} block"
    return m.group(1)


def _part(heading: str) -> str:
    text = _skill_text()
    m = re.search(rf"^## {re.escape(heading)}\b.*?(?=^## |\Z)", text, re.M | re.S)
    assert m, f"SKILL.md is missing section {heading!r}"
    return m.group(0)


def _operator_rule(n: int) -> str:
    text = _skill_text()
    m = re.search(rf"(?ms)^{n}\.\s+.*?(?=^\d+\.\s|\n---|\n## )", text)
    assert m, f"SKILL.md is missing operator rule {n}"
    return m.group(0)


def _guard_pairs(name: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for ln in _guard_block(name).splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        key, sep, raw = ln.partition("=")
        assert sep, f"unparseable DRIFT-GUARD:{name} line: {ln!r}"
        out[key.strip()] = raw.strip()
    return out


def _composition_constants() -> dict[str, int]:
    return {k: int(v.replace("_", "")) for k, v in _guard_pairs("composition").items()}


def test_skill_hook_patterns_match_code():
    spec = _hook_spec().lower()
    documented = {ln.strip().lower() for ln in _guard_block("patterns").splitlines() if ln.strip()}
    assert documented == set(_PATTERNS)            # doc lists exactly the canonical patterns
    for p in _PATTERNS:
        assert p in spec                           # ...and every one actually appears in the code spec


def test_skill_composition_constants_match_code():
    assert _composition_constants() == _COMPOSITION


def test_skill_ship_constants_match_code():
    assert _guard_pairs("ship") == _SHIP


def test_skill_part2_is_tag_line_not_lock_intersection():
    part2 = _part("Part 2").lower()
    for stale in _STALE_PART2:
        assert stale not in part2, f"Part 2 still teaches stale recipe {stale!r}"
    assert "tag_line" in part2
    assert "catalog_at" in part2
    assert "recent_activity" in part2
    assert "exactly 3" in part2
    assert "tags_incomplete" in part2 and "held" in part2
    assert "artist-name" in part2
    assert "no** fallback" in part2                  # stored hashtags / caption hashes never ship
    assert "sent_content" in part2                   # the claim's decision is what the vendor sends
    assert "80-pile" in part2 or "_per_account_hashtag_stores" in part2
    assert "store ∪ corpus" in part2 or "store u corpus" in part2  # named as NOT the posted line
    assert re.search(r"\bno\b.*\bar region floor\b", part2)
    assert re.search(r"\bno\b.*\bmega", part2)
    assert "vet_hashtags" in part2 and "deleted" in part2
    assert not re.search(r"3\s*[–-]\s*4", part2)
    assert "cap 4" not in part2


def test_skill_caption_is_sentence_plus_exactly_three_tags():
    text = _skill_text()
    assert "posted_text_for" in text
    assert "compose_posted_caption" in text
    assert "send_decision" in text
    assert re.search(r"exactly 3", text, re.I)
    assert not re.search(r"3\s*[–-]\s*4\s+tags", text, re.I)
    assert not re.search(r"(max|cap) 4\b", text, re.I)
    assert re.search(r"moment\.hook", text, re.I)


def test_skill_operator_rule2_is_exactly_three_else_held():
    rule2 = _operator_rule(2)
    assert "tag_line" in rule2 and "TAGS_PER_POST" in rule2
    assert re.search(r"exactly 3", rule2, re.I)
    assert "held" in rule2 and "tags_incomplete" in rule2
    assert "vet_hashtags" not in rule2


def test_skill_operator_rule3_is_clip_named_and_platform_active():
    rule3 = _operator_rule(3)
    flat = re.sub(r"\s+", " ", rule3)
    assert "shortlist_source_tags" in rule3
    assert "catalog_at" in rule3
    assert "judge_relevance_if_due" in rule3 and "clip_tag_relevance.json" in rule3
    assert "recent_activity" in rule3
    assert "artist-name" in rule3.lower()
    assert "80-pile" in rule3 or "store ∪ corpus" in rule3 or "store u corpus" in rule3
    assert "renominate" in rule3
    assert "VETTED" in rule3 and re.search(r"no `?VETTED", rule3)
    assert re.search(r"no semantic ban", flat, re.I)
    assert "size_rank_key" not in rule3
    assert re.search(r"no AR floor|no ar floor", rule3, re.I)
    assert re.search(r"no mega", rule3, re.I)
