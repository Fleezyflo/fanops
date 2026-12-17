import json
import pytest
from fanops.config import Config
from fanops.responder import get_responder, LlmResponder

def _pass(cfg, model):
    """One run pass. A responder does not call a request again after its attempt failed, and production builds
    one per pass (cli_run.cmd_run_pass), so each tick of a ceiling test is a fresh responder."""
    return LlmResponder(cfg, model=model).answer_pending(cfg)

def test_get_responder_is_always_llm(tmp_path, monkeypatch):
    # Gates are answered ONLY by the LLM (the no-op ManualResponder was retired): empty/unset OR the
    # literal 'llm' both resolve to the WORKING LlmResponder — there is no other responder to pick.
    cfg = Config(root=tmp_path)
    monkeypatch.delenv("FANOPS_RESPONDER", raising=False)
    assert isinstance(get_responder(cfg), LlmResponder)
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    assert isinstance(get_responder(cfg), LlmResponder)


def test_get_responder_hard_refuses_unknown(tmp_path, monkeypatch):
    # There is no manual mode to fall back to, so a bad FANOPS_RESPONDER must fail LOUDLY at the answer-path
    # chokepoint (get_responder reads responder_mode) rather than silently degrading to a no-op.
    cfg = Config(root=tmp_path)
    for bad in ("manual", "bogus"):
        monkeypatch.setenv("FANOPS_RESPONDER", bad)
        with pytest.raises(ValueError):
            get_responder(cfg)

def test_responder_screens_text_once(tmp_path, monkeypatch):
    # MOL-166: model-authored text is screened ONCE at the responder boundary — em-dashes never land on disk.
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    from fanops.agentstep import write_request, response_path
    from fanops.responder import LlmResponder
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 20.0,
                           "transcript": [{"start": 14, "end": 18, "text": "they slept on me"}],
                           "signal_peaks": []})
    def fake_model(kind, payload):
        return {"source_id": payload["source_id"],
                "picks": [{"start": 14.0, "end": 18.0, "reason": "punchline — then the beat drops",
                           "transcript_excerpt": "they slept on me"}]}
    n = LlmResponder(cfg, model=fake_model).answer_pending(cfg)
    assert n == 1
    data = json.loads(response_path(cfg, "moments", "src_1").read_text())
    assert "—" not in data["picks"][0]["reason"]
    assert "punchline" in data["picks"][0]["reason"]

def test_llm_responder_writes_valid_response(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    from fanops.agentstep import write_request, response_path
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 20.0,
                           "transcript": [{"start": 14, "end": 18, "text": "they slept on me"}],
                           "signal_peaks": []})
    def fake_model(kind, payload):
        return {"source_id": payload["source_id"],
                "picks": [{"start": 14.0, "end": 18.0, "reason": "punchline",
                           "transcript_excerpt": "they slept on me"}]}
    from fanops.responder import LlmResponder
    n = LlmResponder(cfg, model=fake_model).answer_pending(cfg)
    assert n == 1
    data = json.loads(response_path(cfg, "moments", "src_1").read_text())
    assert data["picks"][0]["reason"] == "punchline" and "request_id" in data

def test_llm_responder_invalid_output_leaves_gate_pending_not_raise(tmp_path, monkeypatch):
    # NEW contract (audit N1 + decision a): a present-but-invalid model response must NOT raise.
    # It logs and leaves the gate pending (no response file), so the tick survives.
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    from fanops.agentstep import write_request, response_path
    from fanops.responder import LlmResponder
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 10.0, "transcript": [],
                           "signal_peaks": [], "language": "en", "guidance": ""})
    # model returns a pick missing the required `reason` -> pydantic rejects
    r = LlmResponder(cfg, model=lambda kind, payload: {"picks": [{"start": 1.0, "end": 4.0}]})
    n = r.answer_pending(cfg)                         # must NOT raise
    assert n == 0
    assert not response_path(cfg, "moments", "src_1").exists()   # gate stays pending


def _seed_moment_request(cfg, key="s1"):
    from fanops.agentstep import write_request
    write_request(cfg, kind="moments", key=key,
                  payload={"source_id": key, "duration": 10.0, "transcript": [], "signal_peaks": [],
                           "language": "en", "guidance": ""})

def test_responder_quarantines_one_bad_request_and_answers_the_rest(tmp_path, monkeypatch):
    # H2 / decision b: one request whose model call raises must NOT halt the others.
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_moment_request(cfg, "good")
    _seed_moment_request(cfg, "bad")
    def model(kind, payload):
        if payload["source_id"] == "bad":
            raise RuntimeError("transient LLM 500")
        return {"picks": [{"start": 1.0, "end": 4.0, "reason": "r"}]}
    from fanops.responder import LlmResponder
    from fanops.agentstep import response_path
    r = LlmResponder(cfg, model=model)
    n = r.answer_pending(cfg)
    assert n == 1                                  # good answered, bad quarantined
    assert response_path(cfg, "moments", "good").exists()
    assert not response_path(cfg, "moments", "bad").exists()   # bad gate left pending

def test_responder_toolchain_missing_is_quarantined_not_crash(tmp_path, monkeypatch):
    # decision b: if `claude` is absent, ToolchainMissingError for one gate must be caught per-request
    # (logged, gate stays pending), NOT crash the whole tick.
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_moment_request(cfg, "s1")
    from fanops.errors import ToolchainMissingError
    from fanops.responder import LlmResponder
    from fanops.agentstep import response_path
    def absent(kind, payload):
        raise ToolchainMissingError("claude not found on PATH")
    r = LlmResponder(cfg, model=absent)
    n = r.answer_pending(cfg)                       # must NOT raise
    assert n == 0
    assert not response_path(cfg, "moments", "s1").exists()

def test_responder_forces_gate_source_id_over_model_value(tmp_path, monkeypatch):
    # Issue A: the GATE is authoritative for source_id. The claude -p schema marks source_id required,
    # so the model returns one; a hallucinated/mismatched model source_id must NOT win — the gate's
    # source_id (the real lineage parent) must be what lands on disk.
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    from fanops.agentstep import write_request, response_path
    from fanops.responder import LlmResponder
    import json as J
    write_request(cfg, kind="moments", key="real_src",
                  payload={"source_id": "real_src", "duration": 10.0, "transcript": [],
                           "signal_peaks": [], "language": "en", "guidance": ""})
    # model HALLUCINATES a different source_id
    r = LlmResponder(cfg, model=lambda kind, payload: {
        "source_id": "HALLUCINATED_WRONG",
        "picks": [{"start": 1.0, "end": 4.0, "reason": "r"}]})
    n = r.answer_pending(cfg)
    assert n == 1
    written = J.loads(response_path(cfg, "moments", "real_src").read_text())
    assert written["source_id"] == "real_src"   # the GATE wins, not the model's hallucination


def test_toctou_guard_intact(tmp_path, monkeypatch):
    # MOL-167: the rid_before/rid_after staleness guard is untouched — mid-call re-seed drops the stale answer.
    _assert_toctou_stale_answer_dropped(tmp_path, monkeypatch)

def test_responder_drops_stale_answer_when_gate_reseeded_mid_model_call(tmp_path, monkeypatch):
    _assert_toctou_stale_answer_dropped(tmp_path, monkeypatch)

