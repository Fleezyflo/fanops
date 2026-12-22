"""Google as FanOps's YouTube code meets it: the real client libraries over a scripted transport. No network."""

from __future__ import annotations

import json

from googleapiclient.http import HttpMockSequence

from fanops.post import youtube
from fanops.secret_provider import youtube_token_key

TOKEN = ({"status": "200"}, json.dumps({"access_token": "at", "expires_in": 3600, "token_type": "Bearer"}))
DEAD_GRANT = (
    {"status": "400"},
    json.dumps({"error": "invalid_grant", "error_description": "Token has been expired or revoked."}),
)
SESSION = ({"status": "200", "location": "https://upload.test/session"}, "")


def ok(body: dict):
    return {"status": "200"}, json.dumps(body)


def items(*rows: dict):
    return ok({"items": list(rows)})


def refused(status: int, reason: str):
    """An error answer as YouTube words it. Its message must never reach a post."""
    body = {"error": {"code": status, "message": "BODY TEXT", "errors": [{"reason": reason, "message": "BODY TEXT"}]}}
    return {"status": str(status), "content-type": "application/json"}, json.dumps(body)


class Google(HttpMockSequence):
    """Gives the scripted answers in order; an exception in the script is raised instead. `sent` is every request as
    (method, uri, body), an uploaded file as its bytes."""

    def __init__(self, answers):
        super().__init__(list(answers))
        self.sent = []

    def request(self, uri, method="GET", body=None, headers=None, **_kw):
        self.sent.append((method, uri, body.read() if hasattr(body, "read") else body))
        if isinstance(self._iterable[0], Exception):
            raise self._iterable.pop(0)
        return super().request(uri, method, body=body, headers=headers)


def google(monkeypatch, *answers) -> Google:
    http = Google(answers)
    monkeypatch.setattr(youtube, "_transport", lambda: http)
    return http


def grant(monkeypatch, *channel_ids: str) -> None:
    """The OAuth client is set and each channel's refresh token is in the (in-memory) keyring."""
    from keyring_fake import MemKeyring, install_mem_keyring

    install_mem_keyring(monkeypatch)
    monkeypatch.setenv("YOUTUBE_CLIENT_ID", "client-id")
    monkeypatch.setenv("YOUTUBE_CLIENT_SECRET", "client-secret")
    for channel_id in channel_ids:
        MemKeyring.set_password("fanops", youtube_token_key(channel_id), "refresh-token")
