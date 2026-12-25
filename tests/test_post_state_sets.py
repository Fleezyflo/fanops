# tests/test_post_state_sets.py
"""The sets of post states that `models` owns: which posts are live, which a retirement must leave, and which Review may not
send back. That a new state is thought about at all is what `test_state_liveness` asks."""

from fanops import models
from fanops.ledger import Ledger
from fanops.models import _LIVE_POST_STATES, _PROTECTED_POST_STATES, _REVIEW_REVERT_BLOCKED, PostState


def test_live_post_states_membership_type_and_order_are_unchanged():
    """A TUPLE in this ORDER, not a frozenset: the protected superset is built by concatenating it, and
    test_ledger_cascade_protect asserts tuple equality."""
    assert (
        PostState.published,
        PostState.analyzed,
        PostState.submitted,
        PostState.submitting,
        PostState.needs_reconcile,
    ) == _LIVE_POST_STATES
    assert isinstance(_LIVE_POST_STATES, tuple)
    assert PostState.awaiting_approval not in _LIVE_POST_STATES  # never shipped — not "live"
    assert PostState.queued not in _LIVE_POST_STATES  # approved, still not shipped


def test_protected_post_states_membership_type_and_order_are_unchanged():
    assert (
        PostState.published,
        PostState.analyzed,
        PostState.submitted,
        PostState.submitting,
        PostState.needs_reconcile,
        PostState.awaiting_approval,
        PostState.queued,
        PostState.retired,
    ) == _PROTECTED_POST_STATES
    assert isinstance(_PROTECTED_POST_STATES, tuple)


def test_protected_is_a_strict_superset_of_live():
    """Structural, not a literal: the protected set is DEFINED as live + the operator's in-flight work, so a
    live post can never fall out of cascade protection by a member being edited out of one list only."""
    assert frozenset(_LIVE_POST_STATES) < frozenset(_PROTECTED_POST_STATES)


def test_review_revert_blocked_membership_is_unchanged():
    assert (
        frozenset(
            {
                PostState.published,
                PostState.analyzed,
                PostState.needs_reconcile,
                PostState.submitting,
                PostState.submitted,
            }
        )
        == _REVIEW_REVERT_BLOCKED
    )


# --- the readers resolve to the DEFINITION, not to a copy ---------------------------------------------


def test_the_ledger_class_attributes_re_export_the_definitions():
    """`is`, not `==`: a copy could drift member-by-member and every equality assertion would still pass
    while `Ledger._LIVE_POST_STATES` and `models._LIVE_POST_STATES` disagreed. cli, pipeline and four pin
    tests all read the class attribute, so it must BE the definition."""
    assert Ledger._LIVE_POST_STATES is models._LIVE_POST_STATES
    assert Ledger._PROTECTED_POST_STATES is models._PROTECTED_POST_STATES
