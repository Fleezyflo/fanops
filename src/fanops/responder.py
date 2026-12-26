# src/fanops/responder.py
"""The one place that answers questions. It asks claude one question after the other, checks each answer and stores it.
A run that brings no usable answer is a failed try: claude broke off, or its answer does not fit the schema or leaves a
channel out. A question that failed is asked again in the next pass, and after three tries (`ATTEMPT_CEILING`) it is given
up: the video of a pick question fails, or keeps the clips it has when it was asked for more, and a hook or caption question
gets an answer marked `gave_up`, which `moments` and `caption` take as final. claude's rate limit, quota and login say nothing
about a question and cost it no try."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection
from typing import Any, NamedTuple

from fanops.agentstep import (
    ATTEMPT_CEILING,
    bump_attempts,
    clear_attempts,
    discard_gates_for,
    gate_source_id,
    latest_request_id,
    pending,
    request_path,
    write_response,
)
from fanops.caption_ingest import unanswered
from fanops.config import Config
from fanops.control import guidance_sha
from fanops.errors import LEDGER_ERRORS
from fanops.ledger import Ledger
from fanops.llm import claude_json_meta
from fanops.llm_errors import LlmAuthError, LlmCallHeldError, LlmRateLimitError, LlmSchemaError
from fanops.log import get_logger
from fanops.models import (
    Answer,
    CaptionRequest,
    CaptionSet,
    MomentDecision,
    MomentHookDecision,
    MomentHookRequest,
    MomentRequest,
    SourceErrorKind,
)
from fanops.moments import asked_for_more, hooks_so_far, nothing_more, sanitize_source_title
from fanops.prompts import moment_hook_prompt, moment_pick_prompt
from fanops.prompts_caption import caption_prompt
from fanops.runner import run_each
from fanops.text import sanitize_generated_text


class Kind(NamedTuple):
    question: type[MomentRequest | MomentHookRequest | CaptionRequest]
    prompt: Callable[[Any], str]
    answer: type[MomentDecision | MomentHookDecision | CaptionSet]


KINDS = {
    "moments": Kind(MomentRequest, moment_pick_prompt, MomentDecision),
    "moment_hooks": Kind(MomentHookRequest, moment_hook_prompt, MomentHookDecision),
    "captions": Kind(CaptionRequest, caption_prompt, CaptionSet),
}


def screen_model_text[T: Answer](answer: T) -> T:
    """Every word of claude's that is stored or shown goes through `sanitize_generated_text`, here and once."""
    if isinstance(answer, MomentDecision):
        picks = [p.model_copy(update={"reason": sanitize_generated_text(p.reason) or ""}) for p in answer.picks]
        return answer.model_copy(update={"picks": picks, "source_title": sanitize_source_title(answer.source_title)})
    if isinstance(answer, MomentHookDecision):
        return answer.model_copy(update={"hook": sanitize_generated_text(answer.hook)})
    if isinstance(answer, CaptionSet):
        items = [i.model_copy(update={"caption": sanitize_generated_text(i.caption) or ""}) for i in answer.items]
        return answer.model_copy(update={"items": items})
    return answer


class LlmResponder:
    """One of these serves one pass, however many rounds it has: a question that failed is not asked again before the next
    pass, so what is only passing has time to pass."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._failed: set[tuple[str, str]] = set()

    def answer_pending(self, *, kinds: Collection[str] | None = None) -> int:
        """Ask the open questions, all of them or those of `kinds`. Returns how many got their answer."""
        answered: list[tuple[str, str]] = []

        def ask(question: tuple[str, str]) -> None:
            if self._ask(*question):
                answered.append(question)

        open_now = [
            (kind, key) for kind in KINDS if kinds is None or kind in kinds for key in pending(self.cfg, kind=kind)
        ]
        run_each(open_now, ask, lambda question, exc: self._no_answer(*question, exc))
        return len(answered)

    def _ask(self, kind: str, key: str) -> bool:
        """Ask one question and store what claude answers. Raises why a try failed. False: nothing was stored, and nothing
        is wrong with the question."""
        cfg, what, path = self.cfg, KINDS[kind], request_path(self.cfg, kind, key)
        if (kind, key) in self._failed or not path.exists():  # its video was given up since the list was made
            return False
        log = get_logger(cfg)
        written = json.loads(path.read_text())
        question = what.question.model_validate(written)
        if isinstance(question, MomentHookRequest):
            question.used_hooks = hooks_so_far(cfg, key.split(".", 1)[0])
        prompt = what.prompt(question)
        said, model = claude_json_meta(
            prompt,
            what.answer.model_json_schema(),
            cfg=cfg,
            images=question.frames or None,
            model=cfg.llm_model_for(kind),
        )
        sha = hashlib.sha256(prompt.encode()).hexdigest()[:12]
        log("llm", f"{kind}:{key}", "call", model=model, prompt_sha=sha, brief_sha=guidance_sha(cfg))
        if latest_request_id(cfg, kind, key) != written["request_id"]:
            log("responder", f"{kind}:{key}", "stale", hint="the question was asked anew while claude answered it")
            return False
        answer = screen_model_text(
            what.answer.model_validate({**said, "request_id": written["request_id"], "gave_up": None})
        )
        if (
            isinstance(question, CaptionRequest)
            and isinstance(answer, CaptionSet)
            and (missing := unanswered(question, answer))
        ):
            raise LlmSchemaError(f"no sentence for {', '.join(missing)}")
        write_response(cfg, kind, key, answer.model_dump_json(indent=2))
        clear_attempts(cfg, kind, key)
        return True

    def _no_answer(self, kind: str, key: str, exc: Exception) -> None:
        """What becomes of a question that claude did not answer."""
        cfg, log, unit = self.cfg, get_logger(self.cfg), f"{kind}:{key}"
        if isinstance(exc, LlmRateLimitError):
            if not isinstance(exc, LlmCallHeldError):  # that one never started claude, and `llm` has logged why
                outcome = "login_required" if isinstance(exc, LlmAuthError) else "rate_limit"
                log("responder", unit, outcome, level="warning", err=str(exc)[:160])
            return
        self._failed.add((kind, key))
        why = f"{type(exc).__name__}: {exc}"[:160]
        tries = bump_attempts(cfg, kind, key, why)
        log("responder", unit, "try_failed", level="warning", tries=tries, err=why)
        if tries < ATTEMPT_CEILING:
            return
        try:
            video = self._give_up(kind, key, why)
        except LEDGER_ERRORS as busy:  # the question stays open, and the next pass comes back to it
            log("responder", unit, "give_up_not_saved", level="warning", err=f"{type(busy).__name__}: {busy}"[:160])
            return
        log("responder", unit, "gave_up", level="error", video=video, reason=why)

    def _give_up(self, kind: str, key: str, why: str) -> str | None:
        """End a question for good. Returns the video it was about."""
        cfg = self.cfg
        if kind != "moments":
            answer = KINDS[kind].answer(request_id=latest_request_id(cfg, kind, key), gave_up=why)
            write_response(cfg, kind, key, answer.model_dump_json(indent=2))
            return gate_source_id(Ledger.load(cfg), kind, key)
        with Ledger.transaction(cfg) as led:
            video = gate_source_id(led, kind, key)
            if video in led.sources:
                reason = f"no usable answer to the pick question in {ATTEMPT_CEILING} tries: {why}"
                if asked_for_more(cfg, key):
                    nothing_more(led, cfg, video, reason)
                else:
                    led.stop_source(cfg, video, SourceErrorKind.refused, reason)
        discard_gates_for(cfg, kind, key.split(".", 1)[0])  # the other accounts' picks from this video too
        return video
