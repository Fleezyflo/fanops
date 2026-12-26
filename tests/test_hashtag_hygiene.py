"""Which words may be a hashtag at all, by their letters alone: no keysmash, no sentence in one word, no bare number. What a tag
is worth is not decided here; the platform's numbers say that."""

import pytest

from fanops.hashtags import norm_tag


@pytest.mark.parametrize(
    "raw,want",
    [
        ("", ""),
        ("   ", ""),
        ("#", ""),
        ("#Love", "#love"),
        (" #bars ", "#bars"),
        ("bars", "#bars"),
        ("##bars", "#bars"),
    ],
)
def test_norm_tag_canonicalizes(raw, want):
    assert norm_tag(raw) == want
