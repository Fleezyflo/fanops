import json
import pytest
from fanops.cli import main
from tests.conftest import _REAL_CLAUDE_LOGIN_STATUS   # bound at collection, before the autouse stub

def test_hashtags_cli_help_is_safari_sidecar(capsys):
    """Current hashtags help is instagrapi envelope — no Chrome/Safari harvest."""
    with pytest.raises(SystemExit) as e:
        main(["hashtags", "--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "instagrapi" in out.lower()
    assert "chrome" not in out.lower()
    assert "safari" not in out.lower()
    assert "harvest" not in out.lower()
    with pytest.raises(SystemExit) as e:
        main(["hashtags", "refresh", "--help"])
    assert e.value.code == 0
    refresh = capsys.readouterr().out
    assert "instagrapi" in refresh.lower()
    assert "harvest" not in refresh.lower()
    assert "Safari" not in refresh
    with pytest.raises(SystemExit) as e:
        main(["hashtags", "scrape-login", "--help"])
    assert e.value.code == 0
    login = capsys.readouterr().out
    assert "Chrome" not in login
    assert "instagrapi" in login.lower()
    assert "Safari" not in login
    with pytest.raises(SystemExit) as e:
        main(["hashtags", "discover", "--help"])
    assert e.value.code == 0
    disc = capsys.readouterr().out
    assert "persona" not in disc.lower() or "lock" in disc.lower()
    assert "lock" in disc.lower()


def test_hashtags_activity_help_names_both_platforms(capsys):
    with pytest.raises(SystemExit) as e:
        main(["hashtags", "activity", "--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out.lower()
    assert "tiktok" in out and "youtube" in out
    assert "safari" not in out and "chrome" not in out and "harvest" not in out


def test_gates_blocked_note_flags_remaining_gates():
    # After the run loop, gates still awaiting must produce a LOUD, distinct signal — not be buried
    # in the summary. (B1 already makes a sustained rate-limit halt loud; this covers gates that stay
    # stuck for any reason after the iteration cap.)
    from fanops.cli import _gates_blocked_note
    assert _gates_blocked_note({"awaiting": {"moments": 2, "captions": 0}}) is not None
    assert "BLOCKED" in _gates_blocked_note({"awaiting": {"moments": 0, "captions": 3}})
    assert _gates_blocked_note({"awaiting": {"moments": 0, "captions": 0}}) is None   # converged -> quiet
    assert _gates_blocked_note(None) is None                                          # no status -> quiet

def test_main_status(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["status"]) == 0

def test_main_learn_doctor_dispatches_read_only(tmp_path, monkeypatch, capsys):
    # `fanops learn doctor` wires to the read-only field-shape verdict; on a default (dryrun) backend
    # it logs guidance and exits 0 without touching the network (MOL-358: structured log, not stdout).
    from fanops.config import Config
    monkeypatch.chdir(tmp_path)
    assert main(["learn", "doctor"]) == 0
    log = Config(root=tmp_path).log_path.read_text().lower()
    assert "postiz" in log

def test_advance_exits_cleanly_when_ffprobe_absent(tmp_path, monkeypatch, capsys):
    # ffprobe missing at ingest (ingest_drops runs OUTSIDE the pipeline quarantine) must NOT crash
    # `fanops advance` with a raw traceback. It surfaces as a typed ToolchainMissingError ->
    # cli.main prints one operator-actionable line ("install ffmpeg") + exit 2, like a config error.
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    cfg = Config(root=tmp_path)
    inbox = cfg.inbox; inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "a.mp4").write_bytes(b"V")                      # a drop so ingest attempts ffprobe
    def absent(cmd, **kw):
        raise FileNotFoundError(2, "No such file or directory", cmd[0])
    monkeypatch.setattr("fanops.ingest.subprocess.run", absent)
    rc = main(["advance"])
    assert rc == 2                                           # clean nonzero, not a crash, not 0
    err = capsys.readouterr().err
    assert "ffprobe" in err and "Traceback" not in err

def test_pull_exits_cleanly_when_ytdlp_hangs(tmp_path, monkeypatch, capsys):
    # A hung yt-dlp (dead network, stalled CDN) is killed at download_url's hard bound; the
    # TimeoutExpired reaches cli.main (pull runs pre-Source, outside any quarantine), which must
    # print ONE operator-actionable line + exit 2 — never a raw traceback, never an infinite hang.
    monkeypatch.chdir(tmp_path)
    import subprocess
    def hung(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 600))
    monkeypatch.setattr("fanops.ingest.subprocess.run", hung)
    rc = main(["pull", "https://example.com/v"])
    assert rc == 2                                           # clean nonzero, not a crash
    err = capsys.readouterr().err
    assert "timed out" in err and "Traceback" not in err

def test_corrupt_ledger_exits_cleanly_no_traceback(tmp_path, monkeypatch, capsys):
    # A hand-edit typo in ledger.json must NOT brick every command with a raw traceback.
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    cfg = Config(root=tmp_path)
    cfg.ledger_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.ledger_path.write_bytes(b'{"sources": {,}}')
    rc = main(["status"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "ledger.sqlite invalid:" in err and "Traceback" not in err

def test_corrupt_accounts_exits_cleanly_no_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text('{"accounts": [oops]}')     # not valid JSON
    rc = main(["advance"])                                   # advance loads accounts via pipeline
    assert rc == 2
    err = capsys.readouterr().err
    assert "accounts.json invalid:" in err and "Traceback" not in err

def test_active_account_missing_id_caught_before_run(tmp_path, monkeypatch, capsys):
    # README promise: "An empty account_id on an active account is caught before a run."
    # advance/run must refuse up front with the readable problem from Accounts.validate().
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "", "platforms": ["instagram"], "status": "active"}]}))
    rc = main(["advance"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "account_id" in err and "x" in err and "Traceback" not in err

def test_status_tolerates_incomplete_accounts(tmp_path, monkeypatch):
    # An active-but-incomplete account is a *run* blocker, not a reason to brick read-only
    # commands. status must still report (validate() is only gated on advance/run).
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "", "platforms": ["instagram"], "status": "active"}]}))
    assert main(["status"]) == 0