def _assert_toctou_stale_answer_dropped(tmp_path, monkeypatch):
    # AUDIT A3 (answer-stale TOCTOU): answer_pending reads payload P1 (under rid R1), runs the SLOW
    # model call, then reads the rid. If an overlapping `fanops run` re-seeds the gate (new rid R2 +
    # new payload P2) DURING the model call, the OLD code read R2 AFTER the call and stamped the
    # P1-derived answer with R2 -> read_response's freshness check (R2==R2) PASSED -> the wrong-payload
    # answer was applied as fresh. The fix captures the rid BEFORE the model call and re-verifies it is
    # still latest AFTER; on mismatch it drops the stale answer (gate stays pending for the new request).
    # We model the overlapping re-seed by having the injected model itself re-write the request mid-call.
    from fanops.config import Config
    from fanops.responder import LlmResponder
    from fanops.agentstep import write_request, read_response, latest_request_id
    from fanops.models import MomentDecision
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    write_request(cfg, kind="moments", key="s1",
                  payload={"source_id": "s1", "duration": 10.0, "transcript": [], "signal_peaks": [],
                           "language": "en", "guidance": ""})
    r1 = latest_request_id(cfg, "moments", "s1")

    def reseeding_model(kind, payload):
        # Simulate an overlapping `fanops run` re-seeding the gate DURING the slow model call:
        # a NEW request_id + NEW payload land on disk before this (P1-derived) answer is written.
        write_request(cfg, kind="moments", key="s1",
                      payload={"source_id": "s1", "duration": 99.0, "transcript": [], "signal_peaks": [],
                               "language": "en", "guidance": "RESEEDED"})
        return {"picks": [{"start": 1.0, "end": 4.0, "reason": "from-P1"}]}

    n = LlmResponder(cfg, model=reseeding_model).answer_pending(cfg)
    r2 = latest_request_id(cfg, "moments", "s1")
    assert r2 != r1                                   # the gate WAS re-seeded mid-call
    # The stale (P1-derived) answer must NOT be applied as fresh for the new request R2.
    fresh = read_response(cfg, "moments", "s1", MomentDecision)
    assert fresh is None, "stale P1-derived answer was wrongly accepted as fresh for the re-seeded gate (TOCTOU)"
    # And answer_pending must report it did NOT successfully answer the (now-stale) request.
    assert n == 0


def test_llm_responder_retries_once_on_timeout(tmp_path, monkeypatch):
    # A transient caption-gate timeout (which stranded 2 clips before) is RETRIED once, then succeeds.
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    from fanops.agentstep import write_request, response_path
    from fanops.responder import LlmResponder
    from fanops.llm import LlmTimeoutError
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 20.0,
                           "transcript": [{"start": 14, "end": 18, "text": "x"}], "signal_peaks": []})
    calls = {"n": 0}
    def flaky(kind, payload):
        calls["n"] += 1
        if calls["n"] == 1: raise LlmTimeoutError("claude -p timed out after 300s")
        return {"source_id": payload["source_id"],
                "picks": [{"start": 14.0, "end": 18.0, "reason": "punchline"}]}
    n = LlmResponder(cfg, model=flaky).answer_pending(cfg)
    assert n == 1 and calls["n"] == 2                       # retried once, then answered
    assert response_path(cfg, "moments", "src_1").exists()

def test_llm_responder_double_timeout_leaves_gate_pending_not_raise(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    from fanops.agentstep import write_request, response_path
    from fanops.responder import LlmResponder
    from fanops.llm import LlmTimeoutError
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 20.0, "transcript": [], "signal_peaks": []})
    def always_timeout(kind, payload): raise LlmTimeoutError("timed out")
    n = LlmResponder(cfg, model=always_timeout).answer_pending(cfg)   # must NOT raise
    assert n == 0                                          # not answered
    assert not response_path(cfg, "moments", "src_1").exists()   # gate stays pending (visible via log)

def test_llm_responder_rate_limit_leaves_gate_pending_without_burning_attempts(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    from fanops.agentstep import write_request, response_path, _attempts_path
    from fanops.responder import LlmResponder
    from fanops.llm import LlmRateLimitError
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 20.0, "transcript": [], "signal_peaks": []})
    def rate_limited(kind, payload):
        raise LlmRateLimitError("claude -p rate-limited after retries")
    n = LlmResponder(cfg, model=rate_limited).answer_pending(cfg)
    assert n == 0
    assert not response_path(cfg, "moments", "src_1").exists()
    assert not _attempts_path(cfg, "moments", "src_1").exists()
    assert "rate_limit" in capsys.readouterr().err

# --- M1b: the moment_hooks gate (pass 2 — the frame-seeing hook AUTHOR) -----------------------------
def test_moment_hooks_model_passes_window_frames_as_images(mocker):
    # The whole point of the split: the HOOK pass is a vision call grounded in the PICKED WINDOW's
    # frames. The responder must attach moment_hooks `frames` as images (same plumbing as the pick pass).
    from fanops.responder import _default_claude_model
    spy = mocker.patch("fanops.responder.claude_json_meta", return_value=({"hook": "x"}, None, False))
    _default_claude_model("moment_hooks", {"source_id": "s", "moment_id": "m", "token": "1.00-5.00",
                                           "start": 1.0, "end": 5.0, "frames": ["/k/w0.jpg", "/k/w1.jpg"]})
    assert spy.call_args.kwargs.get("images") == ["/k/w0.jpg", "/k/w1.jpg"]


def test_captions_model_passes_window_frames_as_images(mocker, tmp_path):
    # Captions is a vision gate: this clip's frames go to claude_json_meta as images, with the same
    # keyframe read_root the hook gate uses. An empty frame list stays text-only.
    cfg = Config(root=tmp_path)
    from fanops.responder import _default_claude_model
    spy = mocker.patch("fanops.responder.claude_json_meta", return_value=({"items": []}, None, False))
    frames = ["/k/w0.jpg", "/k/w1.jpg"]
    _default_claude_model("captions", {"clip_id": "c", "start": 1.0, "end": 5.0, "frames": frames}, cfg=cfg)
    assert spy.call_args.kwargs.get("images") == frames
    assert spy.call_args.kwargs.get("read_root") == str(cfg.agent_io / "keyframes")
    _default_claude_model("moment_hooks", {"source_id": "s", "start": 1.0, "end": 5.0, "frames": frames}, cfg=cfg)
    assert spy.call_args.kwargs.get("read_root") == str(cfg.agent_io / "keyframes")
    _default_claude_model("captions", {"clip_id": "c", "frames": []}, cfg=cfg)
    assert not spy.call_args.kwargs.get("images")

def test_moment_hooks_gate_pins_opus(mocker, monkeypatch, tmp_path):
    # The hook author is the CREATIVE vision gate -> opus (the watch-through driver), like the old
    # single-pass moments gate. (The pick pass also stays opus; the cost is owned, see plan D5.)
    monkeypatch.delenv("FANOPS_LLM_MODEL", raising=False)
    cfg = Config(root=tmp_path)
    meta = mocker.patch("fanops.responder.claude_json_meta", return_value=({"hook": "x"}, "claude-opus-4-x", False))
    from fanops.responder import _default_claude_model
    _default_claude_model("moment_hooks", {"source_id": "s", "moment_id": "m", "token": "1.00-5.00",
                                           "start": 1.0, "end": 5.0}, cfg=cfg)
    assert meta.call_args.kwargs["model"] == "opus"

def test_moment_hooks_responder_writes_valid_decision(tmp_path, monkeypatch):
    # End-to-end gate round-trip: a moment_hooks request is answered into a schema-valid
    # MomentHookDecision. Correlation is by the gate KEY (source.token), so NO source_id injection.
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    from fanops.agentstep import write_request, response_path
    from fanops.responder import LlmResponder
    key = "src_1.14.00-21.00"
    write_request(cfg, kind="moment_hooks", key=key,
                  payload={"source_id": "src_1", "moment_id": "m1", "token": "14.00-21.00",
                           "start": 14.0, "end": 21.0, "reason": "punchline",
                           "transcript_excerpt": "they slept on me", "frames": []})
    def fake_model(kind, payload):
        return {"hook": "the line you replay"}
    n = LlmResponder(cfg, model=fake_model).answer_pending(cfg)
    assert n == 1
    data = json.loads(response_path(cfg, "moment_hooks", key).read_text())
    assert data["hook"] == "the line you replay" and "request_id" in data


