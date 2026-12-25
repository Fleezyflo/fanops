# src/fanops/errors.py
"""Typed errors the CLI can catch to print one clean line instead of a traceback."""

from __future__ import annotations

import re
import sqlite3
import subprocess
from typing import TYPE_CHECKING, ClassVar, Literal

if TYPE_CHECKING:
    from fanops.models import ErrorKind


class ControlFileError(Exception):
    """A control file under 00_control/ (ledger.sqlite, accounts.json) is unreadable — malformed or
    schema-violating content — or missing where it must not be. Message is operator-facing and one-line:
    e.g. 'accounts.json invalid: Expecting property name enclosed in double quotes'."""


class LockBusyError(Exception):
    """The ledger lock is held by another LIVE fanops process (overlapping cron) and did not
    free within the timeout. Operator-facing, one-line. Distinct from a *stale* lock, which the
    flock-based lock self-heals automatically (the kernel releases an flock on process death),
    so this only ever means genuine contention — never an orphan needing manual `rm`."""


class RunBusyError(Exception):
    """The per-workspace run lease (respond→advance converge loop) is held by another LIVE fanops
    driver. Operator-facing, one-line. Distinct from LockBusyError (ledger commit) and StageBusyError
    (slow producer subprocess). Self-healing like the others: orphan lockfiles from kill -9 are inert
    (kernel releases the flock on process death); only a LIVE holder blocks."""


class StageBusyError(Exception):
    """A per-stage producer lock (transcribe / framing / keyframes) is held by another LIVE fanops
    process for the SAME (stage, source_id) and did not free within the timeout. Distinct from
    LockBusyError — that's the ledger lock; this is the SLOW-SUBPROCESS lock that closes the
    'two whisper subprocesses on the same audio' race. Operator-facing, one-line. Self-healing
    like LockBusyError: orphan lockfiles from a kill -9'd producer are inert (the kernel releases
    the flock on process death). The point is the bad path becomes unconstructable — a second
    producer entering the same (stage, key) waits inside the lock, finds the artifact on disk the
    first producer wrote, and short-circuits, never spawning a duplicate subprocess."""


class AuthError(Exception):
    """A provider refused a login. `login` names it: the provider, when its key stands before every channel, or one
    channel, "account/platform". Only the posts behind that login wait. The message says how to repair it. It never holds
    a key, nor the text of an answer, which could reflect one."""

    provider: ClassVar[str]

    def __init__(self, message: str, login: str):
        super().__init__(message)
        self.login = login


class ZernioAuthError(AuthError):
    """Zernio refused its key, or one account it holds (`post.zernio.login_refusal` tells them apart)."""

    provider = "zernio"

    def __init__(self, message: str, login: str = provider):
        super().__init__(message, login)


class ZernioApiError(RuntimeError):
    """Zernio answered with something other than the success it was asked for: a non-2xx status that refuses no login, or
    a body that is not the JSON the endpoint documents. The message is already scrubbed. A network failure is not this:
    it stays a `requests.RequestException`, because the publish path tells never-sent from maybe-sent by that type.
    `kind` files the failed post, where the raiser knows it."""

    def __init__(self, message: str, kind: ErrorKind | None = None):
        super().__init__(message)
        self.kind = kind


class YouTubeAuthError(AuthError):
    """Google refused a channel's grant (`invalid_grant`: revoked or expired) or answered 401. The message names the
    command that connects the channel again."""

    provider = "youtube"


class YouTubeApiError(RuntimeError):
    """The YouTube Data API did not do what it was asked, for any reason but the grant. `kind` says whether a retry can
    help. The message names the status and YouTube's reason codes; the response body stays out of it."""

    def __init__(self, message: str, kind: ErrorKind):
        super().__init__(message)
        self.kind = kind


class PosterConfigError(RuntimeError):
    """A live channel resolves to no real provider, so there is nothing to publish through."""


class NoStatusBackendError(RuntimeError):
    """No provider can answer a status poll: the channel has none."""


class ToolchainMissingError(Exception):
    """A required media binary (ffprobe/ffmpeg/whisper) is absent from PATH at a point where the
    work CANNOT be deferred to a per-unit error state — specifically ingest (`ingest_drops` runs
    OUTSIDE the pipeline's per-unit quarantine, before any Source exists to mark `error`). Treated
    as an operator-facing config error (install ffmpeg), one-line, like ControlFileError: `cli.main`
    catches it -> clean exit 2, never a raw traceback. Downstream of ingest a unit records it and
    waits (`RenderRefused("toolchain")`, SourceState.error). Skipping the drop
    instead of raising would be WORSE (it silently drops a real video and never retries).
    ALSO raised by framing.require_cv2 when smart_framing is ON but OpenCV (the [framing] extra) is
    absent or too old to build the YuNet detector: the render path REFUSES rather than silently
    centre-crop every clip while the operator believes subject-tracking happened. Same operator-facing
    contract (one line: `pip install -e '.[framing]'`, exit 2). Gated on smart_framing, so the OFF
    path and the hermetic unit job (cv2 absent by design) never trigger it."""


