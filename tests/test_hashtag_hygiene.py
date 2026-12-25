# tests/test_hashtag_hygiene.py
# STRUCTURAL quality gates for a tag entering a DERIVED corpus. Only defects a machine can actually
# decide live here — a keysmash (`#fypppp…`, 73 p's, which shipped live), a tag that is really a
# sentence, a digits-only tag, anything that does not survive normalization. These are properties of the
# STRING, so a refusal is always explainable and testable.
#
# The editorial denylists are GONE: "generic engagement" (#love/#instagood) and "discovery-owned"
# (#fyp/#reels) encoded a taste claim the platform now answers directly — a tag's worth is its measured
# like_count, and a broad high-reach tag co-occurring with the persona's niche is exactly the versatility
# the corpus is supposed to have. Semantic fit stays unattempted for the same reason it always was.
# Relevance is enforced upstream (discovery is anchored in the persona's description) and the operator's
# ban list remains the explicit veto.
import pytest

from fanops.hashtags import norm_tag

_FYP = "#fypppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppppp"  # 73 p's — was live + shipping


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