def test_status_surfaces_needs_reconcile(tmp_path, monkeypatch, capsys):
    # AUDIT C1: a post parked in needs_reconcile (ambiguous publish — may be live on the platform)
    # is actionable. The operator running `fanops status` must see it without opening the digest,
    # alongside the published/failed counts.
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Post, Platform, PostState
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    led.add_post(Post(id="prec", parent_id="c", account="a", account_id="1",
                      platform=Platform.twitter, caption="x", state=PostState.needs_reconcile, public_url="https://www.instagram.com/p/prec/"))
    led.save()
    rc = main(["status"])
    out = capsys.readouterr().out
    assert rc == 0 and "needs_reconcile=1" in out

def test_status_surfaces_moments_empty(tmp_path, monkeypatch, capsys):
    # V2 M1/F8: a source the model produced ZERO picks for is actionable (re-runnable via
    # retry-source). `fanops status` surfaces the count so under-production is never silent.
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    led.add_source(Source(id="s1", source_path="/x.mp4", state=SourceState.moments_empty))
    led.save()
    rc = main(["status"])
    out = capsys.readouterr().out
    assert rc == 0 and "moments_empty=1" in out

def test_status_surfaces_error_sources(tmp_path, monkeypatch, capsys):
    # Audit: a source parked SourceState.error (e.g. a transient whisper model-download failure) is NOT
    # auto-retried by design — `fanops status` must surface it so the operator knows to run retry-source.
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    led.add_source(Source(id="s1", source_path="/x.mp4", state=SourceState.error,
                          error_reason="whisper produced no JSON (rc=1): connection error fetching model"))
    led.save()
    rc = main(["status"])
    assert rc == 0 and "sources_error=1" in capsys.readouterr().out

def test_retry_source_re_runs_a_moments_empty_source(tmp_path, monkeypatch):
    # V2 M1/F8 + audit H7 (guard): a moments_empty source (model produced nothing) MUST stay
    # re-runnable. retry-source resets it to catalogued so the next run re-transcribes + re-requests.
    # This locks the behavior: if a state-guard is ever added to retry-source, moments_empty must not
    # become silently stranded.
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    led.add_source(Source(id="s1", source_path="/x.mp4", state=SourceState.moments_empty))
    led.save()
    assert main(["retry-source", "s1"]) == 0
    assert Ledger.load(cfg).sources["s1"].state is SourceState.catalogued

def test_main_has_track_adjust_gc(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # these subcommands must exist (FIX F04) — they no-op cleanly on an empty ledger
    assert main(["track"]) == 0
    assert main(["adjust"]) == 0
    assert main(["gc"]) == 0


def test_reconcile_command_skips_without_key(tmp_path, monkeypatch, capsys):
    # AUDIT H4: `fanops reconcile` needs a key (no live status source in dryrun) — skip cleanly,
    # like track, rather than crash.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Post, Platform, PostState
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    led.add_post(Post(id="p", parent_id="c", account="a", account_id="1", platform=Platform.twitter,
                      caption="x", state=PostState.needs_reconcile, submission_id="sub_x", public_url="https://www.instagram.com/p/p/"))
    led.save()
    rc = main(["reconcile"])
    assert rc == 0
    out = capsys.readouterr().out
    assert Ledger.load(cfg).posts["p"].state is PostState.needs_reconcile  # no provider -> not polled
    assert "reconciled" in out


def test_reconcile_command_promotes_published(tmp_path, monkeypatch, capsys, mocker):
    # End-to-end through the CLI with a stubbed status client: a needs_reconcile post with an id
    # is promoted to published. (Phase-B-followup: cmd_reconcile now binds the status poller via
    # _default_get_status and polls OUTSIDE a transaction, then applies inside it — so we stub the
    # poller seam, which exercises the REAL reconcile_posts through the new transactional path,
    # a stronger check than the old stub-out-reconcile_posts version.)
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Post, Platform, PostState
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    led.add_post(Post(id="p", parent_id="c", account="a", account_id="1", platform=Platform.twitter,
                      caption="x", state=PostState.needs_reconcile, submission_id="sub_x", public_url="https://www.instagram.com/p/p/"))
    led.save()
    # cmd_reconcile now delegates to reconcile.reconcile_due, which binds the poller via
    # _default_get_status there — patch the seam at its definition site (exercises the REAL
    # reconcile_due -> reconcile_posts transactional path, network pre-polled outside the lock).
    import fanops.reconcile as rec
    mocker.patch.object(rec, "_default_get_status",
                        return_value=lambda sid: {"status": "published", "publicUrl": "https://x/p"})
    rc = main(["reconcile"])
    assert rc == 0
    again = Ledger.load(cfg)
    assert again.posts["p"].state is PostState.published


def _promote(led):
    from fanops.models import PostState
    for pid, p in list(led.posts.items()):
        if p.state is PostState.needs_reconcile:
            led.posts[pid] = p.model_copy(update={"state": PostState.published})
    return led

def test_run_halts_cleanly_on_advance_error(tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    import fanops.cli as cli
    # make advance raise (simulating e.g. a fatal auth error escaping publish_due)
    mocker.patch.object(cli, "advance", side_effect=RuntimeError("Blotato 401 unauthorized"))
    rc = cli.main(["run"])
    assert rc == 1                                   # halted cleanly with nonzero, no traceback


def test_advance_exits_cleanly_on_auth_error(tmp_path, monkeypatch, mocker, capsys):
    # AUDIT H8: a PostizAuthError (bad/missing key) escaping advance is operator-actionable —
    # `fanops advance` must print a clean one-line pointer and exit nonzero, not crash-dump.
    from fanops.errors import PostizAuthError
    monkeypatch.chdir(tmp_path)
    import fanops.cli as cli
    mocker.patch.object(cli, "advance", side_effect=PostizAuthError("Postiz 401 — check POSTIZ_API_KEY"))
    # advance gates on _check_accounts first; give it a valid active account so we reach advance().
    from fanops.config import Config
    cfg = Config(root=tmp_path); cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}))
    rc = cli.main(["advance"])
    assert rc != 0
    err = capsys.readouterr().err
    assert "Traceback" not in err and "POSTIZ_API_KEY" in err


# --- T1: startup preflight auth-check (the silent-zero-output guard) ------------------------
# Catches the #1 cutover trap BEFORE a run does silent nothing. A missing `claude` binary is a
# failing dep row (health_probes.dep_health_list), not a process-wide exit 2: LLM stages stop
# on ToolchainMissingError, publish and reconcile still run. `claude` on PATH but not logged in on
# the operator's Claude plan, and a bad FANOPS_RESPONDER, still exit 2. Poster creds are unchanged.
# Tests patch shutil.which to control `claude` presence deterministically. The login probe is forced
# to report a problem on the missing-binary cases, so a login refusal cannot hide behind the autouse
# stub (which reports logged in): a missing binary must never reach the probe.