class WrongLength(Exception):
    """ffmpeg exited 0, but the picture of the clip it left is not as long as the cut."""

    def __init__(self, expected: float, measured: float) -> None:
        super().__init__(f"{measured:.2f} s instead of {expected:.2f} s")


class RenderRefused(Exception):
    """A clip was not cut (`clip.render_moment`). `busy`, another process is cutting it, and `toolchain`, a program, a model
    or the disk is not usable, pass by themselves and cost nothing. `failed` is a try that made no whole clip."""

    def __init__(
        self, kind: Literal["busy", "toolchain", "failed"], reason: str, stderr: str | bytes | None = None
    ) -> None:
        super().__init__(reason)
        said = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr or ""
        self.kind, self.stderr_tail = kind, said[-800:]  # ffmpeg prints its banner first and the cause last


class DownloadError(Exception):
    """yt-dlp RAN but exited non-zero (dead/geoblocked/format-gone URL, network refusal). Distinct
    from ToolchainMissingError (binary absent from PATH) and subprocess.TimeoutExpired (hung past the
    bound) — here the tool started, failed, and printed a reason on stderr. Raised by ingest's
    download_url so `fanops pull` surfaces ONE operator-actionable line + exit 2 instead of silently
    ingesting an empty inbox and reporting 'pulled -> 0 sources' as if it succeeded (the discarded
    returncode was an audit silent-failure finding). Message carries the stderr tail, truncated."""


class MetaInsightsScopeError(Exception):
    """Leg 2 (Insight): the Meta Graph media-insights read was REFUSED for lack of the
    `instagram_manage_insights` token scope (a permission error, not a transport blip). Deliberately NOT an
    AuthError — a missing INSIGHTS scope holds back no post (publishing uses a different
    Zernio credential entirely). It fails the insights pass CLOSED + LOUD: pull_imported_insights
    catches this, sets the `insights_blocked` breadcrumb (Home strip + imported pull), and every row keeps its
    PRIOR snapshot — there is no silent degrade and never a wrong number written. Granting the one scope is
    the single unblock. Body WITHHELD from the message (the access_token can appear in a Graph error echo)."""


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
    """Blank the credential VALUES in a signed-storage URL, keeping the param NAME as a breadcrumb. redact() knows only
    the secrets it is given, but a presigned uploadUrl carries its OWN upload credential."""
    return _SIGNED_Q.sub(r"\1<redacted>", s)


def redact(text: str | None, *secrets: str | None, limit: int | None = 200) -> str:
    """Scrub secret values (API keys) out of an external response body BEFORE it lands in a ledger
    error_reason / stderr / run.log, THEN truncate. The 401 paths already WITHHOLD the body entirely;
    this defends the NON-401 echoes — a 5xx/429/4xx debug or WAF page can reflect the presented key
    (stage-5 audit follow-up). Redact-then-truncate so a key straddling the cut is still scrubbed."""
    out = text or ""
    for s in secrets:
        if s:
            out = out.replace(s, "***")
    return out[:limit]


def reason(exc: Exception) -> str:
    """Condense a parse/validation or domain error into one operator-readable line.
    json.JSONDecodeError already stringifies tidily; pydantic's ValidationError is
    multi-line and noisy, so we summarize it as 'N validation error(s): <first loc> — <first msg>'.
    Domain errors (ToolchainMissingError, etc.) are already one-line; we strip any
    redundant class name prefix."""
    from pydantic import ValidationError

    if isinstance(exc, ValidationError):
        errs = exc.errors()
        head = errs[0] if errs else {}
        loc = ".".join(str(x) for x in head.get("loc", ())) or "?"
        return f"{len(errs)} validation error(s): {loc} — {head.get('msg', exc)}"
    # Domain errors often have redundant "Error: " prefixes or class names
    msg = str(exc)
    for prefix in ("ToolchainMissingError: ", "DownloadError: ", "AuthError: "):
        if msg.startswith(prefix):
            msg = msg[len(prefix) :]
            break
    return msg