def test_moment_hooks_frames_unread_leaves_gate_pending(tmp_path, monkeypatch):
    # Unread frames must not write a reason-only hook=; the gate stays pending so the next tick re-runs.
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    from fanops.agentstep import write_request, response_path
    from fanops.responder import LlmResponder
    from fanops.llm import LlmFramesUnreadError
    key = "src_1.14.00-21.00"
    write_request(cfg, kind="moment_hooks", key=key,
                  payload={"source_id": "src_1", "moment_id": "m1", "token": "14.00-21.00",
                           "start": 14.0, "end": 21.0, "reason": "punchline",
                           "transcript_excerpt": "they slept on me", "frames": ["/k/w0.jpg"]})
    def boom(kind, payload):
        raise LlmFramesUnreadError("attached frames unread")
    n = LlmResponder(cfg, model=boom).answer_pending(cfg)
    assert n == 0
    assert not response_path(cfg, "moment_hooks", key).exists()


def test_captions_frames_unread_leaves_gate_pending(tmp_path, monkeypatch):
    # Same as the hook path: unread frames raise and the caption gate stays pending.
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    from fanops.agentstep import write_request, response_path
    from fanops.responder import LlmResponder
    from fanops.llm import LlmFramesUnreadError
    write_request(cfg, kind="captions", key="clip_1",
                  payload={"clip_id": "clip_1", "frames": ["/k/w0.jpg"],
                           "surfaces": [{"surface": "a/instagram", "platform": "instagram"}]})
    def boom(kind, payload):
        raise LlmFramesUnreadError("attached frames unread")
    n = LlmResponder(cfg, model=boom).answer_pending(cfg)
    assert n == 0
    assert not response_path(cfg, "captions", "clip_1").exists()


# ---- AGENT-2: a context-limit failure becomes a LABELLED degraded source, never an infinite-pending wedge ----
def test_context_limit_failure_marks_source_degraded_not_infinite_pending(tmp_path, monkeypatch):
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    from fanops.agentstep import write_request, response_path, _attempts_path
    from fanops.responder import LlmResponder
    from fanops.llm import LlmContextLimitError
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg); led.add_source(Source(id="src_1", source_path="/s.mp4", state=SourceState.signalled)); led.save()
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 99.0, "transcript": [], "signal_peaks": []})
    def boom(kind, payload): raise LlmContextLimitError("claude -p context limit: prompt is too long")
    n = LlmResponder(cfg, model=boom).answer_pending(cfg)
    assert n == 0
    assert not response_path(cfg, "moments", "src_1").exists()        # no answer written
    src = Ledger.load(cfg).sources["src_1"]
    assert src.degraded_reason and "context limit" in src.degraded_reason.lower()   # LABELLED, not silent-pending
    assert src.state != SourceState.error                                 # below ceiling: refuse, not terminate
    assert json.loads(_attempts_path(cfg, "moments", "src_1").read_text())["n"] == 1


def test_context_limit_burns_attempts_to_terminal_moments(tmp_path, monkeypatch):
    # MOL-960: context-limit pending-forever fixed — attempt burn → moments TERMINATE at ceiling.
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.agentstep import response_path, _attempts_path
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.llm import LlmContextLimitError
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    def boom(kind, payload): raise LlmContextLimitError("claude -p context limit: prompt is too long")
    for _ in range(_GATE_DETERMINISTIC_MAX - 1):
        assert _pass(cfg, boom) == 0
        assert Ledger.load(cfg).sources["src_1"].state != SourceState.error
    assert _pass(cfg, boom) == 0
    src = Ledger.load(cfg).sources["src_1"]
    assert src.state == SourceState.error
    assert src.error_reason and "context limit" in src.error_reason.lower()
    assert not _attempts_path(cfg, "moments", "src_1").exists()
    assert not response_path(cfg, "moments", "src_1").exists()


def test_generic_failure_burns_attempts_to_terminal_moments(tmp_path, monkeypatch):
    # MOL-960: repeated bare Exception burns the same shared ceiling (no infinite pending).
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    def boom(kind, payload): raise RuntimeError("cli flaked")
    for _ in range(_GATE_DETERMINISTIC_MAX - 1):
        assert _pass(cfg, boom) == 0
        assert Ledger.load(cfg).sources["src_1"].state != SourceState.error
    assert _pass(cfg, boom) == 0
    src = Ledger.load(cfg).sources["src_1"]
    assert src.state == SourceState.error
    assert src.error_reason and "error" in src.error_reason.lower()


def test_context_limit_ceiling_degrade_clean_on_moment_hooks(tmp_path, monkeypatch):
    # MOL-960: enrichment gate at context-limit ceiling → DEGRADE-clean (hook=None), not SourceState.error.
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.agentstep import response_path
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.llm import LlmContextLimitError
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _led, _mid, key = _seed_picked_moment_for_responder(cfg)
    def boom(kind, payload): raise LlmContextLimitError("context limit")
    for _ in range(_GATE_DETERMINISTIC_MAX):
        assert _pass(cfg, boom) == 0
    src = Ledger.load(cfg).sources["src_1"]
    assert src.state != SourceState.error
    data = json.loads(response_path(cfg, "moment_hooks", key).read_text())
    assert data.get("hook") is None


def test_schema_request_id_gate_populated(tmp_path, monkeypatch):
    # MOL-167: a MomentDecision built WITHOUT request_id/source_id from the model validates; the gate injects both.
    from fanops.models import MomentDecision, MomentPick
    from fanops.agentstep import write_request, response_path, latest_request_id
    from fanops.responder import LlmResponder
    dec = MomentDecision(picks=[MomentPick(start=1.0, end=4.0, reason="r")])
    assert not dec.request_id and not dec.source_id
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 9.0, "transcript": [], "signal_peaks": []})
    rid = latest_request_id(cfg, "moments", "src_1")
    n = LlmResponder(cfg, model=lambda kind, payload: {"picks": [{"start": 0.0, "end": 7.0, "reason": "drop"}]}).answer_pending(cfg)
    assert n == 1
    data = json.loads(response_path(cfg, "moments", "src_1").read_text())
    assert data["request_id"] == rid and data["source_id"] == "src_1"

def test_gate_stamps_authoritative_rid_ignores_model_echo(tmp_path, monkeypatch):
    # MOL-167: no echo-verify — a garbage model request_id is discarded unconditionally.
    from fanops.agentstep import write_request, response_path, latest_request_id
    from fanops.responder import LlmResponder
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 9.0, "transcript": [], "signal_peaks": []})
    rid = latest_request_id(cfg, "moments", "src_1")
    n = LlmResponder(cfg, model=lambda kind, payload: {"request_id": "garbage-rid", "source_id": "wrong",
                "picks": [{"start": 0.0, "end": 7.0, "reason": "drop"}]}).answer_pending(cfg)
    assert n == 1
    data = json.loads(response_path(cfg, "moments", "src_1").read_text())
    assert data["request_id"] == rid and data["source_id"] == "src_1"
    log = cfg.log_path.read_text() if cfg.log_path.exists() else ""
    assert "rid_mismatch" not in log


def test_deterministic_schema_failure_marks_source_degraded_not_silent_pending(tmp_path, monkeypatch):
    # MOL-238 T2.1: inverse of test_llm_responder_invalid_output_leaves_gate_pending_not_raise — one
    # deterministic schema failure (ValidationError, below ceiling) stamps degraded_reason but is NOT terminal.
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    from fanops.agentstep import write_request, response_path
    from fanops.responder import LlmResponder
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg); led.add_source(Source(id="src_1", source_path="/s.mp4", state=SourceState.signalled)); led.save()
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 10.0, "transcript": [], "signal_peaks": []})
    # model returns a pick missing required `reason` -> pydantic raises ValidationError
    def bad_model(kind, payload): return {"picks": [{"start": 1.0, "end": 4.0}]}
    n = LlmResponder(cfg, model=bad_model).answer_pending(cfg)
    assert n == 0
    assert not response_path(cfg, "moments", "src_1").exists()   # gate stays pending
    src = Ledger.load(cfg).sources["src_1"]
    assert src.degraded_reason and "invalid" in src.degraded_reason.lower()   # LABELLED, not silent-pending
    assert src.state != SourceState.error   # pre-terminal: surfaced-but-recoverable, not terminal


