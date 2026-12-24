# tests/test_config.py
import json
import logging
import os

import pytest

from fanops.config import Config
from fanops.errors import ControlFileError


def _validate_settings():
    from fanops.settings import Settings

    Settings.strict_validate()


def _tuning_cfg(tmp_path, obj):
    cfg = Config(root=tmp_path)
    cfg.tuning_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.tuning_path.write_text(json.dumps(obj))
    return cfg


def test_tuning_drops_uncompilable_regex_keeps_good(tmp_path, caplog):
    # A single bad override regex must not nuke the whole override (it used to fall back to ALL
    # defaults at the consumer); tuning() drops only the bad entry, keeps the good ones, warns.
    cfg = _tuning_cfg(tmp_path, {"offbrand_en": ["\\bpls\\b", "(unclosed"]})
    with caplog.at_level(logging.WARNING):
        t = cfg.tuning()
    assert t["offbrand_en"] == ["\\bpls\\b"]
    assert any("offbrand_en" in r.getMessage() for r in caplog.records)


def test_tuning_drops_nonnumeric_lift_weight(tmp_path, caplog):
    # a non-numeric weight value would crash track.lift_score arithmetic — drop it, keep numerics.
    cfg = _tuning_cfg(tmp_path, {"lift_weights": {"saves": 4.0, "bad": "lots"}})
    with caplog.at_level(logging.WARNING):
        t = cfg.tuning()
    assert t["lift_weights"] == {"saves": 4.0}
    assert any("lift_weights" in r.getMessage() for r in caplog.records)


def test_tuning_passes_clean_overrides_unchanged(tmp_path):
    cfg = _tuning_cfg(tmp_path, {"offbrand_en": ["\\bpls\\b"], "lift_weights": {"saves": 5}})
    t = cfg.tuning()
    assert t["offbrand_en"] == ["\\bpls\\b"] and t["lift_weights"] == {"saves": 5}


def test_llm_model_per_gate_defaults(monkeypatch, tmp_path):
    # Unset: each gate passes its tier alias as `--model` (the moment gates opus, captions sonnet, an unknown
    # gate the mechanical tier). claude resolves an alias to its current model, so no retired id is requested.
    monkeypatch.delenv("FANOPS_LLM_MODEL", raising=False)
    c = Config(root=tmp_path)
    assert [c.llm_model_for(k) for k in ("moments", "moment_hooks", "captions", "unknown_kind")] == [
        "opus",
        "opus",
        "sonnet",
        "sonnet",
    ]


def test_llm_model_without_a_gate_takes_the_strong_tier():
    # A call naming no gate (tag nominator, relevance judge) takes opus; a model the caller names wins.
    from fanops import config

    assert config.resolve_llm_model({}) == "opus"
    assert config.resolve_llm_model({}, "sonnet") == "sonnet"
    assert config.resolve_llm_model({"FANOPS_LLM_MODEL": "haiku"}) == "haiku"


@pytest.mark.parametrize("pin", ["opus", "sonnet", "haiku", "claude-opus-5-5"])
def test_llm_model_claude_override_forces_all_gates(monkeypatch, tmp_path, pin):
    # FANOPS_LLM_MODEL naming a Claude model (a tier alias or a claude- id) forces it on every gate.
    monkeypatch.setenv("FANOPS_LLM_MODEL", pin)
    c = Config(root=tmp_path)
    assert c.llm_model_for("moments") == pin and c.llm_model_for("captions") == pin


@pytest.mark.parametrize("pin", ["grok-4.7", "auto", "gpt-5"])
def test_llm_model_leftover_non_claude_override_is_ignored(monkeypatch, tmp_path, caplog, pin):
    # Negative control (fails on 34481cb2, which passed a grok- pin as given): a pin naming no Claude model never
    # reaches --model. Each gate keeps its tier, and the ignored pin is named in a warning.
    monkeypatch.setenv("FANOPS_LLM_MODEL", pin)
    c = Config(root=tmp_path)
    with caplog.at_level(logging.WARNING):
        assert c.llm_model_for("moments") == "opus" and c.llm_model_for("captions") == "sonnet"
    assert any("FANOPS_LLM_MODEL" in r.getMessage() and pin in r.getMessage() for r in caplog.records)


