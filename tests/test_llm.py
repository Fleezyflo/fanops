# tests/test_llm.py
import json
import subprocess
from datetime import UTC, timedelta
from types import SimpleNamespace

import pytest
from claude_fakes import (
    AUTH_STATUS,
    INIT,
    LOGIN_REFUSAL,
    RPM_REFUSAL,
    Claude,
    answer,
    breaker_file,
    claude,
    expire,
    outcomes,
    rate_limit_event,
    result_line,
    stream,
)
from fakes import FakeHost

from fanops.config import Config
from fanops.llm import _claude_strict_schema, claude_json
from fanops.llm_errors import LlmError
from fanops.llm_json import _extract_json_object, _json_candidates
from fanops.source_tags_shortlist import shortlist_source_tags
from fanops.tag_line import _judge as _real_judge  # bound before the autouse _hermetic_llm stubs it
from fanops.timeutil import parse_iso

_SCHEMA = {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]}


@pytest.fixture
def cfg(tmp_path):
    """The root whose rate-limit breaker every call waits on — each test gets its own."""
    return Config(root=tmp_path)


def _done(stdout, *, rc=0, stderr=""):
    """A finished claude for `fanops.llm.subprocess.run` to hand back."""
    return type("R", (), {"returncode": rc, "stdout": stdout, "stderr": stderr})()


def _json_schema_reject():
    return type("R", (), {"returncode": 1, "stdout": "", "stderr": "error: unknown option '--json-schema'"})()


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
    assert "prefixItems" in json.dumps(raw)  # precondition: pydantic still emits it
    assert "prefixItems" not in json.dumps(_claude_strict_schema(raw))


def test_claude_json_sends_strict_schema_without_prefix_items(mocker, cfg):
    from fanops.models import MomentDecision

    class R:
        returncode = 0
        stdout = answer({"picks": []})
        stderr = ""

    run = mocker.patch("fanops.llm.subprocess.run", return_value=R())
    claude_json("pick", MomentDecision.model_json_schema(), cfg=cfg)
    cmd = run.call_args[0][0]
    i = cmd.index("--json-schema")
    assert "prefixItems" not in cmd[i + 1]


def test_claude_json_raises_on_nonzero_exit(mocker, cfg):
    class R:
        returncode = 1
        stdout = ""
        stderr = "auth failed"

    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(RuntimeError, match="claude failed"):
        claude_json("q", _SCHEMA, cfg=cfg)


# --- toolchain error: unknown option / unrecognized option / usage: in body -> LlmToolchainError ---


@pytest.mark.parametrize(
    ("out", "err"),
    [
        pytest.param("", "error: unknown option '--json-schema'", id="unknown_option_stderr"),
        pytest.param("unrecognized option '--json-schema'", "", id="unrecognized_option_stdout"),
        pytest.param("Usage: claude [options] [command]\n...", "", id="usage_output"),
        pytest.param("", "unknown command: foo", id="unknown_command"),
    ],
)
def test_a_cli_usage_error_is_a_toolchain_error(mocker, cfg, out, err):
    from fanops.llm_errors import LlmToolchainError

    class R:
        returncode = 1
        stdout = out
        stderr = err

    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmToolchainError):
        claude_json("q", _SCHEMA, cfg=cfg)


def test_toolchain_error_is_runtime_error_subclass(mocker, cfg):
    # LlmToolchainError subclasses RuntimeError so existing `raises(RuntimeError)` tests stay green
    class R:
        returncode = 1
        stdout = ""
        stderr = "unknown argument --json-schema"

    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(RuntimeError):
        claude_json("q", _SCHEMA, cfg=cfg)


def test_api_error_still_raises_generic_runtime_not_toolchain(mocker, cfg):
    # An API-level error (e.g. auth failure) must NOT be misclassified as LlmToolchainError
    from fanops.llm_errors import LlmToolchainError

    class R:
        returncode = 1
        stdout = ""
        stderr = "API connection failed: 500 Internal Server Error"

    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(RuntimeError) as exc_info:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(exc_info.value, LlmToolchainError)


def test_claude_json_raises_on_unparseable_output(mocker, cfg):
    from fanops.llm_errors import LlmSchemaError

    class R:
        returncode = 0
        stdout = "not json at all"
        stderr = ""

    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmSchemaError, match="could not parse"):
        claude_json("q", _SCHEMA, cfg=cfg)


def test_claude_json_raises_on_non_object_json(mocker, cfg):
    # Valid JSON but not an object (null/array/number/string) is no stream-json event, so there is no result
    # line: the typed LlmSchemaError, not a raw AttributeError from .get(...).
    from fanops.llm_errors import LlmSchemaError

    for stdout in ("null", "[1, 2]", "42", '"hi"'):

        class R:
            returncode = 0
            stderr = ""

        R.stdout = stdout
        mocker.patch("fanops.llm.subprocess.run", return_value=R())
        with pytest.raises(LlmSchemaError, match="could not parse"):
            claude_json("q", _SCHEMA, cfg=cfg)


def test_claude_json_hard_failure_not_retried(mocker, cfg):
    # a non-rate-limit nonzero exit (e.g. auth) must FAIL FAST — no backoff, no retry.
    class R:
        returncode = 1
        stdout = ""
        stderr = "auth failed"

    run = mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(RuntimeError, match="claude failed"):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert run.call_count == 1


