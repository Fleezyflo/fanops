# tests/test_llm.py
import json
from datetime import timedelta
from types import SimpleNamespace
import pytest
from fanops.llm import claude_json, _claude_strict_schema
from fanops.source_tags_shortlist import shortlist_source_tags
from fanops.tag_line import _judge as _real_judge          # bound before the autouse _hermetic_llm stubs it
from fanops.timeutil import parse_iso
from grok_fakes import QUOTA_MESSAGE, QUOTA_REFUSAL, RPM_REFUSAL, breaker_file, expire, grok, outcomes
from tests.conftest import _GROK_MODELS_STDOUT, _REAL_GROK_MODELS

_SCHEMA = {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]}


@pytest.fixture
def cfg(tmp_path):
    """The root whose rate-limit breaker every call waits on — each test gets its own."""
    from fanops.config import Config
    return Config(root=tmp_path)


def _grok_ok_env(obj, *, num_turns=1, model_key="grok-4.6-build"):
    return {
        "text": json.dumps(obj),
        "stopReason": "end_turn",
        "sessionId": "s",
        "requestId": "r",
        "num_turns": num_turns,
        "structuredOutput": obj,
        "modelUsage": {model_key: {"modelCalls": 1}},
    }


def _json_schema_reject():
    return type("R", (), {"returncode": 1, "stdout": "",
                          "stderr": "error: unknown option '--json-schema'"})()


def test_claude_strict_schema_rewrites_prefix_items():
    # Claude Code ≥2.1 strict --json-schema rejects draft-2020-12 prefixItems (Pydantic tuple fields).
    raw = {
        "type": "array",
        "prefixItems": [{"type": "number"}, {"type": "number"}],
        "minItems": 2,
        "maxItems": 2,
    }
    out = _claude_strict_schema({"properties": {"segments": {"items": raw}}})
    dump = json.dumps(out)
    assert "prefixItems" not in dump
    seg = out["properties"]["segments"]["items"]
    assert seg["items"] == {"type": "number"}
    assert seg["minItems"] == 2 and seg["maxItems"] == 2


def test_claude_strict_schema_clears_moment_decision_prefix_items():
    from fanops.models import MomentDecision
    raw = MomentDecision.model_json_schema()
    assert "prefixItems" in json.dumps(raw)                 # precondition: pydantic still emits it
    assert "prefixItems" not in json.dumps(_claude_strict_schema(raw))


def test_claude_json_sends_strict_schema_without_prefix_items(mocker, cfg):
    from fanops.models import MomentDecision
    class R: returncode = 0; stdout = json.dumps(_grok_ok_env({"picks": []})); stderr = ""
    run = mocker.patch("fanops.llm.subprocess.run", return_value=R())
    claude_json("pick", MomentDecision.model_json_schema(), cfg=cfg)
    cmd = run.call_args[0][0]
    i = cmd.index("--json-schema")
    assert "prefixItems" not in cmd[i + 1]


def test_claude_json_raises_on_nonzero_exit(mocker, cfg):
    class R: returncode = 1; stdout = ""; stderr = "auth failed"
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(RuntimeError, match="grok failed"):
        claude_json("q", _SCHEMA, cfg=cfg)

# --- toolchain error: unknown option / unrecognized option / usage: in body -> LlmToolchainError ---

def test_toolchain_error_on_unknown_option_stderr(mocker, cfg):
    from fanops.llm import LlmToolchainError
    class R: returncode = 1; stdout = ""; stderr = "error: unknown option '--json-schema'"
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmToolchainError):
        claude_json("q", _SCHEMA, cfg=cfg)

def test_toolchain_error_on_unrecognized_option_stdout(mocker, cfg):
    from fanops.llm import LlmToolchainError
    class R: returncode = 1; stdout = "unrecognized option '--json-schema'"; stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmToolchainError):
        claude_json("q", _SCHEMA, cfg=cfg)

def test_toolchain_error_on_usage_output(mocker, cfg):
    from fanops.llm import LlmToolchainError
    class R: returncode = 1; stdout = "Usage: claude [options] [command]\n..."; stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmToolchainError):
        claude_json("q", _SCHEMA, cfg=cfg)

