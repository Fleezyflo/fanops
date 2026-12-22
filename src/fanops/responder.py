# src/fanops/responder.py
"""Autonomous agent-gate answerer (FIX F02/F13 + AUDIT B1/H2/N1). Behind the file contract: reads
pending *.request.json, produces a schema-valid *.response.json. LlmResponder = calls `claude -p`
(via fanops.llm.claude_json_meta) with the committed prompt + the exact pydantic JSON schema, validates
the output, and writes the response. Each request is QUARANTINED (one bad gate logs + stays pending,
never halts the others — mirrors advance()'s per-unit quarantine). Gates are answered ONLY by the LLM:
get_responder() always returns the WORKING llm responder (the no-op ManualResponder was retired)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed

from pydantic import ValidationError

from fanops.agentstep import clear_attempts, latest_request_id, pending, request_path, write_response
from fanops.config import Config
from fanops.control import guidance_sha
from fanops.errors import ToolchainMissingError, fail_open
from fanops.escalation import (
    EscalationPosture,
    decide,
    record_attempt,
)
from fanops.escalation import (
    clear_attempts as esc_clear_attempts,
)
from fanops.gate_keys import gate_source_id as _gate_source_id
from fanops.llm import claude_json_meta
from fanops.llm_errors import (
    LlmAuthError,
    LlmCallHeldError,
    LlmContextLimitError,
    LlmFramesUnreadError,
    LlmRateLimitError,
    LlmSchemaError,
    LlmTimeoutError,
    LlmToolchainError,
)
from fanops.log import get_logger
from fanops.models import CaptionSet, MomentDecision, MomentHookDecision
from fanops.prompts import caption_prompt, moment_hook_prompt, moment_pick_prompt
from fanops.responder_policy import (
    terminate_enrichment_gate_failopen,
    terminate_moments_gate_failclosed,
)


def screen_model_text(obj):
    """MOL-166: ONE text-screen chokepoint — sanitize model-authored strings before *.response.json is written."""
    from fanops.moments import _sanitize_source_title
    from fanops.text import sanitize_generated_text

    if isinstance(obj, MomentDecision):
        picks = [p.model_copy(update={"reason": sanitize_generated_text(p.reason) or ""}) for p in obj.picks]
        st = _sanitize_source_title(obj.source_title) if obj.source_title else None
        return obj.model_copy(update={"picks": picks, "source_title": st})
    if isinstance(obj, MomentHookDecision):
        h = (obj.hook or "").strip()
        hook = sanitize_generated_text(h) if h else None
        return obj.model_copy(update={"hook": hook})
    if isinstance(obj, CaptionSet):
        items = [
            item.model_copy(
                update={
                    "caption": sanitize_generated_text(item.caption) or "",
                    "hashtags": [sanitize_generated_text(t) or "" for t in (item.hashtags or [])],
                }
            )
            for item in obj.items
        ]
        return obj.model_copy(update={"items": items})
    return obj


# Agent gates: `moments` (M1b pass 1 — pick the WINDOWS, sees whole-source frames), `moment_hooks` (pass 2 —
# the vision hook AUTHOR, sees the PICKED WINDOW's frames), and `captions` (sentence + lock tags, sees that
# same window's frames). These gates attach `frames` as images. (The moment_casting per-account SELECTION
# gate was removed in P11/MOL-152.)
_SCHEMA = {"moments": MomentDecision, "moment_hooks": MomentHookDecision, "captions": CaptionSet}
_PROMPT = {"moments": moment_pick_prompt, "moment_hooks": moment_hook_prompt, "captions": caption_prompt}
_VISION_GATES = ("moments", "moment_hooks", "captions")  # gates whose payload MAY carry top-level `frames` to attach


def _default_claude_model(kind: str, payload: dict, *, cfg: Config | None = None, log=None) -> dict:
    """The production model: hand claude -p the committed prompt + the gate's JSON schema, on the model
    cfg.llm_model_for(kind) resolves (the tier is PER-GATE — opus for the creative VISION moments gate,
    sonnet for the mechanical caption gate; claude resolves a tier alias to its current model, so a
    version the vendor retires is never requested, and the provenance line names the model that answered). For
    the VISION gates (`moments` = window picks, `moment_hooks` = the frame-seeing on-screen-hook author,
    `captions` = this clip's window), also hand the relevant frames (top-level `frames`) as images with
    the keyframe `read_root`. Unread frames raise LlmFramesUnreadError and the gate stays pending. When
    cfg is given, emit ONE provenance line per call (the model that ANSWERED, the prompt fingerprint, and
    the brief fingerprint) so every creative output is traceable to the exact model + brief that produced
    it (M1/F10). cfg=None (the legacy test path) keeps the old behavior: no pin, no provenance."""
    schema = _SCHEMA[kind].model_json_schema()
    images = (
        (payload.get("frames") or None) if kind in _VISION_GATES else None
    )  # pick: source stills; hook and caption: this window's stills
    prompt = _PROMPT[kind](payload)
    out, answered, frames_unread = claude_json_meta(
        prompt,
        schema,
        cfg=cfg,
        images=images,
        model=(cfg.llm_model_for(kind) if cfg else None),
        read_root=(str(cfg.agent_io / "keyframes") if images and cfg else None),
    )
    if cfg is not None:
        emit = log or get_logger(cfg)
        uid = str(payload.get("source_id") or payload.get("clip_id") or kind)
        emit(
            "llm",
            uid,
            "call",
            model=answered or cfg.llm_model_for(kind),
            prompt_sha=hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12],
            brief_sha=guidance_sha(cfg),
        )
        if frames_unread:  # AGENT-9: a degraded, text-grounded hook — VISIBLE in run.log
            emit("llm", uid, "frames_unread")
    if kind == "moment_hooks" and frames_unread:  # AGENT-9: STAMP the response so ingest lifts it onto the moment
        out = {**out, "hook_frames_unread": True}  # (MomentHookDecision tolerates the key; default False otherwise)
    return out


class LlmResponder:
    """model(kind, request_payload_dict) -> response_dict. Defaults to `claude -p`; injectable for
    tests so no network/subprocess is needed. ONE responder serves one run pass (cli_run.cmd_run_pass,
    studio actions_run.run_prepare): a request whose attempt failed is not called again by the same
    responder, so a failing gate is tried once per pass however many respond->advance rounds it makes."""

    def __init__(self, cfg: Config, model: Callable[[str, dict], dict] | None = None):
        self.cfg = cfg
        # the default model binds cfg so it resolves cfg.llm_model_for + emits the provenance line; an injected
        # test model keeps the bare (kind, payload) -> dict contract.
        self._model = model or (lambda kind, payload: _default_claude_model(kind, payload, cfg=cfg))
        self._failed_rids: set[str] = set()  # request ids whose attempt failed on this responder (in-process only)

    def _answer_one(self, cfg: Config, kind: str, model_cls, key: str, log) -> bool:
        # One gate's answer (the verbatim body of the old inner loop). Returns True iff a fresh,
        # schema-valid response was written; False on stale-reseed / ValidationError / transient error
        # (gate stays pending, quarantined — never raises). EVERY guard here is per-key local state
        # (rid_before/rid_after, the unique response_path) plus self._failed_rids, a set whose add and `in`
        # are atomic, so the pooled fan-out runs N of these concurrently without a lock.
        rid_before = None  # the request answered here, once its file is read
        try:  # decision (b): quarantine per request
            try:
                data = json.loads(request_path(cfg, kind, key).read_text())
            except FileNotFoundError:  # discarded after answer_pending's snapshot: a sibling's ceiling
                return False  # flipped its source to error (terminate_moments_gate_failclosed)
            rid_before = data["request_id"]  # M23: same atomic read as payload — no TOCTOU between reads
            if rid_before in self._failed_rids:
                return False  # its attempt already failed in this run pass: the next pass retries it
            payload = data
            try:
                out = self._model(kind, payload)
            except LlmTimeoutError:  # transient: retry once; second timeout -> deterministic ceiling
                log("responder", f"{kind}:{key}", "timeout_retry", err="model timed out; retrying once")
                try:
                    out = self._model(kind, payload)
                except LlmTimeoutError as e:
                    self._on_deterministic_fail(cfg, kind, key, rid_before, f"timeout x2 in pass: {e}", log)
                    return False
            except LlmFramesUnreadError as e:
                # Frames were attached but never opened. Reason-only is not a hook — leave pending.
                log("responder", f"{kind}:{key}", "frames_unread", err=str(e)[:160])
                return False
            rid_after = latest_request_id(cfg, kind, key)
            if rid_after is None or rid_after != rid_before:
                log(
                    "responder",
                    f"{kind}:{key}",
                    "stale",
                    err=f"gate re-seeded mid-call ({rid_before}->{rid_after}); dropping stale answer",
                )
                return False  # do not write a stale-payload answer
            out = {**out, "request_id": rid_before}  # gate self-stamps the authoritative rid (== rid_after)
            if kind == "moments":  # MomentDecision.source_id is gate-populated; the GATE wins, not the model
                out["source_id"] = payload.get("source_id")
            obj = model_cls(**out)  # decision (a): validate; ValidationError -> pending + log
            obj = screen_model_text(obj)  # MOL-166: screen model-authored text once at the responder boundary
            write_response(
                cfg, kind, key, obj.model_dump_json(indent=2)
            )  # ATOMIC (audit): no torn-read window for a concurrent reader
            clear_attempts(cfg, kind, key)  # MOL-236: success resets the per-gate attempt counter
            return True
        except (
            LlmRateLimitError
        ) as e:  # the LLM's rate, quota or login, never the gate's: no attempt burns (timeout retry too)
            if not isinstance(e, LlmCallHeldError):  # a held call spawned nothing, and the breaker logged its trip
                log(
                    "responder",
                    f"{kind}:{key}",
                    "login_required" if isinstance(e, LlmAuthError) else "rate_limit",
                    err=str(e)[:160],
                )
            return False
        except LlmContextLimitError as e:  # MOL-960: context-limit burns shared attempts (not infinite-pending)
            log("responder", f"{kind}:{key}", "context_limit", err=str(e)[:160])
            self._on_deterministic_fail(
                cfg,
                kind,
                key,
                rid_before,
                f"agent gate {kind} over context limit: {str(e)[:160]}",
                log,
                failure_class="context_limit",
            )
            return False
        except ValidationError as e:  # present-but-invalid: log "invalid", gate stays pending
            log("responder", f"{kind}:{key}", "invalid", err=str(e)[:160])
            self._on_deterministic_fail(
                cfg, kind, key, rid_before, f"agent gate {kind} schema invalid: {str(e)[:160]}", log
            )
        except LlmSchemaError as e:  # MOL-227: unparseable LLM envelope -> labelled degrade, not transient
            log("responder", f"{kind}:{key}", "schema_error", err=str(e)[:160])
            self._on_deterministic_fail(
                cfg, kind, key, rid_before, f"agent gate {kind} schema error: {str(e)[:160]}", log
            )
        except (LlmToolchainError, ToolchainMissingError) as e:
            log("responder", f"{kind}:{key}", "toolchain_error", err=str(e)[:160])
            self._on_deterministic_fail(
                cfg, kind, key, rid_before, f"agent gate {kind} toolchain error: {str(e)[:160]}", log
            )
        # MOL-960: burn shared attempt ceiling; MOL-227: do NOT stamp degraded on bare Exception
        except Exception as e:  # noqa: BLE001  one source's gate failing must not stop the rest
            get_logger(cfg)("responder", f"{kind}:{key}", "error", err=str(e)[:160])
            if rid_before is not None:
                self._failed_rids.add(rid_before)  # an unreadable request has no id to skip
            n = record_attempt(cfg, kind, key)
            if decide("generic", n) is EscalationPosture.terminate:
                self._terminate_gate_source(cfg, kind, key, f"agent gate {kind} error: {str(e)[:160]}")
                esc_clear_attempts(cfg, kind, key)
        return False

    def _on_deterministic_fail(
        self, cfg: Config, kind: str, key: str, rid: str, reason: str, log, *, failure_class: str = "deterministic"
    ) -> None:
        """Stamp degraded AND burn shared attempts via fanops.escalation. At ceiling → terminal matrix.
        The burned request `rid` is not called again by this responder (one run pass)."""
        self._mark_gate_degraded(cfg, kind, key, reason)
        self._failed_rids.add(rid)
        n = record_attempt(cfg, kind, key)
        if decide(failure_class, n) is EscalationPosture.terminate:
            self._terminate_gate_source(cfg, kind, key, reason)
            esc_clear_attempts(cfg, kind, key)

    def _terminate_gate_source(self, cfg: Config, kind: str, key: str, reason: str) -> None:
        """MOL-235 ceiling: moments gate -> SourceState.error (fail-closed). Enrichment gates
        (moment_hooks, captions) synthesize a clean fail-open response so ingest can proceed.
        Wave 7 empty-success honesty: every clean fail-open stamps Source.degraded_reason via
        _mark_gate_degraded — empty hook/items must not look like a healthy LLM answer."""
        log = get_logger(cfg)
        if kind == "moment_hooks":
            terminate_enrichment_gate_failopen(
                cfg,
                kind,
                key,
                reason,
                empty_response_factory=lambda rid: MomentHookDecision(hook=None, request_id=rid),
                mark_degraded=self._mark_gate_degraded,
                screen_model_text=screen_model_text,
                log=log,
            )
            return
        if kind == "captions":
            terminate_enrichment_gate_failopen(
                cfg,
                kind,
                key,
                reason,
                empty_response_factory=lambda rid: CaptionSet(items=[], request_id=rid),
                mark_degraded=self._mark_gate_degraded,
                screen_model_text=screen_model_text,
                log=log,
            )
            return
        terminate_moments_gate_failclosed(cfg, kind, key, reason)

    def _mark_gate_degraded(self, cfg: Config, kind: str, key: str, reason: str) -> None:
        """AGENT-2: park the wedged gate's source-owner with a VISIBLE degraded_reason so the operator sees WHY
        it stalls (master principle: no silent degradation). Best-effort + a breadcrumb; the gate stays pending
        (operator can shrink the source / re-request) but is now diagnosable."""
        from fanops.ledger import Ledger

        # Secondary write after REFUSE/degrade stamp — fail_open protects ledger I/O only (policy §2.6).
        with (
            fail_open(f"responder.{kind}:{key} mark_degraded secondary write degrade:"),
            Ledger.transaction(cfg) as led,
        ):
            sid = _gate_source_id(led, kind, key)
            src = led.sources.get(sid) if sid else None
            if src is not None:
                led.sources[sid] = src.model_copy(update={"degraded_reason": reason})

    def answer_pending(
        self, cfg: Config, *, kinds: tuple[str, ...] | list[str] | None = None, parallel: bool | None = None
    ) -> int:
        """Answer pending agent gates. `kinds` scopes which gates (default: all). `parallel=True`
        forces a worker pool even when FANOPS_CONCURRENT_SOURCES is off — used by recaption so a
        captions-only backlog does not wait on moments/hooks or run one LLM call at a time.
        `parallel=None` keeps the existing concurrent_sources opt-in (run-loop byte-identical)."""
        log = get_logger(cfg)
        # Snapshot every pending (kind, model_cls, key) BEFORE any work — pending() is a glob over the
        # gate dir, so it MUST be read serially (never inside a worker). The flat list is the same set
        # of work the sequential loop would visit, in the same order.
        allow = set(kinds) if kinds is not None else None
        pairs = [
            (kind, model_cls, key)
            for kind, model_cls in _SCHEMA.items()
            if allow is None or kind in allow
            for key in pending(cfg, kind=kind)
        ]
        use_pool = bool(cfg.concurrent_sources) if parallel is None else bool(parallel)
        if not use_pool:
            # DEFAULT OFF — the byte-identical sequential path: answer each gate one at a time, in
            # _SCHEMA-then-pending order, exactly as before. The pool is NOT constructed.
            return sum(self._answer_one(cfg, kind, model_cls, key, log) for kind, model_cls, key in pairs)
        # ON — fan the gate calls out over a bounded pool. Each (kind, key) is a UNIQUE response_path
        # and the TOCTOU guard is per-key local state, so concurrent writes never collide.
        if not pairs:
            return 0
        with ThreadPoolExecutor(max_workers=cfg.concurrent_workers) as ex:  # bound = rate-limit guardrail for claude -p
            futs = [ex.submit(self._answer_one, cfg, kind, model_cls, key, log) for kind, model_cls, key in pairs]
            return sum(fut.result() for fut in as_completed(futs))


def get_responder(cfg: Config):
    # Gates are answered ONLY by the LLM — there is no other responder.
    return LlmResponder(cfg)  # the WORKING responder (claude -p default)