# --- MOL-237: _json_candidates + _extract_json_object pure helpers ---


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

    @pytest.mark.parametrize(
        ("reply", "fragment"),
        [
            pytest.param(
                'The answer is {"score": 9, "label": "good"} end.', '"score": 9', id="bare_brace_object_extracted"
            ),
            pytest.param('{"outer": {"inner": 1}}', '"inner": 1', id="nested_braces_balanced"),
            # Only ```json tagged fences activate fenced-block extraction;
            # the braces are still reachable via the balanced-brace scan.
            pytest.param('```\n{"x": 1}\n```', '"x": 1', id="fenced_block_without_lang_tag"),
        ],
    )
    def test_finds_the_object_in_a_reply(self, reply, fragment):
        text = reply
        cands = _json_candidates(text)
        assert any(fragment in c for c in cands)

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


class TestExtractJsonObject:
    def test_extracts_clean_object(self):
        assert _extract_json_object('{"k": "v"}') == {"k": "v"}

    def test_extracts_object_from_prose(self):
        text = 'Here is the output: {"score": 5, "tag": "good"} thanks.'
        assert _extract_json_object(text) == {"score": 5, "tag": "good"}

    def test_extracts_object_from_fenced_block(self):
        text = 'Result:\n```json\n{"x": 42}\n```\n'
        assert _extract_json_object(text) == {"x": 42}

    @pytest.mark.parametrize(
        "reply",
        [
            pytest.param("[1, 2, 3]", id="array"),
            pytest.param("not json at all", id="invalid_json"),
            pytest.param("", id="empty_string"),
        ],
    )
    def test_returns_none_without_an_object(self, reply):
        assert _extract_json_object(reply) is None

    def test_returns_none_for_scalar(self):
        assert _extract_json_object("42") is None
        assert _extract_json_object('"hello"') is None

    @pytest.mark.parametrize(
        ("expected", "reply"),
        [
            # When both a fenced object and a bare object are present,
            # the fenced one (listed first by _json_candidates) is returned.
            pytest.param({"fenced": 2}, '{"bare": 1}\n```json\n{"fenced": 2}\n```', id="prefers_fenced_over_bare"),
            # If the first candidate is invalid JSON, fall through to a valid one.
            pytest.param(
                {"fallback": True},
                '```json\nnot-valid\n```\n{"fallback": true}',
                id="skips_invalid_falls_through_to_valid",
            ),
        ],
    )
    def test_picks_the_object_to_use(self, expected, reply):
        text = reply
        result = _extract_json_object(text)
        assert result == expected

    def test_nested_object(self):
        text = '{"outer": {"inner": [1, 2]}}'
        assert _extract_json_object(text) == {"outer": {"inner": [1, 2]}}


# --- MOL-241: wire JSON-repair into result-resolution tail ---


def test_claude_json_salvages_prose_wrapped_result(mocker, cfg):
    from fanops.llm_errors import LlmSchemaError

    picks = {"picks": [{"id": "m1", "score": 0.9}]}  # missing schema required field "x"
    prose = f"Here are my picks: {json.dumps(picks)}"

    class R:
        returncode = 0
        stdout = stream(result_line(text=prose))
        stderr = ""

    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmSchemaError):
        claude_json("pick moments", _SCHEMA, cfg=cfg)


def test_claude_json_salvage_logs_warning_breadcrumb(mocker, caplog, cfg):
    import logging

    picks = {"x": 7}
    prose = f"prose {json.dumps(picks)}"

    class R:
        returncode = 0
        stdout = stream(result_line(text=prose))
        stderr = ""

    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with caplog.at_level(logging.WARNING, logger="fanops.llm"):
        claude_json("q", _SCHEMA, cfg=cfg)
    salvage = [r for r in caplog.records if "salvaged via JSON-repair" in r.message]
    assert len(salvage) == 1


def test_claude_json_happy_path_no_salvage_warning(mocker, caplog, cfg):
    import logging

    class R:
        returncode = 0
        stdout = answer({"x": 7})
        stderr = ""

    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with caplog.at_level(logging.WARNING, logger="fanops.llm"):
        assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 7}
    assert not any("salvaged via JSON-repair" in r.message for r in caplog.records)


@pytest.mark.parametrize(
    "prose",
    [
        pytest.param("prose with no json object", id="claude_json_raises_schema_error_when_repair_fails"),
        pytest.param("pure prose with no extractable object", id="no_json_object_raises_llm_schema_error"),
    ],
)
def test_prose_without_json_is_a_schema_error(mocker, cfg, prose):
    from fanops.llm_errors import LlmSchemaError

    class R:
        returncode = 0
        stdout = stream(result_line(text=prose))
        stderr = ""

    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    with pytest.raises(LlmSchemaError, match="no structured_output or JSON result"):
        claude_json("q", _SCHEMA, cfg=cfg)


def test_claude_json_no_finalizer_without_images_even_when_repair_fails(mocker, cfg):
    from fanops.llm_errors import LlmSchemaError

    run = mocker.patch(
        "fanops.llm.subprocess.run", return_value=_done(stream(result_line(text="prose with no json object")))
    )
    with pytest.raises(LlmSchemaError):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert run.call_count == 1


# --- MOL-247: _extract_json_object salvages fenced + balanced-brace prose ---


def test_extract_json_object_from_prose():
    expected = {"winner": "clip_a", "score": 0.85}
    fenced = f"Here is my analysis:\n```json\n{json.dumps(expected)}\n```\nThanks."
    unfenced = f"The result is {json.dumps(expected)} as requested."
    assert _extract_json_object(fenced) == expected
    assert _extract_json_object(unfenced) == expected