def test_llm_model_blank_override_falls_back_to_per_gate(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_LLM_MODEL", "   ")  # whitespace-only -> per-gate tiers
    c = Config(root=tmp_path)
    assert c.llm_model_for("moments") == "opus" and c.llm_model_for("captions") == "sonnet"


def test_hook_router_default_off(monkeypatch, tmp_path):
    # M2 structural-hooks router: opt-in, default OFF (observe-only annotation when on; non-regression)
    monkeypatch.delenv("FANOPS_HOOK_ROUTER", raising=False)
    assert Config(root=tmp_path).hook_router is False


def test_hook_router_opt_in(monkeypatch, tmp_path):
    for on in ("1", "true", "yes", "on"):
        monkeypatch.setenv("FANOPS_HOOK_ROUTER", on)
        assert Config(root=tmp_path).hook_router is True


def test_impact_cut_default_off(monkeypatch, tmp_path):
    # M4 structural-hooks: impact-cut producer is a per-format gate, default OFF (non-regression)
    monkeypatch.delenv("FANOPS_IMPACT_CUT", raising=False)
    assert Config(root=tmp_path).impact_cut is False


def test_impact_cut_opt_in(monkeypatch, tmp_path):
    for on in ("1", "true", "yes", "on"):
        monkeypatch.setenv("FANOPS_IMPACT_CUT", on)
        assert Config(root=tmp_path).impact_cut is True


def test_dirs(tmp_path):
    c = Config(root=tmp_path)
    assert c.inbox == tmp_path / "MohFlow-FanOps" / "01_inbox"
    assert c.agent_io == tmp_path / "MohFlow-FanOps" / "04_agent_io"
    assert c.ledger_path == tmp_path / "MohFlow-FanOps" / "00_control" / "ledger.sqlite"
    assert c.legacy_ledger_json_path == tmp_path / "MohFlow-FanOps" / "00_control" / "ledger.json"
    assert c.reports == tmp_path / "MohFlow-FanOps" / "07_reports"


def test_poster_default_dryrun(monkeypatch, tmp_path):
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    assert Config(root=tmp_path).poster_backend == "dryrun"


def test_poster_env_and_key_trimmed(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "  abc123\n")  # surrounding ws only
    c = Config(root=tmp_path)
    assert c.poster_backend == "zernio" and c.zernio_api_key == "abc123"


def test_poster_backend_known_values_pass_through(monkeypatch, tmp_path):
    for v in ("dryrun", "zernio"):
        monkeypatch.setenv("FANOPS_POSTER", v)
        assert Config(root=tmp_path).poster_backend == v


def test_poster_backend_unknown_falls_back_to_dryrun(monkeypatch, tmp_path):
    # W4: a typo'd backend must resolve to dryrun — get_poster falls back to DryRunPoster for any
    # unrecognized value, so a typo would otherwise show a LIVE banner while posting NOTHING.
    monkeypatch.setenv("FANOPS_POSTER", "zernoi")  # typo of "zernio"
    c = Config(root=tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    assert c.poster_backend == "dryrun"
    assert c.is_live_backend is False  # so the banner shows dryrun, never a false LIVE


def test_retired_poster_value_degrades_like_any_unknown(monkeypatch, tmp_path):
    # FANOPS_POSTER=postiz names a retired backend: it is just an unknown value now (W4) — dryrun, never
    # live, never a backend with creds, whatever POSTIZ_API_KEY the .env still carries.
    monkeypatch.setenv("FANOPS_POSTER", "postiz")
    monkeypatch.setenv("POSTIZ_API_KEY", "k")
    monkeypatch.delenv("FANOPS_LIVE", raising=False)
    c = Config(root=tmp_path)
    assert c.poster_backend == "dryrun"
    assert c.is_live is False and c.is_live_backend is False
    assert c.backend_has_creds("postiz") is False


def test_poster_backend_trims_whitespace(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_POSTER", "  zernio\n")  # a .env value can carry surrounding ws
    assert Config(root=tmp_path).poster_backend == "zernio"


def test_clip_profile_defaults_talk(monkeypatch, tmp_path):
    monkeypatch.delenv("FANOPS_CLIP_PROFILE", raising=False)
    assert Config(root=tmp_path).clip_profile == "talk"  # unset -> talk band, today's behavior


def test_clip_profile_env_trimmed(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_CLIP_PROFILE", "  song\n")  # a .env value can carry surrounding ws
    assert Config(root=tmp_path).clip_profile == "song"


def test_llm_model_for_defaults_to_each_calls_tier(monkeypatch, tmp_path):
    monkeypatch.delenv("FANOPS_LLM_MODEL", raising=False)
    c = Config(root=tmp_path)
    assert [c.llm_model_for(k) for k in ("moments", "moment_hooks", "captions")] == ["opus", "opus", "sonnet"]


def test_is_live_backend_requires_backend_and_key(monkeypatch, tmp_path):
    # Stage-6 audit: the "live backend + key" guard gates the learning passes and reconcile at
    # three sites — one property is its single home so the definition of "live" can't drift.
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    assert Config(root=tmp_path).is_live_backend is False  # dryrun: never live, key or not
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    assert Config(root=tmp_path).is_live_backend is False  # live backend but NO key
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    assert Config(root=tmp_path).is_live_backend is True


def test_is_live_backend_logs_when_registry_unreadable(monkeypatch, tmp_path, caplog):
    # high: is_live + no global creds falls through to per-channel readiness; a TORN accounts.json
    # (load_accounts_safe err) froze the learn/reconcile passes by returning False with NO signal — the
    # operator saw learning frozen and no reason. Keep the fail-safe False, but log WHY.
    monkeypatch.setenv("FANOPS_LIVE", "1")  # operator intends live
    monkeypatch.delenv("FANOPS_POSTER", raising=False)  # dryrun global -> no backend creds -> fall through
    monkeypatch.setattr("fanops.accounts.load_accounts_safe", lambda cfg: (None, "corrupt accounts.json"))
    with caplog.at_level(logging.WARNING):
        live = Config(root=tmp_path).is_live_backend
    assert live is False  # still fail-safe (not provably live)
    assert any("account" in r.getMessage().lower() for r in caplog.records)


def test_effective_publish_mode_logs_on_accounts_error(monkeypatch, tmp_path, caplog):
    # Accounts read failure → 'unknown' (never confident 'live').
    monkeypatch.setenv("FANOPS_LIVE", "1")

    def boom(cfg):
        raise ControlFileError("corrupt")

    monkeypatch.setattr("fanops.accounts.Accounts.load", boom)
    with caplog.at_level(logging.WARNING):
        mode = Config(root=tmp_path).effective_publish_mode()
    assert mode == "unknown"
    assert any("account" in r.getMessage().lower() for r in caplog.records)


def test_burn_subs_defaults_on_and_respects_env(monkeypatch, tmp_path):
    # DEFAULT ON: transcript captions ship live; music batches opt out per-batch. Only off-words disable.
    # (conftest forces it OFF for hermeticity, so delenv to read the true default.)
    monkeypatch.delenv("FANOPS_BURN_SUBS", raising=False)
    assert Config(root=tmp_path).burn_subs is True  # default ON (unset)
    monkeypatch.setenv("FANOPS_BURN_SUBS", "")
    assert Config(root=tmp_path).burn_subs is True  # blank stays ON
    monkeypatch.setenv("FANOPS_BURN_SUBS", "maybe")
    with pytest.raises(ValueError):
        _ = Config(root=tmp_path).burn_subs  # junk refuses (not silently ON)
    monkeypatch.setenv("FANOPS_BURN_SUBS", "0")
    assert Config(root=tmp_path).burn_subs is False
    monkeypatch.setenv("FANOPS_BURN_SUBS", "off")
    assert Config(root=tmp_path).burn_subs is False
    monkeypatch.setenv("FANOPS_BURN_SUBS", "1")
    assert Config(root=tmp_path).burn_subs is True


def test_isolate_vocals_defaults_on_and_respects_env(monkeypatch, tmp_path):
    # DEFAULT ON: stripping the beat (Demucs) before Whisper is the music-transcription fix; it
    # fails open to raw audio when demucs is absent, so ON is safe. Only off-words disable it.
    # (conftest forces it OFF for hermeticity, so delenv to read the true default.)
    monkeypatch.delenv("FANOPS_ISOLATE_VOCALS", raising=False)
    assert Config(root=tmp_path).isolate_vocals is True
    monkeypatch.setenv("FANOPS_ISOLATE_VOCALS", "0")
    assert Config(root=tmp_path).isolate_vocals is False
    monkeypatch.setenv("FANOPS_ISOLATE_VOCALS", "off")
    assert Config(root=tmp_path).isolate_vocals is False
    monkeypatch.setenv("FANOPS_ISOLATE_VOCALS", "1")
    assert Config(root=tmp_path).isolate_vocals is True


def test_asr_model_defaults_medium_and_respects_env(monkeypatch, tmp_path):
    # Default "medium" — fast enough to transcribe a long (~26min) source within the whisper timeout on
    # CPU. Override pins large-v3 (max accuracy) on a fast host.
    monkeypatch.delenv("FANOPS_ASR_MODEL", raising=False)
    assert Config(root=tmp_path).asr_model == "medium"
    monkeypatch.setenv("FANOPS_ASR_MODEL", " large-v3 ")
    assert Config(root=tmp_path).asr_model == "large-v3"


def test_asr_model_for_scales_with_source_duration(monkeypatch, tmp_path):
    # MOL-481: timeout-aware selection — short sources upgrade to large-v3 when RTF fits; long sources
    # step down past medium when duration*RTF would blow the whisper timeout budget on CPU.
    monkeypatch.delenv("FANOPS_ASR_MODEL", raising=False)
    cfg = Config(root=tmp_path)
    assert cfg.asr_model_for(60) == "large-v3"  # 1-min source -> accuracy is free
    assert cfg.asr_model_for(3600) == "small"  # 1-hour source -> medium too slow on CPU
    assert cfg.asr_model_for(None) == "small"  # unknown duration -> conservative fit


def test_asr_model_for_no_medium_inversion_on_long_cpu(monkeypatch, tmp_path):
    # Incident regression: medium @ RTF~1.6 cannot finish a 30min source within the 1.5x timeout.
    monkeypatch.delenv("FANOPS_ASR_MODEL", raising=False)
    cfg = Config(root=tmp_path)
    for dur in (1801, 2000, 2700):
        assert cfg.asr_model_for(float(dur)) != "medium"


def test_asr_model_for_prefers_large_v3_whenever_it_fits(monkeypatch, tmp_path):
    # Subtitle-garbage incident (2026-07-12): the old fixed 300s gate stranded every real source
    # (all >5min) on medium — the proven EN+AR winner (large-v3) was unreachable by construction.
    # The chain now always STARTS at large-v3; only the timeout budget steps it down.
    monkeypatch.delenv("FANOPS_ASR_MODEL", raising=False)
    cfg = Config(root=tmp_path)
    assert cfg.asr_model_for(600.0) == "large-v3"  # 10-min source: 600*2.5 fits the 2640s budget
    assert cfg.asr_model_for(1589.0) == "medium"  # 26.5-min: large-v3 blows the budget -> medium


def test_asr_model_for_downgrades_on_timeout_attempts(monkeypatch, tmp_path):
    monkeypatch.delenv("FANOPS_ASR_MODEL", raising=False)
    cfg = Config(root=tmp_path)
    base = cfg.asr_model_for(3600.0)
    assert cfg.asr_model_for(3600.0, timeout_attempts=1) != base
    assert cfg.asr_model_for(3600.0, timeout_attempts=2) == "base"


def test_asr_model_for_honors_operator_pin_over_duration(monkeypatch, tmp_path):
    # An explicit FANOPS_ASR_MODEL is the operator's call and wins verbatim, regardless of duration.
    monkeypatch.setenv("FANOPS_ASR_MODEL", "small")
    cfg = Config(root=tmp_path)
    assert cfg.asr_model_for(60) == "small" and cfg.asr_model_for(3600) == "small"


def test_asr_language_defaults_en_ar_and_respects_env(monkeypatch, tmp_path):
    # Default "en,ar" — pins BOTH candidates (the runner detects per segment, handling mixed EN+AR in
    # one source). An operator can pin a single language e.g. "ar" for the ~3x decode speedup.
    monkeypatch.delenv("FANOPS_ASR_LANGUAGE", raising=False)
    assert Config(root=tmp_path).asr_language == "en,ar"
    monkeypatch.setenv("FANOPS_ASR_LANGUAGE", "ar")
    assert Config(root=tmp_path).asr_language == "ar"


def test_subtitle_font_default_and_override(monkeypatch, tmp_path):
    monkeypatch.delenv("FANOPS_SUBTITLE_FONT", raising=False)
    assert Config(root=tmp_path).subtitle_font == "Arial Unicode MS"
    monkeypatch.setenv("FANOPS_SUBTITLE_FONT", "X")
    assert Config(root=tmp_path).subtitle_font == "X"


def test_no_creative_variation_property(tmp_path):
    from fanops.config import Config

    assert not hasattr(Config(root=tmp_path), "creative_variation")


def test_variant_learning_defaults_off(monkeypatch, tmp_path):
    from fanops.config import Config

    for k in ("FANOPS_VARIANT_LEARNING", "FANOPS_VARIANT_MIN_POSTS", "FANOPS_VARIANT_MIN_GAP"):
        monkeypatch.delenv(k, raising=False)
    c = Config(root=tmp_path)
    assert c.variant_learning is False
    assert c.variant_min_posts == 3
    assert c.variant_min_gap == 10.0


def test_variant_learning_env_overrides(monkeypatch, tmp_path):
    from fanops.config import Config

    monkeypatch.setenv("FANOPS_VARIANT_LEARNING", "1")
    monkeypatch.setenv("FANOPS_VARIANT_MIN_POSTS", "5")
    monkeypatch.setenv("FANOPS_VARIANT_MIN_GAP", "25")
    c = Config(root=tmp_path)
    assert c.variant_learning is True and c.variant_min_posts == 5 and c.variant_min_gap == 25.0


def test_variant_transfer_defaults_off(monkeypatch, tmp_path):
    from fanops.config import Config

    for k in ("FANOPS_VARIANT_TRANSFER", "FANOPS_VARIANT_TRANSFER_MIN_DONORS", "FANOPS_VARIANT_TRANSFER_MAX_HOOKS"):
        monkeypatch.delenv(k, raising=False)
    c = Config(root=tmp_path)
    assert c.variant_transfer is False
    assert c.variant_transfer_min_donors == 2
    assert c.variant_transfer_max_hooks == 2


def test_variant_transfer_env_overrides(monkeypatch, tmp_path):
    from fanops.config import Config

    monkeypatch.setenv("FANOPS_VARIANT_TRANSFER", "yes")
    monkeypatch.setenv("FANOPS_VARIANT_TRANSFER_MIN_DONORS", "3")
    monkeypatch.setenv("FANOPS_VARIANT_TRANSFER_MAX_HOOKS", "1")
    c = Config(root=tmp_path)
    assert c.variant_transfer is True
    assert c.variant_transfer_min_donors == 3
    assert c.variant_transfer_max_hooks == 1


def test_variant_transfer_bad_ints_raise_at_settings_validate(tmp_path, monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("FANOPS_VARIANT_TRANSFER", "1")
    monkeypatch.setenv("FANOPS_VARIANT_TRANSFER_MIN_DONORS", "notanint")
    with pytest.raises(ValidationError):
        _validate_settings()


def test_config_has_review_dir(tmp_path):
    from fanops.config import Config

    cfg = Config(root=tmp_path)
    assert cfg.review == cfg.base / "00_review"  # the discovery review folder
    # approved subfolder convention (used by intake) is review/approved
    assert (cfg.review / "approved").name == "approved"


def test_variant_amplify_defaults_off(monkeypatch, tmp_path):
    from fanops.config import Config

    for k in (
        "FANOPS_VARIANT_AMPLIFY",
        "FANOPS_VARIANT_AMPLIFY_MIN_POSTS",
        "FANOPS_VARIANT_AMPLIFY_MIN_GAP",
        "FANOPS_VARIANT_AMPLIFY_MIN_STREAK",
    ):
        monkeypatch.delenv(k, raising=False)
    c = Config(root=tmp_path)
    assert c.variant_amplify is False
    assert c.variant_amplify_min_posts == 8
    assert c.variant_amplify_min_gap == 25.0
    assert c.variant_amplify_min_streak == 3


def test_variant_amplify_env_overrides(monkeypatch, tmp_path):
    from fanops.config import Config

    monkeypatch.setenv("FANOPS_VARIANT_AMPLIFY", "1")
    monkeypatch.setenv("FANOPS_VARIANT_AMPLIFY_MIN_POSTS", "12")
    monkeypatch.setenv("FANOPS_VARIANT_AMPLIFY_MIN_GAP", "40")
    monkeypatch.setenv("FANOPS_VARIANT_AMPLIFY_MIN_STREAK", "5")
    c = Config(root=tmp_path)
    assert c.variant_amplify is True
    assert c.variant_amplify_min_posts == 12
    assert c.variant_amplify_min_gap == 40.0
    assert c.variant_amplify_min_streak == 5


@pytest.mark.parametrize(
    ("var", "value"),
    [
        pytest.param(
            "FANOPS_VARIANT_AMPLIFY_MIN_POSTS", "nope", id="variant_amplify_bad_env_raises_at_settings_validate"
        ),
        pytest.param("FANOPS_VARIANT_UCB_C", "abc", id="variant_ucb_c_bad_raises_at_settings_validate"),
        pytest.param(
            "FANOPS_CONCURRENT_WORKERS", "notanint", id="concurrent_workers_bad_int_raises_at_settings_validate"
        ),
    ],
)
def test_a_variant_or_worker_setting_that_is_not_a_number_is_refused(tmp_path, monkeypatch, var, value):
    from pydantic import ValidationError

    monkeypatch.setenv(var, value)
    with pytest.raises(ValidationError):
        _validate_settings()


def test_variant_ucb_defaults_off_and_sqrt2(monkeypatch, tmp_path):
    import math

    from fanops.config import Config

    for k in ("FANOPS_VARIANT_UCB", "FANOPS_VARIANT_UCB_C"):
        monkeypatch.delenv(k, raising=False)
    c = Config(root=tmp_path)
    assert c.variant_ucb is False  # default OFF -> v2 greedy stays the allocator
    assert c.variant_ucb_c == math.sqrt(2)  # UCB1 standard exploration weight


def test_variant_ucb_env_overrides(monkeypatch, tmp_path):
    from fanops.config import Config

    monkeypatch.setenv("FANOPS_VARIANT_UCB", "1")
    monkeypatch.setenv("FANOPS_VARIANT_UCB_C", "0.5")
    c = Config(root=tmp_path)
    assert c.variant_ucb is True and c.variant_ucb_c == 0.5


def test_publish_lead_minutes_default_zero(monkeypatch):
    from fanops.config import Config

    monkeypatch.delenv("FANOPS_PUBLISH_LEAD_MINUTES", raising=False)
    assert Config().publish_lead_minutes == 0


@pytest.mark.parametrize(
    ("value", "minutes"),
    [
        pytest.param("120", 120, id="reads_env"),
        # A negative lead would shift the anchor BEFORE base and could invert the editable window;
        # unlike the other int knobs, this one MUST guard negatives (mirrors variant_ucb_c).
        pytest.param("-30", 0, id="negative_clamps_to_zero"),
    ],
)
def test_publish_lead_minutes_from_env(monkeypatch, value, minutes):
    from fanops.config import Config

    monkeypatch.setenv("FANOPS_PUBLISH_LEAD_MINUTES", value)
    assert Config().publish_lead_minutes == minutes


@pytest.mark.parametrize(
    ("var", "value"),
    [
        pytest.param(
            "FANOPS_PUBLISH_LEAD_MINUTES", "not-a-number", id="publish_lead_minutes_non_int_raises_at_settings_validate"
        ),
        pytest.param("FANOPS_GC_KEEP_DAYS", "garbage", id="gc_keep_days_bad_int_raises_at_settings_validate"),
    ],
)
def test_a_day_or_minute_setting_that_is_not_a_number_is_refused(monkeypatch, tmp_path, var, value):
    from pydantic import ValidationError

    monkeypatch.setenv(var, value)
    with pytest.raises(ValidationError):
        _validate_settings()


def test_aware_reframe_flag_default_off_and_env_on(tmp_path, monkeypatch):
    # Theme 2: the upper-third crop bias is OPT-IN (mirrors burn_subs). Default OFF -> today's
    # centered reframe; only the explicit on-words enable it.
    monkeypatch.delenv("FANOPS_AWARE_REFRAME", raising=False)
    assert Config(root=tmp_path).aware_reframe is False
    monkeypatch.setenv("FANOPS_AWARE_REFRAME", "1")
    assert Config(root=tmp_path).aware_reframe is True
    monkeypatch.setenv("FANOPS_AWARE_REFRAME", "off")
    assert Config(root=tmp_path).aware_reframe is False


def test_require_full_objective_default_off_and_opt_in(monkeypatch, tmp_path):
    # T4 opt-in: block amplify on a DEGRADED-lift winner (a partial objective). Default OFF (learning
    # stays conservative); only explicit on-words enable. Mirrors burn_subs.
    monkeypatch.delenv("FANOPS_REQUIRE_FULL_OBJECTIVE", raising=False)
    assert Config(root=tmp_path).require_full_objective is False
    for on in ("1", "true", "yes", "on"):
        monkeypatch.setenv("FANOPS_REQUIRE_FULL_OBJECTIVE", on)
        assert Config(root=tmp_path).require_full_objective is True


def test_gc_keep_days_config(monkeypatch, tmp_path):
    # content-lifecycle Phase 3: FANOPS_GC_KEEP_DAYS sets the gc retention window; DEFAULT 30; clamped >= 1;
    # non-int -> default. Mirrors publish_lead_minutes.
    monkeypatch.delenv("FANOPS_GC_KEEP_DAYS", raising=False)
    assert Config(root=tmp_path).gc_keep_days == 30  # default
    monkeypatch.setenv("FANOPS_GC_KEEP_DAYS", "90")
    assert Config(root=tmp_path).gc_keep_days == 90


def test_concurrent_sources_default_off_and_opt_in(tmp_path, monkeypatch):
    # Parallel per-source pipeline is OPT-IN (mirrors burn_subs): default OFF -> the byte-identical
    # sequential path; only the explicit on-words enable it. Anything else stays OFF.
    monkeypatch.delenv("FANOPS_CONCURRENT_SOURCES", raising=False)
    assert Config(root=tmp_path).concurrent_sources is False
    for on in ("1", "true", "yes", "on"):
        monkeypatch.setenv("FANOPS_CONCURRENT_SOURCES", on)
        assert Config(root=tmp_path).concurrent_sources is True
    monkeypatch.setenv("FANOPS_CONCURRENT_SOURCES", "off")
    assert Config(root=tmp_path).concurrent_sources is False
    monkeypatch.setenv("FANOPS_CONCURRENT_SOURCES", "")
    assert Config(root=tmp_path).concurrent_sources is False


def test_concurrent_workers_default_and_clamp(tmp_path, monkeypatch):
    # Pool size: default 4; a bad int falls back to 4; clamped >= 1 (a pool of 0 would hang — a
    # deadlock-guard violation). Mirrors the publish_lead_minutes / variant_ucb_c clamp shape.
    monkeypatch.delenv("FANOPS_CONCURRENT_WORKERS", raising=False)
    assert Config(root=tmp_path).concurrent_workers == 4  # default
    monkeypatch.setenv("FANOPS_CONCURRENT_WORKERS", "8")
    assert Config(root=tmp_path).concurrent_workers == 8  # honored
    monkeypatch.setenv("FANOPS_CONCURRENT_WORKERS", "1")
    assert Config(root=tmp_path).concurrent_workers == 1  # minimum
    monkeypatch.setenv("FANOPS_CONCURRENT_WORKERS", "0")
    assert Config(root=tmp_path).concurrent_workers == 1  # clamped up from 0 (no hang)
    monkeypatch.setenv("FANOPS_CONCURRENT_WORKERS", "-3")
    assert Config(root=tmp_path).concurrent_workers == 1  # clamped up from negative


def test_config_live_reread_after_env_mutation(tmp_path, monkeypatch):
    # Go-live dual-write is visible on the next Config() (live os.getenv per property read).
    monkeypatch.delenv("FANOPS_LIVE", raising=False)
    assert Config(root=tmp_path).is_live is False
    monkeypatch.setenv("FANOPS_LIVE", "1")
    assert Config(root=tmp_path).is_live is True


def test_settings_bad_numeric_names_field_in_validation_error(tmp_path, monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("FANOPS_CONCURRENT_WORKERS", "four")
    with pytest.raises(ValidationError) as ei:
        _validate_settings()
    assert "FANOPS_CONCURRENT_WORKERS" in str(ei.value)


def test_settings_poster_typo_raises_at_boundary(monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("FANOPS_POSTER", "zernoi")
    with pytest.raises(ValidationError) as ei:
        _validate_settings()
    assert "FANOPS_POSTER" in str(ei.value)
    monkeypatch.setenv("FANOPS_POSTER", "postiz")  # a retired backend is unrecognized too
    with pytest.raises(ValidationError):
        _validate_settings()


def test_settings_poster_empty_ok_at_boundary(tmp_path):
    assert Config(tmp_path, env={}).settings.poster_backend() == "dryrun"


def test_settings_bool_typo_raises_at_boundary(monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("FANOPS_BURN_SUBS", "maybee")
    with pytest.raises(ValidationError) as ei:
        _validate_settings()
    assert "FANOPS_BURN_SUBS" in str(ei.value)


def test_settings_bool_empty_and_off_words_ok_at_boundary(tmp_path):
    said = Config(tmp_path, env={"FANOPS_BURN_SUBS": "off", "FANOPS_LIVE": "1"}).settings
    assert (said.FANOPS_BURN_SUBS, said.FANOPS_LIVE, said.FANOPS_REQUIRE_FULL_OBJECTIVE) == ("off", "1", "")


def test_config_init_does_not_load_dotenv(tmp_path, monkeypatch):
    sentinel = "BRIEF02_CONFIG_SENTINEL"
    monkeypatch.delenv(sentinel, raising=False)
    (tmp_path / ".env").write_text(f"{sentinel}=from_dotenv\n")
    Config(root=tmp_path)
    assert os.environ.get(sentinel) is None


def test_config_fanops_root_from_process_env(tmp_path, monkeypatch):
    monkeypatch.delenv("FANOPS_ROOT", raising=False)
    monkeypatch.setenv("FANOPS_ROOT", str(tmp_path))
    assert Config().root == tmp_path.resolve()


def test_config_fanops_root_expanduser(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    target = home / "fanops-root"
    target.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FANOPS_ROOT", "~/fanops-root")
    assert Config().root == target.resolve()


def test_config_explicit_root_beats_fanops_root(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    monkeypatch.setenv("FANOPS_ROOT", str(other))
    assert Config(root=explicit).root == explicit


def test_config_root_source_tracks_origin(tmp_path, monkeypatch):
    # root_source is additive metadata used by daemon.root_divergence to tell a deliberate root from a
    # silent cwd fallback; the root PICKED is unchanged (asserted by the sibling precedence tests).
    monkeypatch.delenv("FANOPS_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert Config().root_source == "cwd"
    monkeypatch.setenv("FANOPS_ROOT", str(tmp_path))
    assert Config().root_source == "env"
    assert Config(root=tmp_path).root_source == "arg"  # explicit arg wins even with FANOPS_ROOT set


@pytest.mark.parametrize(
    ("env", "want"), [({}, 80), ({"FANOPS_CORPUS_TARGET": "24"}, 24), ({"FANOPS_CORPUS_TARGET": "0"}, 80)]
)
def test_corpus_target_default_80(tmp_path, env, want):
    """F-5 / MOL-632: FANOPS_CORPUS_TARGET default 80; override and invalid/0 fallback."""
    cfg = Config(tmp_path, env=env)
    assert (cfg.corpus_target, cfg.settings.FANOPS_CORPUS_TARGET) == (want, want)


def test_corpus_target_that_is_no_number_falls_back(tmp_path):
    # The property falls back; `settings` refuses (test_a_setting_that_does_not_parse_is_refused_by_name).
    assert Config(tmp_path, env={"FANOPS_CORPUS_TARGET": "nope"}).corpus_target == 80


def test_two_configs_do_not_see_each_others_settings(tmp_path):
    """The process says FANOPS_ISOLATE_VOCALS=0 (tests/conftest.py); neither of these two may read it there."""
    a = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0", "FANOPS_LLM_MODEL": "haiku", "FANOPS_GC_KEEP_DAYS": "7"})
    b = Config(tmp_path, env={})
    assert (a.smart_framing, a.llm_model_for("moments"), a.gc_keep_days) == (False, "haiku", 7)
    assert (b.smart_framing, b.llm_model_for("moments"), b.gc_keep_days) == (True, "opus", 30)
    assert (a.settings.FANOPS_GC_KEEP_DAYS, b.settings.FANOPS_GC_KEEP_DAYS) == (7, 30)
    assert a.isolate_vocals and b.isolate_vocals and a.settings.FANOPS_ISOLATE_VOCALS == ""


def test_the_folder_comes_from_the_given_environment(tmp_path):
    cfg = Config(env={"FANOPS_ROOT": str(tmp_path)})
    assert (cfg.root, cfg.root_source) == (tmp_path.resolve(), "env")


def test_a_setting_written_later_is_seen(tmp_path):
    """Go-Live writes a switch while the Studio runs."""
    env = {}
    cfg = Config(tmp_path, env=env)
    assert (cfg.settings.FANOPS_LIVE, cfg.is_live) == ("", False)
    env["FANOPS_LIVE"] = "1"
    assert (cfg.settings.FANOPS_LIVE, cfg.is_live) == ("1", True)


def test_a_setting_that_does_not_parse_is_refused_by_name(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_GC_KEEP_DAYS": "3O", "FANOPS_LIVE": "maybee"})
    with pytest.raises(ControlFileError, match=r"FANOPS_LIVE: .*maybee"):
        _ = cfg.settings
    del cfg.env["FANOPS_LIVE"]
    with pytest.raises(ControlFileError, match="FANOPS_GC_KEEP_DAYS"):
        _ = cfg.settings


def test_config_carries_the_host_it_is_given(tmp_path):
    from fanops.host import Host
    from tests.fakes import FakeHost

    host = FakeHost()
    assert Config(tmp_path, host=host).host is host
    assert type(Config(tmp_path).host) is Host


def test_bool_word_is_tri_state_and_keeps_invalid_distinct_from_unset():
    """The shared parser's whole contract. None means "no recognized word" — it is deliberately
    NOT the same fact as "unset", because Config.is_live has to tell those apart (a present-but-
    misspelled FANOPS_LIVE must fail to dryrun, never fall through to the poster derivation). A
    caller distinguishes them by testing the raw string for blankness BEFORE reading this None."""
    from fanops.config import bool_word

    for on in ("1", "true", "yes", "on", "TRUE", "  On  "):
        assert bool_word(on) is True, on
    for off in ("0", "false", "no", "off", "OFF", "  oFf "):
        assert bool_word(off) is False, off
    for none in (None, "", "   ", "garbage", "maybe", "2", "-1", "1.5", "abc"):
        assert bool_word(none) is None, none


def test_env_bool_unrecognized_words_must_not_silently_equal_default():
    """An on-word wins, an off-word wins. An unrecognized WORD must not collapse to `default`
    (that silent fail-open is a defect). Unset/blank may still mean 'use default'."""
    from fanops.config import env_bool

    for default in (True, False):
        assert env_bool("1", default=default) is True
        assert env_bool("off", default=default) is False
        for blank in (None, "", "   "):
            assert env_bool(blank, default=default) is default
        for junk in ("garbage", "maybe", "2", "-1", "1.5"):
            with pytest.raises(ValueError):
                env_bool(junk, default=default)


def test_config_and_settings_share_one_boolean_vocabulary(monkeypatch, tmp_path):
    """The duplication this replaced: config.py hand-copied the on-word tuple into twenty property
    bodies and settings.py declared its own frozenset, so a word added to one and not the other
    would mean a flag read differently depending on which module asked. Both now route through the
    same parser, so the vocabularies cannot drift apart."""
    from fanops import settings as settings_mod
    from fanops.config import bool_word

    assert settings_mod.bool_word is bool_word  # imported, not re-declared
    for word in ("1", "true", "yes", "on", "0", "false", "no", "off"):
        assert settings_mod._validate_bool_word(word) == word  # accepted by the typed boundary
        assert bool_word(word) is not None  # ...and by the runtime read path
    for bad in ("garbage", "maybe", "2"):
        assert bool_word(bad) is None
        with pytest.raises(ValueError):
            settings_mod._validate_bool_word(bad)


def test_config_and_settings_share_one_leaf_ownership():
    """WP1: one _VALID_BACKENDS (Config + Settings + accounts), scrape parsers already single. Identity — a re-declaration in settings would fail `is`."""
    from fanops import accounts as accounts_mod
    from fanops import settings as settings_mod
    from fanops.config import (
        _VALID_BACKENDS,
        parse_scrape_cap,
        parse_scrape_delay,
    )

    assert settings_mod._VALID_BACKENDS is _VALID_BACKENDS
    assert accounts_mod._VALID_BACKENDS is _VALID_BACKENDS
    assert settings_mod.parse_scrape_delay is parse_scrape_delay
    assert settings_mod.parse_scrape_cap is parse_scrape_cap


@pytest.mark.parametrize(("raw", "want"), ((None, None), ("", None), ("   ", None), (" x ", "x")))
def test_ig_scrape_user_config_settings_agree(tmp_path, raw, want):
    """MOL-828: doctor (Settings) and runtime (Config) agree on FANOPS_IG_SCRAPE_USER blank/pad/unset."""
    cfg = Config(tmp_path, env={} if raw is None else {"FANOPS_IG_SCRAPE_USER": raw})
    assert (cfg.ig_scrape_user, cfg.settings.FANOPS_IG_SCRAPE_USER) == (want, want)


@pytest.mark.parametrize(("raw", "want"), ((None, None), ("", None), ("   ", None), (" x ", "x")))
def test_xdg_cache_home_config_settings_agree(tmp_path, raw, want):
    """MOL-828: Settings.XDG_CACHE_HOME and Config.whisper_cache_root resolve the same stripped root."""
    from pathlib import Path

    cfg = Config(tmp_path, env={} if raw is None else {"XDG_CACHE_HOME": raw})
    assert want == cfg.settings.XDG_CACHE_HOME
    assert cfg.whisper_cache_root == (Path(want) if want else Path.home() / ".cache") / "whisper"


# ---- Wave 3: shared scrape-delay / scrape-cap parsers (one rule, two boundaries) ----


def test_parse_scrape_delay_contract():
    """The delay parser Settings.strict_validate and the runtime reader now share. Unset/blank -> the
    default pair; "0" -> None (pacing off); a good pair round-trips; every malformed shape RAISES so the
    strict boundary can fail loud (the runtime reader catches it and keeps the default)."""
    from fanops.config import _SCRAPE_DELAY_DEFAULT, parse_scrape_delay

    assert parse_scrape_delay(None) == list(_SCRAPE_DELAY_DEFAULT)
    assert parse_scrape_delay("   ") == list(_SCRAPE_DELAY_DEFAULT)
    assert parse_scrape_delay("0") is None
    assert parse_scrape_delay("1.5,4") == [1.5, 4.0]
    assert parse_scrape_delay(" 2 , 5 ") == [2.0, 5.0]
    for bad in ("abc", "1", "1,2,3", "5,2", "-1,3", "2,x"):
        with pytest.raises(ValueError):
            parse_scrape_delay(bad)


def test_parse_scrape_cap_contract():
    """The integer-knob parser (try-cap / co-tag / parallel). Unset/blank -> default; below floor clamps
    to default (a valid re-normalized operator choice); a good value passes; a non-int RAISES."""
    from fanops.config import parse_scrape_cap

    assert parse_scrape_cap(None, default=25, floor=1) == 25
    assert parse_scrape_cap("  ", default=25, floor=1) == 25
    assert parse_scrape_cap("0", default=25, floor=1) == 25  # sub-floor clamps to default
    assert parse_scrape_cap("50", default=25, floor=1) == 50
    assert parse_scrape_cap("0", default=40, floor=0) == 0  # floor=0 keeps an explicit 0
    with pytest.raises(ValueError):
        parse_scrape_cap("lots", default=25, floor=1)


def test_scrape_delay_bad_raises_at_settings_validate_but_runtime_fails_open(monkeypatch, caplog, tmp_path):
    """The two boundaries in one test: doctor's strict path RAISES on a malformed delay, while the Layer A
    runtime reader catches it, breadcrumbs, and keeps the default pacing (a fat-fingered env must never
    silently remove the pacing that the 2026-07-29 account lock proved is load-bearing)."""
    from pydantic import ValidationError

    from fanops.config import _SCRAPE_DELAY_DEFAULT

    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "5,2")  # inverted range
    with pytest.raises(ValidationError) as ei:
        _validate_settings()
    assert "FANOPS_HASHTAG_SCRAPE_DELAY" in str(ei.value)
    with caplog.at_level(logging.WARNING):
        assert Config(root=tmp_path).hashtag_scrape_delay == list(_SCRAPE_DELAY_DEFAULT)  # runtime fails OPEN
    assert any("FANOPS_HASHTAG_SCRAPE_DELAY" in r.getMessage() for r in caplog.records)


def test_scrape_try_cap_noninteger_raises_at_settings_but_runtime_fails_open(monkeypatch):
    """A non-integer try-cap raises at the strict boundary (doctor) yet the runtime reader keeps its
    module default — the strict copy is no longer cosmetic, both route through parse_scrape_cap."""
    from pydantic import ValidationError

    from fanops import config as config_mod
    from fanops import hashtag_refresh

    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_TRY_CAP", "notanint")
    with pytest.raises(ValidationError) as ei:
        _validate_settings()
    assert "FANOPS_HASHTAG_SCRAPE_TRY_CAP" in str(ei.value)
    assert hashtag_refresh._scrape_try_cap() == config_mod._SCRAPE_TRY_CAP_DEFAULT


def test_auto_adopt_is_registered_boolenv(tmp_path):
    """FANOPS_AUTO_ADOPT is a first-class BoolEnv now (not a raw os.getenv typo-stays-ON read): a garbage
    word fails the strict boundary, and a real off-word validates — the daemon reads cfg.auto_adopt so
    "false"/"off" actually turns the drift self-adopt OFF (the old `!= "0"` treated them as ON)."""
    from fanops.config import env_bool
    from fanops.settings import BOOL_ENV_FIELDS

    assert "FANOPS_AUTO_ADOPT" in BOOL_ENV_FIELDS
    typo = Config(tmp_path, env={"FANOPS_AUTO_ADOPT": "maybee"})
    with pytest.raises(ControlFileError, match="FANOPS_AUTO_ADOPT"):
        _ = typo.settings
    with pytest.raises(ValueError, match="maybee"):
        _ = typo.auto_adopt
    off = Config(tmp_path, env={"FANOPS_AUTO_ADOPT": "false"})
    assert (off.settings.FANOPS_AUTO_ADOPT, off.auto_adopt) == ("false", False)
    assert env_bool("false", default=True) is False
    assert env_bool("off", default=True) is False


def test_layer_a_daemon_llm_product_flags_go_through_config():
    """WP2: Layer A / daemon / llm must not getenv product knobs that Config now owns."""
    import inspect

    from fanops import hashtag_refresh as hashtag_refresh_mod
    from fanops import ig_safari_shell
    from fanops.daemon import ensure
    from fanops.llm import claude_json_meta

    delay_src = inspect.getsource(ig_safari_shell.pace_since_last)
    assert "hashtag_scrape_delay" in delay_src
    assert "os.getenv" not in delay_src
    for fn, prop in (
        (hashtag_refresh_mod._scrape_try_cap, "hashtag_scrape_try_cap"),
        (hashtag_refresh_mod._scrape_cotag_enqueue_cap, "hashtag_scrape_cotag_enqueue"),
        (hashtag_refresh_mod._scrape_parallel, "hashtag_scrape_parallel"),
    ):
        src = inspect.getsource(fn)
        assert prop in src and "os.getenv" not in src
    ensure_src = inspect.getsource(ensure)
    assert "cfg.auto_adopt" in ensure_src
    assert 'os.getenv("FANOPS_AUTO_ADOPT")' not in ensure_src
    llm_src = inspect.getsource(claude_json_meta)
    assert 'os.getenv("FANOPS_LLM_MODEL")' not in llm_src


def test_config_scrape_knobs_runtime_fail_open(monkeypatch, tmp_path, caplog):
    """Config is the runtime door: documented defaults, env override, fail-open on junk (doctor still raises)."""
    import logging

    from fanops.config import _SCRAPE_COTAG_ENQUEUE_DEFAULT, _SCRAPE_DELAY_DEFAULT, _SCRAPE_TRY_CAP_DEFAULT

    c = Config(root=tmp_path)
    monkeypatch.delenv("FANOPS_HASHTAG_SCRAPE_DELAY", raising=False)
    monkeypatch.delenv("FANOPS_HASHTAG_SCRAPE_TRY_CAP", raising=False)
    monkeypatch.delenv("FANOPS_HASHTAG_SCRAPE_COTAG_ENQUEUE", raising=False)
    monkeypatch.delenv("FANOPS_HASHTAG_SCRAPE_PARALLEL", raising=False)
    monkeypatch.delenv("FANOPS_AUTO_ADOPT", raising=False)
    assert c.hashtag_scrape_delay == list(_SCRAPE_DELAY_DEFAULT)
    assert c.hashtag_scrape_try_cap == _SCRAPE_TRY_CAP_DEFAULT
    assert c.hashtag_scrape_cotag_enqueue == _SCRAPE_COTAG_ENQUEUE_DEFAULT
    assert c.hashtag_scrape_parallel == 1
    assert c.auto_adopt is True
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "2,5")
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_TRY_CAP", "50")
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_COTAG_ENQUEUE", "7")
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_PARALLEL", "3")
    assert c.hashtag_scrape_delay == [2.0, 5.0]
    assert c.hashtag_scrape_try_cap == 50
    assert c.hashtag_scrape_cotag_enqueue == 7
    assert c.hashtag_scrape_parallel == 3
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "5,2")
    with caplog.at_level(logging.WARNING):
        assert c.hashtag_scrape_delay == list(_SCRAPE_DELAY_DEFAULT)
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_TRY_CAP", "notanint")
    assert c.hashtag_scrape_try_cap == _SCRAPE_TRY_CAP_DEFAULT