def test_llm_schema_error_marks_source_degraded(tmp_path, monkeypatch):
    # MOL-227: an LlmSchemaError in the gate path stamps degraded_reason; gate stays pending.
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    from fanops.agentstep import write_request, response_path
    from fanops.responder import LlmResponder
    from fanops.llm import LlmSchemaError
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg); led.add_source(Source(id="src_1", source_path="/s.mp4", state=SourceState.signalled)); led.save()
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 10.0, "transcript": [], "signal_peaks": []})
    def schema_fail(kind, payload): raise LlmSchemaError("claude -p returned non-JSON envelope")
    n = LlmResponder(cfg, model=schema_fail).answer_pending(cfg)
    assert n == 0
    assert not response_path(cfg, "moments", "src_1").exists()
    src = Ledger.load(cfg).sources["src_1"]
    assert src.degraded_reason and "schema error" in src.degraded_reason.lower()


def test_bare_exception_does_not_stamp_degraded(tmp_path, monkeypatch):
    # MOL-227: a generic Exception caught by the bare except must NOT stamp degraded_reason.
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    from fanops.agentstep import write_request, response_path
    from fanops.responder import LlmResponder
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg); led.add_source(Source(id="src_1", source_path="/s.mp4", state=SourceState.signalled)); led.save()
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 10.0, "transcript": [], "signal_peaks": []})
    def transient(kind, payload): raise RuntimeError("transient LLM 500")
    n = LlmResponder(cfg, model=transient).answer_pending(cfg)
    assert n == 0
    assert not response_path(cfg, "moments", "src_1").exists()
    src = Ledger.load(cfg).sources["src_1"]
    assert not src.degraded_reason


def test_successful_write_clears_attempts(tmp_path, monkeypatch):
    # MOL-236: a successful write_response resets the per-gate attempt counter to zero.
    from fanops.agentstep import write_request, bump_attempts, _attempts_path
    from fanops.responder import LlmResponder
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 20.0,
                           "transcript": [{"start": 14, "end": 18, "text": "x"}], "signal_peaks": []})
    bump_attempts(cfg, "moments", "src_1"); bump_attempts(cfg, "moments", "src_1"); bump_attempts(cfg, "moments", "src_1")
    def ok_model(kind, payload):
        return {"source_id": payload["source_id"],
                "picks": [{"start": 14.0, "end": 18.0, "reason": "punchline"}]}
    n = LlmResponder(cfg, model=ok_model).answer_pending(cfg)
    assert n == 1
    assert not _attempts_path(cfg, "moments", "src_1").exists()
    assert bump_attempts(cfg, "moments", "src_1") == 1   # subsequent failure starts from 1


def _seed_source_and_moments_gate(cfg, key="src_1", state=None):
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    from fanops.agentstep import write_request
    state = state or SourceState.signalled
    led = Ledger.load(cfg); led.add_source(Source(id=key, source_path="/s.mp4", state=state)); led.save()
    write_request(cfg, kind="moments", key=key,
                  payload={"source_id": key, "duration": 10.0, "transcript": [], "signal_peaks": []})


def _bad_pick_model(kind, payload):
    return {"picks": [{"start": 1.0, "end": 4.0}]}   # missing reason -> ValidationError

def test_deterministic_gate_terminates_source_after_ceiling(tmp_path, monkeypatch):
    # MOL-240 T2.2: after _GATE_DETERMINISTIC_MAX deterministic failures, source lands SourceState.error.
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.agentstep import response_path, _attempts_path
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    for tick in range(1, _GATE_DETERMINISTIC_MAX):
        assert _pass(cfg, _bad_pick_model) == 0
        assert not response_path(cfg, "moments", "src_1").exists()
        src = Ledger.load(cfg).sources["src_1"]
        assert src.state != SourceState.error
        assert src.degraded_reason
        if tick < _GATE_DETERMINISTIC_MAX - 1:
            assert json.loads(_attempts_path(cfg, "moments", "src_1").read_text())["n"] == tick
    assert _pass(cfg, _bad_pick_model) == 0
    src = Ledger.load(cfg).sources["src_1"]
    assert src.state == SourceState.error
    assert src.error_reason and "moments" in src.error_reason
    assert not _attempts_path(cfg, "moments", "src_1").exists()
    assert not response_path(cfg, "moments", "src_1").exists()


def test_schema_error_ceiling_terminates_source(tmp_path, monkeypatch):
    # MOL-235: LlmSchemaError escalates identically at the deterministic ceiling.
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.agentstep import response_path
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.llm import LlmSchemaError
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    def schema_fail(kind, payload): raise LlmSchemaError("non-JSON envelope")
    for _ in range(_GATE_DETERMINISTIC_MAX):
        assert _pass(cfg, schema_fail) == 0
        assert not response_path(cfg, "moments", "src_1").exists()
    src = Ledger.load(cfg).sources["src_1"]
    assert src.state == SourceState.error and src.error_reason and "moments" in src.error_reason


def test_double_timeout_escalates_to_ceiling(tmp_path, monkeypatch):
    # H11: two consecutive timeouts in one pass hit deterministic ceiling + error + gate discard.
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.agentstep import pending, request_path, _attempts_path
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.llm import LlmTimeoutError
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    calls = {"n": 0}
    def always_timeout(kind, payload):
        calls["n"] += 1; raise LlmTimeoutError("timed out")
    for _ in range(_GATE_DETERMINISTIC_MAX):
        assert _pass(cfg, always_timeout) == 0
    src = Ledger.load(cfg).sources["src_1"]
    assert src.state == SourceState.error
    assert src.error_reason and "deterministic ceiling" in src.error_reason
    assert pending(cfg, kind="moments") == []
    assert not request_path(cfg, "moments", "src_1").exists()
    assert calls["n"] == _GATE_DETERMINISTIC_MAX * 2   # two model calls per pass
    assert not _attempts_path(cfg, "moments", "src_1").exists()


def test_single_timeout_then_success_unchanged(tmp_path, monkeypatch):
    # H11: first timeout retries once; second call succeeds (retry-once semantics preserved).
    from fanops.agentstep import response_path
    from fanops.responder import LlmResponder
    from fanops.llm import LlmTimeoutError
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    calls = {"n": 0}
    def flaky(kind, payload):
        calls["n"] += 1
        if calls["n"] == 1: raise LlmTimeoutError("timed out")
        return {"source_id": payload["source_id"],
                "picks": [{"start": 1.0, "end": 4.0, "reason": "ok"}]}
    n = LlmResponder(cfg, model=flaky).answer_pending(cfg)
    assert n == 1 and calls["n"] == 2
    assert response_path(cfg, "moments", "src_1").exists()


def test_reseed_resets_deterministic_attempts(tmp_path, monkeypatch):
    # MOL-235: write_request re-seed clears the attempt counter — fresh N attempts for a new question.
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.agentstep import write_request, _attempts_path
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    for _ in range(_GATE_DETERMINISTIC_MAX - 1):
        _pass(cfg, _bad_pick_model)
    assert json.loads(_attempts_path(cfg, "moments", "src_1").read_text())["n"] == _GATE_DETERMINISTIC_MAX - 1
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 99.0, "transcript": [], "signal_peaks": []})
    assert not _attempts_path(cfg, "moments", "src_1").exists()
    _pass(cfg, _bad_pick_model)
    src = Ledger.load(cfg).sources["src_1"]
    assert src.state != SourceState.error
    assert json.loads(_attempts_path(cfg, "moments", "src_1").read_text())["n"] == 1


def test_terminated_gate_source_is_resumable(tmp_path, monkeypatch):
    # MOL-235: ceiling terminal stamp is recoverable via resume_source (MOL-121).
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.pipeline import resume_source
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    for _ in range(_GATE_DETERMINISTIC_MAX):
        _pass(cfg, _bad_pick_model)
    led = Ledger.load(cfg)
    assert led.sources["src_1"].state == SourceState.error
    assert resume_source(led, "src_1") is True
    assert led.sources["src_1"].state == SourceState.catalogued
    assert led.sources["src_1"].error_reason is None