# --- the claude transport: one invocation, the operator's Claude plan ---


def _answering(mocker, obj=None, **kw):
    return mocker.patch("fanops.llm.subprocess.run", return_value=_done(answer(obj or {"x": 1}, **kw)))


def test_every_call_is_one_safe_mode_stream_json_invocation(mocker, cfg):
    # Negative control (fails on 34481cb2, which spawned grok): text and vision alike run one `claude -p` shape —
    # stream-json in and out, the operator's customizations off, no tools, nothing saved — from a fresh temp dir,
    # and never `--bare`, which reads only an API key, never the operator's login. The prompt rides stdin.
    run = _answering(mocker)
    assert claude_json("SECRET_TRANSCRIPT_TOKEN", _SCHEMA, cfg=cfg) == {"x": 1}
    cmd = run.call_args[0][0]
    assert cmd[:2] == ["claude", "-p"]
    assert {"--safe-mode", "--verbose", "--no-session-persistence"} <= set(cmd)
    assert cmd[cmd.index("--input-format") + 1] == "stream-json"
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    assert cmd[cmd.index("--tools") + 1] == ""
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == _SCHEMA
    assert "--bare" not in cmd and not any("SECRET_TRANSCRIPT_TOKEN" in a for a in cmd)
    assert "fanops-claude-" in run.call_args.kwargs["cwd"]
    msg = json.loads(run.call_args.kwargs["input"])
    assert msg == {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": "SECRET_TRANSCRIPT_TOKEN"}]},
    }


def test_vision_frames_ride_stdin_as_image_blocks_before_the_text(mocker, cfg, tmp_path):
    # Negative control (fails on 34481cb2, whose grok took the frames in argv, after the text): the one stream-json
    # user message carries each frame as a base64 image block, png or jpeg by extension, then the prompt.
    import base64

    png, jpg = tmp_path / "a.png", tmp_path / "b.JPG"
    png.write_bytes(b"\x89PNG frame")
    jpg.write_bytes(b"\xff\xd8 frame")
    run = _answering(mocker)
    claude_json("what colour", _SCHEMA, cfg=cfg, images=[str(png), str(jpg)])
    content = json.loads(run.call_args.kwargs["input"])["message"]["content"]
    assert [b["type"] for b in content] == ["image", "image", "text"]
    assert content[0]["source"] == {
        "type": "base64",
        "media_type": "image/png",
        "data": base64.b64encode(b"\x89PNG frame").decode(),
    }
    assert content[1]["source"]["media_type"] == "image/jpeg"
    assert content[2] == {"type": "text", "text": "what colour"}
    assert not any(content[0]["source"]["data"] in a for a in run.call_args[0][0])


def test_an_unreadable_frame_is_a_toolchain_error(mocker, cfg, tmp_path):
    from fanops.llm_errors import LlmToolchainError

    run = _answering(mocker)
    with pytest.raises(LlmToolchainError, match="frame unreadable"):
        claude_json("q", _SCHEMA, cfg=cfg, images=[str(tmp_path / "gone.png")])
    assert run.call_count == 0


def test_the_child_env_keeps_only_the_plan_login(mocker, monkeypatch, cfg):
    # Negative control (fails on f12e7ebd, which dropped three ANTHROPIC_* keys, CLAUDECODE and CLAUDE_CODE_* only):
    # no ANTHROPIC_* variable reaches the call (each can move billing off the plan or pick its model), nor any
    # CLAUDE* one an enclosing Claude Code session sets (CLAUDE_EFFORT caps the effort), but the plan token and the
    # config dir holding the operator's login stay.
    for k, v in {
        "ANTHROPIC_API_KEY": "leftover-key",
        "ANTHROPIC_AUTH_TOKEN": "tok",
        "ANTHROPIC_BASE_URL": "http://proxy.invalid",
        "ANTHROPIC_MODEL": "claude-haiku-leftover",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_EFFORT": "low",
        "CLAUDE_PID": "4242",
        "CLAUDE_AGENT_SDK_VERSION": "0.9",
        "CLAUDE_CODE_OAUTH_TOKEN": "plan-login",
        "CLAUDE_CONFIG_DIR": "/nonexistent/claude-config",
    }.items():
        monkeypatch.setenv(k, v)
    run = _answering(mocker)
    claude_json("q", _SCHEMA, cfg=cfg)
    child = run.call_args.kwargs["env"]
    assert not [k for k in child if k.startswith("ANTHROPIC")]
    assert {k for k in child if k.startswith("CLAUDE")} == {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"}
    assert child["CLAUDE_CODE_OAUTH_TOKEN"] == "plan-login" and child["HOME"]


def test_a_structured_answer_returns_with_the_model_that_answered(mocker, cfg):
    # Positive control: structured_output is the object; modelUsage's first key names the model that answered.
    from fanops.llm import claude_json_meta

    run = _answering(mocker, {"x": 7}, model="claude-opus-5-5")
    assert claude_json_meta("q", _SCHEMA, cfg=cfg, model="opus") == ({"x": 7}, "claude-opus-5-5", False)
    cmd = run.call_args[0][0]
    assert cmd[cmd.index("--model") + 1] == "opus"


def test_structured_output_wins_over_the_result_text(mocker, cfg):
    mocker.patch(
        "fanops.llm.subprocess.run",
        return_value=_done(stream(INIT, result_line({"x": 7}, text="prose that is not the object"))),
    )
    assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 7}


