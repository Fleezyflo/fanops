"""What reaches Sentry: nothing without a DSN; with one, unhandled errors, and no credential in them."""

import json
import sys

import pytest
import requests
import sentry_sdk
import sentry_sdk.transport

from fanops import cli
from fanops.config import Config
from fanops.log import init_sentry

_SECRETS = {
    "ZERNIO_API_KEY": "sk_zernio-secret",
    "META_GRAPH_TOKEN": "EAA-graph-secret",
    "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-claude-secret",
}


@pytest.fixture
def sent(monkeypatch):
    """The events the SDK hands to its transport."""
    for name, value in _SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("SENTRY_AGENT_HINTS", "0")
    events = []

    class Recording(sentry_sdk.transport.Transport):
        def capture_envelope(self, envelope):
            events.extend(e for item in envelope.items if (e := item.get_event()))

    monkeypatch.setattr(sentry_sdk.transport, "HttpTransport", Recording)
    yield events
    sentry_sdk.get_global_scope().set_client(None)


def _signed_error() -> requests.ConnectionError:
    url = "https://b.s3.amazonaws.com/v.mp4?X-Amz-Signature=signed-secret&X-Amz-Credential=cred-secret&x=1"
    request = requests.Request("PUT", url, headers={"Authorization": f"Bearer {_SECRETS['ZERNIO_API_KEY']}"}).prepare()
    return requests.ConnectionError(f"put failed {request.url} {' '.join(_SECRETS.values())}", request=request)


def _failing_view():
    raise KeyError(_SECRETS["ZERNIO_API_KEY"])


def _tick(tmp_path, monkeypatch) -> dict | None:
    def fails(_cfg, _base_time):
        headers = {"Authorization": f"Bearer {_SECRETS['ZERNIO_API_KEY']}"}  # a frame local
        sentry_sdk.add_breadcrumb(message=f"crumb {headers}", data={"url": _signed_error().request.url})
        raise _signed_error()

    monkeypatch.setattr(cli, "_cmd_run_pass", fails)
    return cli._tick(Config(root=tmp_path), "2026-01-01T00:00:00Z")


def test_a_failed_tick_is_sent_without_any_credential(tmp_path, monkeypatch, sent):
    monkeypatch.setenv("SENTRY_DSN", "https://public@o1.ingest.sentry.io/1")
    monkeypatch.setattr("fanops.cli_run.running_code_sha", lambda _cfg: "c0ffee")
    init_sentry(Config(root=tmp_path))
    assert _tick(tmp_path, monkeypatch) is None
    (event,) = sent
    text = json.dumps(event, default=str)
    assert "-secret" not in text
    (exc,) = event["exception"]["values"]
    assert exc["type"] == "ConnectionError" and "X-Amz-Signature=<redacted>" in exc["value"]
    assert (event["release"], event["environment"]) == ("c0ffee", "dryrun")
    assert not [f for f in exc["stacktrace"]["frames"] if "vars" in f]
    assert "user" not in event
    # run.log and stderr hold the same scrubbed text.
    assert "-secret" not in Config(root=tmp_path).log_path.read_text()


def test_with_no_dsn_the_sdk_is_not_loaded_and_nothing_is_sent(tmp_path, monkeypatch, sent):
    with monkeypatch.context() as m:
        for name in [n for n in sys.modules if n.split(".")[0] == "sentry_sdk"]:
            m.delitem(sys.modules, name)
        init_sentry(Config(root=tmp_path))
        assert "sentry_sdk" not in sys.modules
    assert _tick(tmp_path, monkeypatch) is None
    assert sent == []


def test_a_failed_studio_request_is_sent_without_its_query_cookies_or_credentials(tmp_path, monkeypatch, sent):
    pytest.importorskip("flask")
    from fanops.studio.app import create_app

    monkeypatch.setenv("SENTRY_DSN", "https://public@o1.ingest.sentry.io/1")
    app = create_app(Config(root=tmp_path))
    app.add_url_rule("/boom", view_func=_failing_view)
    client = app.test_client()
    client.set_cookie("session", "cookie-secret")
    assert client.get("/boom?token=query-secret", headers={"X-Api-Key": "header-secret"}).status_code == 500
    (event,) = sent
    assert "-secret" not in json.dumps(event, default=str)
    assert event["exception"]["values"][-1]["type"] == "KeyError"
    assert event["request"]["url"].endswith("/boom")


def test_outgoing_requests_carry_no_sentry_headers(tmp_path, monkeypatch, sent):
    """The SDK adds trace headers to every request by default, and a signed upload or a vendor must not get them."""
    import http.client

    monkeypatch.setenv("SENTRY_DSN", "https://public@o1.ingest.sentry.io/1")
    init_sentry(Config(root=tmp_path))
    wire = []
    conn = http.client.HTTPConnection("vendor.test")
    monkeypatch.setattr(conn, "connect", lambda: None)
    monkeypatch.setattr(conn, "send", lambda data: wire.append(data))
    conn.request("PUT", "/v.mp4?X-Amz-Signature=x", body=b"v")
    head = b"".join(wire).lower()
    assert b"put /v.mp4" in head and b"sentry" not in head and b"baggage" not in head
