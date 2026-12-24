"""The outside world as a table. What a test did not declare is refused, so a passing test also proves what the code
leaves alone.

An answer may be a value, an exception to raise, a function of the call, or a list of these to use up in order.
For a program the value is its output, its exit code, or a whole `CompletedProcess`; `None` means it is not installed.
For a request it is `(status, body)`, where a body that is no text is sent as JSON, or a whole `Response`."""

from __future__ import annotations

import io
import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests
from requests.adapters import BaseAdapter

from fanops.host import Host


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


def writes(payload: bytes, code: int = 0) -> Callable[..., int]:
    """An encoder: it leaves `payload` at its last argument and exits with `code`."""

    def run(argv: Sequence[str], **_: object) -> int:
        Path(argv[-1]).write_bytes(payload)
        return code

    return run


def video_tools(made: Callable[[float], float] = float) -> dict[str, Callable[..., int | str]]:
    """An ffmpeg and an ffprobe that agree, for `FakeHost(run=video_tools())`. ffmpeg writes the length of the cut it
    was asked for into the file it leaves, and ffprobe reads it back. `made` turns the length asked for into the length
    made. A file that ffmpeg did not make is two minutes long, and this ffmpeg can draw text."""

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
        return f"1080\n1920\n{seconds}\n{seconds}\n"

    return {"ffmpeg": ffmpeg, "ffprobe": ffprobe}


class FakeHttp(requests.Session):
    """A real session whose network is a table: `{("GET", "https://api.example.com/v2/accounts"): (200, {…})}`.
    The address stands without its query; `sent` holds every request as it would have left."""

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

    def send(self, request: requests.PreparedRequest, *_args: Any, **_kwargs: Any) -> requests.Response:
        self.sent.append(request)
        answer = _answer(self.answers, (request.method, (request.url or "").partition("?")[0]), request)
        if isinstance(answer, requests.Response):
            return answer
        status, body = answer
        content = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        r = requests.Response()
        r.status_code, r.url, r.request, r.encoding = status, request.url or "", request, "utf-8"
        r.raw = io.BytesIO(content)
        return r

    def close(self) -> None:
        pass


class FakeHost(Host):
    """A Mac that runs nothing. Its clock moves only when the code sleeps."""

    def __init__(
        self,
        *,
        run: Mapping[str, Any] | None = None,
        http: Mapping[tuple[str, str], Any] | None = None,
        now: datetime = datetime(2026, 1, 5, 12, tzinfo=UTC),
        platform: str = "darwin",
    ) -> None:
        self.programs = dict(run or {})
        self.http = FakeHttp(http or {})
        self.platform = platform
        self.ran: list[list[str]] = []
        self.slept: list[float] = []
        self._now, self._start = now, now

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
        if isinstance(answer, subprocess.CompletedProcess):
            return answer
        code, out = (answer, "") if isinstance(answer, int) else (0, answer)
        return subprocess.CompletedProcess(words, code, stdout=out, stderr="")

    def which(self, program: str) -> str | None:
        return f"/usr/bin/{program}" if self.programs.get(program) is not None else None

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return (self._now - self._start).total_seconds()

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self._now += timedelta(seconds=seconds)
