"""What a failed send means: nothing was sent, try again, or a refused login that other posts stand behind too."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping

import requests

from fanops.accounts import load_accounts_safe
from fanops.config import Config
from fanops.errors import AuthError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import ErrorKind, Post, PostState


def channel_of(post: Post) -> str:
    """The channel a post goes to, by the name a refused login gives it (`AuthError.login`)."""
    return f"{post.account}/{post.platform.value}"


def refusal_before(refused: Mapping[str, AuthError], provider: str, post: Post) -> AuthError | None:
    """The refusal this post waits behind, if any: of its provider's key, or of its own channel."""
    return refused.get(provider) or refused.get(channel_of(post))


def log_refused(cfg: Config, stage: str, refusal: AuthError, waiting: int) -> None:
    """One error line for a refused login, with the number of posts that wait behind it."""
    get_logger(cfg)(
        stage,
        refusal.login,
        "auth_refused",
        level="error",
        provider=refusal.provider,
        waiting=waiting,
        err=str(refusal),
    )


def refused_logins(cfg: Config, led: Ledger) -> Counter[str]:
    """What a provider said when it refused a login -> the queued posts that go out once it accepts it again. The posts of
    an account out of use, or of a retired clip, do not."""
    accounts, _ = load_accounts_safe(cfg)
    return Counter(
        p.error_reason
        for p in led.posts_in_state(PostState.queued)
        if p.error_kind is ErrorKind.auth and p.error_reason
        if accounts.non_active_row(p.account) is None and led.can_promote(p)
    )


def is_transient_failure(post: Post) -> bool:
    """A failed post whose cause passes by itself, so it may go out again (the daemon's re-queue, the Studio's retry)."""
    return post.error_kind is ErrorKind.transient


def _is_never_sent_transport(exc: Exception) -> bool:
    """True only when the create POST never established (safe to re-queue).
    `_is_transient_publish_error` cannot carry this: ReadTimeout is transient and maybe-sent."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(exc, requests.exceptions.ConnectionError):
        msg = str(exc).lower()
        return any(
            s in msg
            for s in (
                "connection refused",
                "failed to establish",
                "nameresolution",
                "name resolution",
                "errno 61",
                "errno 111",
                "newconnectionerror",
            )
        )
    return False


def _is_transient_publish_error(exc: Exception) -> bool:
    """True for network/timeout/5xx blips where retrying (or parking needs_reconcile) beats terminal failed.
    Permanent 4xx/auth/validation -> False (retrying won't help). AuthError is never transient."""
    if isinstance(exc, AuthError):
        return False
    if isinstance(exc, requests.exceptions.RequestException):
        return isinstance(
            exc,
            (
                requests.exceptions.ConnectionError,
                requests.exceptions.ConnectTimeout,
                requests.exceptions.Timeout,
                requests.exceptions.ReadTimeout,
            ),
        )
    if isinstance(exc, RuntimeError):
        msg = str(exc)
        lower = msg.lower()
        m = re.search(r"\((\d{3})\)", msg)
        if m:
            code = int(m.group(1))
            if code == 401:
                return False
            if 400 <= code < 500:
                return False
            if 500 <= code < 600:
                return True
        if "upstream request 401" in lower and "timed out" in lower:
            return False
        if any(
            x in lower
            for x in (
                "nameresolution",
                "name resolution",
                "failed to resolve",
                "read timed out",
                "max retries exceeded",
                "connection refused",
                "connection reset",
                "connection aborted",
            )
        ):
            return True
        if "timed out" in lower or "timeout" in lower:
            return True
    return False