def test_ceiling_never_writes_response(tmp_path, monkeypatch):
    # MOL-235: fail-closed — escalation never writes a *.response.json at any tick.
    from fanops.agentstep import response_path
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    for _ in range(_GATE_DETERMINISTIC_MAX + 2):
        _pass(cfg, _bad_pick_model)
        assert not response_path(cfg, "moments", "src_1").exists()


def test_degraded_and_terminal_gate_surface_to_operator(tmp_path, monkeypatch, capsys):
    # MOL-245 T2.4: degraded (pre-terminal) in digest subsection; ceiling-terminal in status + digest
    # Failures + Studio Run recoverable list.
    from fanops.cli import main
    from fanops.digest import render_digest
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.studio import views
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    monkeypatch.chdir(tmp_path)
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg, key="gate_src")
    assert _pass(cfg, _bad_pick_model) == 0
    src = Ledger.load(cfg).sources["gate_src"]
    assert src.degraded_reason and src.state != SourceState.error
    md = render_digest(Ledger.load(cfg), cfg)
    deg = md.split("## Degraded (pre-terminal)")[1].split("##")[0]
    assert "gate_src" in deg and "schema invalid" in deg
    for _ in range(_GATE_DETERMINISTIC_MAX - 1):
        _pass(cfg, _bad_pick_model)
    src = Ledger.load(cfg).sources["gate_src"]
    assert src.state == SourceState.error and src.error_reason
    rc = main(["status"])
    out = capsys.readouterr().out
    assert rc == 0 and "sources_error=1" in out
    md = render_digest(Ledger.load(cfg), cfg)
    fail = md.split("## Failures")[1].split("##")[0]
    assert "gate_src" in fail and "moments" in fail
    if "## Degraded (pre-terminal)" in md:
        assert "gate_src" not in md.split("## Degraded (pre-terminal)")[1].split("##")[0]
    errored = views.pipeline_status(cfg)["errored"]
    assert any(row["id"] == "gate_src" and "moments" in (row.get("error_reason") or "") for row in errored)


def test_context_limit_marks_source_degraded_for_captions_gate(tmp_path):
    # context-limit-no-source-mark: a captions gate that hits the LLM context limit must mark its SOURCE
    # degraded (the no-silent-degradation principle), same as the moment gates. Captions key on a CLIP id, so
    # the source is resolved clip->moment->source. Previously captions was skipped (sid=None) -> the stall was
    # invisible in status/digest and the operator had to grep run.log.
    from fanops.responder import LlmResponder
    from fanops.ledger import Ledger
    from fanops.models import Source, Moment, MomentState, Clip, ClipState
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4"))
    led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r",
                          state=MomentState.clipped))
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.queued))
    led.save()
    LlmResponder(cfg)._mark_gate_degraded(
        cfg, "captions", "clip_1", "agent gate captions over context limit: payload too big")
    src = Ledger.load(cfg).sources["src_1"]
    assert src.degraded_reason and "captions" in src.degraded_reason and "context limit" in src.degraded_reason


# --- toolchain error gate behaviour (LlmToolchainError as deterministic, fail-open for enrichment gates) ---

def _seed_picked_moment_for_responder(cfg, source_id="src_1", token="10.00-28.00"):
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState, Moment, MomentState
    from fanops.agentstep import write_request
    from fanops.ids import child_id
    led = Ledger.load(cfg)
    led.add_source(Source(id=source_id, source_path="/s.mp4", state=SourceState.picks_decided))
    mid = child_id("moment", source_id, token)
    led.add_moment(Moment(id=mid, parent_id=source_id, content_token=token,
                          start=10.0, end=28.0, reason="r", state=MomentState.picked))
    led.save()
    key = f"{source_id}.{token}"
    write_request(cfg, kind="moment_hooks", key=key, payload={
        "source_id": source_id, "moment_id": mid, "token": token,
        "start": 10.0, "end": 28.0, "reason": "r",
        "transcript_excerpt": "", "frames": [], "signal_peaks": [], "language": "en"})
    return led, mid, key


def _seed_captions_gate_for_responder(cfg):
    from fanops.ledger import Ledger
    from fanops.models import Source, Moment, MomentState, Clip, ClipState
    from fanops.agentstep import write_request
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r",
                          state=MomentState.clipped))
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.captions_requested))
    led.save()
    write_request(cfg, kind="captions", key="clip_1", payload={
        "clip_id": "clip_1", "transcript_excerpt": "", "language": "en", "guidance": "",
        "surfaces": [{"surface": "a/instagram", "platform": "instagram"}]})
    return led


def test_toolchain_error_ceiling_terminates_moments_source(tmp_path, monkeypatch):
    # Test 3: moments gate ceiling with LlmToolchainError -> SourceState.error (unchanged behavior)
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    from fanops.agentstep import write_request
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.llm import LlmToolchainError
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg); led.add_source(Source(id="src_1", source_path="/s.mp4", state=SourceState.signalled)); led.save()
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 10.0, "transcript": [], "signal_peaks": []})
    def toolchain_fail(kind, payload): raise LlmToolchainError("unknown option --json-schema")
    for _ in range(_GATE_DETERMINISTIC_MAX):
        assert _pass(cfg, toolchain_fail) == 0
    src = Ledger.load(cfg).sources["src_1"]
    assert src.state is SourceState.error and src.error_reason and "moments" in src.error_reason


def test_toolchain_error_ceiling_moment_hooks_writes_clean_response(tmp_path, monkeypatch):
    # Test 1 (part a): after _GATE_DETERMINISTIC_MAX toolchain failures on moment_hooks, gate has clean
    # response (hook=None) — NOT SourceState.error. Enrichment gates fail open, not terminal.
    # Wave 7: empty-success stamps Source.degraded_reason (fail-open clean), not silent health.
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.llm import LlmToolchainError
    from fanops.agentstep import response_path
    from fanops.models import SourceState
    from fanops.ledger import Ledger
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    led, mid, key = _seed_picked_moment_for_responder(cfg)
    def toolchain_fail(kind, payload): raise LlmToolchainError("unknown option --json-schema")
    for _ in range(_GATE_DETERMINISTIC_MAX):
        assert _pass(cfg, toolchain_fail) == 0
    src = Ledger.load(cfg).sources["src_1"]
    assert src.state is not SourceState.error
    assert src.degraded_reason and "fail-open clean" in src.degraded_reason
    assert "moment_hooks" in src.degraded_reason
    rp = response_path(cfg, "moment_hooks", key)
    assert rp.exists()
    data = json.loads(rp.read_text())
    assert data.get("hook") is None


def test_toolchain_error_moment_hooks_ceiling_ingests_decided(tmp_path, monkeypatch):
    # Test 1 (part b): after ceiling, ingest_moment_hooks promotes moment to decided (hook=None)
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.llm import LlmToolchainError
    from fanops.models import MomentState, SourceState
    from fanops.moments import ingest_moment_hooks
    from fanops.ledger import Ledger
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    led, mid, key = _seed_picked_moment_for_responder(cfg)
    def toolchain_fail(kind, payload): raise LlmToolchainError("unknown option --json-schema")
    for _ in range(_GATE_DETERMINISTIC_MAX):
        _pass(cfg, toolchain_fail)
    led = Ledger.load(cfg)
    led = ingest_moment_hooks(led, cfg, "src_1")
    m = led.moments[mid]
    assert m.state is MomentState.decided and m.hook is None
    assert led.sources["src_1"].state is SourceState.moments_decided
    assert led.sources["src_1"].state is not SourceState.error
    assert led.sources["src_1"].degraded_reason and "fail-open clean" in led.sources["src_1"].degraded_reason


