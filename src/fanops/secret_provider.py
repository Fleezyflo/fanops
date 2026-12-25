"""Which keys live in this Mac's keychain (`Host.secret`) and never in `.env`."""

from __future__ import annotations

SECRET_KEYS = frozenset({"ZERNIO_API_KEY", "META_GRAPH_TOKEN", "YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET"})


def youtube_token_key(channel_id: str) -> str:
    """The keychain entry of one YouTube channel's refresh token. A channel id is case-sensitive: it is used verbatim."""
    return f"YOUTUBE_REFRESH_TOKEN:{channel_id}"