def test_the_result_text_when_no_structured_output(mocker, cfg):
    mocker.patch("fanops.llm.subprocess.run", return_value=_done(stream(result_line(text=json.dumps({"x": 4})))))
    assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 4}


def test_the_answered_model_falls_back_to_the_pin_without_modelUsage(mocker, cfg):
    from fanops.llm import claude_json_meta

    line = result_line({"x": 1})
    del line["modelUsage"]
    mocker.patch("fanops.llm.subprocess.run", return_value=_done(stream(line)))
    assert claude_json_meta("q", _SCHEMA, cfg=cfg, model="sonnet")[1] == "sonnet"


def test_a_cli_without_json_schema_gets_one_prompt_side_retry(mocker, cfg):
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw["input"]))
        return _json_schema_reject() if "--json-schema" in cmd else _done(stream(result_line(text='{"x": 2}')))

    mocker.patch("fanops.llm.subprocess.run", side_effect=run)
    assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 2}
    assert len(calls) == 2 and "--json-schema" not in calls[1][0]
    text = json.loads(calls[1][1])["message"]["content"][-1]["text"]
    assert text.startswith("Respond with ONLY a single JSON object") and text.endswith("q")


def test_a_missing_claude_is_toolchain_missing(mocker, cfg):
    from fanops.errors import ToolchainMissingError

    def absent(cmd, **kw):
        raise FileNotFoundError(2, "No such file", cmd[0])

    mocker.patch("fanops.llm.subprocess.run", side_effect=absent)
    with pytest.raises(ToolchainMissingError, match="claude not found on PATH"):
        claude_json("q", _SCHEMA, cfg=cfg)


@pytest.mark.parametrize(
    "said",
    [  # claude's wording (https://code.claude.com/docs/en/errors)
        "Not logged in · Please run /login",
        "Login reached its time limit · Please run /login",
        "Failed to authenticate: this login reached its time limit",
        "Failed to authenticate: your claude.ai login expired",
        "Failed to authenticate: OAuth session expired and could not be refreshed",
        "OAuth token revoked",
        "OAuth token has expired. Please obtain a new token or refresh your existing token.",
        "Invalid API key",
        "Authentication required · Sign in again to continue",
        'API Error: 401 {"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}',
    ],
)
def test_a_login_failure_is_held_on_the_first_response(said, mocker, cfg):
    # Negative control (fails on f12e7ebd, which read a login failure as the gate's toolchain fault, so each gate
    # burned an attempt): the account's state holds every call like quota. The first response raises LlmAuthError,
    # nothing retries or sleeps, and the breaker holds every call after it, naming the login.
    from fanops.llm_errors import LlmAuthError, LlmCallHeldError

    run = mocker.patch(
        "fanops.llm.subprocess.run", return_value=_done(stream(INIT, result_line(text=said, is_error=True)), rc=1)
    )
    sleep = mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmAuthError, match="not signed in"):
        claude_json("q", _SCHEMA, cfg=cfg)
    with pytest.raises(LlmCallHeldError, match="not signed in"):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert run.call_count == 1 and sleep.call_count == 0
    assert json.loads(breaker_file(cfg).read_text())["login"] is True
    assert outcomes(cfg, "llm") == ["login_required_tripped"]


def test_a_401_api_error_status_is_a_login_failure(mocker, cfg):
    # Negative control (fails on f12e7ebd, where a 401 was a plain failure): the status alone says so.
    from fanops.llm_errors import LlmAuthError

    refused = stream(INIT, result_line(text="API Error: request refused", is_error=True, api_error_status=401))
    run = mocker.patch("fanops.llm.subprocess.run", return_value=_done(refused, rc=1))
    with pytest.raises(LlmAuthError):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert run.call_count == 1 and breaker_file(cfg).exists()


def test_a_bad_flag_stays_a_toolchain_error_and_holds_nothing(mocker, cfg):
    # Positive control: a broken install is the install's fault, not the account's — LlmToolchainError, no hold.
    from fanops.llm_errors import LlmRateLimitError, LlmToolchainError

    mocker.patch(
        "fanops.llm.subprocess.run", return_value=_done("", rc=1, stderr="error: unknown option '--safe-mode'")
    )
    with pytest.raises(LlmToolchainError) as ei:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(ei.value, LlmRateLimitError) and not breaker_file(cfg).exists()


def test_a_login_hold_clears_once_the_login_is_back(mocker, cfg):
    from fanops.llm_errors import LlmAuthError

    spawns, state = [], {"refuse": True}
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude(spawns, state, refusal=LOGIN_REFUSAL))
    with pytest.raises(LlmAuthError):
        claude_json("q", _SCHEMA, cfg=cfg)
    expire(cfg)
    state["refuse"] = False  # the operator signed in again
    assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 1}  # the probe answers ...
    assert not breaker_file(cfg).exists() and len(spawns) == 2  # ... and clears the hold
    assert outcomes(cfg, "llm") == ["login_required_tripped", "login_required_cleared"]


# --- models: each call names its tier; FANOPS_LLM_MODEL forces one Claude model on all ---


def _gate(kind, payload):
    def call(cfg):
        from fanops.responder import _default_claude_model

        return _default_claude_model(kind, payload, cfg=cfg)

    return call