def test_toolchain_error_on_unknown_command(mocker, cfg):
    from fanops.llm import LlmToolchainError
    class R: returncode = 1; stdout = ""; stderr = "unknown command: foo"
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmToolchainError):
        claude_json("q", _SCHEMA, cfg=cfg)

def test_toolchain_error_is_runtime_error_subclass(mocker, cfg):
    # LlmToolchainError subclasses RuntimeError so existing `raises(RuntimeError)` tests stay green
    class R: returncode = 1; stdout = ""; stderr = "unknown argument --json-schema"
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(RuntimeError):
        claude_json("q", _SCHEMA, cfg=cfg)

def test_api_error_still_raises_generic_runtime_not_toolchain(mocker, cfg):
    # An API-level error (e.g. auth failure) must NOT be misclassified as LlmToolchainError
    from fanops.llm import LlmToolchainError
    class R: returncode = 1; stdout = ""; stderr = "API connection failed: 500 Internal Server Error"
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(RuntimeError) as exc_info:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(exc_info.value, LlmToolchainError)

def test_claude_json_raises_on_unparseable_output(mocker, cfg):
    from fanops.llm import LlmSchemaError
    class R: returncode = 0; stdout = "not json at all"; stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmSchemaError, match="could not parse"):
        claude_json("q", _SCHEMA, cfg=cfg)

def test_claude_json_raises_on_non_object_json(mocker, cfg):
    # Valid JSON but not an object (null/array/number/string) must become the typed
    # LlmSchemaError, not a raw AttributeError from env.get(...).
    from fanops.llm import LlmSchemaError
    for stdout in ("null", "[1, 2]", "42", "\"hi\""):
        class R: returncode = 0; stderr = ""
        R.stdout = stdout
        mocker.patch("fanops.llm.subprocess.run", return_value=R())
        with pytest.raises(LlmSchemaError, match="could not parse"):
            claude_json("q", _SCHEMA, cfg=cfg)

def test_claude_json_hard_failure_not_retried(mocker, cfg):
    # a non-rate-limit nonzero exit (e.g. auth) must FAIL FAST — no backoff, no retry.
    class R: returncode = 1; stdout = ""; stderr = "auth failed"
    run = mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(RuntimeError, match="grok failed"):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert run.call_count == 1


# --- MOL-237: _json_candidates + _extract_json_object pure helpers ---

from fanops.llm import _json_candidates, _extract_json_object

class TestJsonCandidates:
    def test_fenced_block_is_first_candidate(self):
        text = 'Here is the result:\n```json\n{"a": 1}\n```\nDone.'
        cands = _json_candidates(text)
        assert cands[0].strip() == '{"a": 1}'

    def test_multiple_fenced_blocks_all_returned(self):
        text = '```json\n{"x": 1}\n```\nand\n```json\n{"y": 2}\n```'
        cands = _json_candidates(text)
        assert len(cands) >= 2
        assert any('"x": 1' in c for c in cands)
        assert any('"y": 2' in c for c in cands)

    def test_bare_brace_object_extracted(self):
        text = 'The answer is {"score": 9, "label": "good"} end.'
        cands = _json_candidates(text)
        assert any('"score": 9' in c for c in cands)

    def test_fenced_blocks_before_bare_braces(self):
        # fenced-block candidates come BEFORE bare-brace candidates
        text = '{"bare": true}\n```json\n{"fenced": true}\n```'
        cands = _json_candidates(text)
        fenced_idx = next(i for i, c in enumerate(cands) if '"fenced"' in c)
        bare_idx = next(i for i, c in enumerate(cands) if '"bare"' in c)
        assert fenced_idx < bare_idx

    def test_empty_text_returns_empty(self):
        assert _json_candidates("") == []
        assert _json_candidates("no braces here") == []

    def test_array_not_included(self):
        # object-only: bare arrays at top level are NOT returned
        cands = _json_candidates("[1, 2, 3]")
        assert all("[" not in c or "{" in c for c in cands)

    def test_nested_braces_balanced(self):
        text = '{"outer": {"inner": 1}}'
        cands = _json_candidates(text)
        assert any('"inner": 1' in c for c in cands)

    def test_fenced_block_without_lang_tag(self):
        # Only ```json tagged fences activate fenced-block extraction;
        # the braces are still reachable via the balanced-brace scan.
        text = '```\n{"x": 1}\n```'
        cands = _json_candidates(text)
        assert any('"x": 1' in c for c in cands)


