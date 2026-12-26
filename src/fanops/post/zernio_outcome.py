"""What came of one create at Zernio. `ZernioPoster.publish` alone turns it into the state of a post."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Created:
    """Zernio took the post, now or at an earlier send of the same create. One that is up already comes with its link
    and the platform's own id."""

    post_id: str
    link: str | None = None
    media_id: str | None = None


@dataclass(frozen=True, slots=True)
class ReconciliationRequired:
    """Nobody knows whether the post is up. `candidate_post_id` is another post that Zernio named: a hint, never this
    post's id."""

    reason: str
    evidence: str
    candidate_post_id: str | None = None


@dataclass(frozen=True, slots=True)
class TerminalFailure:
    """Nothing was created, for certain. Only this makes a post `failed`, and a failed post is sent again."""

    reason: str
    evidence: str


ZernioCreateResult = Created | ReconciliationRequired | TerminalFailure