def test_toolchain_error_ceiling_captions_writes_empty_response(tmp_path, monkeypatch):
    # Test 2 (part a): captions gate ceiling with toolchain error writes clean items=[] response.
    # Wave 7: empty-success stamps Source.degraded_reason (fail-open clean) on the owning source.
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.llm import LlmToolchainError
    from fanops.agentstep import response_path
    from fanops.ledger import Ledger
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_captions_gate_for_responder(cfg)
    def toolchain_fail(kind, payload): raise LlmToolchainError("unknown option --json-schema")
    for _ in range(_GATE_DETERMINISTIC_MAX):
        assert _pass(cfg, toolchain_fail) == 0
    src = Ledger.load(cfg).sources["src_1"]
    assert src.degraded_reason and "fail-open clean" in src.degraded_reason
    assert "captions" in src.degraded_reason
    rp = response_path(cfg, "captions", "clip_1")
    assert rp.exists()
    data = json.loads(rp.read_text())
    assert data.get("items") == []


def test_ceiling_discards_gate_pending_empty(tmp_path, monkeypatch):
    # H07: after moments ceiling + successful terminate, pending() is empty (gate files gone).
    from fanops.agentstep import pending, request_path
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    for _ in range(_GATE_DETERMINISTIC_MAX):
        _pass(cfg, _bad_pick_model)
    assert pending(cfg, kind="moments") == []
    assert not request_path(cfg, "moments", "src_1").exists()


def test_pass4_zero_llm_calls_after_ceiling(tmp_path, monkeypatch):
    # H07: pass 4+ after ceiling must not invoke the model (gate discarded, source terminal).
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    calls = {"n": 0}
    def counting_bad(kind, payload):
        calls["n"] += 1; return _bad_pick_model(kind, payload)
    for _ in range(_GATE_DETERMINISTIC_MAX):
        _pass(cfg, counting_bad)
    n_before = calls["n"]
    assert _pass(cfg, counting_bad) == 0
    assert calls["n"] == n_before   # zero new LLM calls on pass 4


def test_ceiling_discard_blocks_auto_resume(tmp_path, monkeypatch):
    # H07: deterministic ceiling error_reason blocks reconcile_source_progress auto-resume.
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.pipeline import reconcile_source_progress
    from fanops.log import get_logger
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    for _ in range(_GATE_DETERMINISTIC_MAX):
        _pass(cfg, _bad_pick_model)
    assert Ledger.load(cfg).sources["src_1"].state is SourceState.error
    with Ledger.transaction(cfg) as led:
        reconcile_source_progress(led, cfg, get_logger(cfg))
    assert Ledger.load(cfg).sources["src_1"].state is SourceState.error


def test_permanent_gate_failure_zero_llm_on_subsequent_run(tmp_path, monkeypatch, mocker):
    # E2E B05: permanent gate failure -> error, pending()==[], zero LLM on subsequent answer pass.
    from fanops.agentstep import pending
    from fanops.responder import _GATE_DETERMINISTIC_MAX, get_responder
    from fanops.models import SourceState
    from fanops.ledger import Ledger
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    for _ in range(_GATE_DETERMINISTIC_MAX):
        _pass(cfg, _bad_pick_model)
    assert Ledger.load(cfg).sources["src_1"].state is SourceState.error
    assert pending(cfg, kind="moments") == []
    invoked = []
    def rec(cmd, **kw):
        invoked.append(cmd)
        raise AssertionError("LLM invoked after ceiling")
    mocker.patch("fanops.llm.subprocess.run", side_effect=rec)
    assert get_responder(cfg).answer_pending(cfg) == 0
    assert invoked == []
    assert pending(cfg, kind="moments") == []


def test_toolchain_error_captions_ceiling_ingests_captioned(tmp_path, monkeypatch):
    # Test 2 (part b): captions fail-open (items=[]) -> ingest HOLDs caption_missing_language.
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.llm import LlmToolchainError
    from fanops.models import ClipState
    from fanops.caption import ingest_captions
    from fanops.ledger import Ledger
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_captions_gate_for_responder(cfg)
    def toolchain_fail(kind, payload): raise LlmToolchainError("unknown option --json-schema")
    for _ in range(_GATE_DETERMINISTIC_MAX):
        _pass(cfg, toolchain_fail)
    led = Ledger.load(cfg)
    led = ingest_captions(led, cfg, "clip_1")
    assert led.clips["clip_1"].state is ClipState.held
    assert "caption_missing_language" in (led.clips["clip_1"].held_reason or "")
    assert led.sources["src_1"].degraded_reason and "fail-open clean" in led.sources["src_1"].degraded_reason


def test_terminate_gate_source_moment_hooks_stamps_degraded(tmp_path, monkeypatch):
    # Wave 7: _terminate_gate_source itself owns the fail-open degraded_reason stamp (not only the caller).
    from fanops.responder import LlmResponder
    from fanops.agentstep import response_path, latest_request_id
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _led, _mid, key = _seed_picked_moment_for_responder(cfg)
    rid = latest_request_id(cfg, "moment_hooks", key)
    LlmResponder(cfg)._terminate_gate_source(cfg, "moment_hooks", key, "unit test ceiling")
    src = Ledger.load(cfg).sources["src_1"]
    assert src.state is not SourceState.error
    assert src.degraded_reason and "fail-open clean" in src.degraded_reason
    assert "moment_hooks" in src.degraded_reason
    data = json.loads(response_path(cfg, "moment_hooks", key).read_text())
    assert data.get("hook") is None and data.get("request_id") == rid


def test_terminate_gate_source_captions_stamps_degraded(tmp_path, monkeypatch):
    # Wave 7: captions clean fail-open stamps owning source degraded_reason + items=[].
    from fanops.responder import LlmResponder
    from fanops.agentstep import response_path, latest_request_id
    from fanops.ledger import Ledger
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_captions_gate_for_responder(cfg)
    rid = latest_request_id(cfg, "captions", "clip_1")
    LlmResponder(cfg)._terminate_gate_source(cfg, "captions", "clip_1", "unit test ceiling")
    src = Ledger.load(cfg).sources["src_1"]
    assert src.degraded_reason and "fail-open clean" in src.degraded_reason
    assert "captions" in src.degraded_reason
    data = json.loads(response_path(cfg, "captions", "clip_1").read_text())
    assert data.get("items") == [] and data.get("request_id") == rid


# --- quota refusals (the 2026-12-17 canary): never the gate's fault, never an attempt ---