class TestExtractJsonObject:
    def test_extracts_clean_object(self):
        assert _extract_json_object('{"k": "v"}') == {"k": "v"}

    def test_extracts_object_from_prose(self):
        text = 'Here is the output: {"score": 5, "tag": "good"} thanks.'
        assert _extract_json_object(text) == {"score": 5, "tag": "good"}

    def test_extracts_object_from_fenced_block(self):
        text = 'Result:\n```json\n{"x": 42}\n```\n'
        assert _extract_json_object(text) == {"x": 42}

    def test_returns_none_for_array(self):
        assert _extract_json_object("[1, 2, 3]") is None

    def test_returns_none_for_scalar(self):
        assert _extract_json_object("42") is None
        assert _extract_json_object('"hello"') is None

    def test_returns_none_for_invalid_json(self):
        assert _extract_json_object("not json at all") is None

    def test_returns_none_for_empty_string(self):
        assert _extract_json_object("") is None

    def test_prefers_fenced_over_bare(self):
        # When both a fenced object and a bare object are present,
        # the fenced one (listed first by _json_candidates) is returned.
        text = '{"bare": 1}\n```json\n{"fenced": 2}\n```'
        result = _extract_json_object(text)
        assert result == {"fenced": 2}

    def test_skips_invalid_falls_through_to_valid(self):
        # If the first candidate is invalid JSON, fall through to a valid one.
        text = '```json\nnot-valid\n```\n{"fallback": true}'
        result = _extract_json_object(text)
        assert result == {"fallback": True}

    def test_nested_object(self):
        text = '{"outer": {"inner": [1, 2]}}'
        assert _extract_json_object(text) == {"outer": {"inner": [1, 2]}}


# --- MOL-241: wire JSON-repair into result-resolution tail ---

def test_claude_json_salvages_prose_wrapped_result(mocker, cfg):
    from fanops.llm import LlmSchemaError
    picks = {"picks": [{"id": "m1", "score": 0.9}]}   # missing schema required field "x"
    prose = f'Here are my picks: {json.dumps(picks)}'
    env = _grok_ok_env({"x": 1}); del env["structuredOutput"]; env["text"] = prose
    class R: returncode = 0; stdout = json.dumps(env); stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmSchemaError):
        claude_json("pick moments", _SCHEMA, cfg=cfg)

def test_claude_json_salvage_logs_warning_breadcrumb(mocker, caplog, cfg):
    import logging
    picks = {"x": 7}
    prose = f'prose {json.dumps(picks)}'
    env = _grok_ok_env({"x": 1}); del env["structuredOutput"]; env["text"] = prose
    class R: returncode = 0; stdout = json.dumps(env); stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with caplog.at_level(logging.WARNING, logger="fanops.llm"):
        claude_json("q", _SCHEMA, cfg=cfg)
    salvage = [r for r in caplog.records if "salvaged via JSON-repair" in r.message]
    assert len(salvage) == 1

def test_claude_json_happy_path_no_salvage_warning(mocker, caplog, cfg):
    import logging
    class R: returncode = 0; stdout = json.dumps(_grok_ok_env({"x": 7})); stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with caplog.at_level(logging.WARNING, logger="fanops.llm"):
        assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 7}
    assert not any("salvaged via JSON-repair" in r.message for r in caplog.records)

def test_claude_json_raises_schema_error_when_repair_fails(mocker, cfg):
    from fanops.llm import LlmSchemaError
    env = _grok_ok_env({"x": 1}); del env["structuredOutput"]; env["text"] = "prose with no json object"
    class R: returncode = 0; stdout = json.dumps(env); stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmSchemaError, match="no structuredOutput or JSON text"):
        claude_json("q", _SCHEMA, cfg=cfg)