def test_preflight_missing_claude_is_not_a_process_refusal(tmp_path, monkeypatch, mocker, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)     # isolate the assertion to the llm case
    mocker.patch("shutil.which", return_value=None)          # the trap: llm responder, no `claude`
    mocker.patch("fanops.llm.claude_login_status", return_value=None)   # logged out: refuses if ever consulted
    from fanops.config import Config
    from fanops.cli import _check_preflight
    from fanops.health_probes import dep_health_list
    from fanops.health_types import Severity
    cfg = Config(root=tmp_path)
    assert _check_preflight(cfg) == 0
    err = capsys.readouterr().err
    assert "refusing to run" not in err and "Traceback" not in err
    claude = next(d for d in dep_health_list(cfg) if d.name == "claude")
    assert claude.ok is False and claude.severity is Severity.FAIL
    assert claude.detail == "claude CLI not on PATH"


def test_missing_claude_advance_still_publishes_and_reconciles(tmp_path, monkeypatch, mocker, capsys):
    # Wiring proof: advance still calls preflight (after _check_accounts), and a missing binary
    # does not return there. Publish and reconcile — the stages after the LLM gates — still run.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)
    import shutil
    real_which = shutil.which
    def _which(name, *a, **k):
        return None if name == "claude" else real_which(name, *a, **k)
    mocker.patch("shutil.which", side_effect=_which)
    mocker.patch("fanops.llm.claude_login_status", return_value=None)
    from fanops.config import Config
    import fanops.pipeline as pipeline
    cfg = Config(root=tmp_path); cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}))
    seen = []
    real_pub, real_rec = pipeline._publish_safe, pipeline._reconcile_safe
    mocker.patch.object(pipeline, "_publish_safe", lambda c, log: seen.append("publish") or real_pub(c, log))
    mocker.patch.object(pipeline, "_reconcile_safe", lambda c, log: seen.append("reconcile") or real_rec(c, log))
    rc = main(["advance"])
    err = capsys.readouterr().err
    assert rc == 0
    assert seen == ["publish", "reconcile"]
    assert "refusing to run" not in err and "Traceback" not in err


def test_preflight_refuses_manual_responder(tmp_path, monkeypatch, capsys):
    # The no-op manual responder was retired: FANOPS_RESPONDER=manual is a HARD REFUSE at preflight
    # (exit 2 + one clean stderr line), NEVER a silent no-LLM run. There is no manual mode to fall back to.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_RESPONDER", "manual")
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)
    from fanops.config import Config
    from fanops.cli import _check_preflight
    assert _check_preflight(Config(root=tmp_path)) == 2
    err = capsys.readouterr().err
    assert "FANOPS_RESPONDER" in err and "Traceback" not in err


def test_preflight_missing_claude_default_responder_is_not_a_process_refusal(tmp_path, monkeypatch, mocker, capsys):
    # Empty/unset FANOPS_RESPONDER → llm. A missing CLI still does not refuse the process.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FANOPS_RESPONDER", raising=False)
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)
    mocker.patch("shutil.which", return_value=None)
    mocker.patch("fanops.llm.claude_login_status", return_value=None)
    from fanops.config import Config
    from fanops.cli import _check_preflight
    rc = _check_preflight(Config(root=tmp_path))
    assert rc == 0
    err = capsys.readouterr().err
    assert "refusing to run" not in err and "Traceback" not in err


def test_preflight_passes_llm_when_claude_present_no_api_key(tmp_path, monkeypatch, mocker):
    # Correctly-configured live cutover: FANOPS_RESPONDER=llm, `claude` ON PATH and logged in on the
    # Claude plan, NO ANTHROPIC_API_KEY, postiz + its key. Must pass — the gate never wants an API key.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_RESPONDER", "llm")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("FANOPS_POSTER", "postiz")
    monkeypatch.setenv("POSTIZ_URL", "https://p.example.com"); monkeypatch.setenv("POSTIZ_API_KEY", "pk")
    mocker.patch("shutil.which", return_value="/usr/local/bin/claude")
    from fanops.config import Config
    from fanops.cli import _check_preflight
    assert _check_preflight(Config(root=tmp_path)) == 0


def test_preflight_ignores_a_leftover_transport(tmp_path, monkeypatch, mocker, capsys):
    # The live .env still holds FANOPS_LLM_TRANSPORT=cursor: it selects nothing, claude answers.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_LLM_TRANSPORT", "cursor")
    mocker.patch("shutil.which", side_effect=lambda b: "/usr/local/bin/claude" if b == "claude" else None)
    from fanops.config import Config
    from fanops.cli import _check_preflight
    assert _check_preflight(Config(root=tmp_path)) == 0
    err = capsys.readouterr().err
    assert "refusing to run" not in err and "Traceback" not in err


def test_preflight_not_logged_in_is_exit_2(tmp_path, monkeypatch, mocker, capsys):
    # Negative control (fails on 34481cb2, which asked grok): claude on PATH but logged out refuses the run, naming
    # the unattended path: a `claude setup-token` token in the .env every tick re-reads.
    from claude_fakes import auth_status
    monkeypatch.chdir(tmp_path)
    mocker.patch("shutil.which", side_effect=lambda b: "/usr/local/bin/claude" if b == "claude" else None)
    monkeypatch.setattr("fanops.llm.claude_login_status", _REAL_CLAUDE_LOGIN_STATUS)
    mocker.patch("fanops.llm.subprocess.run", side_effect=auth_status(loggedIn=False, authMethod="none"))
    from fanops.config import Config
    from fanops.cli import _check_preflight
    assert _check_preflight(Config(root=tmp_path)) == 2
    err = capsys.readouterr().err
    assert "claude auth login" in err and "claude setup-token" in err
    assert f"CLAUDE_CODE_OAUTH_TOKEN in {tmp_path / '.env'}" in err


