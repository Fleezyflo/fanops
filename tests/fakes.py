"""The outside world as a table. What a test did not declare is refused, so a passing test also proves what the code
leaves alone.

An answer may be a value, an exception to raise, a function of the call, or a list of these to use up in order.
For a program the value is its output, its exit code, or a whole `CompletedProcess`; `None` means it is not installed.
For a request it is `(status, body)`, where a body that is no text is sent as JSON, or a whole `Response`."""

from __future__ import annotations

import io
import json
import plistlib
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from urllib.parse import urlsplit

import requests
from requests.adapters import BaseAdapter, HTTPAdapter

from fanops import daemon, launchd
from fanops.config import Config
from fanops.host import Host
from fanops.log import get_logger


class Undeclared(BaseException):
    """The code made a call its test does not know. No `Exception`, so that no handler in the code can swallow it."""


def _answer(table: dict[Any, Any], key: Any, *call: Any, **details: Any) -> Any:
    if key not in table:
        raise Undeclared(f"{key} was not declared; declared: {sorted(map(str, table)) or 'nothing'}")
    answer = table[key]
    if isinstance(answer, list):
        if not answer:
            raise Undeclared(f"{key} was called once more than declared")
        answer = answer.pop(0)
    if callable(answer):
        answer = answer(*call, **details)
    if isinstance(answer, BaseException):
        raise answer
    return answer


class Spy:
    """A stand-in for one function of the host. It answers as a program of `FakeHost` does (a value, an exception, a list
    used up in order, or a function of the same arguments) and keeps the `args` and `kwargs` of every call in `calls`."""

    def __init__(self, answer: Any = None) -> None:
        self.answer = answer
        self.calls: list[SimpleNamespace] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(SimpleNamespace(args=args, kwargs=kwargs))
        return _answer(vars(self), "answer", *args, **kwargs)


def writes(payload: bytes, code: int = 0) -> Callable[..., int]:
    """An encoder: it leaves `payload` at its last argument and exits with `code`."""

    def run(argv: Sequence[str], **_: object) -> int:
        Path(argv[-1]).write_bytes(payload)
        return code

    return run


def probes(
    width: int = 1920, height: int = 1080, seconds: float = 12.0, *, video: Callable[[str], bool] = lambda path: True
) -> Callable[..., str]:
    """An ffprobe that finds this size and length in every file, and a picture in those of which `video` says so."""

    def run(argv: Sequence[str], **_: object) -> str:
        if "stream=codec_type" in argv:
            return "video\n" if video(argv[-1]) else "\n"
        return f"width={width}\nheight={height}\nduration={seconds}\n"

    return run


def video_tools(made: Callable[[float], float] = float) -> dict[str, Any]:
    """An ffmpeg and an ffprobe that agree, for `FakeHost(run=video_tools())`. ffmpeg writes the length of the cut it
    was asked for into the file it leaves, and ffprobe reads it back. `made` turns the length asked for into the length
    made. A file that ffmpeg did not make is two minutes long, unless its text is a number: those are its seconds. This
    ffmpeg can draw text. No program has a file open (lsof exits 1)."""

    def ffmpeg(argv: Sequence[str], **_: object) -> int | str:
        if "-filters" in argv:
            return " .. subtitles  V->V  Render text subtitles"
        if argv[-1] == "-":  # it looks or listens, and writes no file
            return ""
        flag = "-to" if "-to" in argv else "-t"  # one range, or one length for each range that is joined
        cut = sum(float(argv[i + 1]) for i, word in enumerate(argv) if word == flag)
        Path(argv[-1]).write_text(f"{made(cut):.3f}")
        return 0

    def ffprobe(argv: Sequence[str], **_: object) -> str:
        if "stream=codec_type" in argv:
            return "video\n"
        said = Path(argv[-1]).read_bytes()
        seconds = said.decode() if said.replace(b".", b"").isdigit() else "120.000"
        return f"width=1080\nheight=1920\nduration={seconds}\nduration={seconds}\n"

    return {"ffmpeg": ffmpeg, "ffprobe": ffprobe, "lsof": 1}


def done(out: str = "", code: int = 0, err: str = "") -> subprocess.CompletedProcess[str]:
    """What a program leaves that has ended."""
    return subprocess.CompletedProcess([], code, stdout=out, stderr=err)