def test_claude_json_no_finalizer_without_images_even_when_repair_fails(mocker, cfg):
    from fanops.llm import LlmSchemaError
    env = _grok_ok_env({"x": 1}); del env["structuredOutput"]; env["text"] = "prose with no json object"
    run = mocker.patch("fanops.llm.subprocess.run", return_value=type("R", (), {
        "returncode": 0, "stdout": json.dumps(env), "stderr": ""})())
    with pytest.raises(LlmSchemaError):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert run.call_count == 1


# --- MOL-247: _extract_json_object salvages fenced + balanced-brace prose ---

def test_extract_json_object_from_prose():
    expected = {"winner": "clip_a", "score": 0.85}
    fenced = f'Here is my analysis:\n```json\n{json.dumps(expected)}\n```\nThanks.'
    unfenced = f'The result is {json.dumps(expected)} as requested.'
    assert _extract_json_object(fenced) == expected
    assert _extract_json_object(unfenced) == expected


def test_no_json_object_raises_llm_schema_error(mocker, cfg):
    from fanops.llm import LlmSchemaError
    env = _grok_ok_env({"x": 1}); del env["structuredOutput"]; env["text"] = "pure prose with no extractable object"
    class R: returncode = 0; stdout = json.dumps(env); stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmSchemaError, match="no structuredOutput or JSON text"):
        claude_json("q", _SCHEMA, cfg=cfg)


# --- grok transport ---

def test_dispatch_routes_grok(mocker, monkeypatch, cfg):
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    monkeypatch.delenv("FANOPS_LLM_MODEL", raising=False)
    class R: returncode = 0; stdout = json.dumps(_grok_ok_env({"x": 1})); stderr = ""
    run = mocker.patch("fanops.llm.subprocess.run", return_value=R())
    assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 1}
    cmd = run.call_args[0][0]
    assert cmd[0] == "grok"
    assert "--no-auto-update" in cmd
    assert "-p" not in cmd
    assert "--prompt-file" in cmd
    assert "--json-schema" in cmd
    assert "--tools" in cmd and cmd[cmd.index("--tools") + 1] == ""
    assert "--disable-web-search" in cmd and "--no-subagents" in cmd
    assert "--strict-mcp-config" not in cmd
    assert "--allowedTools" not in cmd
    assert "--bare" not in cmd
    assert "-m" not in cmd                                           # pin unset → grok's own default model
    assert "q" not in cmd
    assert run.call_args.kwargs.get("input") in (None, "")

def test_grok_pops_xai_api_key_from_child_env(mocker, monkeypatch, cfg):
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    monkeypatch.setenv("XAI_API_KEY", "xai-should-not-leak")
    monkeypatch.setenv("GROK_CODE_XAI_API_KEY", "also-no")
    class R: returncode = 0; stdout = json.dumps(_grok_ok_env({"x": 1})); stderr = ""
    run = mocker.patch("fanops.llm.subprocess.run", return_value=R())
    claude_json("q", _SCHEMA, cfg=cfg)
    child = run.call_args.kwargs["env"]
    assert "XAI_API_KEY" not in child
    assert "GROK_CODE_XAI_API_KEY" not in child

def test_grok_prompt_file_not_argv(mocker, monkeypatch, cfg):
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    class R: returncode = 0; stdout = json.dumps(_grok_ok_env({"x": 3})); stderr = ""
    run = mocker.patch("fanops.llm.subprocess.run", return_value=R())
    claude_json("SECRET_TRANSCRIPT_TOKEN", _SCHEMA, cfg=cfg)
    cmd = run.call_args[0][0]
    assert "SECRET_TRANSCRIPT_TOKEN" not in cmd
    pf = cmd[cmd.index("--prompt-file") + 1]
    assert pf.startswith("/")

def test_grok_structuredOutput_preferred(mocker, monkeypatch, cfg):
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    env = _grok_ok_env({"x": 7}); env["text"] = "prose that is not the object"
    class R: returncode = 0; stdout = json.dumps(env); stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 7}

def test_grok_text_json_when_no_structuredOutput(mocker, monkeypatch, cfg):
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    env = _grok_ok_env({"x": 4}); del env["structuredOutput"]
    class R: returncode = 0; stdout = json.dumps(env); stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 4}