def test_preflight_refuses_a_login_that_bills_the_api_and_run_makes_no_gate_call(tmp_path, monkeypatch, mocker,
                                                                                  capsys):
    # Negative control (fails on 34481cb2): claude signed in with an API key would bill the Anthropic API, not
    # the operator's Claude plan. The preflight refuses first, naming the method, so the run never reaches a
    # gate: the only claude spawn is the free `auth status` probe.
    monkeypatch.setenv("FANOPS_ROOT", str(tmp_path))           # explicit root: no daemon-divergence refusal
    monkeypatch.setattr("fanops.llm.claude_login_status", _REAL_CLAUDE_LOGIN_STATUS)
    argv = []
    def claude(cmd, **kw):
        argv.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": json.dumps({"loggedIn": True, "authMethod": "api_key"}),
                              "stderr": ""})()
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude)
    import fanops.cli_run as cli_run
    run_pass = mocker.patch.object(cli_run, "cmd_run_pass")
    from fanops.config import Config
    cfg = Config(root=tmp_path); cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}))
    assert main(["run"]) == 2
    err = capsys.readouterr().err
    assert "api_key" in err and "bills the Anthropic API" in err
    assert argv == [["claude", "auth", "status", "--json"]]
    run_pass.assert_not_called()


@pytest.mark.parametrize("method", ["claude.ai", "oauth_token"])
def test_preflight_passes_a_plan_login(method, tmp_path, monkeypatch, mocker):
    # Negative control for oauth_token (fails on f12e7ebd, which refused it): the `claude setup-token` token is the
    # Claude plan too, and the unattended path.
    from claude_fakes import auth_status
    monkeypatch.setattr("fanops.llm.claude_login_status", _REAL_CLAUDE_LOGIN_STATUS)
    mocker.patch("fanops.llm.subprocess.run", side_effect=auth_status(authMethod=method))
    from fanops.config import Config
    from fanops.cli import _check_preflight
    assert _check_preflight(Config(root=tmp_path)) == 0


@pytest.mark.parametrize("method, bills", [("api_key_helper", "the Anthropic API"), ("third_party", "a cloud provider")])
def test_preflight_refuses_a_login_off_the_plan(method, bills, tmp_path, monkeypatch, mocker, capsys):
    # Negative control (fails on f12e7ebd, which called third_party an Anthropic API bill).
    from claude_fakes import auth_status
    monkeypatch.setattr("fanops.llm.claude_login_status", _REAL_CLAUDE_LOGIN_STATUS)
    mocker.patch("fanops.llm.subprocess.run", side_effect=auth_status(authMethod=method))
    from fanops.config import Config
    from fanops.cli import _check_preflight
    assert _check_preflight(Config(root=tmp_path)) == 2
    assert f"signed in with {method}, which bills {bills}, not your Claude plan" in capsys.readouterr().err


def test_heartbeat_flushes_stdout_after_the_line(tmp_path, monkeypatch):
    # launchd captures daemon.out from a block-buffered pipe. The line must be flushed after it
    # is written, or the file stalls while the process is still heartbeating.
    import io
    import fanops.cli as cli
    from fanops.config import Config
    class _Out(io.StringIO):
        def __init__(self):
            super().__init__()
            self.at_flush = ""
        def flush(self):
            self.at_flush = self.getvalue()
            return super().flush()
    out = _Out()
    monkeypatch.setattr("sys.stdout", out)
    cli._heartbeat(Config(root=tmp_path), {"published_in_run": 0}, origin="loop")
    assert "heartbeat" in out.at_flush
    assert json.loads(out.at_flush)["published_in_run"] == 0

def test_run_halts_cleanly_when_responder_raises(tmp_path, monkeypatch, mocker, capsys):
    # AUDIT H7: `fanops run` is the REQUIRED unattended mode. If the LLM responder raises
    # (model call error, a malformed response failing validation), the run loop must DEGRADE
    # cleanly — nonzero exit + one log line — not crash the cron loop with a raw traceback.
    monkeypatch.chdir(tmp_path)
    import fanops.cli as cli
    class _Boom:
        def answer_pending(self, cfg):
            raise RuntimeError("LLM responder exploded mid-gate")
    mocker.patch.object(cli, "get_responder", return_value=_Boom())
    rc = cli.main(["run"])
    assert rc == 1                                   # clean nonzero, loop did not crash
    err = capsys.readouterr().err
    assert "Traceback" not in err                    # degraded, not a stack dump
    assert "RuntimeError" in err                     # the one-line halt message names the cause

def test_run_learning_pass_is_guarded_to_live_backends(tmp_path, monkeypatch):
    # E1 (learning_pass_guard): the new post-loop learning pass (pull_metrics -> classify ->
    # amplify -> retire) runs ONLY when the backend is live AND its key is set (is_live_backend)
    # (the identical reconcile guard at pipeline.py:106). In dryrun (the default, FANOPS_POSTER
    # unset) the guard short-circuits, the pass is never entered, and `run` still converges and
    # exits 0 — a regression guard that the learning pass does NOT run in dryrun and does NOT
    # break run's exit code.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FANOPS_POSTER", raising=False)       # dryrun backend
    from fanops.config import Config
    cfg = Config(root=tmp_path); cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}))
    assert main(["run", "--base-time", "2026-06-02T18:00:00Z"]) == 0

def test_run_learning_pass_not_entered_in_dryrun(tmp_path, monkeypatch, mocker):
    # E1 HARDEN (mutation-proven): the exit==0 assertion above is BLIND to whether the learning
    # pass actually ran — with the guard removed (`if True:`), pull_metrics in dryrun-no-key raises
    # RuntimeError from BlotatoMetricsClient.__init__, which the swallow-all `except Exception`
    # (cli.py:211) eats, so the exit code STAYS 0 and the hollow test still passes. This test binds
    # the real guarantee by SPYING on the learning-pass entry point: spy fanops.cli.pull_metrics
    # (so even an ungated body cannot reach the real client) and assert it is NEVER called in
    # dryrun. Removing/weakening the cli.py:204 guard makes this FAIL (spy.call_count==1).
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FANOPS_POSTER", raising=False)       # dryrun backend (default)
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)     # no key
    import fanops.cli as cli
    spy = mocker.patch.object(cli, "pull_metrics", side_effect=lambda led, cfg, **kw: led)
    from fanops.config import Config
    cfg = Config(root=tmp_path); cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}))
    rc = main(["run", "--base-time", "2026-06-02T18:00:00Z"])
    assert rc == 0                                            # run still converges + exits 0
    assert spy.call_count == 0                                # the learning pass is NEVER entered in dryrun