def test_quota_refusals_burn_no_attempt_and_never_flip_the_source(tmp_path, mocker, monkeypatch):
    # Negative control for the canary: the LLM refused every call for quota, the refusal was a plain RuntimeError,
    # each tick burned an attempt, and at the ceiling (3) two sources flipped to error. Here three ticks each
    # reach claude (the breaker's window runs out in between) and each is refused: nothing burns, both gates stay
    # pending, the source keeps its state. In a tick the first refusal holds the second gate, which logs nothing.
    import fanops.llm as llm
    from fanops.agentstep import _attempts_path, request_path, response_path, write_request
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from claude_fakes import claude, expire, outcomes
    monkeypatch.setattr("fanops.responder.claude_json_meta", llm.claude_json_meta)   # the real seam
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    write_request(cfg, kind="moments", key="src_1.b",
                  payload={"source_id": "src_1", "duration": 10.0, "transcript": [], "signal_peaks": []})
    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude(spawns, {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    per_tick = []
    for _ in range(3):
        before = len(spawns)
        assert LlmResponder(cfg).answer_pending(cfg) == 0
        per_tick.append(len(spawns) - before)
        expire(cfg)
    assert per_tick == [1, 1, 1]                    # one refused call per tick, never retried; the other gate held
    for key in ("src_1", "src_1.b"):
        assert not _attempts_path(cfg, "moments", key).exists()
        assert request_path(cfg, "moments", key).exists() and not response_path(cfg, "moments", key).exists()
    assert Ledger.load(cfg).sources["src_1"].state is SourceState.signalled
    assert outcomes(cfg, "responder") == ["rate_limit"] * 3
    assert outcomes(cfg, "llm") == ["rate_limit_tripped"] * 3


def test_a_logged_out_claude_burns_no_attempt_and_the_gate_is_answered_once_it_signs_in(tmp_path, mocker,
                                                                                         monkeypatch):
    # Negative control (fails on f12e7ebd, which read "Not logged in" as the gate's toolchain fault: every pass burned
    # an attempt, and at the ceiling the source flipped to error). A login failure is the account's state: across four
    # real run passes nothing burns, the source keeps its state, and the breaker holds every call, so each pass makes
    # one refused call however many rounds it runs. Once claude is signed in again, the next pass's probe clears the
    # breaker and the gate is answered.
    import fanops.llm as llm
    from fanops.agentstep import _attempts_path, pending, response_path
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from claude_fakes import LOGIN_REFUSAL, breaker_file, claude, expire, outcomes
    monkeypatch.setattr("fanops.responder.claude_json_meta", llm.claude_json_meta)   # the real seam
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg, state=SourceState.moments_requested)
    spawns, state = [], {"refuse": True}
    mocker.patch("fanops.llm.subprocess.run",
                 side_effect=claude(spawns, state, reply={"picks": []}, refusal=LOGIN_REFUSAL))

    def claude_calls():
        return sum(1 for cmd in spawns if cmd[0] == "claude")  # the patch is process-wide: count claude's argv only
    for n in range(1, 5):
        rounds, out = _run_pass(cfg, monkeypatch)
        assert rounds > 1 and out.gates_stderr                  # the gate stayed open through every round ...
        assert claude_calls() == n                              # ... one refused call; the breaker held the rest
        assert llm.breaker_hold(cfg) is not None
        assert not _attempts_path(cfg, "moments", "src_1").exists()
        assert Ledger.load(cfg).sources["src_1"].state is SourceState.moments_requested
        expire(cfg)                                             # the window runs out before the next pass
    assert outcomes(cfg, "responder") == ["login_required"] * 4
    assert outcomes(cfg, "llm") == ["login_required_tripped"] * 4
    state["refuse"] = False                                     # the operator signs in again
    rounds, out = _run_pass(cfg, monkeypatch)
    assert claude_calls() == 5 and rounds == 1 and out.gates_stderr is None   # the probe answers the gate ...
    assert response_path(cfg, "moments", "src_1").exists() and pending(cfg, kind="moments") == []
    assert not breaker_file(cfg).exists()                       # ... and clears the breaker
    assert not _attempts_path(cfg, "moments", "src_1").exists()
    # the clear, then the answered call's provenance line
    assert outcomes(cfg, "llm") == ["login_required_tripped"] * 4 + ["login_required_cleared", "call"]


def test_a_rate_limit_on_the_timeout_retry_burns_no_attempt(tmp_path, monkeypatch):
    # The timeout retry runs inside the timeout handler, so a rate limit raised there skipped the rate-limit
    # branch and fell through to the generic one, which burns an attempt.
    from fanops.agentstep import _attempts_path, response_path
    from fanops.llm import LlmRateLimitError, LlmTimeoutError
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    calls = []

    def model(kind, payload):
        calls.append(kind)
        raise LlmTimeoutError("timed out") if len(calls) == 1 else LlmRateLimitError("claude rate-limited")
    assert LlmResponder(cfg, model=model).answer_pending(cfg) == 0
    assert len(calls) == 2
    assert not _attempts_path(cfg, "moments", "src_1").exists()
    assert not response_path(cfg, "moments", "src_1").exists()


def test_a_schema_error_still_burns_an_attempt(tmp_path, mocker, monkeypatch):
    # Positive control: only a rate or quota refusal is exempt. claude answering garbage is an attempt as before.
    import fanops.llm as llm
    from fanops.agentstep import _attempts_path
    monkeypatch.setattr("fanops.responder.claude_json_meta", llm.claude_json_meta)
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg)
    mocker.patch("fanops.llm.subprocess.run",
                 return_value=type("R", (), {"returncode": 0, "stdout": "not json at all", "stderr": ""})())
    assert LlmResponder(cfg).answer_pending(cfg) == 0
    assert _attempts_path(cfg, "moments", "src_1").exists()


# --- a failing gate is tried once per run pass; a flip discards every moments gate of its source (2026-12-17) ---

def _run_pass(cfg, monkeypatch):
    """One real cli_run.cmd_run_pass whose advance only reports the gates still pending, so the pass keeps
    making respond->advance rounds while a gate stays open. Returns (rounds, outcome)."""
    from fanops import cli, cli_run
    from fanops.agentstep import pending
    from fanops.pipeline import GATE_KINDS
    rounds = []

    def advance(c, *, base_time):
        rounds.append(base_time)
        return {"awaiting": {k: len(pending(c, kind=k)) for k in GATE_KINDS}}
    monkeypatch.setattr(cli, "advance", advance)
    out = cli_run.cmd_run_pass(cfg, "2026-12-17T00:00:00Z")
    assert out.status is not None, out.halt_stderr
    return len(rounds), out


def _seed_account_gates(cfg, sid, handles, **source):
    """A source waiting on one moments gate per targeted account, keyed {source_id}.{handle} as
    moments.request_moments writes them."""
    from fanops.agentstep import write_request
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    led = Ledger.load(cfg)
    led.add_source(Source(id=sid, **{"source_path": "/s.mp4", "state": SourceState.moments_requested, **source}))
    led.save()
    for h in handles:
        write_request(cfg, kind="moments", key=f"{sid}.{h}",
                      payload={"source_id": sid, "handle": h, "duration": 10.0, "transcript": [], "signal_peaks": []})


def _schema_fail(kind, payload):
    from fanops.llm import LlmSchemaError
    raise LlmSchemaError("claude output could not parse as stream-json (no result line)")


def test_a_failing_gate_is_called_once_per_run_pass_and_flips_on_the_third(tmp_path, mocker, monkeypatch):
    # Negative control for canary u5 (fails on b7fefbd2): cmd_run_pass makes up to ten respond->advance rounds
    # and built a responder each round, so a gate whose LLM answer was not JSON was called every round and hit
    # the attempt ceiling inside one pass. Now the pass calls it once however many rounds run, so the ceiling
    # takes three passes (three ticks) and a transient failure has time to clear.
    import fanops.llm as llm
    from fanops.agentstep import _attempts_path, pending
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from claude_fakes import garbage
    monkeypatch.setattr("fanops.responder.claude_json_meta", llm.claude_json_meta)   # the real seam
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg, state=SourceState.moments_requested)
    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=garbage(spawns))

    def claude_calls():
        return sum(1 for cmd in spawns if cmd[0] == "claude")  # the patch is process-wide: count claude's argv only
    for n in range(1, _GATE_DETERMINISTIC_MAX):
        rounds, out = _run_pass(cfg, monkeypatch)
        assert rounds > 1 and out.gates_stderr                  # the gate stayed open through every round
        assert claude_calls() == n                              # ...and claude was called once in the pass
        assert json.loads(_attempts_path(cfg, "moments", "src_1").read_text())["n"] == n
        assert Ledger.load(cfg).sources["src_1"].state is SourceState.moments_requested
    rounds, out = _run_pass(cfg, monkeypatch)
    assert claude_calls() == _GATE_DETERMINISTIC_MAX and rounds == 1 and out.gates_stderr is None
    src = Ledger.load(cfg).sources["src_1"]
    assert src.state is SourceState.error and "deterministic ceiling" in src.error_reason
    assert pending(cfg, kind="moments") == [] and not _attempts_path(cfg, "moments", "src_1").exists()


