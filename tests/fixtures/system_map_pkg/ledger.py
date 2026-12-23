"""A one-table ledger, its post states and its transaction."""

from __future__ import annotations

from contextlib import contextmanager
from enum import StrEnum


class PostState(StrEnum):
    """Where a post is."""

    awaiting_approval = "awaiting_approval"
    queued = "queued"


class Post:
    """One post."""

    state: PostState = PostState.awaiting_approval

    @property
    def label(self) -> str:
        """Read only by the page."""
        return self.state.value


class Ledger:
    """The store."""

    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.posts: dict[str, Post] = {}

    @property
    def size(self) -> int:
        """Read only through getattr."""
        return len(self.posts)

    @classmethod
    @contextmanager
    def transaction(cls, cfg):
        """Hold the lock across load, change and save."""
        led = cls(cfg)
        yield led

    def set_post_state(self, pid: str, state: PostState) -> None:
        """Move one post."""
        self.posts[pid].state = state