def test_run_learning_pass_entered_with_live_backend_and_key(tmp_path, monkeypatch, mocker):
    # E1 HARDEN (positive branch): with a LIVE backend (FANOPS_POSTER=zernio) AND a key set, the
    # guard's true-branch fires and the learning pass runs EXACTLY ONCE per run. pull_metrics /
    # classify_outcomes / amplify / retire are all spied to harmless no-ops so nothing touches the
    # network. This pins that the guard is a real branch (not dead code): flip either condition off
    # and the spy stops being called (covered by the dryrun test above).
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_POSTER", "zernio")            # live backend
    monkeypatch.setenv("ZERNIO_API_KEY", "k-test")           # key present
    import fanops.cli as cli
    # ECC fix #1: the learn pass now FETCHES (two-phase) before pull_metrics — stub the fetch so no network
    mocker.patch.object(cli, "_default_list_posts", return_value=lambda w: [])
    spy = mocker.patch.object(cli, "pull_metrics", side_effect=lambda led, cfg, **kw: led)
    mocker.patch.object(cli, "classify_outcomes", return_value={"winners": [], "losers": []})
    mocker.patch.object(cli, "amplify", side_effect=lambda led, cfg, winners, **kw: led)
    mocker.patch.object(cli, "retire", side_effect=lambda led, losers, **kw: led)
    from fanops.config import Config
    cfg = Config(root=tmp_path); cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}))
    rc = main(["run", "--base-time", "2026-06-02T18:00:00Z"])
    assert rc == 0
    assert spy.call_count == 1                                # learning pass runs once when live+keyed

def test_run_learning_pass_entered_with_postiz_backend_and_key(tmp_path, monkeypatch, mocker):
    # M2 gate site #2 (the headline unfreeze): a postiz+key deployment is now live, so cmd_run's learn
    # block fires EXACTLY ONCE on Postiz — the change that turns the loop on for the operator's real
    # backend. Spies keep it network-free; flip the backend to dryrun and it stops (covered above).
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_POSTER", "postiz")            # live postiz backend
    monkeypatch.setenv("POSTIZ_URL", "https://postiz.example.com")
    monkeypatch.setenv("POSTIZ_API_KEY", "pk-test")          # postiz key present
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)     # NO blotato key — postiz is live on its own key
    import fanops.cli as cli
    mocker.patch.object(cli, "_default_list_posts", return_value=lambda w: [])   # ECC fix #1: stub two-phase fetch
    spy = mocker.patch.object(cli, "pull_metrics", side_effect=lambda led, cfg, **kw: led)
    mocker.patch.object(cli, "classify_outcomes", return_value={"winners": [], "losers": []})
    mocker.patch.object(cli, "amplify", side_effect=lambda led, cfg, winners, **kw: led)
    mocker.patch.object(cli, "retire", side_effect=lambda led, losers, **kw: led)
    from fanops.config import Config
    cfg = Config(root=tmp_path); cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}))
    rc = main(["run", "--base-time", "2026-06-02T18:00:00Z"])
    assert rc == 0
    assert spy.call_count == 1                                # learning pass runs once when postiz+keyed

def _run_with_live_learning_stubs(tmp_path, monkeypatch, mocker):
    # shared setup: a live postiz backend with the learn-pass network stubbed (spies keep it offline).
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_POSTER", "postiz"); monkeypatch.setenv("POSTIZ_URL", "https://postiz.example.com")
    monkeypatch.setenv("POSTIZ_API_KEY", "pk-test"); monkeypatch.delenv("BLOTATO_API_KEY", raising=False)
    import fanops.cli as cli
    mocker.patch.object(cli, "_default_list_posts", return_value=lambda w: [])
    mocker.patch.object(cli, "pull_metrics", side_effect=lambda led, cfg, **kw: led)
    mocker.patch.object(cli, "classify_outcomes", return_value={"winners": [], "losers": []})
    mocker.patch.object(cli, "amplify", side_effect=lambda led, cfg, winners, **kw: led)
    mocker.patch.object(cli, "retire", side_effect=lambda led, losers, **kw: led)
    spy = mocker.patch.object(cli, "apply_p4_dim_bias", side_effect=lambda led, cfg: led)
    from fanops.config import Config
    cfg = Config(root=tmp_path); cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}))
    return spy

def test_run_fires_p4_dim_bias_when_flag_on_and_live(tmp_path, monkeypatch, mocker):
    # the P4(b) cross-account reach dim-bias actuator must fire in the AUTONOMOUS run loop when its flag
    # is on + live backend — symmetric with apply_variant_amplify. Before, it was reachable ONLY via the
    # manual `fanops p4-bias` verb, so unattended runs never applied it. Network-free (spied); the actuator
    # self-guards on the flag AND stays validation-frozen until cutover, so wiring it in is fail-SAFE.
    monkeypatch.setenv("FANOPS_P4_DIM_BIAS", "1")            # operator intent ON
    spy = _run_with_live_learning_stubs(tmp_path, monkeypatch, mocker)
    assert main(["run", "--base-time", "2026-06-02T18:00:00Z"]) == 0
    assert spy.call_count == 1                                # fired once in the autonomous loop

def test_run_skips_p4_dim_bias_when_flag_off(tmp_path, monkeypatch, mocker):
    # symmetric kill-switch: flag OFF -> apply_p4_dim_bias is NEVER called from run (default behavior).
    monkeypatch.delenv("FANOPS_P4_DIM_BIAS", raising=False)  # flag OFF (default)
    spy = _run_with_live_learning_stubs(tmp_path, monkeypatch, mocker)
    assert main(["run", "--base-time", "2026-06-02T18:00:00Z"]) == 0
    assert spy.call_count == 0

def test_run_prints_heartbeat_with_version(tmp_path, monkeypatch, capsys):
    # B5/E2: every `fanops run` must emit a heartbeat line on stdout carrying the fanops version,
    # so a monitor diffing consecutive lines can distinguish 'alive-but-idle' from 'cron is dead'.
    # Today fanops.__version__ is undefined (AttributeError) and no heartbeat line is printed.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FANOPS_POSTER", raising=False)       # dryrun backend
    from fanops.config import Config
    cfg = Config(root=tmp_path); cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}))
    assert main(["run", "--base-time", "2026-06-02T18:00:00Z"]) == 0
    out = capsys.readouterr().out
    import fanops
    assert fanops.__version__ in out
    assert "heartbeat" in out

def _heartbeat_value(out: str) -> str:
    # Extract the "heartbeat" ts from the single JSON heartbeat line on stdout.
    line = next(ln for ln in out.splitlines() if '"heartbeat"' in ln)
    return json.loads(line)["heartbeat"]