def test_grok_answered_model_prefers_modelUsage_key(mocker, monkeypatch, cfg):
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    env = _grok_ok_env({"x": 1}, model_key="grok-4.6-build")
    class R: returncode = 0; stdout = json.dumps(env); stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    from fanops.llm import claude_json_meta
    _, model, _ = claude_json_meta("q", _SCHEMA, model="grok-4.5", cfg=cfg)
    assert model == "grok-4.6-build"

def test_grok_answered_model_falls_back_to_pin_without_modelUsage(mocker, monkeypatch, cfg):
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    env = _grok_ok_env({"x": 1}); del env["modelUsage"]
    class R: returncode = 0; stdout = json.dumps(env); stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    from fanops.llm import claude_json_meta
    _, model, _ = claude_json_meta("q", _SCHEMA, model="grok-4.5", cfg=cfg)
    assert model == "grok-4.5"

def test_grok_never_passes_opus_sonnet(mocker, monkeypatch, cfg):
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    class R: returncode = 0; stdout = json.dumps(_grok_ok_env({"x": 1})); stderr = ""
    run = mocker.patch("fanops.llm.subprocess.run", return_value=R())
    claude_json("q", _SCHEMA, model="opus", cfg=cfg)
    cmd = run.call_args[0][0]
    assert "-m" not in cmd                                           # the opus tier is grok's own default
    assert "opus" not in cmd and "sonnet" not in cmd

def test_grok_missing_binary(mocker, monkeypatch, cfg):
    from fanops.errors import ToolchainMissingError
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    def absent(cmd, **kw): raise FileNotFoundError(2, "No such file", cmd[0])
    mocker.patch("fanops.llm.subprocess.run", side_effect=absent)
    with pytest.raises(ToolchainMissingError, match="grok") as ei:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert "FANOPS_LLM_TRANSPORT=claude" not in str(ei.value)

def test_grok_unknown_model_is_toolchain_error(mocker, monkeypatch, cfg):
    from fanops.llm import LlmToolchainError
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    class R:
        returncode = 1
        stdout = json.dumps({"type": "error", "message": "Couldn't set model 'x': Invalid params: \"unknown model id\""})
        stderr = ""
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmToolchainError, match="grok"):
        claude_json("q", _SCHEMA, cfg=cfg)

def test_grok_rate_limit_raises_typed_after_retries(mocker, monkeypatch, cfg):
    from fanops.llm import LlmRateLimitError
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    class RL:
        returncode = 1
        stdout = json.dumps({"type": "error", "message": "rate limit 429"})
        stderr = ""
    run = mocker.patch("fanops.llm.subprocess.run", return_value=RL())
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert run.call_count == 5   # _MAX_RL_RETRIES 4 → 5 attempts


# --- served models: no call names a model unless FANOPS_LLM_MODEL does ---

_SERVED = ("grok-4.7", "grok-4.7-build-fast")


def _served_only_grok(calls: list):
    """A grok that serves only _SERVED, as grok 1.0.77 did on 2026-12-17. `models` lists them; a call
    naming any other model fails as every canary call did. Each generation argv lands in `calls`."""
    def run(cmd, **kw):
        if cmd[-1] == "models":
            return type("R", (), {"returncode": 0, "stdout": _GROK_MODELS_STDOUT, "stderr": ""})()
        calls.append(cmd)
        model = cmd[cmd.index("-m") + 1] if "-m" in cmd else None
        if model is not None and model not in _SERVED:
            err = {"type": "error", "message": f"Couldn't set model '{model}': Invalid params: \"unknown model id\""}
            return type("R", (), {"returncode": 1, "stdout": json.dumps(err), "stderr": ""})()
        reply = {"names": ["#a"], "clips": [{"id": "c1", "names": ["#a"]}]}
        return type("R", (), {"returncode": 0, "stdout": json.dumps(_grok_ok_env(reply, model_key="grok-4.7")),
                              "stderr": ""})()
    return run


def _gate(kind, payload):
    def call(cfg):
        from fanops.responder import _default_claude_model
        return _default_claude_model(kind, payload, cfg=cfg)
    return call