def test_the_flip_discards_every_accounts_moments_gate_of_its_source(tmp_path, monkeypatch):
    # Negative control for canary u5b (fails on b7fefbd2): a source waits on one moments gate per targeted
    # account. The flip discarded only the gate that hit the ceiling; its siblings stayed pending, were called
    # again for an errored source, and each had its counter reset at its own ceiling. Now the flip discards them
    # all: the flipping pass calls the source once, the next pass not at all, and nothing is left behind.
    from fanops import cli
    from fanops.agentstep import _attempts_path, pending, request_path, response_path
    from fanops.ledger import Ledger
    from fanops.models import SourceState
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    cfg = Config(root=tmp_path)
    handles = ("a", "b", "c")
    _seed_account_gates(cfg, "src_1", handles)
    calls = []

    def model(kind, payload):
        calls.append(payload["handle"])
        _schema_fail(kind, payload)
    monkeypatch.setattr(cli, "get_responder", lambda c: LlmResponder(c, model=model))
    for _ in range(_GATE_DETERMINISTIC_MAX - 1):
        _run_pass(cfg, monkeypatch)
    assert sorted(calls) == sorted(handles * (_GATE_DETERMINISTIC_MAX - 1))   # every account, once a pass
    calls.clear()
    _run_pass(cfg, monkeypatch)                                 # the first gate's last attempt flips the source
    assert calls == ["a"]                                       # no call for the source after the flip
    assert Ledger.load(cfg).sources["src_1"].state is SourceState.error
    for h in handles:                                           # every account's gate is gone, counter included
        key = f"src_1.{h}"
        assert not request_path(cfg, "moments", key).exists() and not response_path(cfg, "moments", key).exists()
        assert not _attempts_path(cfg, "moments", key).exists()
    assert pending(cfg, kind="moments") == []
    _run_pass(cfg, monkeypatch)
    assert calls == ["a"]                                       # the next pass calls nothing either


def test_a_ceiling_flipped_source_is_never_reopened_automatically(tmp_path):
    # Guard, not a negative control: it passes on b7fefbd2 too. MOL-813 leaves a source its moments gate flipped
    # at the ceiling for the operator (`retry-source`). Canary u5's producer logged `warm_resume
    # resume_at=signalled` for such sources every round, but that warm-up runs on a private ledger it never
    # saves. Pin it with warm artifacts on disk, so a resume WOULD start at signalled: tick after tick, neither
    # the producer nor reconcile_source_progress reopens the source or re-requests its moments.
    from fanops.agentstep import pending
    from fanops.artifacts import infer_resume_stage
    from fanops.ledger import Ledger
    from fanops.log import get_logger
    from fanops.models import SourceState
    from fanops.pipeline import reconcile_source_progress
    from fanops.produce import run_all
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    from fanops.signals import _SIDECAR_V
    from claude_fakes import outcomes
    from tests.fixtures.speech_segments import talk_seg
    cfg = Config(root=tmp_path)
    video = tmp_path / "vid.mp4"
    video.write_bytes(b"V")
    seg = talk_seg("they slept on me", start=0, end=1)
    (cfg.agent_io / "transcripts").mkdir(parents=True)
    (cfg.agent_io / "transcripts" / "vid.json").write_text(json.dumps({"language": "en", "segments": [seg]}))
    (cfg.agent_io / "signals").mkdir(parents=True)
    (cfg.agent_io / "signals" / "src_1.json").write_text(json.dumps({"v": _SIDECAR_V, "peaks": [], "duration": 10.0}))
    _seed_account_gates(cfg, "src_1", ("a",), source_path=str(video), transcript=[seg], language="en",
                        meta={"transcribed": True})
    for _ in range(_GATE_DETERMINISTIC_MAX):
        _pass(cfg, _schema_fail)
    led = Ledger.load(cfg)
    assert led.sources["src_1"].state is SourceState.error
    assert infer_resume_stage(cfg, led, "src_1") == "signalled"   # a resume would start at signalled: the guard bites
    log = get_logger(cfg)
    for _ in range(3):                                            # three ticks
        run_all(cfg, set(), log)                                  # the producer's warm-resume
        with Ledger.transaction(cfg) as led:
            reconcile_source_progress(led, cfg, log)              # the auto-resume at advance's transaction entry
        src = Ledger.load(cfg).sources["src_1"]
        assert src.state is SourceState.error and "deterministic ceiling" in src.error_reason
        assert pending(cfg, kind="moments") == []
    assert outcomes(cfg, "produce").count("warm_resume") == 3     # the producer warmed it every tick, as in u5
    assert "auto_resume" not in outcomes(cfg, "pipeline")


def test_a_gate_that_failed_once_is_answered_on_the_next_pass(tmp_path, monkeypatch):
    # Positive control: a failed attempt costs the gate the rest of its pass and nothing more. The next pass calls
    # it again, it answers, its counter clears, and nothing is left awaiting.
    from fanops import cli
    from fanops.agentstep import _attempts_path, pending, read_response
    from fanops.models import MomentDecision, SourceState
    cfg = Config(root=tmp_path)
    _seed_source_and_moments_gate(cfg, state=SourceState.moments_requested)
    calls = []

    def flaky(kind, payload):
        calls.append(kind)
        if len(calls) == 1:
            _schema_fail(kind, payload)
        return {"picks": [{"start": 1.0, "end": 4.0, "reason": "punchline"}]}
    monkeypatch.setattr(cli, "get_responder", lambda c: LlmResponder(c, model=flaky))
    rounds, out = _run_pass(cfg, monkeypatch)
    assert rounds > 1 and out.gates_stderr and calls == ["moments"]
    assert json.loads(_attempts_path(cfg, "moments", "src_1").read_text())["n"] == 1
    rounds, out = _run_pass(cfg, monkeypatch)
    assert rounds == 1 and out.gates_stderr is None and calls == ["moments", "moments"]
    ans = read_response(cfg, "moments", "src_1", MomentDecision)
    assert ans is not None and ans.source_id == "src_1" and [p.reason for p in ans.picks] == ["punchline"]
    assert not _attempts_path(cfg, "moments", "src_1").exists() and pending(cfg, kind="moments") == []


def test_the_flip_leaves_the_sources_hook_and_caption_gates_to_be_answered(tmp_path, monkeypatch):
    # Positive control: the flip discards the source's moments gates only. Its moment_hooks and captions gates
    # belong to moments it already picked, and the same pass still answers them.
    from fanops import cli
    from fanops.agentstep import bump_attempts, pending, read_response, request_path, write_request
    from fanops.ledger import Ledger
    from fanops.models import (CaptionSet, Clip, ClipState, Moment, MomentHookDecision, MomentState, Source,
                               SourceState)
    from fanops.responder import _GATE_DETERMINISTIC_MAX
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", state=SourceState.moments_requested, language="en"))
    led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="10.00-28.00", start=10.0, end=28.0,
                          reason="r", state=MomentState.picked))
    led.add_moment(Moment(id="mom_2", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r",
                          state=MomentState.clipped))
    led.add_clip(Clip(id="clip_1", parent_id="mom_2", path="/c.mp4", state=ClipState.captions_requested))
    led.save()
    write_request(cfg, kind="moments", key="src_1",
                  payload={"source_id": "src_1", "duration": 10.0, "transcript": [], "signal_peaks": []})
    for _ in range(_GATE_DETERMINISTIC_MAX - 1):
        bump_attempts(cfg, "moments", "src_1")                  # this pass's attempt is its last
    write_request(cfg, kind="moment_hooks", key="src_1.10.00-28.00",
                  payload={"source_id": "src_1", "moment_id": "mom_1", "token": "10.00-28.00",
                           "start": 10.0, "end": 28.0, "frames": []})
    write_request(cfg, kind="captions", key="clip_1",
                  payload={"clip_id": "clip_1", "surfaces": [{"surface": "a/instagram", "platform": "instagram"}]})

    def model(kind, payload):
        if kind == "moments":
            _schema_fail(kind, payload)
        if kind == "moment_hooks":
            return {"hook": "wait for the drop"}
        return {"items": [{"surface": "a/instagram", "caption": "the drop", "language": "en"}]}
    monkeypatch.setattr(cli, "get_responder", lambda c: LlmResponder(c, model=model))
    _run_pass(cfg, monkeypatch)
    assert Ledger.load(cfg).sources["src_1"].state is SourceState.error
    assert not request_path(cfg, "moments", "src_1").exists()
    hook = read_response(cfg, "moment_hooks", "src_1.10.00-28.00", MomentHookDecision)
    cap = read_response(cfg, "captions", "clip_1", CaptionSet)
    assert hook is not None and hook.hook == "wait for the drop"
    assert cap is not None and [i.caption for i in cap.items] == ["the drop"]
    assert pending(cfg, kind="moment_hooks") == [] and pending(cfg, kind="captions") == []
