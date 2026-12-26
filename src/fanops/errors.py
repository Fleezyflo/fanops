"""What can go wrong, by its type: whoever catches an error decides by that, never by its text. The message is one line
for the operator."""

from __future__ import annotations

import re
import sqlite3
import subprocess
from enum import StrEnum
from typing import ClassVar, Literal

from pydantic import ValidationError


class ErrorKind(StrEnum):
    """Why a send failed (`Post.error_kind`), set once, where it fails. Whoever asks reads this and never the text of
    `error_reason`. None is an unknown reason."""

    rate_limit = "rate_limit"
    oversize = "oversize"
    bad_payload = "bad_payload"
    transient = "transient"
    auth = "auth"  # the login was refused: the post waits until it is repaired
    unknown = "unknown"


def error_kind_for_http_status(code: int) -> ErrorKind:
    """The kind of a failure that is known by its HTTP status alone."""
    if code == 429:
        return ErrorKind.rate_limit
    if code == 413:
        return ErrorKind.oversize
    if 400 <= code < 500:
        return ErrorKind.bad_payload
    return ErrorKind.unknown


class ControlFileError(Exception):
    """A file in 00_control/ cannot be read, or is missing where it must not be."""


class LockBusyError(Exception):
    """Another process has held the ledger's lock too long. It is alive: the system lets go of a lock when its process
    ends."""


class RunBusyError(Exception):
    """Another process is making clips. It is alive, as with LockBusyError."""


class StageBusyError(Exception):
    """Another process is at the same slow work for the same video (`stage_lock`) and did not finish in time."""


class AuthError(Exception):
    """A provider refused a login. `login` names it: the provider, when its key stands before every channel, or one
    channel, "account/platform". Only the posts behind that login wait. The message says how to repair it. It never holds
    a key, nor the text of an answer, which could reflect one."""

    provider: ClassVar[str]

    def __init__(self, message: str, login: str) -> None:
        super().__init__(message)
        self.login = login


class ZernioAuthError(AuthError):
    """Zernio refused its key, or one account it holds (`post.zernio.login_refusal` tells them apart)."""

    provider = "zernio"

    def __init__(self, message: str, login: str = provider) -> None:
        super().__init__(message, login)


class ZernioApiError(RuntimeError):
    """Zernio answered with something other than the success it was asked for: a non-2xx status that refuses no login, or
    a body that is not the JSON the endpoint documents. The message is already scrubbed. A network failure is not this:
    it stays a `requests.RequestException`, because the publish path tells never-sent from maybe-sent by that type.
    `kind` files the failed post, where the raiser knows it."""

    def __init__(self, message: str, kind: ErrorKind | None = None) -> None:
        super().__init__(message)
        self.kind = kind


class YouTubeAuthError(AuthError):
    """Google refused a channel's grant (`invalid_grant`: revoked or expired) or answered 401. The message names the
    command that connects the channel again."""

    provider = "youtube"


class YouTubeApiError(RuntimeError):
    """The YouTube Data API did not do what it was asked, for any reason but the grant. `kind` says whether a retry can
    help. The message names the status and YouTube's reason codes; the response body stays out of it."""

    def __init__(self, message: str, kind: ErrorKind) -> None:
        super().__init__(message)
        self.kind = kind


class PosterConfigError(RuntimeError):
    """A live channel resolves to no real provider, so there is nothing to publish through."""


class NoStatusBackendError(RuntimeError):
    """No provider can answer a status poll: the channel has none."""


class ToolchainMissingError(Exception):
    """A program or a model that the work needs is not there: ffmpeg, yt-dlp, whisper, the face detector. Taking in a
    video ends with it, so that the video stays in the inbox. Later work writes it down on the video or the moment,
    which then waits."""


class RenderRefused(Exception):
    """A clip was not cut (`clip.cutting`). `busy`, another process is cutting it, and `toolchain`, a program, a model
    or the disk is not usable, pass by themselves and cost nothing. `failed` is a try that made no whole clip."""

    def __init__(
        self, kind: Literal["busy", "toolchain", "failed"], reason: str, stderr: str | bytes | None = None
    ) -> None:
        super().__init__(reason)
        said = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr or ""
        self.kind, self.stderr_tail = kind, said[-800:]  # ffmpeg says the cause last


class DownloadError(Exception):
    """yt-dlp ran and brought nothing: the link is dead, blocked or has no such format. The message ends with what it
    said last."""


# What reading a hand-edited control file raises: `Accounts.load`, `Personas.load`.
CONTROL_FILE_ERRORS = (ControlFileError, OSError)
# What changing one raises: the same, or the file's lock being held.
CONTROL_WRITE_ERRORS = (*CONTROL_FILE_ERRORS, LockBusyError)
# What a `Ledger.transaction` raises on its own, before anything its body raises.
LEDGER_ERRORS = (ControlFileError, LockBusyError, sqlite3.Error, OSError)
# What ffmpeg work other than cutting a clip raises: taking frames, shrinking a file, reading a new video.
RENDER_ERRORS = (
    ToolchainMissingError,
    StageBusyError,
    subprocess.SubprocessError,
    OSError,
    ValueError,
)


_SIGNED_Q = re.compile(
    r"([?&](?:X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token|Signature|sig)=)[^&\s\"']+", re.I
)


def scrub_signed(s: str) -> str:
    """Blank the signature in the address of an upload, which is a key of its own that `redact` does not know."""
    return _SIGNED_Q.sub(r"\1<redacted>", s)


def redact(text: str | None, *secrets: str | None, limit: int | None = 200) -> str:
    """Take our keys out of a provider's answer before it is written anywhere: an error page can reflect the request.
    Only then is it cut to length, so that no half of a key is left."""
    out = text or ""
    for s in secrets:
        if s:
            out = out.replace(s, "***")
    return out[:limit]


def reason(exc: Exception) -> str:
    """An error in one line for the operator. pydantic's many lines become the number of errors and the first of them."""
    if isinstance(exc, ValidationError):
        first = exc.errors()[0]
        loc = ".".join(str(x) for x in first["loc"]) or "?"
        return f"{exc.error_count()} validation error(s): {loc} — {first['msg']}"
    msg = str(exc)
    for prefix in ("ToolchainMissingError: ", "DownloadError: ", "AuthError: "):
        if msg.startswith(prefix):
            msg = msg[len(prefix) :]
            break
    return msg
