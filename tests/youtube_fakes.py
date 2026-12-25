"""Google as FanOps's YouTube code meets it: the real client libraries over scripted answers. No network."""

from __future__ import annotations

import io
import json

import requests
from requests.adapters import BaseAdapter

from fanops.secret_provider import youtube_token_key
from tests.fakes import Undeclared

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


class Google(BaseAdapter):
    """Gives the scripted answers in order; an exception in the script is raised instead. `sent` is every request as
    (method, uri, body), an uploaded file as its bytes."""

    def __init__(self, answers):
        super().__init__()
        self.answers = list(answers)
        self.sent = []

    def send(self, request, **_kw):
        body = request.body
        self.sent.append((request.method, request.url, body.read() if hasattr(body, "read") else body))
        if not self.answers:
            raise Undeclared(f"{request.method} {request.url} after the last scripted answer")
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        headers, text = answer
        said = requests.Response()
        said.status_code, said.request, said.raw = int(headers["status"]), request, io.BytesIO(text.encode())
        said.headers.update(headers)
        return said

    def close(self):
        pass


def google(cfg, *answers) -> Google:
    """From now on Google answers this config with `answers`, one for each request."""
    api = Google(answers)
    cfg.host.http.mount("https://", api)
    return api


def grant(cfg, *channel_ids: str) -> None:
    """The OAuth client is set and each channel's refresh token is in the keychain."""
    cfg.env |= {"YOUTUBE_CLIENT_ID": "client-id", "YOUTUBE_CLIENT_SECRET": "client-secret"}
    for channel_id in channel_ids:
        cfg.host.set_secret(youtube_token_key(channel_id), "refresh-token")