_SRC = SimpleNamespace(title="t", language="en")
# Every path that calls claude: the three gates, the tag nominator, the clip-relevance judge — and its tier.
_CALL_PATHS = {
    "moments gate": _gate(
        "moments",
        {"source_id": "s", "duration": 42.0, "transcript": [], "signal_peaks": [], "language": "en", "guidance": ""},
    ),
    "moment_hooks gate": _gate(
        "moment_hooks", {"source_id": "s", "moment_id": "m", "token": "1.00-5.00", "start": 1.0, "end": 5.0}
    ),
    "captions gate": _gate("captions", {"clip_id": "c1", "start": 1.0, "end": 5.0}),
    "tag nominator": lambda cfg: shortlist_source_tags(_SRC, "x", cfg=cfg),
    "relevance judge": lambda cfg: _real_judge(_SRC, ["#a"], {"c1": "x"}, cfg=cfg),
}
_TIER = {
    "moments gate": "opus",
    "moment_hooks gate": "opus",
    "captions gate": "sonnet",
    "tag nominator": "opus",
    "relevance judge": "opus",
}


def _models_asked(mocker, monkeypatch, tmp_path, path) -> list[str]:
    """Run call path `path` once against an answering claude; the `--model` each spawn named."""
    import fanops.llm as llm

    monkeypatch.setattr("fanops.responder.claude_json_meta", llm.claude_json_meta)  # the real seam
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return _done(answer({"names": ["#a"], "clips": [{"id": "c1", "names": ["#a"]}]}))

    mocker.patch("fanops.llm.subprocess.run", side_effect=run)
    _CALL_PATHS[path](Config(root=tmp_path))
    return [c[c.index("--model") + 1] for c in calls]


@pytest.mark.parametrize("path", sorted(_CALL_PATHS))
def test_each_call_path_names_its_tier(path, mocker, monkeypatch, tmp_path):
    # Unpinned: the moment gates and a call naming no gate (nominator, judge) ask for opus, captions for sonnet.
    # claude resolves each alias to its current model, so no retired id is ever requested.
    monkeypatch.delenv("FANOPS_LLM_MODEL", raising=False)
    assert _models_asked(mocker, monkeypatch, tmp_path, path) == [_TIER[path]]


@pytest.mark.parametrize("pin", ["haiku", "claude-opus-5-5"])
@pytest.mark.parametrize("path", sorted(_CALL_PATHS))
def test_a_claude_pin_forces_every_call_path(path, pin, mocker, monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_LLM_MODEL", pin)
    assert _models_asked(mocker, monkeypatch, tmp_path, path) == [pin]


@pytest.mark.parametrize("path", sorted(_CALL_PATHS))
def test_a_leftover_grok_pin_is_ignored(path, mocker, monkeypatch, tmp_path, caplog):
    # Negative control (fails on 34481cb2, which passed a grok- pin as given): a pin that names no Claude model never
    # reaches --model; each call keeps its tier, and the ignored pin is named in a warning.
    import logging

    monkeypatch.setenv("FANOPS_LLM_MODEL", "grok-4.7")
    with caplog.at_level(logging.WARNING):
        assert _models_asked(mocker, monkeypatch, tmp_path, path) == [_TIER[path]]
    assert any("FANOPS_LLM_MODEL" in r.getMessage() and "grok-4.7" in r.getMessage() for r in caplog.records)


# --- the login: every question asks for it first, and doctor shows it ---

_ENV_FILE = "/fanops-root/.env"


def _probe(says):
    """What `claude_login_status` makes of a claude that answers `says`."""
    from fanops.llm import claude_login_status

    return claude_login_status(Config("/fanops-root", env={}, host=FakeHost(run={"claude": says})))


def _reports(*, rc=0, **login):
    """A claude that reports AUTH_STATUS updated by `login` and exits with `rc`."""
    return subprocess.CompletedProcess([], rc, stdout=json.dumps({**AUTH_STATUS, **login}), stderr="")


@pytest.mark.parametrize("method", ["claude.ai", "oauth_token"])
def test_a_plan_login_is_no_problem(method, monkeypatch):
    # Negative control (fails on f12e7ebd, which refused oauth_token): a `claude setup-token` token is the plan
    # too, the path the CLI itself recommends for unattended jobs.
    from fanops.llm import claude_login_problem

    monkeypatch.setenv("ANTHROPIC_API_KEY", "leftover-key")
    asked = []
    status = _probe(lambda argv, *, env, **_: asked.append((argv, env)) or _reports(authMethod=method))
    assert claude_login_problem(status, _ENV_FILE) is None
    ((argv, env),) = asked
    assert argv == ["claude", "auth", "status", "--json"]
    assert "ANTHROPIC_API_KEY" not in env  # it asks about the calls' own login


@pytest.mark.parametrize("method", ["claude.ai", "oauth_token"])
def test_a_question_is_asked_on_a_plan_login(tmp_path, method):
    claude = Claude(answer({"x": 1}), authMethod=method)
    cfg = Config(tmp_path, env={}, host=FakeHost(run={"claude": claude}))
    assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 1} and claude.asked == ["q"]


