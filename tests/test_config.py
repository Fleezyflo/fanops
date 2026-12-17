# tests/test_config.py
import json
import logging
import os
import pytest
from fanops.config import Config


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
    # Unset: every gate follows grok's own default model (None = no `-m`). The pinned grok-4.6 /
    # grok-4.5 these resolved to were retired by the vendor and failed every call ("unknown model id").
    monkeypatch.delenv("FANOPS_LLM_MODEL", raising=False)
    c = Config(root=tmp_path)
    assert c.llm_model_for("moments") is None
    assert c.llm_model_for("captions") is None
    assert c.llm_model_for("unknown_kind") is None

def test_llm_model_tiers_split_with_one_edit(monkeypatch, tmp_path):
    # Both tiers stay wired per gate, so pinning one is one edit to _GROK_MODEL_ALIASES: the moment
    # gates and a call naming no gate (tag nominator, relevance judge) take opus, captions take sonnet.
    from fanops import config
    monkeypatch.delenv("FANOPS_LLM_MODEL", raising=False)
    monkeypatch.setitem(config._GROK_MODEL_ALIASES, "opus", "grok-strong")
    monkeypatch.setitem(config._GROK_MODEL_ALIASES, "sonnet", "grok-fast")
    c = Config(root=tmp_path)
    assert [c.llm_model_for(k) for k in ("moments", "moment_hooks", "captions")] == [
        "grok-strong", "grok-strong", "grok-fast"]
    assert config.resolve_grok_model() == "grok-strong"

def test_llm_model_global_override_forces_all_gates(monkeypatch, tmp_path):
    # D1: leftover FANOPS_LLM_MODEL=claude-opus-4-x must not reach -m; each gate keeps its tier.
    monkeypatch.setenv("FANOPS_LLM_MODEL", "claude-opus-4-x")
    c = Config(root=tmp_path)
    assert c.llm_model_for("moments") is None
    assert c.llm_model_for("captions") is None