_SRC = SimpleNamespace(title="t", language="en")
# Every path that calls grok: the three gates, the tag nominator, the clip-relevance judge.
_CALL_PATHS = {
    "moments gate": _gate("moments", {"source_id": "s", "duration": 42.0, "transcript": [],
                                      "signal_peaks": [], "language": "en", "guidance": ""}),
    "moment_hooks gate": _gate("moment_hooks", {"source_id": "s", "moment_id": "m", "token": "1.00-5.00",
                                                "start": 1.0, "end": 5.0}),
    "captions gate": _gate("captions", {"clip_id": "c1", "start": 1.0, "end": 5.0}),
    "tag nominator": lambda cfg: shortlist_source_tags(_SRC, "x", cfg=cfg),
    "relevance judge": lambda cfg: _real_judge(_SRC, ["#a"], {"c1": "x"}, cfg=cfg),
}


@pytest.mark.parametrize("path", sorted(_CALL_PATHS))
def test_unpinned_call_names_no_model(path, mocker, monkeypatch, tmp_path):
    # Negative control for the 2026-12-17 canary: grok served only grok-4.7, and every gate, the
    # nominator and the judge asked for the retired pins grok-4.6 / grok-4.5, so all 64 calls failed
    # "unknown model id". With FANOPS_LLM_MODEL unset, a call follows grok's own default model.
    import fanops.llm as llm
    from fanops.config import Config
    monkeypatch.delenv("FANOPS_LLM_MODEL", raising=False)
    monkeypatch.setattr("fanops.responder.claude_json_meta", llm.claude_json_meta)   # the real seam
    calls = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=_served_only_grok(calls))
    _CALL_PATHS[path](Config(root=tmp_path))
    assert len(calls) == 1
    assert "-m" not in calls[0]
    assert not {"grok-4.6", "grok-4.5"} & set(calls[0])


@pytest.mark.parametrize("path", sorted(_CALL_PATHS))
def test_pinned_call_passes_the_id_as_given(path, mocker, monkeypatch, tmp_path):
    # FANOPS_LLM_MODEL forces ONE model on every call: the gates, the nominator and the judge alike.
    import fanops.llm as llm
    from fanops.config import Config
    monkeypatch.setenv("FANOPS_LLM_MODEL", "grok-4.7")
    monkeypatch.setattr("fanops.responder.claude_json_meta", llm.claude_json_meta)
    calls = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=_served_only_grok(calls))
    _CALL_PATHS[path](Config(root=tmp_path))
    assert len(calls) == 1 and calls[0][calls[0].index("-m") + 1] == "grok-4.7"


def test_grok_models_lists_the_served_ids(mocker):
    class R: returncode = 0; stdout = _GROK_MODELS_STDOUT; stderr = ""
    run = mocker.patch("fanops.llm.subprocess.run", return_value=R())
    assert _REAL_GROK_MODELS() == ["grok-4.7", "grok-4.7-build-fast"]
    assert run.call_args[0][0] == ["grok", "--no-auto-update", "models"]


def test_grok_models_is_none_when_the_probe_fails(mocker):
    class R: returncode = 1; stdout = ""; stderr = "not logged in"
    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    assert _REAL_GROK_MODELS() is None
    mocker.patch("fanops.llm.subprocess.run", side_effect=FileNotFoundError(2, "No such file", "grok"))
    assert _REAL_GROK_MODELS() is None


# --- quota refusals and the rate-limit breaker (2026-12-17 canary: grok's free usage ran out) ---

@pytest.mark.parametrize("stdout, stderr", [
    ("", QUOTA_REFUSAL),
    (json.dumps({"type": "error", "message": QUOTA_MESSAGE, "cwd": "/tmp/fanops-grok-x"}), ""),
    (json.dumps({"type": "error", "message": "Couldn't start session: ..."}), QUOTA_REFUSAL),
], ids=["stderr", "stdout-error-object", "stdout-unrelated"])
def test_quota_refusal_is_a_rate_limit_on_either_stream(stdout, stderr, mocker):
    # Negative control for the canary: grok's quota refusal matched no rate-limit marker, so each gate got a
    # plain RuntimeError, burned an attempt, and two sources flipped to error at the ceiling. It is a rate
    # limit now, on whichever stream grok prints it (the run.log body is stderr-first; with --output-format
    # json grok documents an error object on stdout), raised on the first refusal: no retry, no sleep.
    from fanops.llm import LlmRateLimitError, _grok_json_meta
    run = mocker.patch("fanops.llm.subprocess.run",
                       return_value=type("R", (), {"returncode": 1, "stdout": stdout, "stderr": stderr})())
    sleep = mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError, match="out of quota.*usage limit"):
        _grok_json_meta("q", _SCHEMA)
    assert run.call_count == 1 and sleep.call_count == 0


