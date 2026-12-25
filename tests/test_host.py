"""The seam to the Mac and the network, against real processes and a real local server, and the stand-in for it."""

import json
import socket
import subprocess
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from socket import AF_INET, AF_INET6
from types import SimpleNamespace

import pytest
import requests

from fanops.config import Config
from fanops.host import Host, _IPv4Only
from fanops.log import configure
from tests.fakes import FakeHost, Undeclared


def test_run_returns_output_and_code():
    host = Host({})
    said = host.run(["/bin/echo", "Shām"], timeout=10)
    assert (said.returncode, said.stdout, said.stderr) == (0, "Shām\n", "")
    failed = host.run(["/bin/sh", "-c", "echo no >&2; exit 3"], timeout=10)
    assert (failed.returncode, failed.stdout, failed.stderr) == (3, "", "no\n")


def test_a_program_sees_the_environment_of_its_host_and_nothing_else(monkeypatch):
    monkeypatch.setenv("FROM_THE_PARENT", "1")
    assert Host({"WHO": "me"}).run(["/usr/bin/env"], timeout=10).stdout == "WHO=me\n"


def test_a_program_is_looked_for_where_the_host_looks(tmp_path):
    tool = tmp_path / "tool"
    tool.write_text("#!/bin/sh\necho here\n")
    tool.chmod(0o755)
    host = Host({"PATH": str(tmp_path)})
    assert (host.which("tool"), host.which("sh")) == (str(tool), None)
    assert host.run(["tool"], timeout=10).stdout == "here\n"
    with pytest.raises(FileNotFoundError):
        host.run(["sh"], timeout=10)


class Keychain(Host):
    """A Mac whose keychain is a dictionary, behind the package that reads the real one. `answers` makes it fail."""

    def __init__(self, answers: Exception | None = None, keeps: bool = True):
        super().__init__({})
        self.kept, self.answers, self.keeps, self.errors = {}, answers, keeps, SimpleNamespace(KeyringError=KeyError)

    def package(self, name):
        assert name == "keyring"
        return self

    def get_password(self, service, name):
        if self.answers:
            raise self.answers
        return self.kept.get((service, name))

    def set_password(self, service, name, value):
        if self.keeps:
            self.kept[service, name] = value


def test_a_key_is_written_and_read_back():
    host = Keychain()
    host.set_secret("ZERNIO_API_KEY", " the key ")
    assert host.kept == {("fanops", "ZERNIO_API_KEY"): " the key "} and host.secret("ZERNIO_API_KEY") == "the key"
    assert host.secret("META_GRAPH_TOKEN") is None


def test_a_keychain_that_does_not_answer_is_reported_once(caplog):
    host = Keychain(RuntimeError("Keychain locked"))
    assert host.secret("ZERNIO_API_KEY") is host.secret("META_GRAPH_TOKEN") is None
    (said,) = caplog.records
    assert said.levelname == "WARNING" and "Keychain locked" in said.getMessage()
    with pytest.raises(OSError, match="could not write ZERNIO_API_KEY"):
        host.set_secret("ZERNIO_API_KEY", "k")


def test_a_key_that_the_keychain_drops_was_not_written():
    """The caller deletes the other copy of the key next."""
    with pytest.raises(OSError, match="not there"):
        Keychain(keeps=False).set_secret("ZERNIO_API_KEY", "k")
    with pytest.raises(ValueError, match="line break"):
        Keychain().set_secret("ZERNIO_API_KEY", "a\nb")


def test_without_the_keyring_package_the_keys_are_in_the_env_file(caplog):
    host = Host({})
    host.package = {"keyring": None}.get
    assert host.secret("ZERNIO_API_KEY") is None and caplog.records == []
    with pytest.raises(OSError, match="not installed"):
        host.set_secret("ZERNIO_API_KEY", "k")


def test_a_package_that_is_missing_or_broken_is_none(tmp_path, monkeypatch, caplog):
    (tmp_path / "of_another_cpu.py").write_text("raise OSError('wrong architecture')")
    monkeypatch.syspath_prepend(tmp_path)
    host = Host({})
    assert host.package("json") is json and host.package("no_such_package") is None and caplog.records == []
    assert host.package("of_another_cpu") is None and "wrong architecture" in caplog.text


def test_run_hands_over_input_environment_and_folder(tmp_path):
    r = Host({}).run(
        ["/bin/sh", "-c", 'cat; echo "$WHO"; pwd -P'], timeout=10, input="in ", env={"WHO": "me"}, cwd=tmp_path
    )
    assert r.stdout == f"in me\n{tmp_path.resolve()}\n"


def test_a_program_never_waits_for_the_keyboard():
    """Without `input` it reads an empty file. ffmpeg would otherwise take the terminal's keys."""
    assert Host({}).run(["/bin/cat"], timeout=10).stdout == ""


def test_output_that_is_no_text_is_read_anyway():
    assert Host({}).run(["/bin/sh", "-c", r"printf 'a\377b'"], timeout=10).stdout == "a\ufffdb"