@pytest.mark.parametrize(
    ("login", "said"),
    [
        ({"loggedIn": False, "authMethod": "none"}, "CLAUDE_CODE_OAUTH_TOKEN in /"),
        ({"authMethod": "api_key"}, "signed in with api_key, which bills the Anthropic API, not your Claude plan"),
        ({"authMethod": "api_key_helper"}, "signed in with api_key_helper, which bills the Anthropic API"),
        ({"authMethod": "third_party"}, "signed in with third_party, which bills a cloud provider"),
    ],
    ids=["signed out", "api_key", "api_key_helper", "third_party"],
)
def test_no_question_is_asked_on_a_login_off_the_plan(tmp_path, login, said):
    """The refusal comes before the question, so it is never billed. The login is asked for again when the hold ends."""
    from fanops.llm_errors import LlmAuthError, LlmCallHeldError

    claude = Claude("a question", **login)
    cfg = Config(tmp_path, env={}, host=FakeHost(run={"claude": claude}))
    with pytest.raises(LlmAuthError, match=said):
        claude_json("q", _SCHEMA, cfg=cfg)
    with pytest.raises(LlmCallHeldError):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert claude.asked == [] and len(cfg.host.ran) == 1
    assert outcomes(cfg, "llm") == ["login_required_tripped"]


@pytest.mark.parametrize(
    "method, bills",
    [("api_key", "the Anthropic API"), ("api_key_helper", "the Anthropic API"), ("third_party", "a cloud provider")],
)
def test_a_login_that_bills_something_else_is_refused(method, bills):
    # Negative control (fails on f12e7ebd for third_party, which it called an Anthropic API bill).
    from fanops.llm import claude_login_problem

    problem = claude_login_problem(_probe(_reports(authMethod=method)), _ENV_FILE)
    assert f"signed in with {method}, which bills {bills}, not your Claude plan" in problem


@pytest.mark.parametrize(
    "rc, reported", [(1, {"loggedIn": False, "authMethod": "none"}), (0, {"loggedIn": True, "authMethod": "none"})]
)
def test_not_logged_in_names_the_unattended_path(rc, reported):
    from fanops.llm import claude_login_problem

    problem = claude_login_problem(_probe(_reports(rc=rc, **reported)), _ENV_FILE)
    assert problem.startswith("claude is not logged in. Run `claude auth login`") and "claude setup-token" in problem
    assert f"CLAUDE_CODE_OAUTH_TOKEN in {_ENV_FILE}" in problem


@pytest.mark.parametrize(
    "says", [2, "not json", None, subprocess.TimeoutExpired("claude", 15)], ids=["exit", "garbage", "absent", "timeout"]
)
def test_a_probe_that_fails_is_a_problem_never_a_raise(says):
    """Who would pay is not known then, so nothing is asked. It does not say that nobody is logged in."""
    from fanops.llm import claude_login_problem

    assert _probe(says) is None
    problem = claude_login_problem(None, _ENV_FILE)
    assert problem.startswith("`claude auth status` gave no answer. Run `claude auth login`")


def test_the_status_carries_the_login_end_and_no_personal_fields():
    from datetime import datetime

    status = _probe(
        _reports(
            email="someone@example.invalid",
            orgId="org-1",
            orgName="Org",
            accountUuid="acct-1",
            loginExpiresAt="2026-12-25T17:04:11.000Z",
        )
    )
    assert status == {
        "loggedIn": True,
        "authMethod": "claude.ai",
        "loginExpiresAt": datetime(2026, 12, 25, 17, 4, 11, tzinfo=UTC),
    }


def test_an_unreadable_login_end_is_no_date():
    status = _probe(_reports(loginExpiresAt="soon"))
    assert status["loginExpiresAt"] is None and status["authMethod"] == "claude.ai"


# --- quota and rate refusals, and the rate-limit breaker ---


def test_a_rejected_rate_limit_event_is_quota_on_the_first_call(mocker, cfg):
    # Negative control (fails on 34481cb2): the plan's refusal is the rejected rate_limit_event claude streams,
    # whatever the result line says. It raises on the first response — no retry, no sleep — and trips the breaker.
    from fanops.llm_errors import LlmCallHeldError, LlmRateLimitError

    refused = stream(INIT, rate_limit_event("rejected"), result_line(text="Request refused", is_error=True))
    run = mocker.patch("fanops.llm.subprocess.run", return_value=_done(refused, rc=1))
    sleep = mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError, match="out of quota: usage limit") as ei:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(ei.value, LlmCallHeldError)
    assert run.call_count == 1 and sleep.call_count == 0 and breaker_file(cfg).exists()


def test_overage_in_use_is_held_like_quota(mocker, cfg):
    # Negative control (fails on 34481cb2): the plan let this call through on paid overage and it answered, but
    # extra usage is never spent silently — the first such response raises and every call after it is held.
    from fanops.llm_errors import LlmCallHeldError, LlmRateLimitError

    run = mocker.patch(
        "fanops.llm.subprocess.run",
        return_value=_done(answer({"x": 1}, limit=rate_limit_event("allowed", overage=True))),
    )
    sleep = mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError, match="overage") as ei:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(ei.value, LlmCallHeldError)
    with pytest.raises(LlmCallHeldError):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert run.call_count == 1 and sleep.call_count == 0


def test_a_timeout_that_sat_on_a_usage_limit_is_quota_not_a_timeout(mocker, cfg):
    # Negative control (fails on 34481cb2): claude can wait out a usage limit until it resets, so the call times out.
    # Its partial stdout — bytes, as subprocess hands it over — holds the rejected event: that is quota, which burns
    # no gate attempt, never a timeout, which does.
    from fanops.llm_errors import LlmRateLimitError, LlmTimeoutError

    partial = stream(INIT, rate_limit_event("rejected")).encode()

    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"], output=partial)

    mocker.patch("fanops.llm.subprocess.run", side_effect=run)
    with pytest.raises(LlmRateLimitError, match="out of quota: usage limit") as ei:
        claude_json("q", _SCHEMA, cfg=cfg, timeout=5)
    assert not isinstance(ei.value, LlmTimeoutError) and breaker_file(cfg).exists()