def test_a_quota_refusal_spawns_grok_once_and_holds_the_next_call(mocker, cfg):
    # Negative control: a quota resets over a rolling 24 hours, so retrying it in the call bought nothing but
    # 5 grok spawns and up to a minute of sleep. One spawn, no sleep, then the breaker holds every call.
    from fanops.llm import LlmCallHeldError, LlmRateLimitError, breaker_path
    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=grok(spawns, {"refuse": True}))
    sleep = mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError) as refused:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(refused.value, LlmCallHeldError)
    assert len(spawns) == 1 and sleep.call_count == 0
    for _ in range(3):
        with pytest.raises(LlmCallHeldError, match="usage limit"):
            claude_json("q", _SCHEMA, cfg=cfg)
    assert len(spawns) == 1 and sleep.call_count == 0               # held: grok never spawned again
    assert breaker_path(cfg) == breaker_file(cfg)                    # persisted in the root's 00_control/
    rec = json.loads(breaker_file(cfg).read_text())
    assert parse_iso(rec["until"]) - parse_iso(rec["tripped_at"]) == timedelta(minutes=15)
    assert outcomes(cfg, "llm") == ["rate_limit_tripped"]            # one line when it trips, none per held call


def test_a_per_minute_429_still_backs_off_in_the_call(mocker, cfg):
    # Positive control: a per-minute refusal can clear in seconds, so it keeps the in-call backoff: _MAX_RL_RETRIES
    # retries with a sleep before each, and only then the LlmRateLimitError that trips the breaker.
    from fanops.llm import _MAX_RL_RETRIES, LlmCallHeldError, LlmRateLimitError
    run = mocker.patch("fanops.llm.subprocess.run",
                       return_value=type("R", (), {"returncode": 1, "stdout": "", "stderr": RPM_REFUSAL})())
    sleep = mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError, match=f"after {_MAX_RL_RETRIES} retries") as refused:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(refused.value, LlmCallHeldError)
    assert run.call_count == _MAX_RL_RETRIES + 1 and sleep.call_count == _MAX_RL_RETRIES
    assert breaker_file(cfg).exists()