def test_run_kills_at_the_limit(tmp_path):
    cfg = Config(root=tmp_path)
    configure(cfg)
    with pytest.raises(subprocess.TimeoutExpired):
        cfg.host.run(["/bin/sleep", "30"], timeout=0.2)
    (line,) = [json.loads(x) for x in cfg.log_path.read_text().splitlines()]
    assert (line["level"], line["stage"], line["unit_id"], line["outcome"]) == ("warning", "host", "sleep", "timeout")
    assert "0.2" in line["msg"] and "30" not in cfg.log_path.read_text().replace(line["ts"], "")


def test_meta_is_reached_over_ipv4_alone():
    """A Mac without a working IPv6 route loses about 20 s on every connection that tries it first. Here the same port
    answers under both families, and "localhost" names both on a Mac."""
    reached = []

    class Answers(BaseHTTPRequestHandler):
        def do_GET(self):
            reached.append(self.server.address_family)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass

    class OverIPv6(HTTPServer):
        address_family = AF_INET6

    http = Host({}).http
    assert isinstance(http.get_adapter("https://graph.facebook.com/v21.0/me"), _IPv4Only)
    assert not isinstance(http.get_adapter("https://zernio.com/api"), _IPv4Only)
    session = requests.Session()
    with OverIPv6(("::1", 0), Answers) as six, HTTPServer(("127.0.0.1", six.server_port), Answers) as four:
        for server in (six, four):
            threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        session.mount("http://localhost", _IPv4Only())
        assert session.get(f"http://localhost:{six.server_port}/", timeout=5).status_code == 200
        for server in (six, four):
            server.shutdown()
    assert reached == [AF_INET]


def test_a_missing_program_is_an_os_error():
    assert Host({}).which("no-such-program-here") is None
    with pytest.raises(FileNotFoundError):
        Host({}).run(["no-such-program-here"], timeout=10)


def test_http_reaches_a_local_server():
    """Each request opens a connection of its own, as `requests.get` does: on a kept one that the server is closing, a
    send would fail in a way that leaves open whether it arrived. This server closes no connection itself and serves one
    at a time, so the second answer comes only once the first connection is closed."""
    peers = []
    host = Host({})

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            peers.append(self.client_address)
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = False

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        address = f"http://127.0.0.1:{server.server_port}/x"
        assert [host.http.get(address, timeout=10).json() for _ in range(2)] == [{"ok": True}] * 2
    finally:
        host.http.close()
        server.shutdown()
        server.server_close()
    assert len(set(peers)) == 2


def test_the_clock_is_the_macs():
    host = Host({})
    before, start = datetime.now(UTC), host.monotonic()
    host.sleep(0.01)
    assert before <= host.now() <= datetime.now(UTC)
    assert host.monotonic() - start >= 0.01


def test_a_fake_host_refuses_an_undeclared_call():
    host = FakeHost(run={"ffmpeg": "done"}, http={("GET", "https://api.example.com/v2/accounts"): (200, [])})
    assert host.run(["/opt/homebrew/bin/ffmpeg", "-i", "x"], timeout=1).stdout == "done"
    assert host.http.get("https://api.example.com/v2/accounts", params={"page": 2}, timeout=1).json() == []
    for call in (
        lambda: host.run(["rm", "-r", "/"], timeout=1),
        lambda: host.http.get("https://api.example.com/v2/posts", timeout=1),
        lambda: host.http.post("https://api.example.com/v2/accounts", timeout=1),
    ):
        with pytest.raises(Undeclared):
            try:
                call()
            except Exception:  # noqa: BLE001  a handler like the product's must not hide it
                pytest.fail("a catch-all swallowed the refusal")
    assert host.http.sent[0].url == "https://api.example.com/v2/accounts?page=2"


def test_a_fake_host_answers_as_declared():
    host = FakeHost(
        run={"git": ["a", 1], "claude": lambda argv, *, input, **_: f"{argv[1]} {input}", "yt-dlp": None},
        http={("POST", "https://x.example/posts"): [(201, {"id": 1}), requests.ConnectionError("gone")]},
    )
    assert [host.run(["git"], timeout=1).stdout, host.run(["git"], timeout=1).returncode] == ["a", 1]
    with pytest.raises(Undeclared):
        host.run(["git"], timeout=1)
    assert host.run(["claude", "-p"], timeout=1, input="hi").stdout == "-p hi"
    assert (host.which("claude"), host.which("yt-dlp"), host.which("ffmpeg")) == ("/usr/bin/claude", None, None)
    with pytest.raises(FileNotFoundError):
        host.run(["yt-dlp"], timeout=1)
    assert host.http.post("https://x.example/posts", json={}, timeout=1).status_code == 201
    with pytest.raises(requests.ConnectionError):
        host.http.post("https://x.example/posts", json={}, timeout=1)


def test_a_fake_clock_moves_only_when_the_code_sleeps():
    host = FakeHost(now=datetime(2026, 3, 1, 9, tzinfo=UTC))
    assert (host.now(), host.monotonic()) == (datetime(2026, 3, 1, 9, tzinfo=UTC), 0)
    host.sleep(90)
    assert (host.now(), host.monotonic(), host.slept) == (datetime(2026, 3, 1, 9, 1, 30, tzinfo=UTC), 90, [90])


def test_listens_asks_the_port_itself():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    assert Host({}).listens("127.0.0.1", port) is True
    server.close()
    assert Host({}).listens("127.0.0.1", port) is False