def reply(
    status: int,
    body: Any = "",
    headers: Mapping[str, str] | None = None,
    *,
    request: requests.PreparedRequest | None = None,
) -> requests.Response:
    """A server's answer, as `requests` gives it to the code. A body that is no text is sent as JSON."""
    r = requests.Response()
    r.status_code, r.encoding = status, "utf-8"
    if request is not None:
        r.url, r.request = request.url or "", request
    r.headers.update(headers or {})
    r.raw = io.BytesIO(
        body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
    )
    return r


class FakeHttp(requests.Session):
    """A real session whose network is a table: `{("GET", "https://api.example.com/v2/accounts"): (200, {…})}`.
    The address stands without its query; `sent` holds every request as it would have left. Only the server that the test
    itself runs on this Mac (`LocalZernio`) is asked for real."""

    def __init__(self, answers: Mapping[tuple[str, str], Any]) -> None:
        super().__init__()
        self.trust_env = False
        self.sent: list[requests.PreparedRequest] = []
        for scheme in ("http://", "https://"):
            self.mount(scheme, _Table(dict(answers), self.sent))


class _Table(BaseAdapter):
    def __init__(self, answers: dict[tuple[str, str], Any], sent: list[requests.PreparedRequest]) -> None:
        super().__init__()
        self.answers, self.sent = answers, sent

    def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> requests.Response:
        self.sent.append(request)
        if (request.url or "").startswith(tuple(LocalZernio.running)):
            return HTTPAdapter().send(request, *args, **kwargs)
        answer = _answer(self.answers, (request.method, (request.url or "").partition("?")[0]), request)
        if isinstance(answer, requests.Response):
            return answer
        return reply(*answer, request=request)

    def close(self) -> None:
        pass