def test_a_second_process_within_the_cooldown_spawns_no_grok(mocker, cfg, tmp_path):
    # The breaker is a file, not process memory: another process inside the window (the next daemon tick,
    # Studio) raises LlmCallHeldError and never reaches grok, here a stub on PATH that would leave a mark.
    import os
    import subprocess
    import sys
    from fanops.llm import LlmRateLimitError
    real_run = subprocess.run                                        # the patch below replaces subprocess.run
    mocker.patch("fanops.llm.subprocess.run", side_effect=grok([], {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", _SCHEMA, cfg=cfg)
    stub, mark = tmp_path / "bin" / "grok", tmp_path / "grok-ran"
    stub.parent.mkdir()
    stub.write_text(f"#!/bin/sh\ntouch '{mark}'\nexit 1\n")
    stub.chmod(0o755)
    child = ("import sys\nfrom fanops.config import Config\nfrom fanops.llm import LlmCallHeldError, claude_json\n"
             "try:\n    claude_json('q', {'type': 'object'}, cfg=Config(root=sys.argv[1]))\n"
             "except LlmCallHeldError:\n    sys.exit(0)\nsys.exit(3)\n")
    env = {**os.environ, "PATH": f"{stub.parent}{os.pathsep}{os.environ.get('PATH', '')}"}
    r = real_run([sys.executable, "-c", child, str(cfg.root)], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr[-600:]
    assert not mark.exists()


def test_after_the_window_one_call_probes_while_the_others_wait(mocker, cfg):
    from fanops.llm import LlmCallHeldError, LlmRateLimitError
    spawns, state, waited = [], {"refuse": True, "caller_meanwhile": False}, []
    answer = grok(spawns, state)

    def run(cmd, **kw):
        if state["caller_meanwhile"]:                                # a second caller arrives while the probe is out
            state["caller_meanwhile"] = False
            with pytest.raises(LlmCallHeldError):
                claude_json("q2", _SCHEMA, cfg=cfg)
            waited.append(len(spawns))
        return answer(cmd, **kw)
    mocker.patch("fanops.llm.subprocess.run", side_effect=run)
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", _SCHEMA, cfg=cfg)
    expire(cfg)
    state.update(refuse=False, caller_meanwhile=True)                # the quota is back
    before = len(spawns)
    assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 1}           # the probe answers ...
    assert len(spawns) == before + 1 and waited == [before]          # ... alone: the caller that came meanwhile waited
    assert not breaker_file(cfg).exists()                            # ... and clears the breaker
    claude_json("q", _SCHEMA, cfg=cfg)
    assert len(spawns) == before + 2                                 # every call reaches grok again
    assert outcomes(cfg, "llm") == ["rate_limit_tripped", "rate_limit_cleared"]


def test_a_refused_probe_holds_every_call_for_another_window(mocker, cfg):
    from fanops.llm import LlmCallHeldError, LlmRateLimitError, breaker_hold
    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=grok(spawns, {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", _SCHEMA, cfg=cfg)
    expire(cfg)
    assert breaker_hold(cfg) is None
    with pytest.raises(LlmRateLimitError) as probe:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(probe.value, LlmCallHeldError) and len(spawns) == 2    # the probe reached grok, refused
    for _ in range(3):
        with pytest.raises(LlmCallHeldError):
            claude_json("q", _SCHEMA, cfg=cfg)
    assert len(spawns) == 2 and breaker_hold(cfg) is not None        # held for a fresh window
    assert outcomes(cfg, "llm") == ["rate_limit_tripped", "rate_limit_tripped"]  # the trip, the refused probe


def test_any_other_answer_clears_the_breaker(mocker, cfg):
    # Only a rate or quota refusal holds the breaker. A probe that grok answers with garbage shows it is serving
    # again: the schema error stands, and the next call reaches grok.
    from fanops.llm import LlmRateLimitError, LlmSchemaError
    spawns, state = [], {"refuse": True}
    refusing = grok(spawns, state)

    def run(cmd, **kw):
        if state["refuse"]:
            return refusing(cmd, **kw)
        spawns.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "not json at all", "stderr": ""})()
    mocker.patch("fanops.llm.subprocess.run", side_effect=run)
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", _SCHEMA, cfg=cfg)
    expire(cfg)
    state["refuse"] = False
    with pytest.raises(LlmSchemaError):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not breaker_file(cfg).exists()
    assert outcomes(cfg, "llm") == ["rate_limit_tripped", "rate_limit_cleared"]


def test_an_unreadable_breaker_record_holds_nothing(mocker, cfg):
    # A hand-mangled record must not hold every LLM call for good: the next call probes and grok decides.
    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=grok(spawns, {"refuse": False}))
    breaker_file(cfg).parent.mkdir(parents=True, exist_ok=True)
    breaker_file(cfg).write_text("{not json")
    assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 1}
    assert len(spawns) == 1 and not breaker_file(cfg).exists()


@pytest.mark.parametrize("path", sorted(_CALL_PATHS))
def test_every_call_path_waits_on_a_tripped_breaker(path, mocker, monkeypatch, cfg):
    # The three gates, the tag nominator and the relevance judge all go through the one door.
    import fanops.llm as llm
    monkeypatch.setattr("fanops.responder.claude_json_meta", llm.claude_json_meta)
    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=grok(spawns, {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(llm.LlmRateLimitError):
        claude_json("q", _SCHEMA, cfg=cfg)
    before = len(spawns)
    with pytest.raises(llm.LlmCallHeldError):
        _CALL_PATHS[path](cfg)
    assert len(spawns) == before