def test_llm_model_blank_override_falls_back_to_per_gate(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_LLM_MODEL", "   ")               # whitespace-only -> per-gate tiers
    c = Config(root=tmp_path)
    assert c.llm_model_for("moments") is None and c.llm_model_for("captions") is None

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
    monkeypatch.setenv("ZERNIO_API_KEY", "  abc123\n")    # surrounding ws only
    c = Config(root=tmp_path)
    assert c.poster_backend == "zernio" and c.zernio_api_key == "abc123"

def test_poster_backend_known_values_pass_through(monkeypatch, tmp_path):
    for v in ("dryrun", "postiz", "zernio"):
        monkeypatch.setenv("FANOPS_POSTER", v)
        assert Config(root=tmp_path).poster_backend == v

def test_poster_backend_unknown_falls_back_to_dryrun(monkeypatch, tmp_path):
    # W4: a typo'd backend must resolve to dryrun — get_poster falls back to DryRunPoster for any
    # unrecognized value, so a typo would otherwise show a LIVE banner while posting NOTHING.
    monkeypatch.setenv("FANOPS_POSTER", "positz")        # typo of "postiz"
    c = Config(root=tmp_path)
    monkeypatch.setenv("POSTIZ_API_KEY", "k")
    assert c.poster_backend == "dryrun"
    assert c.is_live_backend is False                    # so the banner shows dryrun, never a false LIVE

def test_poster_backend_trims_whitespace(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_POSTER", "  postiz\n")    # a .env value can carry surrounding ws
    assert Config(root=tmp_path).poster_backend == "postiz"

def test_clip_profile_defaults_talk(monkeypatch, tmp_path):
    monkeypatch.delenv("FANOPS_CLIP_PROFILE", raising=False)
    assert Config(root=tmp_path).clip_profile == "talk"     # unset -> talk band, today's behavior

def test_clip_profile_env_trimmed(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_CLIP_PROFILE", "  song\n")   # a .env value can carry surrounding ws
    assert Config(root=tmp_path).clip_profile == "song"

def test_responder_defaults_llm_when_unset(monkeypatch, tmp_path):
    # Foundation honesty: empty/unset FANOPS_RESPONDER resolves to llm (docs/CONFIG.md). Presence of
    # `claude` on PATH never auto-toggles — only this env resolution does. Whitespace-empty is unset.
    monkeypatch.delenv("FANOPS_RESPONDER", raising=False)
    assert Config(root=tmp_path).responder_mode == "llm"
    monkeypatch.setenv("FANOPS_RESPONDER", "  ")
    assert Config(root=tmp_path).responder_mode == "llm"

def test_responder_manual_now_hard_refused(monkeypatch, tmp_path):
    # The no-op manual responder was retired: FANOPS_RESPONDER=manual is a HARD REFUSE, not a mode.
    monkeypatch.setenv("FANOPS_RESPONDER", "manual")
    with pytest.raises(ValueError):
        Config(root=tmp_path).responder_mode

def test_responder_llm_explicit(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    assert Config(root=tmp_path).responder_mode == "llm"

def test_llm_transport_defaults_claude_when_unset(monkeypatch, tmp_path):
    # D1: unset FANOPS_LLM_TRANSPORT resolves to grok (the only transport).
    monkeypatch.delenv("FANOPS_LLM_TRANSPORT", raising=False)
    cfg = Config(root=tmp_path)
    assert cfg.llm_transport == "grok" and cfg.llm_cli_binary == "grok"

def test_llm_transport_grok(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    cfg = Config(root=tmp_path)
    assert cfg.llm_transport == "grok" and cfg.llm_cli_binary == "grok"

def test_llm_transport_claude_env_is_ignored(monkeypatch, tmp_path, caplog):
    # D1: leftover FANOPS_LLM_TRANSPORT=claude cannot select another CLI.
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "claude")
    with caplog.at_level(logging.WARNING):
        cfg = Config(root=tmp_path)
        assert cfg.llm_transport == "grok" and cfg.llm_cli_binary == "grok"
    assert any("FANOPS_LLM_TRANSPORT" in r.getMessage() for r in caplog.records)

def test_llm_model_for_maps_aliases_when_transport_grok(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    monkeypatch.delenv("FANOPS_LLM_MODEL", raising=False)
    c = Config(root=tmp_path)
    assert c.llm_model_for("moments") is None
    assert c.llm_model_for("moment_hooks") is None
    assert c.llm_model_for("captions") is None

def test_llm_model_for_grok_pin_passthrough(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "grok")
    monkeypatch.setenv("FANOPS_LLM_MODEL", "grok-4.6")
    c = Config(root=tmp_path)
    assert c.llm_model_for("captions") == "grok-4.6"

def test_llm_model_for_claude_unchanged(monkeypatch, tmp_path):
    # D1: aliases always apply (transport is always grok).
    monkeypatch.delenv("FANOPS_LLM_TRANSPORT", raising=False)
    monkeypatch.delenv("FANOPS_LLM_MODEL", raising=False)
    c = Config(root=tmp_path)
    assert c.llm_model_for("moments") is None
    assert c.llm_model_for("captions") is None

def test_llm_transport_unknown_warns_and_falls_back(monkeypatch, tmp_path, caplog):
    # D1: unknown leftover cannot select another CLI — resolve ignores it and returns grok.
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "openai")
    with caplog.at_level(logging.WARNING):
        cfg = Config(root=tmp_path)
        assert cfg.llm_transport == "grok"
    assert any("FANOPS_LLM_TRANSPORT" in r.getMessage() for r in caplog.records)

def test_is_live_backend_requires_backend_and_key(monkeypatch, tmp_path):
    # Stage-6 audit: the "live backend + key" guard gates the learning passes and reconcile at
    # three sites — one property is its single home so the definition of "live" can't drift.
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    assert Config(root=tmp_path).is_live_backend is False        # dryrun: never live, key or not
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    assert Config(root=tmp_path).is_live_backend is False        # live backend but NO key
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    assert Config(root=tmp_path).is_live_backend is True

def test_is_live_backend_postiz_uses_postiz_key(monkeypatch, tmp_path):
    # M2: a Postiz deployment is live on POSTIZ_API_KEY. The redefinition that unfreezes the learning
    # loop on Postiz. dryrun/zernio truth tables stay byte-identical (above).
    monkeypatch.setenv("FANOPS_POSTER", "postiz")
    monkeypatch.delenv("POSTIZ_API_KEY", raising=False)
    assert Config(root=tmp_path).is_live_backend is False        # postiz but NO postiz key
    monkeypatch.setenv("POSTIZ_API_KEY", "pk")
    assert Config(root=tmp_path).is_live_backend is True         # postiz + postiz key → live

def test_responder_mode_unknown_hard_refuses(monkeypatch, tmp_path):
    # Typo policy is now FAIL LOUD, not warn->manual: there is no manual mode to fall back to, so an
    # unknown FANOPS_RESPONDER (e.g. 'llmm') RAISES rather than silently disabling the answer path.
    # Empty/unset alone still resolves to llm — only a NON-EMPTY bad value raises.
    monkeypatch.setenv("FANOPS_RESPONDER", "llmm")               # typo of "llm"
    with pytest.raises(ValueError):
        Config(root=tmp_path).responder_mode

def test_is_live_backend_logs_when_registry_unreadable(monkeypatch, tmp_path, caplog):
    # high: is_live + no global creds falls through to per-channel readiness; a TORN accounts.json
    # (load_accounts_safe err) froze the learn/reconcile passes by returning False with NO signal — the
    # operator saw learning frozen and no reason. Keep the fail-safe False, but log WHY.
    monkeypatch.setenv("FANOPS_LIVE", "1")                       # operator intends live
    monkeypatch.delenv("FANOPS_POSTER", raising=False)          # dryrun global -> no backend creds -> fall through
    monkeypatch.setattr("fanops.accounts.load_accounts_safe", lambda cfg: (None, "corrupt accounts.json"))
    with caplog.at_level(logging.WARNING):
        live = Config(root=tmp_path).is_live_backend
    assert live is False                                        # still fail-safe (not provably live)
    assert any("account" in r.getMessage().lower() for r in caplog.records)

def test_effective_publish_mode_logs_on_accounts_error(monkeypatch, tmp_path, caplog):
    # Accounts read failure → 'unknown' (never confident 'live').
    monkeypatch.setenv("FANOPS_LIVE", "1")
    def boom(cfg): raise RuntimeError("corrupt")
    monkeypatch.setattr("fanops.accounts.Accounts.load", boom)
    with caplog.at_level(logging.WARNING):
        mode = Config(root=tmp_path).effective_publish_mode()
    assert mode == "unknown"
    assert any("account" in r.getMessage().lower() for r in caplog.records)

def test_burn_subs_defaults_on_and_respects_env(monkeypatch, tmp_path):
    # DEFAULT ON: transcript captions ship live; music batches opt out per-batch. Only off-words disable.
    # (conftest forces it OFF for hermeticity, so delenv to read the true default.)
    monkeypatch.delenv("FANOPS_BURN_SUBS", raising=False)
    assert Config(root=tmp_path).burn_subs is True            # default ON (unset)
    monkeypatch.setenv("FANOPS_BURN_SUBS", "")
    assert Config(root=tmp_path).burn_subs is True            # blank stays ON
    monkeypatch.setenv("FANOPS_BURN_SUBS", "maybe")
    with pytest.raises(ValueError):
        Config(root=tmp_path).burn_subs                       # junk refuses (not silently ON)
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
    assert cfg.asr_model_for(60) == "large-v3"        # 1-min source -> accuracy is free
    assert cfg.asr_model_for(3600) == "small"         # 1-hour source -> medium too slow on CPU
    assert cfg.asr_model_for(None) == "small"         # unknown duration -> conservative fit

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
    assert cfg.asr_model_for(600.0) == "large-v3"      # 10-min source: 600*2.5 fits the 2640s budget
    assert cfg.asr_model_for(1589.0) == "medium"       # 26.5-min: large-v3 blows the budget -> medium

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
    for k in ("FANOPS_VARIANT_TRANSFER", "FANOPS_VARIANT_TRANSFER_MIN_DONORS",
              "FANOPS_VARIANT_TRANSFER_MAX_HOOKS"):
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
    assert cfg.review == cfg.base / "00_review"        # the discovery review folder
    # approved subfolder convention (used by intake) is review/approved
    assert (cfg.review / "approved").name == "approved"


def test_variant_amplify_defaults_off(monkeypatch, tmp_path):
    from fanops.config import Config
    for k in ("FANOPS_VARIANT_AMPLIFY", "FANOPS_VARIANT_AMPLIFY_MIN_POSTS",
              "FANOPS_VARIANT_AMPLIFY_MIN_GAP", "FANOPS_VARIANT_AMPLIFY_MIN_STREAK"):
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


def test_variant_amplify_bad_env_raises_at_settings_validate(tmp_path, monkeypatch):
    from pydantic import ValidationError
    monkeypatch.setenv("FANOPS_VARIANT_AMPLIFY_MIN_POSTS", "nope")
    with pytest.raises(ValidationError):
        _validate_settings()


def test_variant_ucb_defaults_off_and_sqrt2(monkeypatch, tmp_path):
    from fanops.config import Config
    import math
    for k in ("FANOPS_VARIANT_UCB", "FANOPS_VARIANT_UCB_C"):
        monkeypatch.delenv(k, raising=False)
    c = Config(root=tmp_path)
    assert c.variant_ucb is False                      # default OFF -> v2 greedy stays the allocator
    assert c.variant_ucb_c == math.sqrt(2)             # UCB1 standard exploration weight

def test_variant_ucb_env_overrides(monkeypatch, tmp_path):
    from fanops.config import Config
    monkeypatch.setenv("FANOPS_VARIANT_UCB", "1")
    monkeypatch.setenv("FANOPS_VARIANT_UCB_C", "0.5")
    c = Config(root=tmp_path)
    assert c.variant_ucb is True and c.variant_ucb_c == 0.5

def test_variant_ucb_c_bad_raises_at_settings_validate(tmp_path, monkeypatch):
    from pydantic import ValidationError
    monkeypatch.setenv("FANOPS_VARIANT_UCB_C", "abc")
    with pytest.raises(ValidationError):
        _validate_settings()


def test_publish_lead_minutes_default_zero(monkeypatch):
    from fanops.config import Config
    monkeypatch.delenv("FANOPS_PUBLISH_LEAD_MINUTES", raising=False)
    assert Config().publish_lead_minutes == 0

def test_publish_lead_minutes_reads_env(monkeypatch):
    from fanops.config import Config
    monkeypatch.setenv("FANOPS_PUBLISH_LEAD_MINUTES", "120")
    assert Config().publish_lead_minutes == 120

def test_publish_lead_minutes_non_int_raises_at_settings_validate(monkeypatch, tmp_path):
    from pydantic import ValidationError
    monkeypatch.setenv("FANOPS_PUBLISH_LEAD_MINUTES", "not-a-number")
    with pytest.raises(ValidationError):
        _validate_settings()

def test_publish_lead_minutes_negative_clamps_to_zero(monkeypatch):
    # A negative lead would shift the anchor BEFORE base and could invert the editable window;
    # unlike the other int knobs, this one MUST guard negatives (mirrors variant_ucb_c).
    from fanops.config import Config
    monkeypatch.setenv("FANOPS_PUBLISH_LEAD_MINUTES", "-30")
    assert Config().publish_lead_minutes == 0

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
    assert Config(root=tmp_path).gc_keep_days == 30                      # default
    monkeypatch.setenv("FANOPS_GC_KEEP_DAYS", "90")
    assert Config(root=tmp_path).gc_keep_days == 90
def test_gc_keep_days_bad_int_raises_at_settings_validate(monkeypatch, tmp_path):
    from pydantic import ValidationError
    monkeypatch.setenv("FANOPS_GC_KEEP_DAYS", "garbage")
    with pytest.raises(ValidationError):
        _validate_settings()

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
    assert Config(root=tmp_path).concurrent_workers == 4                 # default
    monkeypatch.setenv("FANOPS_CONCURRENT_WORKERS", "8")
    assert Config(root=tmp_path).concurrent_workers == 8                 # honored
    monkeypatch.setenv("FANOPS_CONCURRENT_WORKERS", "1")
    assert Config(root=tmp_path).concurrent_workers == 1                 # minimum
    monkeypatch.setenv("FANOPS_CONCURRENT_WORKERS", "0")
    assert Config(root=tmp_path).concurrent_workers == 1                 # clamped up from 0 (no hang)
    monkeypatch.setenv("FANOPS_CONCURRENT_WORKERS", "-3")
    assert Config(root=tmp_path).concurrent_workers == 1                 # clamped up from negative
def test_concurrent_workers_bad_int_raises_at_settings_validate(tmp_path, monkeypatch):
    from pydantic import ValidationError
    monkeypatch.setenv("FANOPS_CONCURRENT_WORKERS", "notanint")
    with pytest.raises(ValidationError):
        _validate_settings()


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
    monkeypatch.setenv("FANOPS_POSTER", "postizz")
    with pytest.raises(ValidationError) as ei:
        _validate_settings()
    assert "FANOPS_POSTER" in str(ei.value)


def test_settings_poster_empty_ok_at_boundary(monkeypatch):
    from fanops.settings import Settings
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    assert Settings().poster_backend() == "dryrun"


def test_settings_responder_defaults_llm_when_unset(monkeypatch):
    from fanops.settings import Settings
    monkeypatch.delenv("FANOPS_RESPONDER", raising=False)
    assert Settings().responder_mode() == "llm"
    monkeypatch.setenv("FANOPS_RESPONDER", "")
    assert Settings().responder_mode() == "llm"


def test_settings_responder_typo_raises_at_boundary(monkeypatch):
    from pydantic import ValidationError
    monkeypatch.setenv("FANOPS_RESPONDER", "llmm")
    with pytest.raises(ValidationError) as ei:
        _validate_settings()
    assert "FANOPS_RESPONDER" in str(ei.value)


def test_settings_llm_transport_typo_raises_at_boundary(monkeypatch):
    # D1: leftover FANOPS_LLM_TRANSPORT=openai/claude must not ValidationError at Settings.strict_validate.
    from fanops.settings import Settings
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "openai")
    Settings()
    _validate_settings()
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "claude")
    Settings()
    _validate_settings()


def test_settings_bool_typo_raises_at_boundary(monkeypatch):
    from pydantic import ValidationError
    monkeypatch.setenv("FANOPS_BURN_SUBS", "maybee")
    with pytest.raises(ValidationError) as ei:
        _validate_settings()
    assert "FANOPS_BURN_SUBS" in str(ei.value)


def test_settings_bool_empty_and_off_words_ok_at_boundary(monkeypatch):
    from fanops.settings import Settings
    for k in _BOOL_KEYS_FOR_SETTINGS_TEST:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FANOPS_BURN_SUBS", "off")
    monkeypatch.setenv("FANOPS_LIVE", "1")
    Settings()  # must not raise


_BOOL_KEYS_FOR_SETTINGS_TEST = (
    "FANOPS_LIVE", "FANOPS_REQUIRE_FULL_OBJECTIVE", "FANOPS_BURN_SUBS",
)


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
    assert Config(root=tmp_path).root_source == "arg"      # explicit arg wins even with FANOPS_ROOT set


def test_corpus_target_default_80(tmp_path, monkeypatch):
    """F-5 / MOL-632: FANOPS_CORPUS_TARGET default 80; override and invalid/0 fallback."""
    from fanops.settings import Settings
    monkeypatch.delenv("FANOPS_CORPUS_TARGET", raising=False)
    assert Config(root=tmp_path).corpus_target == 80
    assert Settings().FANOPS_CORPUS_TARGET == 80
    monkeypatch.setenv("FANOPS_CORPUS_TARGET", "24")
    assert Config(root=tmp_path).corpus_target == 24
    assert Settings().FANOPS_CORPUS_TARGET == 24
    monkeypatch.setenv("FANOPS_CORPUS_TARGET", "0")
    assert Config(root=tmp_path).corpus_target == 80
    assert Settings().FANOPS_CORPUS_TARGET == 80
    monkeypatch.setenv("FANOPS_CORPUS_TARGET", "nope")
    assert Config(root=tmp_path).corpus_target == 80          # Config fail-opens; Settings raises on bad int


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
    assert settings_mod.bool_word is bool_word                 # imported, not re-declared
    for word in ("1", "true", "yes", "on", "0", "false", "no", "off"):
        assert settings_mod._validate_bool_word(word) == word  # accepted by the typed boundary
        assert bool_word(word) is not None                     # ...and by the runtime read path
    for bad in ("garbage", "maybe", "2"):
        assert bool_word(bad) is None
        with pytest.raises(ValueError):
            settings_mod._validate_bool_word(bad)


def test_config_and_settings_share_one_leaf_ownership():
    """WP1: one _VALID_BACKENDS (Config + Settings + accounts), one responder helper,
    scrape parsers already single. Identity — a re-declaration in settings would fail `is`."""
    from fanops import accounts as accounts_mod
    from fanops import settings as settings_mod
    from fanops.config import (
        _VALID_BACKENDS, _VALID_RESPONDERS,
        parse_scrape_cap, parse_scrape_delay, resolve_llm_transport, resolve_responder_mode,
    )
    assert settings_mod._VALID_BACKENDS is _VALID_BACKENDS
    assert accounts_mod._VALID_BACKENDS is _VALID_BACKENDS
    assert settings_mod._VALID_RESPONDERS is _VALID_RESPONDERS
    assert settings_mod.resolve_responder_mode is resolve_responder_mode
    assert settings_mod.resolve_llm_transport is resolve_llm_transport
    assert settings_mod.parse_scrape_delay is parse_scrape_delay
    assert settings_mod.parse_scrape_cap is parse_scrape_cap


@pytest.mark.parametrize("raw", (None, "", "   ", " x "))
def test_ig_scrape_user_config_settings_agree(monkeypatch, tmp_path, raw):
    """MOL-828: doctor (Settings) and runtime (Config) agree on FANOPS_IG_SCRAPE_USER blank/pad/unset."""
    from fanops.settings import Settings
    if raw is None:
        monkeypatch.delenv("FANOPS_IG_SCRAPE_USER", raising=False)
    else:
        monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", raw)
    assert Config(root=tmp_path).ig_scrape_user == Settings().FANOPS_IG_SCRAPE_USER


@pytest.mark.parametrize("raw", (None, "", "   ", " x "))
def test_xdg_cache_home_config_settings_agree(monkeypatch, tmp_path, raw):
    """MOL-828: Settings.XDG_CACHE_HOME and Config.whisper_cache_root resolve the same stripped root."""
    from pathlib import Path
    from fanops.settings import Settings
    if raw is None:
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_CACHE_HOME", raw)
    s = Settings().XDG_CACHE_HOME
    cfg_root = Config(root=tmp_path).whisper_cache_root
    expected = (Path.home() / ".cache" / "whisper") if s is None else (Path(s).expanduser() / "whisper")
    assert cfg_root == expected


# ---- Wave 3: shared scrape-delay / scrape-cap parsers (one rule, two boundaries) ----

def test_parse_scrape_delay_contract():
    """The delay parser Settings.strict_validate and the runtime reader now share. Unset/blank -> the
    default pair; "0" -> None (pacing off); a good pair round-trips; every malformed shape RAISES so the
    strict boundary can fail loud (the runtime reader catches it and keeps the default)."""
    from fanops.config import parse_scrape_delay, _SCRAPE_DELAY_DEFAULT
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
    assert parse_scrape_cap("0", default=25, floor=1) == 25          # sub-floor clamps to default
    assert parse_scrape_cap("50", default=25, floor=1) == 50
    assert parse_scrape_cap("0", default=40, floor=0) == 0           # floor=0 keeps an explicit 0
    with pytest.raises(ValueError):
        parse_scrape_cap("lots", default=25, floor=1)


def test_scrape_delay_bad_raises_at_settings_validate_but_runtime_fails_open(monkeypatch, caplog):
    """The two boundaries in one test: doctor's strict path RAISES on a malformed delay, while the Layer A
    runtime reader catches it, breadcrumbs, and keeps the default pacing (a fat-fingered env must never
    silently remove the pacing that the 2026-07-29 account lock proved is load-bearing)."""
    from pydantic import ValidationError
    from fanops.config import _SCRAPE_DELAY_DEFAULT
    from fanops.ig_hashtag_scrape import _scrape_delay_range
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_DELAY", "5,2")          # inverted range
    with pytest.raises(ValidationError) as ei:
        _validate_settings()
    assert "FANOPS_HASHTAG_SCRAPE_DELAY" in str(ei.value)
    with caplog.at_level(logging.WARNING):
        assert _scrape_delay_range() == list(_SCRAPE_DELAY_DEFAULT)   # runtime fails OPEN to the default
    assert any("FANOPS_HASHTAG_SCRAPE_DELAY" in r.getMessage() for r in caplog.records)


def test_scrape_try_cap_noninteger_raises_at_settings_but_runtime_fails_open(monkeypatch):
    """A non-integer try-cap raises at the strict boundary (doctor) yet the runtime reader keeps its
    module default — the strict copy is no longer cosmetic, both route through parse_scrape_cap."""
    from pydantic import ValidationError
    from fanops import fanops_hashtags
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_TRY_CAP", "notanint")
    with pytest.raises(ValidationError) as ei:
        _validate_settings()
    assert "FANOPS_HASHTAG_SCRAPE_TRY_CAP" in str(ei.value)
    assert fanops_hashtags._scrape_try_cap() == fanops_hashtags._SCRAPE_TRY_CAP


def test_auto_adopt_is_registered_boolenv(monkeypatch, tmp_path):
    """FANOPS_AUTO_ADOPT is a first-class BoolEnv now (not a raw os.getenv typo-stays-ON read): a garbage
    word fails the strict boundary, and a real off-word validates — the daemon reads cfg.auto_adopt so
    "false"/"off" actually turns the drift self-adopt OFF (the old `!= "0"` treated them as ON)."""
    from pydantic import ValidationError
    from fanops.settings import Settings, BOOL_ENV_FIELDS
    from fanops.config import env_bool
    assert "FANOPS_AUTO_ADOPT" in BOOL_ENV_FIELDS
    monkeypatch.setenv("FANOPS_AUTO_ADOPT", "maybee")
    with pytest.raises(ValidationError) as ei:
        _validate_settings()
    assert "FANOPS_AUTO_ADOPT" in str(ei.value)
    with pytest.raises(ValueError):
        Config(root=tmp_path).auto_adopt
    monkeypatch.setenv("FANOPS_AUTO_ADOPT", "false")
    Settings()  # must not raise
    assert Config(root=tmp_path).auto_adopt is False
    assert env_bool("false", default=True) is False
    assert env_bool("off", default=True) is False


def test_layer_a_daemon_llm_product_flags_go_through_config():
    """WP2: Layer A / daemon / llm must not getenv product knobs that Config now owns.
    Dynamic FANOPS_IG_SCRAPE_PASSWORD_<SLUG> stays on os.environ membership (arch extractor)."""
    import inspect
    from fanops import fanops_hashtags as fh
    from fanops import ig_hashtag_scrape as igs
    from fanops.daemon import ensure
    from fanops.llm import claude_json_meta
    delay_src = inspect.getsource(igs._scrape_delay_range)
    assert "hashtag_scrape_delay" in delay_src
    assert "os.getenv" not in delay_src
    pw_src = inspect.getsource(igs.scrape_password_for)
    assert "ig_scrape_password" in pw_src
    assert 'os.getenv("FANOPS_IG_SCRAPE_PASSWORD")' not in pw_src
    assert "os.environ" in pw_src                              # SLUG keys stay dynamic
    for fn, prop in (
        (fh._scrape_try_cap, "hashtag_scrape_try_cap"),
        (fh._scrape_cotag_enqueue_cap, "hashtag_scrape_cotag_enqueue"),
        (fh._scrape_parallel, "hashtag_scrape_parallel"),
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


def test_llm_transport_is_studio_settable():
    # D4: FANOPS_LLM_TRANSPORT leaves STUDIO_SETTABLE (DeprecatedStr, same pattern as FANOPS_RESPONDER).
    from fanops.settings import DEPRECATED, STUDIO_SETTABLE
    assert "FANOPS_LLM_TRANSPORT" not in STUDIO_SETTABLE
    assert "FANOPS_LLM_TRANSPORT" in DEPRECATED


def test_responder_and_anthropic_are_deprecated_not_studio():
    from fanops.settings import DEPRECATED, STUDIO_SETTABLE
    assert "FANOPS_RESPONDER" in DEPRECATED
    assert "ANTHROPIC_API_KEY" in DEPRECATED
    assert "FANOPS_RESPONDER" not in STUDIO_SETTABLE
    assert "ANTHROPIC_API_KEY" not in STUDIO_SETTABLE
