"""The names in this Mac's keychain (`Host.secret`) that are no settings; `settings.KEYCHAIN` has those that are."""

from __future__ import annotations


def youtube_token_key(channel_id: str) -> str:
    """The keychain entry of one YouTube channel's refresh token. A channel id is case-sensitive: it is used verbatim."""
    return f"YOUTUBE_REFRESH_TOKEN:{channel_id}"