def test_run_heartbeat_timestamp_changes_between_runs(tmp_path, monkeypatch, capsys):
    # B5/E2 (mutation-proven dead-man's-switch): the heartbeat ts is the load-bearing signal — an
    # external monitor diffing consecutive lines reads 'cron is dead' iff the ts STOPS advancing.
    # The hollow committed test only checks the constant JSON key "heartbeat" is present, which a
    # FROZEN ts (the exact B5 'dead-cron-looks-alive' regression) still satisfies. This test runs
    # `run` TWICE and asserts the two heartbeat ts VALUES DIFFER — freezing the ts in cli._heartbeat
    # makes it FAIL. (datetime.now(timezone.utc).isoformat() is microsecond-resolution, so two real
    # invocations always differ; we also assert each is a parseable ISO timestamp, not a constant.)
    from datetime import datetime
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FANOPS_POSTER", raising=False)       # dryrun backend
    from fanops.config import Config
    cfg = Config(root=tmp_path); cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}))

    assert main(["run", "--base-time", "2026-06-02T18:00:00Z"]) == 0
    hb1 = _heartbeat_value(capsys.readouterr().out)
    assert main(["run", "--base-time", "2026-06-02T18:00:00Z"]) == 0
    hb2 = _heartbeat_value(capsys.readouterr().out)

    # both are real ISO timestamps (a frozen constant string would not be monotonic) ...
    t1, t2 = datetime.fromisoformat(hb1), datetime.fromisoformat(hb2)
    # ... and the ts ADVANCED run-to-run: a frozen ts (B5 regression) gives hb1 == hb2 -> FAIL here.
    assert hb1 != hb2
    assert t2 >= t1

def test_gc_removes_old_analyzed_clip_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    import os, time
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    f = cfg.clips / "old.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"X")
    old = time.time() - 60 * 86400                   # 60 days old
    os.utime(f, (old, old))
    led.add_clip(Clip(id="cold", parent_id="m", path=str(f), state=ClipState.analyzed))
    led.save()
    from fanops.cli import main
    rc = main(["gc", "--keep-days", "30"])
    assert rc == 0 and not f.exists()                # the 60d-old analyzed clip file removed

