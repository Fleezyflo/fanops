"""Ids that come from what they name, so that the same work gets the same id in every process. Python's own `hash()` is
another one in each."""

import hashlib


def short_hash(*parts: str) -> str:
    return hashlib.sha1("\x00".join(parts).encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


def make_id(kind: str, source: str) -> str:
    """The id of something that stands alone, from its content or its path."""
    return f"{kind}_{short_hash(kind, source)}"


def child_id(kind: str, parent_id: str, content_token: str) -> str:
    """The id of something that belongs to another, from the parent's id and what tells it from its siblings:
    '14.00-21.00' for a moment, `surface_key` for a post. Never its place in a list."""
    return f"{kind}_{short_hash(kind, parent_id, content_token)}"


def content_id(kind: str, parent_id: str, content_token: str) -> str:
    """As `make_id`."""
    return child_id(kind, parent_id, content_token)


def surface_key(account: str, platform: str) -> str:
    """A channel, an account on a platform, as part of an id."""
    return f"{account}|{platform}"
