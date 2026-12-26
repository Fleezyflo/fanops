"""What can go wrong with a question to claude, by its type, and how its own words tell which it is."""

from __future__ import annotations


class LlmError(RuntimeError):
    """claude ran, and the call failed. Raised itself when none of the others fits."""


class LlmTimeoutError(LlmError):
    """claude did not finish in time."""


class LlmRateLimitError(LlmError):
    """claude refused for its rate or its quota, still after the waits in the call."""


class LlmAuthError(LlmRateLimitError):
    """claude is not signed in on the operator's plan. That is no fault of the question, so it costs it no try, and like
    a used-up quota it holds every call (the breaker in `llm`) until the login is back."""


class LlmCallHeldError(LlmRateLimitError):
    """The breaker held this call, and claude was not started. The breaker has logged why, so a caller logs nothing."""


class LlmContextLimitError(LlmError):
    """The question is too long for the model."""


class LlmSchemaError(LlmError):
    """The answer does not have the shape that was asked for."""


class LlmToolchainError(LlmError):
    """This version of claude does not know an option. Asking again does not help."""


_CONTEXT_LIMIT_MARKERS = (
    "prompt is too long",
    "context length",
    "exceeds the maximum",
    "too many tokens",
    "maximum context",
)
_TOOLCHAIN_MARKERS = (
    "unknown option",
    "unrecognized option",
    "unknown argument",
    "unknown command",
    "usage:",
    "unknown flag",
    "invalid option",
    "invalid flag",
)


def is_context_limit(text: str) -> bool:
    t = (text or "").lower()
    return any(m in t for m in _CONTEXT_LIMIT_MARKERS)


def is_toolchain_error(text: str) -> bool:
    t = (text or "").lower()
    return any(m in t for m in _TOOLCHAIN_MARKERS)