def test_resolve_promotes_a_needs_reconcile_post(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Post, PostState, Platform
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(Post(id="p1", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="x", state=PostState.needs_reconcile, submission_id="fanops_t", public_url="https://www.instagram.com/p/p1/"))
    from fanops.cli import main
    assert main(["resolve", "p1", "published", "--url", "https://x/p", "--submission-id", "blotato_9"]) == 0
    led = Ledger.load(cfg)
    p = led.posts["p1"]
    assert p.state is PostState.published and p.public_url == "https://x/p"
    assert p.submission_id == "blotato_9"

def test_resolve_with_submission_id_sets_tracking_fields(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Post, PostState, Platform, is_real_submission_id
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(Post(id="p1", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="x", state=PostState.needs_reconcile, submission_id="fanops_t",
                          reconcile_candidate_id="cand-99", public_url=""))
    from fanops.cli import main
    assert main(["resolve", "p1", "published", "--url", "https://x/p", "--submission-id", "zernio-real-42"]) == 0
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.published
    assert p.public_url == "https://x/p"
    assert p.submission_id == "zernio-real-42"
    assert is_real_submission_id(p.submission_id)
    assert p.published_at
    assert p.publish_hour is not None and p.publish_dow is not None
    assert p.reconcile_candidate_id is None
    assert list(cfg.published.rglob("p1.json")), "resolve with sid must archive like reconcile promote"

def test_resolve_with_submission_id_pull_metrics_binds(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Post, PostState, Platform
    from fanops.track import _metrics_trackable, pull_metrics
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(Post(id="p1", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="x", state=PostState.failed, submission_id="fanops_t", public_url=""))
    from fanops.cli import main
    assert main(["resolve", "p1", "published", "--url", "https://x/p", "--submission-id", "zernio-real-42"]) == 0
    led = Ledger.load(cfg)
    p = led.posts["p1"]
    assert _metrics_trackable(cfg, p.submission_id)
    pull_metrics(led, cfg, list_posts=lambda w: [{"postSubmissionId": "zernio-real-42", "metrics": {"likes": 3.0}}])
    assert led.posts["p1"].metrics.get("likes") == 3.0

def test_resolve_rejects_fanops_submission_id(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Post, PostState, Platform
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(Post(id="p1", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="x", state=PostState.needs_reconcile, submission_id="fanops_t", public_url=""))
    from fanops.cli import main
    assert main(["resolve", "p1", "published", "--url", "https://x/p", "--submission-id", "fanops_dead"]) == 2
    assert "fanops_" in capsys.readouterr().err
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.needs_reconcile and p.submission_id == "fanops_t"

def test_unhold_resets_a_held_clip(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_clip(Clip(id="c1", parent_id="m1", path="/c.mp4", state=ClipState.held, held=True,
                          held_reason="brand risk"))
    from fanops.cli import main
    assert main(["unhold", "c1"]) == 0
    c = Ledger.load(cfg).clips["c1"]
    assert c.state is ClipState.captions_requested and c.held is False

def test_retry_source_resets_error_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/s.mp4", state=SourceState.error,
                              error_reason="toolchain missing: ffmpeg"))
    from fanops.cli import main
    assert main(["retry-source", "s1"]) == 0
    s = Ledger.load(cfg).sources["s1"]
    assert s.state is SourceState.catalogued and s.error_reason is None


# ── Phase F hardening (the adversarial skeptics found these paths correct in the live
# binary but UNCOVERED — deleting a guard / mis-mapping a branch passed the suite undetected,
# the exact H9 blind spot. These pin the unknown-id exits, the resolve `failed` branch, the
# retry-source re-transcribe flag, and the retry-metrics published/not-published split.) ──

def test_resolve_can_fail_a_post_and_unknown_id_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Post, PostState, Platform
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(Post(id="p1", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="x", state=PostState.needs_reconcile, submission_id="fanops_t", public_url="https://www.instagram.com/p/p1/"))
    from fanops.cli import main
    # the `failed` branch (the committed test only exercised `published` -> a mis-map slipped through)
    assert main(["resolve", "p1", "failed"]) == 0
    assert Ledger.load(cfg).posts["p1"].state is PostState.failed
    # unknown post -> clean exit 2 + stderr, NOT a KeyError traceback
    assert main(["resolve", "nope", "published"]) == 2
    assert "no such post: nope" in capsys.readouterr().err


def test_unhold_unknown_clip_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.cli import main
    Config(root=tmp_path)
    assert main(["unhold", "nope"]) == 2          # guard fires -> exit 2, not an uncaught KeyError
    assert "no such clip: nope" in capsys.readouterr().err


def test_retry_source_forces_real_retranscribe_and_unknown_id_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        # a source that ALREADY transcribed once (meta flag set) — a state-only reset would
        # re-enter the pipeline but transcribe.py:82 SKIPS it (meta.transcribed is True), leaving
        # a stale transcript. retry-source must clear the flag to force a real re-transcribe.
        led.add_source(Source(id="s1", source_path="/s.mp4", state=SourceState.error,
                              error_reason="boom", meta={"transcribed": True}))
    from fanops.cli import main
    assert main(["retry-source", "s1"]) == 0
    assert Ledger.load(cfg).sources["s1"].meta["transcribed"] is False
    # unknown source -> clean exit 2
    assert main(["retry-source", "nope"]) == 2
    assert "no such source: nope" in capsys.readouterr().err


def test_retry_metrics_published_vs_not_vs_unknown(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Post, PostState, Platform
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(Post(id="pub", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="x", state=PostState.published, submission_id="s", public_url="https://www.instagram.com/p/pub/"))
        led.add_post(Post(id="que", parent_id="c2", account="a", account_id="1", platform=Platform.instagram,
                          caption="y", state=PostState.queued, public_url="https://www.instagram.com/p/que/"))
    from fanops.cli import main
    # published -> exit 0, and the post STAYS published so the next `track` re-pulls (no state flip)
    assert main(["retry-metrics", "pub"]) == 0
    assert Ledger.load(cfg).posts["pub"].state is PostState.published
    # not published -> exit 2 with the state in the message
    assert main(["retry-metrics", "que"]) == 2
    assert "not published" in capsys.readouterr().err
    # unknown post -> exit 2
    assert main(["retry-metrics", "nope"]) == 2
    assert "no such post: nope" in capsys.readouterr().err


def test_discover_and_intake_via_cli(tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    bank = tmp_path / "bank"; bank.mkdir()
    (bank / "v.mp4").write_bytes(b"VID")
    mocker.patch("fanops.discover.probe_dimensions", return_value=(0, 0, 0.0))
    mocker.patch("fanops.discover.make_thumbnail", side_effect=lambda p, o, **k: (o.write_bytes(b"J") or True))
    from fanops.cli import main
    assert main(["discover", str(bank)]) == 0
    cfg = Config(root=tmp_path)
    assert (cfg.review / "manifest.json").exists()
    # approve the one entry, then intake
    from fanops.ingest import sha256_of
    eid = sha256_of(bank / "v.mp4")[:16]
    (cfg.review / "approved").mkdir(parents=True, exist_ok=True)
    (cfg.review / f"{eid}.jpg").rename(cfg.review / "approved" / f"{eid}.jpg")
    assert main(["intake"]) == 0
    assert (cfg.inbox / "v.mp4").exists()

def test_discover_unknown_folder_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    from fanops.cli import main
    assert main(["discover", str(tmp_path / "nope")]) == 2
    assert "no such" in capsys.readouterr().err.lower() and "Traceback" not in capsys.readouterr().err


def test_amplify_variants_verb_runs_and_is_noop_below_gate(tmp_path, monkeypatch, capsys):
    # The verb is registered, runs clean, and (empty ledger) amplifies nothing.
    monkeypatch.setenv("FANOPS_VARIANT_AMPLIFY", "1")
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    Ledger.load(Config(root=tmp_path)).save()            # empty ledger on disk
    rc = main(["amplify-variants"])
    assert rc == 0
    assert "variant-amplify" in capsys.readouterr().out  # printed a summary line


def test_amplify_variants_inert_when_flag_off(tmp_path, monkeypatch):
    monkeypatch.delenv("FANOPS_VARIANT_AMPLIFY", raising=False)
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    Ledger.load(Config(root=tmp_path)).save()
    assert main(["amplify-variants"]) == 0               # flag OFF -> apply_variant_amplify inert


def test_studio_refuses_non_loopback_host(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    import fanops.cli as cli
    assert cli.main(["studio", "--host", "0.0.0.0", "--dev-reload"]) == 2
    assert "loopback" in capsys.readouterr().err.lower()


def test_studio_refuses_unmanaged_foreground(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    import fanops.cli as cli

    assert cli.main(["studio", "--host", "127.0.0.1", "--port", "9999"]) == 2

    err = capsys.readouterr().err
    assert "unmanaged foreground Studio" in err
    assert "--install" in err
    assert "--dev-reload" in err


def test_studio_app_refuses_when_not_serving(tmp_path, monkeypatch, capsys, mocker):
    monkeypatch.chdir(tmp_path)
    import fanops.cli as cli
    mocker.patch.object(cli, "_studio_port_busy", return_value=False)
    opener = mocker.patch("fanops.studio_desktop.open_studio_window")
    rc = cli.main(["studio", "--app", "--host", "127.0.0.1", "--port", "9999"])
    assert rc != 0
    err = capsys.readouterr().err
    assert "unmanaged foreground" not in err
    assert "--install" in err
    opener.assert_not_called()


def test_studio_app_opens_window_when_serving(tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    import fanops.cli as cli
    mocker.patch.object(cli, "_studio_port_busy", return_value=True)
    opener = mocker.patch("fanops.studio_desktop.open_studio_window", return_value=0)
    assert cli.main(["studio", "--app", "--host", "127.0.0.1", "--port", "8787"]) == 0
    opener.assert_called_once_with("http://127.0.0.1:8787")


def test_studio_managed_path_runs_without_reloader(tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    import fanops.cli as cli
    fake_app = mocker.Mock()
    create_app = mocker.Mock(return_value=fake_app)
    mocker.patch("fanops.studio.app.create_app", create_app)
    ensure = mocker.patch("fanops.postiz_lifecycle.ensure_up")
    mocker.patch("fanops.health.system_health", return_value=[])
    mocker.patch.object(cli, "_studio_port_busy", return_value=False)

    assert cli.main([
        "studio",
        "--managed",
        "--host",
        "127.0.0.1",
        "--port",
        "9999",
    ]) == 0

    create_app.assert_called_once()
    fake_app.run.assert_called_once()
    _, kwargs = fake_app.run.call_args
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 9999
    assert kwargs["debug"] is False
    assert kwargs["threaded"] is True
    assert kwargs["use_reloader"] is False
    ensure.assert_not_called()


def test_studio_dev_reload_path_enables_reloader(tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    import fanops.cli as cli
    fake_app = mocker.Mock()
    mocker.patch("fanops.studio.app.create_app", return_value=fake_app)
    mocker.patch("fanops.health.system_health", return_value=[])
    mocker.patch.object(cli, "_studio_port_busy", return_value=False)

    assert cli.main(["studio", "--dev-reload"]) == 0

    fake_app.run.assert_called_once()
    _, kwargs = fake_app.run.call_args
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8787
    assert kwargs["debug"] is False
    assert kwargs["threaded"] is True
    assert kwargs["use_reloader"] is True


def test_studio_port_busy_probes_liveness(tmp_path):
    import socket
    import fanops.cli as cli

    srv = socket.socket()
    try:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        host, port = srv.getsockname()
        assert cli._studio_port_busy(host, port) is True
        srv.close()
        assert cli._studio_port_busy(host, port) is False
    finally:
        srv.close()


def test_studio_managed_guard_uses_liveness_not_launchd(
    tmp_path,
    monkeypatch,
    mocker,
):
    import sys as _sys

    monkeypatch.chdir(tmp_path)
    import fanops.cli as cli

    monkeypatch.setattr(_sys, "platform", "darwin")
    fake_app = mocker.Mock()
    mocker.patch("fanops.studio.app.create_app", return_value=fake_app)
    mocker.patch("fanops.health.system_health", return_value=[])
    mocker.patch.object(
        cli.daemon,
        "studio_agent_status",
        side_effect=AssertionError(
            "guard must not consult launchd registration"
        ),
    )
    mocker.patch.object(cli, "_studio_port_busy", return_value=False)

    assert cli.main(["studio", "--managed", "--port", "9999"]) == 0
    fake_app.run.assert_called_once()


def test_studio_managed_guard_trips_when_port_serving(
    tmp_path,
    monkeypatch,
    mocker,
    capsys,
):
    import sys as _sys

    monkeypatch.chdir(tmp_path)
    import fanops.cli as cli

    monkeypatch.setattr(_sys, "platform", "darwin")
    create_app = mocker.Mock()
    mocker.patch("fanops.studio.app.create_app", create_app)
    mocker.patch.object(cli, "_studio_port_busy", return_value=True)

    assert cli.main(["studio", "--managed"]) == 0
    create_app.assert_not_called()
    assert "already serving" in capsys.readouterr().out


def test_pull_rejects_non_http_url(tmp_path, monkeypatch, capsys):
    # Stage-4 audit: the pull url is handed to yt-dlp verbatim. Validate the scheme at the argparse
    # boundary: file:///-style schemes and flag-lookalike args ('-foo', argument injection into
    # yt-dlp) must die with the standard argparse usage error (exit 2), never reach a subprocess.
    import pytest
    monkeypatch.chdir(tmp_path)
    for bad in ("file:///etc/passwd", "ftp://x/y", "-U"):
        with pytest.raises(SystemExit) as ei:
            main(["pull", bad])
        assert ei.value.code == 2


def test_gc_surfaces_oserror_not_silent(tmp_path, monkeypatch, capsys, mocker):
    # FIX 9: cmd_gc's `except OSError: pass` hid a failed clip removal (could mask a disk-fill / perms
    # problem). An OSError during removal must be surfaced to stderr; gc still completes (exit 0).
    monkeypatch.chdir(tmp_path)
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState, Fmt
    cfg = Config(root=tmp_path)
    clip_file = tmp_path / "old_clip.mp4"; clip_file.write_bytes(b"X")
    import os as _os
    _os.utime(clip_file, (0, 0))                              # mtime far in the past -> past the cutoff
    led = Ledger.load(cfg)
    led.add_clip(Clip(id="c_old", parent_id="m", path=str(clip_file), aspect=Fmt.r9x16,
                      state=ClipState.analyzed))
    led.save()
    mocker.patch("os.remove", side_effect=OSError(13, "Permission denied"))
    rc = main(["gc", "--keep-days", "1"])                    # keep-days 0 is now refused (wipe-safety); 1 still sweeps the epoch-mtime file
    assert rc == 0                                            # gc still completes
    err = capsys.readouterr().err
    assert "gc:" in err and "old_clip.mp4" in err            # the failed removal is surfaced, not silent


def test_run_learn_block_logs_auth_error_with_type_name(tmp_path, monkeypatch, mocker):
    # FIX 10: the learn block's `except Exception as e:` logged everything at one level, so a swallowed
    # AuthError looked like a transient 5xx. The log entry must include the exception TYPE name so an
    # auth failure in the learn pass is distinguishable in run.log.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_POSTER", "zernio"); monkeypatch.setenv("ZERNIO_API_KEY", "k-test")
    import fanops.cli as cli
    from fanops.errors import PostizAuthError
    mocker.patch.object(cli, "pull_metrics", side_effect=PostizAuthError("postiz 401 — bad key"))
    from fanops.config import Config
    cfg = Config(root=tmp_path); cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps(
        {"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}))
    rc = main(["run", "--base-time", "2026-06-02T18:00:00Z"])
    assert rc == 0                                            # learn hiccup is swallowed (run stays 0)
    log = cfg.log_path.read_text() if cfg.log_path.exists() else ""
    assert "PostizAuthError" in log                         # the type name is in the breadcrumb

def test_main_hashtags_refresh_writes_the_cache_failopen(tmp_path, monkeypatch, capsys):
    # Without scrape session Layer A aborts loudly (exit 2) and leaves the cache untouched.
    from fanops.config import Config
    monkeypatch.delenv("FANOPS_IG_SCRAPE_USER", raising=False)
    monkeypatch.delenv("FANOPS_IG_SCRAPE_PASSWORD", raising=False)
    monkeypatch.chdir(tmp_path)
    assert main(["hashtags", "refresh"]) == 2
    log = Config(root=tmp_path).log_path.read_text().lower()
    compact = log.replace(" ", "")
    assert "refresh_aborted" in compact or "no_scrape" in compact or "aborted" in compact
    assert not (tmp_path / "MohFlow-FanOps" / "00_control" / "hashtags.json").exists()


def test_main_hashtags_verbs_are_refresh_and_discover_only(tmp_path, monkeypatch, capsys):
    # The one-shot `hashtags migrate` verb (the corpus-hygiene sweep) is GONE with the curated corpus it
    # rewrote — argparse must REJECT it rather than silently accept an unknown subcommand.
    import pytest
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as ei:
        main(["hashtags", "migrate"])
    assert ei.value.code == 2                             # argparse "invalid choice", not a silent no-op