def test_a_timeout_with_no_refusal_is_still_a_timeout(mocker, cfg):
    # Positive control: partial stdout that refuses nothing (an allowed event) is a plain timeout.
    from fanops.llm_errors import LlmTimeoutError

    partial = stream(INIT, rate_limit_event()).encode()

    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"], output=partial)

    mocker.patch("fanops.llm.subprocess.run", side_effect=run)
    with pytest.raises(LlmTimeoutError, match="claude timed out"):
        claude_json("q", _SCHEMA, cfg=cfg, timeout=5)
    assert not breaker_file(cfg).exists()


def test_an_api_error_status_529_backs_off_then_raises(mocker, cfg):
    # Negative control (fails on 34481cb2, which named every rate refusal 429): an overload rejected before
    # processing is safe to retry, so it keeps the in-call backoff, then raises naming its status.
    from fanops.llm import _MAX_RL_RETRIES
    from fanops.llm_errors import LlmCallHeldError, LlmRateLimitError

    overloaded = stream(INIT, result_line(text="API Error: server overload", is_error=True, api_error_status=529))
    run = mocker.patch("fanops.llm.subprocess.run", return_value=_done(overloaded, rc=1))
    sleep = mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError, match=f"status=529\\) after {_MAX_RL_RETRIES} retries") as ei:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(ei.value, LlmCallHeldError)
    assert run.call_count == _MAX_RL_RETRIES + 1 and sleep.call_count == _MAX_RL_RETRIES


def test_rate_wording_on_a_failed_exit_backs_off_then_raises(mocker, cfg):
    from fanops.llm import _MAX_RL_RETRIES
    from fanops.llm_errors import LlmRateLimitError

    run = mocker.patch(
        "fanops.llm.subprocess.run", return_value=_done("", rc=1, stderr="API Error: 429 Too Many Requests")
    )
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError, match="rate-limited"):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert run.call_count == _MAX_RL_RETRIES + 1


def test_status_digits_inside_event_lines_are_no_rate_limit(mocker, cfg):
    # Event lines carry ids, durations and token counts, and one can spell 429 or 529. Only what a failed call said
    # (the result line's text, stdout that is not an event, stderr) is read for a refusal.
    noisy = stream(
        {**INIT, "session_id": "5290c429-1111-4000-8000-000000000529"},
        {**result_line(text="API Error: 500 internal server error", is_error=True), "duration_ms": 4291},
    )
    run = mocker.patch("fanops.llm.subprocess.run", return_value=_done(noisy, rc=1))
    with pytest.raises(RuntimeError, match="claude failed") as ei:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert type(ei.value) is LlmError and run.call_count == 1 and not breaker_file(cfg).exists()


@pytest.mark.parametrize("said", ["Usage limit reached ∙ resets 3am", "You've reached your individual usage limit"])
def test_usage_limit_wording_on_a_failed_call_is_quota(said, mocker, cfg):
    # The wording claude prints for a usage limit is quota too when no event says so: raised on the first refusal.
    from fanops.llm_errors import LlmRateLimitError

    run = mocker.patch("fanops.llm.subprocess.run", return_value=_done("", rc=1, stderr=said))
    sleep = mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError, match="out of quota"):
        claude_json("q", _SCHEMA, cfg=cfg)
    assert run.call_count == 1 and sleep.call_count == 0


def test_usage_limit_wording_inside_an_answer_is_no_refusal(mocker, cfg):
    # A clip about a limit reached is an answer: refusal wording counts only on a call that failed.
    _answering(mocker, {"x": 1, "why": "his patience limit reached zero, a usage limit of the soul"})
    assert claude_json("q", _SCHEMA, cfg=cfg)["x"] == 1
    assert not breaker_file(cfg).exists()


def test_a_quota_refusal_spawns_claude_once_and_holds_the_next_call(mocker, cfg):
    # The quota resets in hours, so retrying it in the call bought nothing but spawns and sleep. One spawn, no
    # sleep, then the breaker holds every call.
    from fanops.llm import breaker_path
    from fanops.llm_errors import LlmCallHeldError, LlmRateLimitError

    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude(spawns, {"refuse": True}))
    sleep = mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError) as refused:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(refused.value, LlmCallHeldError)
    assert len(spawns) == 1 and sleep.call_count == 0
    for _ in range(3):
        with pytest.raises(LlmCallHeldError, match="usage limit"):
            claude_json("q", _SCHEMA, cfg=cfg)
    assert len(spawns) == 1 and sleep.call_count == 0  # held: claude never spawned again
    assert breaker_path(cfg) == breaker_file(cfg)  # persisted in the root's 00_control/
    rec = json.loads(breaker_file(cfg).read_text())
    assert parse_iso(rec["until"]) - parse_iso(rec["tripped_at"]) == timedelta(minutes=15)
    assert outcomes(cfg, "llm") == ["rate_limit_tripped"]  # one line when it trips, none per held call