class FakeHost(Host):
    """A Mac that runs nothing: launchd knows no job of FanOps, and its code stands in no git checkout. Its `clock` moves
    only when the code sleeps or the test sets it, and a random pause is the shortest one.
    `ports` are those on which a program listens, `secrets` the entries of the keychain, and `packages` optional libraries by
    name: None for one that is not installed. Speech recognition is, and any other that is not named is this Python's own."""

    def __init__(
        self,
        *,
        run: Mapping[str, Any] | None = None,
        http: Mapping[tuple[str, str], Any] | None = None,
        now: datetime = datetime(2026, 1, 5, 12, tzinfo=UTC),
        platform: str = "darwin",
        ports: Sequence[int] = (),
        secrets: Mapping[str, str] | None = None,
        packages: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__({})
        self.programs = {"launchctl": 113, "git": 128, **(run or {})}
        self.http = FakeHttp(http or {})
        self.platform = platform
        self.ports = set(ports)
        self.secrets = dict(secrets or {})
        self.packages = {"faster_whisper": object(), **(packages or {})}
        self.ran: list[list[str]] = []
        self.slept: list[float] = []
        self.clock = self._start = now

    def run(
        self,
        argv: Sequence[str | Path],
        *,
        timeout: float,
        input: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        words = [str(a) for a in argv]
        self.ran.append(words)
        program = Path(words[0]).name
        answer = _answer(self.programs, program, words, timeout=timeout, input=input, env=env, cwd=cwd)
        if answer is None:
            raise FileNotFoundError(2, "No such file or directory", program)
        if hasattr(answer, "returncode"):
            return answer
        code, out = (answer, "") if isinstance(answer, int) else (0, answer)
        return subprocess.CompletedProcess(words, code, stdout=out, stderr="")

    def which(self, program: str) -> str | None:
        return f"/usr/bin/{program}" if self.programs.get(program) is not None else None

    def now(self) -> datetime:
        return self.clock

    def monotonic(self) -> float:
        return (self.clock - self._start).total_seconds()

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.clock += timedelta(seconds=seconds)

    def jitter(self, low: float, high: float) -> float:
        return low

    def listens(self, address: str, port: int) -> bool:
        return port in self.ports

    def appends(self, pid: int, fd: int, path: Path) -> bool:
        return False

    def package(self, name: str) -> Any:
        return self.packages[name] if name in self.packages else super().package(name)

    def secret(self, name: str) -> str | None:
        return self.secrets.get(name)

    def set_secret(self, name: str, value: str) -> None:
        self.secrets[name] = value


class FakeMac(FakeHost):
    """The Mac that `cfg` lives on, as production knows it. A command changes it as it would there, so a test reads off how
    the keeper left the Mac: `done` names every change in order, "merge" or "start com.fanops.run".

    launchd holds the loaded `jobs`, each label with its process id, or None for a timer that waits, and the `plists` they
    were loaded with. `head` is checked out,
    `github` has what a fetch finds, merged at `merged_at`, `ledger` is the commit whose version the ledger has, and `studio`
    is what the Studio says about itself. The virtual environment has `uv` of this version, and packages that are `outdated` or not. `fails` names a
    step that fails, with what it says: fetch, merge, pip, sync, migrate. `diverged` is a commit of its own in the checkout,
    and a pump that is `mute` does not say which code it runs."""

    def __init__(self, cfg: Config, *, head: str = "1" * 40) -> None:
        programs = {
            "launchctl": self._launchctl,
            "git": self._git,
            "ps": self._ps,
            Path(sys.executable).name: self._python,
        }
        super().__init__(run=programs, http={("GET", "http://127.0.0.1:8787/_fingerprint"): self._fingerprint})
        self.cfg, cfg.host = cfg, self
        self.jobs: dict[str, int | None] = {}
        self.born: dict[int, datetime] = {}
        self.head = self.github = self.ledger = self._fetched = head
        self.merged_at = self.clock
        self.studio: dict[str, Any] | None = None
        self.uv = daemon.uv_pin()
        self.outdated = self.diverged = self.mute = False
        self.fails: dict[str, str] = {}
        self.done: list[str] = []
        self.plists: dict[str, dict[str, Any]] = {}

    def appends(self, pid: int, fd: int, path: Path) -> bool:
        """launchd opens the log files of its jobs so."""
        return pid in self.jobs.values()

    def start(self, label: str) -> None:
        """A new process of this job, on the code that is checked out."""
        pid = self.jobs[label] = 4321 + len(self.born)
        self.born[pid] = self.clock
        self.done.append(f"start {label}")
        if label == launchd.PUMP_LABEL and not self.mute:
            get_logger(self.cfg)("run", "-", "tick", pid=pid, code=self.head)
        if label == daemon.STUDIO_LABEL:
            env = self.plists[label]["EnvironmentVariables"]
            self.studio = {"pid": pid, "sha": self.head, "generation": env.get("FANOPS_STUDIO_GENERATION")}

    def _launchctl(self, argv: Sequence[str], **_: object) -> int | str:
        verb, last = argv[1], argv[-1]
        if last.endswith(".plist"):
            plist = plistlib.loads(Path(last).read_bytes())
            label = plist["Label"]
        else:
            plist, label = {}, last.rsplit("/", 1)[-1]
        if verb in ("bootstrap", "load"):
            if label in self.jobs:
                return 5
            self.plists[label], self.jobs[label] = plist, None
            if plist.get("KeepAlive"):
                self.start(label)
            return 0
        if label not in self.jobs:
            return 113
        if verb in ("bootout", "unload"):
            del self.jobs[label]
        elif verb == "kickstart":
            self.start(label)
        elif verb == "list":
            pid = self.jobs[label]
            return (f'\t"PID" = {pid};\n' if pid else "") + '\t"LastExitStatus" = 0;\n'
        elif verb != "print":
            raise Undeclared(f"launchctl {verb}")
        return 0

    def _ps(self, argv: Sequence[str], **_: object) -> int | str:
        pid = int(argv[-1])
        if argv[1:3] != ["-o", "etime="] or pid not in self.jobs.values():
            return 1
        up = int((self.clock - self.born[pid]).total_seconds())
        return f"{up // 86400:02}-{up // 3600 % 24:02}:{up // 60 % 60:02}:{up % 60:02}\n"

    def _step(self, name: str, **change: Any) -> int | subprocess.CompletedProcess[str]:
        if name in self.fails:
            return subprocess.CompletedProcess([], 1, "", self.fails[name])
        vars(self).update(change)
        if name != "fetch":
            self.done.append(name)
        return 0

    def _git(self, argv: Sequence[str], **_: object) -> int | str | subprocess.CompletedProcess[str]:
        """What the keeper asks of git. It may move the checkout forward and nothing else, and no hook may run then."""
        match argv[3:]:
            case ["rev-parse", "HEAD"]:
                return self.head
            case ["rev-parse", "HEAD", "origin/main"]:
                return f"{self.head}\n{self._fetched}\n"
            case ["log", "-1", "--format=%H %cI", "origin/main"]:
                return f"{self._fetched} {self.merged_at.isoformat()}\n"
            case ["merge-base", "--is-ancestor", "HEAD", "origin/main"]:
                return int(self.diverged)
            case ["fetch", "origin"]:
                return self._step("fetch", _fetched=self.github)
            case ["-c", "core.hooksPath=/dev/null", "merge", "--ff-only", "origin/main"]:
                return self._step("merge", head=self._fetched)
        raise Undeclared(" ".join(argv))

    def _python(self, argv: Sequence[str], **_: object) -> int | str | subprocess.CompletedProcess[str]:
        match argv[2:]:
            case ["uv", "--version"]:
                return f"uv {self.uv} (5fa93ac02 2026-12-17)" if self.uv else 1
            case ["pip", "install", package]:
                return self._step("pip", uv=package.removeprefix("uv=="))
            case ["uv", "sync", "--frozen", *_extras, "--check"]:
                return int(self.outdated)
            case ["uv", "sync", "--frozen", *_extras]:
                return self._step("sync", outdated=False)
            case ["fanops.ledger", "migrate"]:
                return 0 if self.ledger == self.head else self._step("migrate", ledger=self.head)
        raise Undeclared(" ".join(argv))

    def _fingerprint(self, _request: requests.PreparedRequest) -> tuple[int, dict[str, Any]]:
        if self.studio is None:
            raise requests.ConnectionError("connection refused")
        return 200, self.studio


class LocalZernio(ThreadingHTTPServer):
    """Zernio on a port of this Mac, for a test that sends for real. `env` turns publishing on and sends there. It
    takes uploads and posts and keeps both: `videos` by their public address, `created` in the order they came. Its lists
    are empty, and a post it is asked about is still on its way. `asked` holds every request, "GET /posts/z1". A test's own
    answer goes into `answers` under that name: `(status, body)`, or a function that is called while the client waits and
    hangs up by returning None. A body of bytes is sent as it is."""

    running: ClassVar[set[str]] = set()

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _ZernioAnswers)
        self.videos: dict[str, bytes] = {}
        self.created: list[dict] = []
        self.asked: list[str] = []
        self.answers: dict[str, tuple[int, dict | bytes] | Callable[[], tuple[int, dict | bytes] | None]] = {}
        self.url = f"http://127.0.0.1:{self.server_port}/v2"
        self.env = {"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "zk", "ZERNIO_API_URL": self.url}
        self.running.add(self.url)

    def publishes(self, url: str, platform: str = "instagram") -> None:
        """From now on a post is out as soon as it is taken, and stands at this address."""
        leg = {"platform": platform, "status": "published", "platformPostUrl": url}
        self.answers["POST /posts"] = (202, {"id": "z1", "status": "published", "platforms": [leg]})

    def server_close(self) -> None:
        self.running.discard(self.url)
        super().server_close()


class _ZernioAnswers(BaseHTTPRequestHandler):
    server: LocalZernio

    def _say(self, status: int, body: dict | bytes) -> None:
        said = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(said)))
        self.end_headers()
        self.wfile.write(said)

    def _own_answer(self) -> bool:
        """Whether the test answers this request itself. Notes the request."""
        name = f"{self.command} {urlsplit(self.path).path.removeprefix('/v2')}"
        self.server.asked.append(name)
        own = self.server.answers.get(name)
        if own is None:
            return False
        said = own() if callable(own) else own
        if said is not None:
            self._say(*said)
        return True

    def do_GET(self) -> None:
        if self._own_answer():
            return
        _, _, sid = self.server.asked[-1].partition("/posts/")
        self._say(200, {"id": sid, "status": "publishing"} if sid else {"data": [], "pagination": {"hasMore": False}})

    def do_POST(self) -> None:
        sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        zernio, n = self.server, len(self.server.videos)
        if self._own_answer():
            return
        if self.path == "/v2/media/uploads":
            public = f"https://media.zernio.com/m/{n}.mp4"
            zernio.videos[public] = b""
            self._say(200, {"id": f"up{n}", "uploadUrl": f"{zernio.url}/put/{n}", "url": public})
        elif self.path.endswith("/complete"):
            self._say(200, {"status": "completed"})
        else:
            zernio.created.append(json.loads(sent))
            self._say(202, {"id": f"z{len(zernio.created)}", "status": "publishing"})

    def do_PUT(self) -> None:
        sent = self.rfile.read(int(self.headers["Content-Length"]))
        if not self._own_answer():
            self.server.videos[f"https://media.zernio.com/m/{self.path.rpartition('/')[2]}.mp4"] = sent
            self._say(200, {})

    def log_message(self, format: str, *args: object) -> None:
        pass
