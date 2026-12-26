"""What reaches Sentry: nothing without a DSN; with one, unhandled errors, and no credential in them."""

import gzip
import importlib
import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
import requests
import sentry_sdk
from sentry_sdk.envelope import Envelope

from fanops.config import Config
from fanops.log import init_sentry
from fanops.runner import Step, run_steps
from tests.fakes import FakeHost

_SECRETS = {
    "ZERNIO_API_KEY": "sk_zernio-secret",
    "META_GRAPH_TOKEN": "EAA-graph-secret",
    "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-claude-secret",
}


class _Taker(BaseHTTPRequestHandler):
    """Takes every request, and keeps its address, its headers and its body."""

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.taken.append((self.path, dict(self.headers), body))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_PUT = do_POST

    def log_message(self, format, *args) -> None:
        pass


class _Sentry(ThreadingHTTPServer):
    """Sentry on a port of this Mac. `env` holds the DSN that leads there."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Taker)
        self.taken: list[tuple[str, dict, bytes]] = []
        self.env = {**_SECRETS, "SENTRY_DSN": f"http://public@127.0.0.1:{self.server_port}/1"}

    def events(self) -> list[dict]:
        sentry_sdk.flush(5)
        unpack = {"gzip": gzip.decompress, "br": lambda body: importlib.import_module("brotli").decompress(body)}
        sent = [
            Envelope.deserialize(unpack[h["Content-Encoding"]](body))
            for path, h, body in self.taken
            if "/envelope/" in path
        ]
        return [event for envelope in sent for item in envelope.items if (event := item.get_event())]


@pytest.fixture
def sentry():
    with _Sentry() as server:
        Thread(target=server.serve_forever, daemon=True).start()
        yield server
        sentry_sdk.get_global_scope().set_client(None)
        server.shutdown()


def _signed_error() -> requests.ConnectionError:
    url = "https://b.s3.amazonaws.com/v.mp4?X-Amz-Signature=signed-secret&X-Amz-Credential=cred-secret&x=1"
    request = requests.Request("PUT", url, headers={"Authorization": f"Bearer {_SECRETS['ZERNIO_API_KEY']}"}).prepare()
    return requests.ConnectionError(f"put failed {request.url} {' '.join(_SECRETS.values())}", request=request)


def _failing_view():
    raise KeyError(_SECRETS["ZERNIO_API_KEY"])


def _tick(cfg) -> None:
    def fails(_cfg):
        headers = {"Authorization": f"Bearer {_SECRETS['ZERNIO_API_KEY']}"}  # a frame local
        sentry_sdk.add_breadcrumb(message=f"crumb {headers}", data={"url": _signed_error().request.url})
        raise _signed_error()

    _done, undone = run_steps(cfg, [Step("pass", fails)])
    assert list(undone) == ["pass"]


def test_a_failed_tick_is_sent_without_any_credential(tmp_path, sentry):
    cfg = Config(tmp_path, env=sentry.env, host=FakeHost(run={"git": "c0ffee"}))
    init_sentry(cfg)
    _tick(cfg)
    (event,) = sentry.events()
    text = json.dumps(event, default=str)
    assert "-secret" not in text
    (exc,) = event["exception"]["values"]
    assert exc["type"] == "ConnectionError" and "X-Amz-Signature=<redacted>" in exc["value"]
    assert (event["release"], event["environment"]) == ("c0ffee", "off")
    assert not [f for f in exc["stacktrace"]["frames"] if "vars" in f]
    assert "user" not in event
    # run.log and stderr hold the same scrubbed text.
    assert "-secret" not in cfg.log_path.read_text()


def test_with_no_dsn_nothing_is_reported(tmp_path):
    code = """
import sys
from pathlib import Path
import sentry_sdk
from fanops.config import Config
from fanops.log import init_sentry
init_sentry(Config(Path(sys.argv[1]), env={"ZERNIO_API_KEY": "k"}))
assert not sentry_sdk.get_client().is_active()
"""
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=True, timeout=60)


def test_a_failed_studio_request_is_sent_without_its_query_cookies_or_credentials(tmp_path, sentry):
    pytest.importorskip("flask")
    from fanops.studio.app import create_app

    app = create_app(Config(tmp_path, env=sentry.env, host=FakeHost()))
    app.add_url_rule("/boom", view_func=_failing_view)
    client = app.test_client()
    client.set_cookie("session", "cookie-secret")
    assert client.get("/boom?token=query-secret", headers={"X-Api-Key": "header-secret"}).status_code == 500
    (event,) = sentry.events()
    assert "-secret" not in json.dumps(event, default=str)
    assert event["exception"]["values"][-1]["type"] == "KeyError"
    assert event["request"]["url"].endswith("/boom")


def test_outgoing_requests_carry_no_sentry_headers(tmp_path, sentry):
    """The SDK adds trace headers to every request by default, and a signed upload or a vendor must not get them."""
    init_sentry(Config(tmp_path, env=sentry.env, host=FakeHost()))
    requests.put(f"http://127.0.0.1:{sentry.server_port}/v.mp4?X-Amz-Signature=x", data=b"v", timeout=10)
    ((path, headers, body),) = sentry.taken
    assert path.startswith("/v.mp4") and body == b"v"
    assert not [name for name in headers if "sentry" in name.lower() or name.lower() == "baggage"]