def test_a_per_minute_429_still_backs_off_in_the_call(mocker, cfg):
    # Positive control: a per-minute refusal can clear in seconds, so it keeps the in-call backoff: _MAX_RL_RETRIES
    # retries with a sleep before each, and only then the LlmRateLimitError that trips the breaker.
    from fanops.llm import _MAX_RL_RETRIES
    from fanops.llm_errors import LlmCallHeldError, LlmRateLimitError

    run = mocker.patch("fanops.llm.subprocess.run", return_value=_done(RPM_REFUSAL, rc=1))
    sleep = mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError, match=f"after {_MAX_RL_RETRIES} retries") as refused:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(refused.value, LlmCallHeldError)
    assert run.call_count == _MAX_RL_RETRIES + 1 and sleep.call_count == _MAX_RL_RETRIES
    assert breaker_file(cfg).exists()


def test_a_second_process_within_the_cooldown_spawns_no_claude(mocker, cfg, tmp_path):
    # The breaker is a file, not process memory: another process inside the window (the next daemon tick,
    # Studio) raises LlmCallHeldError and never reaches claude, here a stub on PATH that would leave a mark.
    import os
    import sys

    from fanops.llm_errors import LlmRateLimitError

    real_run = subprocess.run  # the patch below replaces subprocess.run
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude([], {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", _SCHEMA, cfg=cfg)
    stub, mark = tmp_path / "bin" / "claude", tmp_path / "claude-ran"
    stub.parent.mkdir()
    stub.write_text(f"#!/bin/sh\ntouch '{mark}'\nexit 1\n")
    stub.chmod(0o755)
    child = (
        "import sys\nfrom fanops.config import Config\nfrom fanops.llm import LlmCallHeldError, claude_json\n"
        "try:\n    claude_json('q', {'type': 'object'}, cfg=Config(root=sys.argv[1]))\n"
        "except LlmCallHeldError:\n    sys.exit(0)\nsys.exit(3)\n"
    )
    env = {**os.environ, "PATH": f"{stub.parent}{os.pathsep}{os.environ.get('PATH', '')}"}
    r = real_run([sys.executable, "-c", child, str(cfg.root)], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr[-600:]
    assert not mark.exists()


def test_after_the_window_one_call_probes_while_the_others_wait(mocker, cfg):
    from fanops.llm_errors import LlmCallHeldError, LlmRateLimitError

    spawns, state, waited = [], {"refuse": True, "caller_meanwhile": False}, []
    answering = claude(spawns, state)

    def run(cmd, **kw):
        if state["caller_meanwhile"]:  # a second caller arrives while the probe is out
            state["caller_meanwhile"] = False
            with pytest.raises(LlmCallHeldError):
                claude_json("q2", _SCHEMA, cfg=cfg)
            waited.append(len(spawns))
        return answering(cmd, **kw)

    mocker.patch("fanops.llm.subprocess.run", side_effect=run)
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", _SCHEMA, cfg=cfg)
    expire(cfg)
    state.update(refuse=False, caller_meanwhile=True)  # the quota is back
    before = len(spawns)
    assert claude_json("q", _SCHEMA, cfg=cfg) == {"x": 1}  # the probe answers ...
    assert len(spawns) == before + 1 and waited == [before]  # ... alone: the caller that came meanwhile waited
    assert not breaker_file(cfg).exists()  # ... and clears the breaker
    claude_json("q", _SCHEMA, cfg=cfg)
    assert len(spawns) == before + 2  # every call reaches claude again
    assert outcomes(cfg, "llm") == ["rate_limit_tripped", "rate_limit_cleared"]


def test_a_refused_probe_holds_every_call_for_another_window(mocker, cfg):
    from fanops.llm import breaker_hold
    from fanops.llm_errors import LlmCallHeldError, LlmRateLimitError

    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude(spawns, {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", _SCHEMA, cfg=cfg)
    expire(cfg)
    assert breaker_hold(cfg) is None
    with pytest.raises(LlmRateLimitError) as probe:
        claude_json("q", _SCHEMA, cfg=cfg)
    assert not isinstance(probe.value, LlmCallHeldError) and len(spawns) == 2  # the probe reached claude, refused
    for _ in range(3):
        with pytest.raises(LlmCallHeldError):
            claude_json("q", _SCHEMA, cfg=cfg)
    assert len(spawns) == 2 and breaker_hold(cfg) is not None  # held for a fresh window
    assert outcomes(cfg, "llm") == ["rate_limit_tripped", "rate_limit_tripped"]  # the trip, the refused probe


def test_any_other_answer_clears_the_breaker(mocker, cfg):
    # Only a rate or quota refusal holds the breaker. A probe that claude answers with garbage shows it is serving
    # again: the schema error stands, and the next call reaches claude.
    from fanops.llm_errors import LlmRateLimitError, LlmSchemaError

    spawns, state = [], {"refuse": True}
    refusing = claude(spawns, state)

    def run(cmd, **kw):
        if state["refuse"]:
            return refusing(cmd, **kw)
        spawns.append(cmd)
        return _done("not json at all")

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
    # A hand-mangled record must not hold every LLM call for good: the next call probes and claude decides.
    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude(spawns, {"refuse": False}))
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
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude(spawns, {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(llm.LlmRateLimitError):
        claude_json("q", _SCHEMA, cfg=cfg)
    before = len(spawns)
    with pytest.raises(llm.LlmCallHeldError):
        _CALL_PATHS[path](cfg)
    assert len(spawns) == before
