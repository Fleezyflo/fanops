# tests/test_doctor.py — Phase 3b: `fanops doctor` read-only first-run health screen. Asserts only
# on env-controlled checks (key/claude/notes), never host-dependent toolchain presence.
import json
import logging
from datetime import UTC
from typing import ClassVar

import pytest

from fanops import doctor
from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.ledger import Ledger
from tests.conftest import _REAL_CLAUDE_LOGIN_STATUS, on_zernio  # bound at collection, before the autouse stub

LIVE = {"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "zk"}

_KEY = "sk-zernio-LEAK-CANARY-1234567890"  # a recognizable sentinel: must never reach the report  (gitleaks:allow)


def _zernio_cfg(tmp_path, *, mapped=True, env=None):
    """One ACTIVE account, fully mapped to Zernio or with an unmapped instagram channel. Writes via cfg paths
    so the data-root layout (MohFlow-FanOps/00_control) is never hand-guessed."""
    cfg = Config(tmp_path, env=env)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    integ = {"instagram": "ig_1"} if mapped else {}
    # R2: a mapped channel pairs integrations[p] with backends[p] (no drift); unmapped stays empty.
    backs = {"instagram": "zernio"} if mapped else {}
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@probe",
                        "platforms": ["instagram"],
                        "status": "active",
                        "integrations": integ,
                        "backends": backs,
                    }
                ]
            }
        )
    )
    return cfg


def _env_check(rep):
    return next((c for c in rep["checks"] if "strict Settings" in c["label"]), None)


def test_doctor_fails_on_a_misspelled_live_switch(tmp_path, caplog):
    # The program goes on with publishing off and warns; the doctor FAILS and names the setting (W4).
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "ture"})
    with caplog.at_level(logging.WARNING):
        assert cfg.is_live is False
    assert any("FANOPS_LIVE" in r.getMessage() for r in caplog.records)
    ec = _env_check(doctor.doctor_report(cfg))
    assert ec is not None and ec["ok"] is False
    assert "FANOPS_LIVE" in ec["hint"]


def test_doctor_passes_valid_env(tmp_path):
    rep = doctor.doctor_report(Config(tmp_path, env={}))
    ec = _env_check(rep)
    assert ec is not None and ec["ok"] is True


def test_doctor_flags_missing_brand_brief(tmp_path):
    # context.md is the #1 output lever; its ABSENCE used to be silent. doctor must surface it as a
    # readiness failure so an operator never runs an ungrounded engine without knowing.
    cfg = Config(root=tmp_path)  # no context.md written
    rep = doctor.doctor_report(cfg)
    bc = next((c for c in rep["checks"] if "brand brief" in c["label"].lower()), None)
    assert bc is not None and bc["ok"] is False and "context.md" in bc["hint"]


@pytest.mark.parametrize(
    ("brief", "ok"),
    [
        pytest.param("BRAND: confident, bilingual. Pick the bars.", True, id="passes_with_brand_brief"),
        # present but blank -> still ungrounded
        pytest.param("   \n\t  ", False, id="flags_empty_brand_brief"),
    ],
)
def test_doctor_checks_the_brand_brief(tmp_path, brief, ok):
    cfg = Config(root=tmp_path)
    cfg.context_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.context_path.write_text(brief)
    rep = doctor.doctor_report(cfg)
    bc = next((c for c in rep["checks"] if "brand brief" in c["label"].lower()), None)
    assert bc is not None and bc["ok"] is ok


def test_doctor_always_checks_llm_cli(tmp_path):
    # Gates are answered ONLY by the LLM, so the CLI check is ALWAYS surfaced.
    rep = doctor.doctor_report(Config(root=tmp_path))
    assert any("claude" in c["label"].lower() for c in rep["checks"])


def _login_row(tmp_path, monkeypatch, mocker, **reported) -> dict:
    """doctor's `claude on PATH` row, the real login probe reading a claude that reports `reported`."""
    from claude_fakes import auth_status

    monkeypatch.setattr("fanops.llm.claude_login_status", _REAL_CLAUDE_LOGIN_STATUS)
    mocker.patch("fanops.llm.subprocess.run", side_effect=auth_status(**reported))
    rep = doctor.doctor_report(Config(root=tmp_path))
    return next(c for c in rep["checks"] if c["label"] == "claude on PATH")


def _ends_in(days: int) -> str:
    from datetime import datetime, timedelta

    return (datetime.now(UTC) + timedelta(days=days)).isoformat().replace("+00:00", "Z")


def test_doctor_claude_signed_in_is_a_pass(tmp_path, monkeypatch, mocker):
    path = _login_row(tmp_path, monkeypatch, mocker)
    assert path["ok"] is True and path["hint"] == "signed in with claude.ai"
    assert "NOT proof" not in path["hint"]


def test_doctor_not_logged_in_is_a_fail_check(tmp_path, monkeypatch, mocker):
    path = _login_row(tmp_path, monkeypatch, mocker, loggedIn=False, authMethod="none")
    assert path["ok"] is False and "claude auth login" in path["hint"] and "claude setup-token" in path["hint"]


def test_doctor_names_a_login_that_bills_the_api(tmp_path, monkeypatch, mocker):
    # The same refusal as before a question: claude signed in some way that bills the Anthropic API.
    path = _login_row(tmp_path, monkeypatch, mocker, authMethod="api_key")
    assert path["ok"] is False
    assert "api_key" in path["hint"] and "bills the Anthropic API" in path["hint"]


def test_doctor_passes_a_setup_token_login(tmp_path, monkeypatch, mocker):
    # Negative control (fails on f12e7ebd, which refused it): the `claude setup-token` token is the plan.
    path = _login_row(tmp_path, monkeypatch, mocker, authMethod="oauth_token", loginExpiresAt=None)
    assert path["ok"] is True and path["severity"] == "info" and path["hint"] == "signed in with oauth_token"


def test_doctor_warns_within_a_week_of_a_stored_login_ending(tmp_path, monkeypatch, mocker):
    # Negative control (fails on f12e7ebd, which never read the end date): the operator's stored login ends, and the
    # daemon then stops calling the LLM. Three days out is a WARN naming the unattended path; personal fields never
    # reach the row.
    ends = _ends_in(3)
    path = _login_row(
        tmp_path,
        monkeypatch,
        mocker,
        loginExpiresAt=ends,
        email="someone@example.invalid",
        orgName="Acme Org",
        accountUuid="acct-1",
    )
    assert path["ok"] is True and path["severity"] == "warn"
    hint = path["hint"]
    assert hint.startswith(f"signed in with claude.ai; this login ends by {ends[:10]}")
    assert "The daemon stops calling the LLM when it ends" in hint
    assert f"`claude setup-token` + CLAUDE_CODE_OAUTH_TOKEN in {tmp_path / '.env'}" in hint
    assert not [p for p in ("someone@example.invalid", "Acme Org", "acct-1") if p in hint]


def test_doctor_passes_a_stored_login_a_month_out(tmp_path, monkeypatch, mocker):
    ends = _ends_in(30)
    path = _login_row(tmp_path, monkeypatch, mocker, loginExpiresAt=ends)
    assert path["ok"] is True and path["severity"] == "info"
    assert path["hint"] == f"signed in with claude.ai; this login ends by {ends[:10]}"


def test_doctor_claude_missing_hint_names_login(tmp_path, monkeypatch):
    import shutil

    _real = shutil.which
    monkeypatch.setattr("shutil.which", lambda b, *a, **k: None if b == "claude" else _real(b, *a, **k))
    rep = doctor.doctor_report(Config(root=tmp_path))
    claude = next(c for c in rep["checks"] if "claude" in c["label"].lower())
    assert claude["ok"] is False
    hint = claude.get("hint") or ""
    assert "claude auth login" in hint and "API key" in hint


def test_doctor_notes_review_queue_count(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path)
    cfg.review.mkdir(parents=True, exist_ok=True)
    (cfg.review / "a.jpg").write_bytes(b"J")
    (cfg.review / "b.jpg").write_bytes(b"J")
    rep = doctor.doctor_report(cfg)
    assert any("2" in n and "review" in n.lower() for n in rep["notes"])


def test_cli_doctor_runs_and_prints(tmp_path, monkeypatch, capsys):
    from fanops.cli import main

    monkeypatch.chdir(tmp_path)
    rc = main(["doctor"])
    assert rc in (0, 1)
    assert "doctor" in capsys.readouterr().out.lower()


# --- Zernio key hygiene + Blotato-string fixes ---


def test_doctor_report_never_leaks_zernio_key(tmp_path, monkeypatch):
    from fanops.health_types import DepHealth

    monkeypatch.setattr("fanops.health_probes.zernio_dep_health", lambda c: DepHealth("zernio", True, "reachable"))
    rep = doctor.doctor_report(
        _zernio_cfg(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": _KEY}), zernio_auth=lambda c: True
    )
    assert _KEY not in json.dumps(rep)  # the key VALUE must never reach a label/hint/note


def test_doctor_accounts_hint_names_studio_not_blotato(tmp_path, monkeypatch):
    # line-38 Blotato-string fix: the accounts-mapping hint must name the real post-PR#22 path (Studio), not Blotato
    rep = doctor.doctor_report(_zernio_cfg(tmp_path, mapped=False))  # @probe instagram unmapped -> problem surfaced
    ac = next(c for c in rep["checks"] if "accounts.json" in c["label"])
    assert ac["ok"] is False and "Blotato" not in ac["hint"] and "Studio" in ac["hint"]


def test_doctor_ship_report_omits_insights_check(tmp_path):
    # No doctor emits IG insights checks — ship doctor must not emit it even when blocked.
    cfg = Config(root=tmp_path)
    cfg.insights_blocked_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.insights_blocked_path.write_text(json.dumps({"blocked": True}))
    rep = doctor.doctor_report(cfg)
    assert not any("insights" in c["label"].lower() for c in rep["checks"])


# --- T10: Zernio auth in doctor (network-injected) ---


def _zernio_check(rep):
    return next((c for c in rep["checks"] if "zernio" in c["label"].lower()), None)


def test_doctor_zernio_auth_ok_and_fail(tmp_path, monkeypatch):
    # A zernio-routed deployment: a good key -> ok; a 401 (ZernioAuthError) / unreachable (False) -> fail-closed.
    from fanops.errors import ZernioAuthError

    monkeypatch.setenv("ZERNIO_API_KEY", "zk-LEAK-CANARY")
    # one active tiktok channel routed to zernio so the check is applicable
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@tk",
                        "platforms": ["tiktok"],
                        "status": "active",
                        "access": "zernio",
                        "integrations": {"tiktok": "tk_1"},
                        "backends": {"tiktok": "zernio"},
                    }
                ]
            }
        )
    )
    ok_rep = doctor.doctor_report(cfg, zernio_auth=lambda c: True)
    zc = _zernio_check(ok_rep)
    assert zc is not None and zc["ok"] is True

    def _boom(c):
        raise ZernioAuthError("401")

    bad = doctor.doctor_report(cfg, zernio_auth=_boom)
    zc2 = _zernio_check(bad)
    assert zc2 is not None and zc2["ok"] is False

    unreachable = doctor.doctor_report(cfg, zernio_auth=lambda c: False)
    zc3 = _zernio_check(unreachable)
    assert zc3 is not None and zc3["ok"] is False


def test_doctor_zernio_deployment_checks_zernio_and_lists_no_retired_deps(tmp_path, monkeypatch):
    """A Zernio-only live deployment: Zernio auth is checked, and the dependency rows hold no Postiz or Docker
    entry — the retired backend's leftover creds and compose dir are never probed."""
    from fanops import health_probes
    from fanops.health_types import DepHealth

    cfg = Config(tmp_path, env={"POSTIZ_API_KEY": _KEY, "ZERNIO_API_KEY": "zk-not-a-secret", "FANOPS_LIVE": "1"})
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@tk",
                        "platforms": ["tiktok"],
                        "status": "active",
                        "integrations": {"tiktok": "tk_1"},
                        "backends": {"tiktok": "zernio"},
                    }
                ]
            }
        )
    )

    monkeypatch.setattr(health_probes, "zernio_dep_health", lambda c: DepHealth("zernio", True, "reachable"))
    rep = doctor.doctor_report(cfg, zernio_auth=lambda c: True)
    zc = _zernio_check(rep)
    assert zc is not None and zc["ok"] is True
    names = {d["name"] for d in rep["deps"]}
    assert "zernio" in names and not names & {"postiz", "docker"}
    assert _KEY not in json.dumps(rep)


def test_doctor_warns_on_a_channel_still_routed_to_the_retired_backend(tmp_path, monkeypatch):
    """A channel accounts.json still routes to Postiz is a WARN naming the operator steps — never a FAIL, and
    never an accounts.json problem (validate() blocks runs; this must not stop the other channels)."""
    from fanops.accounts import retired_route_note

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "perca.late",
                        "account_id": "",
                        "platforms": ["instagram"],
                        "status": "active",
                        "integrations": {"instagram": "cmqno5ops0abcdefghijklmno"},
                        "backends": {"instagram": "postiz"},
                    },
                    {
                        "handle": "molhamhomsi",
                        "account_id": "",
                        "platforms": ["instagram"],
                        "status": "retired",
                        "integrations": {"instagram": "cmqno5ops0abcdefghijklmnp"},
                        "backends": {"instagram": "postiz"},
                    },
                ]
            }
        )
    )
    rep = doctor.doctor_report(cfg)
    note = retired_route_note("perca.late", "instagram")
    warn = [c for c in rep["checks"] if c["label"] == note]
    assert len(warn) == 1
    assert warn[0]["severity"] == "warn" and warn[0]["ok"] is True
    assert "docs/design/zernio-switchover.md" in warn[0]["hint"]
    assert not any("molhamhomsi" in c["label"] for c in rep["checks"])  # a retired account strands nothing
    acct = next(c for c in rep["checks"] if c["label"].startswith("accounts.json valid"))
    assert acct["ok"] is True


# --- T12: permanent daemon-liveness + past-due-backlog guard (fail-closed) ---


def _daemon_check(rep):
    return next((c for c in rep["checks"] if "daemon" in c["label"].lower() or "pump" in c["label"].lower()), None)


def _write_heartbeat(cfg, *, age_seconds):
    """Append a valid run.log heartbeat JSON line whose ts is `age_seconds` in the past (mirrors
    log.py so daemon._heartbeat_age_s parses it)."""
    import json
    from datetime import datetime, timedelta

    ts = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
    cfg.log_path.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": ts,
        "level": "info",
        "stage": "heartbeat",
        "unit_id": "-",
        "outcome": "ok",
        "origin": "loop",
        "heartbeat": ts,
        "published_in_run": "0",
    }
    with open(cfg.log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, separators=(",", ":")) + "\n")


def _seed_queued_post(cfg, *, when, account="a", pid="pq", cid="c1"):
    """Add ONE queued post with scheduled_time=`when` (an ISO string) via the ledger. It carries a complete
    tag line (U3), so past due it is drainable backlog, not a post held for its tags."""
    from tag_line_fakes import qualify

    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source

    led = Ledger.load(cfg)
    led.add_source(Source(id="s1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(id="m1", parent_id="s1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped)
    )
    led.add_clip(Clip(id=cid, parent_id="m1", path="/c.mp4", state=ClipState.queued))
    led.add_post(
        Post(
            id=pid,
            parent_id=cid,
            account=account,
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.queued,
            scheduled_time=when,
        )
    )
    led.save()
    qualify(cfg, led, led.posts[pid])


def _fresh_daemon_reader(_cfg, _interval):
    return {"installed": True, "loaded": True, "verdict": "ok", "heartbeat_age_s": 30}


def _deploy_check(rep):
    return next((c for c in rep["checks"] if "current code" in c["label"].lower()), None)


def _write_accounts_for_daemon(cfg, rows):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": rows}))


def _acct_row(handle, status, account_id="1"):
    return {
        "handle": handle,
        "account_id": account_id,
        "platforms": ["instagram"],
        "status": status,
        "backends": {"instagram": "zernio"},
        "integrations": {"instagram": account_id},
    }


# --- MOL-474: faster-whisper [asr] import probe (transcribe._fw_available) ---


def _fw_check(rep):
    return next((c for c in rep["checks"] if "faster-whisper" in c["label"].lower()), None)


def test_doctor_fails_when_faster_whisper_unavailable(tmp_path, monkeypatch):
    # Bare install (no [asr] extra) -> doctor fails closed with the venv recipe.
    monkeypatch.setattr("fanops.transcribe._fw_available", lambda: False)
    c = _fw_check(doctor.doctor_report(Config(root=tmp_path)))
    assert c is not None and c["ok"] is False and "[asr]" in c["hint"]


def test_doctor_passes_when_faster_whisper_available(tmp_path, monkeypatch):
    # [asr] installed -> the faster-whisper probe passes (engine selection matches transcribe_source).
    monkeypatch.setattr("fanops.transcribe._fw_available", lambda: True)
    c = _fw_check(doctor.doctor_report(Config(root=tmp_path)))
    assert c is not None and c["ok"] is True


def test_deploy_code_check_fails_on_sha_drift(tmp_path, monkeypatch):
    """STD-VER-02: loaded pump reporting a stale pump SHA must FAIL the deploy gate."""
    from fanops import daemon

    cfg = Config(root=tmp_path)
    monkeypatch.setattr(daemon, "_pump_code", lambda _c, _pid: "aaa111deadbeef")
    monkeypatch.setattr(daemon, "_version_signal", lambda c: ("bbb222cafef00d", "git-head"))
    row = doctor._deploy_code_check(cfg, daemon_status=_fresh_daemon_reader)
    assert row is not None and row["ok"] is False
    assert "aaa111deadbeef"[:12] in row["hint"] and "bbb222cafef00d"[:12] in row["hint"]
    assert "git pull --ff-only" in row["hint"]


def test_deploy_code_check_passes_when_shas_match(tmp_path, monkeypatch):
    from fanops import daemon

    cfg = Config(root=tmp_path)
    sha = "same_sha_on_disk_and_pump"
    monkeypatch.setattr(daemon, "_pump_code", lambda _c, _pid: sha)
    monkeypatch.setattr(daemon, "_version_signal", lambda c: (sha, "git-head"))
    row = doctor._deploy_code_check(cfg, daemon_status=_fresh_daemon_reader)
    assert row is not None and row["ok"] is True


def test_deploy_code_check_fails_when_either_sha_missing(tmp_path, monkeypatch):
    """A loaded pump with a missing pump SHA or a missing disk SHA fails the deploy gate."""
    from fanops import daemon

    cfg = Config(root=tmp_path)
    monkeypatch.setattr(daemon, "_pump_code", lambda _c, _pid: None)
    monkeypatch.setattr(daemon, "_version_signal", lambda c: ("bbb222cafef00d", "git-head"))
    row = doctor._deploy_code_check(cfg, daemon_status=_fresh_daemon_reader)
    assert row is not None and row["ok"] is False
    assert "pump SHA" in row["hint"]

    monkeypatch.setattr(daemon, "_pump_code", lambda _c, _pid: "aaa111deadbeef")
    monkeypatch.setattr(daemon, "_version_signal", lambda c: (None, "unavailable"))
    row = doctor._deploy_code_check(cfg, daemon_status=_fresh_daemon_reader)
    assert row is not None and row["ok"] is False
    assert "disk SHA" in row["hint"]


def test_deploy_code_check_omitted_when_daemon_not_loaded(tmp_path):
    def _unloaded(_cfg, _interval):
        return {"installed": True, "loaded": False, "verdict": "not loaded"}

    assert doctor._deploy_code_check(Config(root=tmp_path), daemon_status=_unloaded) is None


def test_doctor_fails_on_dead_daemon_or_past_due_backlog(tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    FUT = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    PAST = (datetime.now(UTC) - timedelta(hours=6)).isoformat()

    # (a) MISSING signal (no run.log heartbeat ever) -> FAIL CLOSED (unknown != healthy), no crash.
    cfg = Config(root=tmp_path)
    c = _daemon_check(doctor.doctor_report(cfg))
    assert c is not None and c["ok"] is False

    # (b) STALE tick (heartbeat 3h old) + a future-only queue -> FAIL (dead/stopped pump).
    cfg_b = Config(root=tmp_path / "b")
    _write_heartbeat(cfg_b, age_seconds=3 * 3600)
    _seed_queued_post(cfg_b, when=FUT)
    c_b = _daemon_check(doctor.doctor_report(cfg_b))
    assert c_b is not None and c_b["ok"] is False

    # (c) LIVE tick (fresh 30s heartbeat) but N PAST-DUE queued -> FAIL naming drainable count + breakdown.
    cfg_c = Config(root=tmp_path / "c")
    _write_heartbeat(cfg_c, age_seconds=30)
    _seed_queued_post(cfg_c, when=PAST)
    on_zernio(cfg_c, "a/instagram")
    c_c = _daemon_check(doctor.doctor_report(cfg_c))
    assert c_c is not None and c_c["ok"] is False
    assert "drainable past-due" in c_c["hint"] and "total queued" in c_c["hint"]

    # (d) HEALTHY: fresh tick + only-future queued -> PASS.
    cfg_d = Config(root=tmp_path / "d")
    _write_heartbeat(cfg_d, age_seconds=30)
    _seed_queued_post(cfg_d, when=FUT)
    c_d = _daemon_check(doctor.doctor_report(cfg_d))
    assert c_d is not None and c_d["ok"] is True


_DESTINATION_LABEL = "every queued post has a live destination"


def _destination_check(cfg):
    return next(
        c
        for c in doctor._assemble_doctor_checks(cfg, daemon_status=_fresh_daemon_reader)
        if c["label"] == _DESTINATION_LABEL
    )


def test_queued_non_active_destination_warns_with_handle_count_and_oldest(tmp_path):
    """A future queued post on a non-active account warns; an active queued post does not count."""
    from fanops.health_types import DepHealth, HealthReport, report_is_healthy

    older = "2026-01-15T08:00:00Z"
    future = "2027-06-01T00:00:00Z"
    cfg = Config(root=tmp_path)
    _write_accounts_for_daemon(cfg, [_acct_row("@gone", "retired"), _acct_row("@live", "active")])
    _seed_queued_post(cfg, when=future, account="gone", pid="p_future", cid="c_future")
    _seed_queued_post(cfg, when=older, account="gone", pid="p_old", cid="c_old")
    _seed_queued_post(cfg, when="2027-04-01T00:00:00Z", account="live", pid="p_live", cid="c_live")
    c = _destination_check(cfg)
    assert c["severity"] == "warn" and c["ok"] is True
    assert "gone" in c["hint"] and "2 queued" in c["hint"] and older in c["hint"]
    assert future not in c["hint"] and "live" not in c["hint"]
    other = doctor._check("unrelated probe", True)
    rep = HealthReport(checks=[other, c], notes=[], deps=[DepHealth("d", True, "up")])
    assert report_is_healthy(rep) is True


def test_queued_destination_ok_when_active_or_empty(tmp_path):
    empty = doctor._queued_live_destination_check(Config(root=tmp_path / "empty"))
    assert empty["label"] == _DESTINATION_LABEL
    assert empty["severity"] == "ok" and empty["ok"] is True and empty["hint"] == ""
    cfg = Config(root=tmp_path / "active")
    _write_accounts_for_daemon(cfg, [_acct_row("@live", "active")])
    _seed_queued_post(cfg, when="2027-04-01T00:00:00Z", account="live")
    active = doctor._queued_live_destination_check(cfg)
    assert active["severity"] == "ok" and active["ok"] is True and active["hint"] == ""


def test_source_files_check_names_each_missing_file_and_what_waits_on_it(tmp_path):
    """A source whose working copy is gone renders nothing and its hookless clips never re-render, and no
    surface said so (Dec 21: 7 live sources had no file). WARN names each one by its length and size (ingest
    keeps no file name), with what waits on it. A retired source and a file on disk are not named."""
    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState, Moment, MomentState, Source, SourceState

    cfg = Config(root=tmp_path)
    here = tmp_path / "here.mp4"
    here.write_bytes(b"V")
    led = Ledger.load(cfg)
    led.add_source(
        Source(id="s_gone", source_path=str(tmp_path / "gone.mp4"), duration=600.0, meta={"bytes": 2_500_000_000})
    )
    led.add_source(
        Source(id="s_old", source_path=str(tmp_path / "old.mp4"), duration=1500.0, meta={"bytes": 323188161})
    )
    led.add_source(Source(id="s_here", source_path=str(here)))
    led.add_source(Source(id="s_retired", source_path=str(tmp_path / "r.mp4"), state=SourceState.retired))
    for mid, sid, st in (
        ("m1", "s_gone", MomentState.decided),
        ("m2", "s_gone", MomentState.decided),
        ("m3", "s_gone", MomentState.clipped),
        ("m4", "s_here", MomentState.decided),
    ):
        led.add_moment(Moment(id=mid, parent_id=sid, start=0, end=7, reason="r", state=st))
    led.add_clip(Clip(id="c3", parent_id="m3", path="/c.mp4", state=ClipState.queued, hook_burn_failed=True))
    led.save()
    c = doctor._source_files_check(cfg)
    assert c["label"] == "every source file is on disk" and c["severity"] == "warn" and c["ok"] is True
    assert c["hint"] == (
        "s_gone (10 min, 2.50 GB): 2 moments to render, 1 clip to re-render with its hook; "
        "s_old (25 min, 0.32 GB): nothing waits on it now"
        " — drop each original file into the inbox again to put it back"
    )


def test_source_files_check_is_ok_when_every_file_is_on_disk(tmp_path):
    from fanops.ledger import Ledger
    from fanops.models import Source

    cfg = Config(root=tmp_path)
    assert doctor._source_files_check(cfg) == doctor._check("every source file is on disk", True, "")
    here = tmp_path / "here.mp4"
    here.write_bytes(b"V")
    led = Ledger.load(cfg)
    led.add_source(Source(id="s_here", source_path=str(here)))
    led.save()
    assert doctor._source_files_check(cfg)["severity"] == "ok"


def test_daemon_backlog_ignores_retired_account_past_due(tmp_path):
    """Past-due queued posts on non-active accounts must not inflate drainable backlog (publish_due parity)."""
    from datetime import datetime, timedelta

    PAST = (datetime.now(UTC) - timedelta(hours=6)).isoformat()
    cfg = Config(root=tmp_path)
    _write_accounts_for_daemon(cfg, [_acct_row("@gone", "retired")])
    _seed_queued_post(cfg, when=PAST, account="gone")
    c = doctor._daemon_liveness_check(cfg, status_reader=_fresh_daemon_reader)
    assert c["ok"] is True


def test_daemon_backlog_ignores_retired_lineage_past_due(tmp_path):
    """Past-due queued posts under retired lineage must not inflate drainable backlog."""
    from datetime import datetime, timedelta

    from fanops.ledger import Ledger
    from fanops.models import ClipState

    PAST = (datetime.now(UTC) - timedelta(hours=6)).isoformat()
    cfg = Config(root=tmp_path)
    _seed_queued_post(cfg, when=PAST)
    led = Ledger.load(cfg)
    led.set_clip_state("c1", ClipState.retired)
    led.save()
    c = doctor._daemon_liveness_check(cfg, status_reader=_fresh_daemon_reader)
    assert c["ok"] is True


def test_daemon_backlog_ignores_past_due_on_a_channel_with_no_provider(tmp_path):
    """NEGATIVE CONTROL. publish_due never sends a post whose channel has no provider (it logs `no_provider` and
    leaves it queued), yet the backlog counted it as drainable. On Dec 21 all 100 'drainable past-due' posts
    were Instagram posts of three active accounts routed to the retired Postiz, and the doctor FAILed the pump
    for them. They are named apart; a post the pump can send is still the backlog."""
    from datetime import datetime, timedelta

    PAST = (datetime.now(UTC) - timedelta(hours=6)).isoformat()
    cfg = Config(tmp_path, env=LIVE)
    postiz = {**_acct_row("@ig", "active", account_id="9"), "backends": {"instagram": "postiz"}}
    _write_accounts_for_daemon(cfg, [postiz])
    _seed_queued_post(cfg, when=PAST, account="ig", pid="p_ig", cid="c_ig")
    assert doctor._daemon_liveness_check(cfg, status_reader=_fresh_daemon_reader)["ok"] is True
    _write_accounts_for_daemon(cfg, [postiz, _acct_row("@live", "active")])
    _seed_queued_post(cfg, when=PAST, account="live", pid="p_live", cid="c_live")
    c = doctor._daemon_liveness_check(cfg, status_reader=_fresh_daemon_reader)
    assert c["ok"] is False
    assert "1 drainable past-due" in c["hint"] and "1 on channels with no provider" in c["hint"]


def test_daemon_backlog_hint_includes_queue_breakdown(tmp_path):
    """When drainable backlog exists, hint names parked, lineage, and total queued counts."""
    from datetime import datetime, timedelta

    from fanops.ledger import Ledger
    from fanops.models import ClipState

    PAST = (datetime.now(UTC) - timedelta(hours=6)).isoformat()
    cfg = Config(root=tmp_path)
    _write_accounts_for_daemon(cfg, [_acct_row("@live", "active"), _acct_row("@gone", "retired")])
    _seed_queued_post(cfg, when=PAST, account="live", pid="p_drain", cid="c_drain")
    _seed_queued_post(cfg, when=PAST, account="gone", pid="p_parked", cid="c_parked")
    _seed_queued_post(cfg, when=PAST, account="live", pid="p_lineage", cid="c_lineage")
    led = Ledger.load(cfg)
    led.set_clip_state("c_lineage", ClipState.retired)
    led.save()
    c = doctor._daemon_liveness_check(cfg, status_reader=_fresh_daemon_reader)
    assert c["ok"] is False
    hint = c["hint"]
    assert "1 drainable past-due" in hint
    assert "1 parked on non-active accounts" in hint
    assert "1 retired lineage" in hint
    assert "3 total queued" in hint


def _append_fresh_line(cfg, *, stage="llm"):
    """Append one FRESH run.log line of any kind — the activity signal daemon_progress reads to prove
    a long stage is still emitting (== alive)."""
    import json
    from datetime import datetime

    cfg.log_path.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": datetime.now(UTC).isoformat(),
        "level": "info",
        "stage": stage,
        "unit_id": "-",
        "outcome": "ok",
    }
    with open(cfg.log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, separators=(",", ":")) + "\n")


def test_doctor_passes_stale_heartbeat_during_live_mid_pass(tmp_path, monkeypatch):
    # The daemon check inherits the fix: a stale LOOP heartbeat but FRESH run.log activity (the pass is
    # still emitting) reads alive, not "pump wedged". Activity — not stage_age, not the loop heartbeat.
    import fcntl
    import os
    from datetime import datetime, timedelta

    from fanops.pipeline_run import _lock_path, note_stage

    cfg = Config(root=tmp_path)
    _write_heartbeat(cfg, age_seconds=3 * 3600)  # loop heartbeat is 3h stale
    _append_fresh_line(cfg, stage="llm")  # ...but the pass IS still emitting NOW
    FUT = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    _seed_queued_post(cfg, when=FUT)
    monkeypatch.setattr("fanops.daemon.subprocess.run", _fake_launchctl_daemon(list=(0, '\t"PID" = 1;\n')))
    lp = _lock_path(cfg)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        note_stage(cfg, "transcribe", "src-1")
        c = _daemon_check(doctor.doctor_report(cfg))
        assert c is not None and c["ok"] is True
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_doctor_hint_says_log_silent_when_stage_wedged(tmp_path, monkeypatch):
    # Change 1d wording: when a stage IS held AND the log has gone SILENT past the ceiling, the doctor
    # mid-pass hint says "log SILENT {n}s", NOT "has run {stage_age}s" — silence is the wedged signal.
    import fcntl
    import json
    import os
    from datetime import datetime, timedelta

    from fanops.health_probes import _STAGE_HANG_CEILING_S
    from fanops.pipeline_run import _lock_path

    cfg = Config(root=tmp_path)
    _write_heartbeat(cfg, age_seconds=3 * 3600)  # stale loop heartbeat
    sil = datetime.now(UTC) - timedelta(seconds=_STAGE_HANG_CEILING_S + 200)
    rec = {"ts": sil.isoformat(), "level": "info", "stage": "transcribe", "unit_id": "src-1", "outcome": "ok"}
    with open(cfg.log_path, "a", encoding="utf-8") as fh:  # newest line is SILENT > ceiling
        fh.write(json.dumps(rec) + "\n")
    monkeypatch.setattr("fanops.daemon.subprocess.run", _fake_launchctl_daemon(list=(0, '\t"PID" = 1;\n')))
    s = sil.strftime("%Y-%m-%dT%H:%M:%SZ")
    lp = _lock_path(cfg)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(
        fd, json.dumps({"pid": 1, "started": s, "stage": "transcribe", "unit": "src-1", "stage_started": s}).encode()
    )
    try:
        c = _daemon_check(doctor.doctor_report(cfg))
        assert c is not None and c["ok"] is False
        assert "log SILENT" in c["hint"] and "has run" not in c["hint"]
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_setup_next_action_awaiting_gate_wording(tmp_path, monkeypatch):
    # Change 4 wording: operator prose says "awaiting gate answer(s)", never "blocked on gate(s)"
    # (pending work the cursor responder is clearing — not a fault). The internal field name
    # blocked_on_gates is untouched (machine-scraped); only the human sentence changed.
    from fanops import pipeline_status
    from fanops.doctor import setup_next_action
    from fanops.pipeline_status import SourceBacklog

    cfg = Config(root=tmp_path)
    fake = SourceBacklog(actionable=0, blocked_on_gates=3, recoverable=0, inventory=0, held=0, rows=[])
    monkeypatch.setattr(pipeline_status, "source_backlog", lambda led, c: fake)
    msg = setup_next_action(cfg)
    assert "awaiting gate answer(s)" in msg
    assert "blocked on gate" not in msg


def _fake_launchctl_daemon(**spec):
    import subprocess

    def run(cmd, *a, **k):
        verb = cmd[1] if len(cmd) > 1 else ""
        rc, out = spec.get(verb, (0, ""))
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")

    return run


# --- the Instagram logins in Safari ---
def test_doctor_hashtag_scrape_check_is_na_without_a_scrape_user(tmp_path, monkeypatch):
    """MOL-965: FANOPS_IG_SCRAPE_USER unset is N/A (omitted) — never ok=True pretend PASS. Listed and not held
    is a PASS: the seat is the account's Safari profile, which leaves no file to look for."""
    monkeypatch.delenv("FANOPS_IG_SCRAPE_USER", raising=False)
    cfg = Config(root=tmp_path)
    rep = doctor.doctor_report(cfg)
    assert not any("Instagram logins in Safari" in c["label"] for c in rep["checks"])
    assert doctor._hashtag_scrape_check(cfg) is None
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    row = doctor._hashtag_scrape_check(Config(root=tmp_path))
    assert row["ok"] is True and row["hint"] == ""


def test_doctor_hashtag_scrape_check_fails_when_every_safari_seat_is_refused(tmp_path):
    """NEGATIVE CONTROL. Dec 19: doctor PASSed "scrape session present" while every tick logged LoginRequired. The
    tick records Instagram's refusal as an auth hold on the account; the doctor judges EVERY scrape user by that
    hold, FAILs when all are held, WARNs when some are, names the Safari window as the fix, and calls nothing (HT3)."""
    from fanops.hashtag_scrape_policy import _charge_scrape_user
    from fanops.ig_safari_shell import LoginRequired

    cfg = Config(tmp_path, env={"FANOPS_IG_SCRAPE_USER": "a,b"})
    assert doctor._hashtag_scrape_check(cfg)["severity"] == "ok"
    _charge_scrape_user(cfg, "a", LoginRequired("web 200"))
    row = doctor._hashtag_scrape_check(cfg)
    assert row["severity"] == "warn"
    assert row["hint"] == (
        "Instagram refused a in Safari — log in to Instagram in that account's Safari profile "
        "window, then run fanops hashtags scrape-login"
    )
    _charge_scrape_user(cfg, "b", LoginRequired("web 200"))
    row = doctor._hashtag_scrape_check(cfg)
    assert row["severity"] == "fail" and row["ok"] is False
    assert row["hint"].startswith("Instagram refused a, b in Safari")


def test_doctor_hashtag_scrape_check_fails_an_unreadable_cooldown_file(tmp_path, monkeypatch):
    from fanops.hashtag_scrape_policy import _cooldown_path

    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    cfg = Config(root=tmp_path)
    _cooldown_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    _cooldown_path(cfg).write_text("not-json{{{")
    row = doctor._hashtag_scrape_check(cfg)
    assert row["ok"] is False and "cannot tell whether Instagram refused" in row["hint"]


def test_doctor_hashtag_scrape_check_source_has_no_live_probe():
    """HT3 acceptance: the doctor hashtag check reads the cooldown file only — never Safari, never the tag API."""
    import inspect

    src = inspect.getsource(doctor._hashtag_scrape_check)
    for banned in ("open_web_session", "ensure_scrape_safari", "safari_", "probe("):
        assert banned not in src
    assert "_is_auth_hold" in src


def test_doctor_ast_never_references_persist_or_freeze():
    """CPDP-WP4: doctor.py must not Name/ImportFrom/alias what writes a login's wait."""
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).resolve().parents[1] / "src" / "fanops" / "doctor.py").read_text())
    banned = {"_charge_scrape_user", "_clear_cooldown"}
    hits = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and n.id in banned:
            hits.append(n.id)
        elif isinstance(n, ast.ImportFrom):
            hits.extend(a.asname or a.name for a in n.names if a.name in banned or (a.asname or "") in banned)
        elif isinstance(n, ast.alias) and (n.name in banned or (n.asname or "") in banned):
            hits.append(n.asname or n.name)
    assert hits == [], f"doctor must not reference persist/freeze: {hits}"


# ---- Wave 4: doctor operational sensors (WARN unless fatal) + honesty guards ----


def _by_label(rep, needle):
    return next((c for c in rep["checks"] if needle in c["label"]), None)


def test_cli_on_path_and_logged_in_is_pass(tmp_path, monkeypatch):
    """claude on PATH + signed in on the plan (claude_login_status) is a login-probe PASS — never the old
    'PATH is NOT proof of login' WARN. Autouse `_hermetic_llm` already stubs both."""
    rep = doctor.doctor_report(Config(root=tmp_path))
    cli = next(c for c in rep["checks"] if c["label"] == "claude on PATH")
    assert cli["ok"] is True and cli.get("severity") != "warn"
    assert "NOT proof" not in (cli.get("hint") or "")


def test_half_live_never_fails_open_to_a_silent_healthy_pass(tmp_path, monkeypatch):
    """If the live-route coherence check cannot be COMPUTED (route read raises), half-live must not present
    solid LIVE — ok=False with a hint that LIVE was not confirmed."""
    monkeypatch.setenv("FANOPS_LIVE", "1")

    def _boom(self):
        raise ControlFileError("route read hiccup")

    monkeypatch.setattr(type(Config(root=tmp_path)), "live_route_exists", property(_boom))
    rep = doctor.doctor_report(Config(root=tmp_path))
    lr = _by_label(rep, "live route exists")
    assert lr is not None and lr["ok"] is False
    assert "not confirmed" in (lr.get("hint") or "").lower()


def test_operational_sensors_warn_on_backlog_and_parked_reopen(tmp_path, monkeypatch):
    """blocked_on_gates, degraded/errored sources, and parked machine re-opens surface as
    Severity.FAIL so report_is_healthy / doctor exit are NONZERO (MOL-960/MOL-965)."""
    from fanops import pipeline_status
    from fanops.pipeline_status import SourceBacklog

    cfg = Config(root=tmp_path)
    fake = SourceBacklog(actionable=0, blocked_on_gates=2, recoverable=1, inventory=0, held=0, rows=[])
    monkeypatch.setattr(pipeline_status, "source_backlog", lambda led, c, *a, **k: fake)

    class _Src:
        meta: ClassVar = {"pending_reopen": {"origin": "amplify"}}

    class _Led:
        sources: ClassVar = {"s1": _Src()}
        posts: ClassVar = {}

    monkeypatch.setattr("fanops.ledger.Ledger.load", classmethod(lambda cls, c: _Led()))
    checks = doctor._operational_sensor_checks(cfg)
    labels = {c["label"]: c for c in checks}
    assert labels["no sources awaiting gate answers"]["severity"] == "fail"
    assert labels["no degraded/errored sources"]["severity"] == "fail"
    assert labels["no parked machine re-opens"]["severity"] == "fail"
    assert all(c["ok"] is False for c in checks)  # progress-blocking → unhealthy


def test_operational_sensor_warns_on_stale_pending_gate(tmp_path, monkeypatch):
    """A pending agent-gate older than _GATE_STALE_TICKS ticks is Severity.FAIL (progress-blocking);
    a fresh gate would not surface. MOL-960/MOL-965: doctor exit must not stay green on a stuck responder."""
    from datetime import datetime

    from fanops import daemon, pipeline_status

    cfg = Config(root=tmp_path)
    old = datetime.now(UTC).timestamp() - 10_000
    monkeypatch.setattr(pipeline_status, "_pending_gates", lambda c: [(old, "moments", "k1")])
    monkeypatch.setattr(daemon, "installed_interval", lambda c: 600)
    monkeypatch.setattr(
        "fanops.ledger.Ledger.load",
        classmethod(lambda cls, c: (_ for _ in ()).throw(ControlFileError("isolate gate sensor"))),
    )
    gate = next((c for c in doctor._operational_sensor_checks(cfg) if "stale agent gates" in c["label"]), None)
    assert gate is not None and gate["ok"] is False and gate.get("severity") == "fail"


def test_operational_sensor_warns_on_unknown_gate_age(tmp_path, monkeypatch):
    """R1b: missing opened_at → None epoch → Severity.UNKNOWN 'gate age unknown' (not silent green)."""
    from fanops import daemon, pipeline_status

    cfg = Config(root=tmp_path)
    monkeypatch.setattr(pipeline_status, "_pending_gates", lambda c: [(None, "moments", "legacy")])
    monkeypatch.setattr(daemon, "installed_interval", lambda c: 600)
    monkeypatch.setattr(
        "fanops.ledger.Ledger.load",
        classmethod(lambda cls, c: (_ for _ in ()).throw(ControlFileError("isolate gate sensor"))),
    )
    gate = next((c for c in doctor._operational_sensor_checks(cfg) if "stale agent gates" in c["label"]), None)
    assert gate is not None and gate["ok"] is False and gate.get("severity") == "unknown"
    assert "gate age unknown" in (gate.get("hint") or "")


def test_operational_sensor_fails_on_an_unreadable_scrape_cooldown(tmp_path):
    """A non-object .hashtag_scrape_cooldown.json makes every policy read raise, so nothing scrapes
    until the operator acts: doctor shows a FAIL row naming the file, the cause and a remedy that clears it
    (deleting the file removes the row). Fails on main: the cooldown sensor swallowed the ControlFileError
    and emitted no row at all."""
    from fanops.hashtag_scrape_policy import _cooldown_path

    cfg = Config(root=tmp_path)
    p = _cooldown_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("[]")
    row = next((c for c in doctor._operational_sensor_checks(cfg) if "Instagram login" in c["label"]), None)
    assert row is not None and row["severity"] == "fail" and row["ok"] is False
    assert ".hashtag_scrape_cooldown.json invalid: top-level must be an object, got list" in row["hint"]
    assert "delete it" in row["hint"] and "auth hold" in row["hint"] and "UTC-day request count" in row["hint"]
    assert "scrape-login does not clear it" in row["hint"]
    p.unlink()  # the remedy
    assert not any("Instagram login" in c["label"] for c in doctor._operational_sensor_checks(cfg))


def test_the_doctor_says_when_a_login_can_be_asked_again(tmp_path):
    """No login is left: the row names the reason, when it ends, and what the operator can do, or that nothing helps."""
    from fanops.hashtag_scrape_policy import _charge_scrape_user
    from fanops.ig_safari_shell import LoginRequired, WebThrottled

    cfg = Config(tmp_path, env={"FANOPS_IG_SCRAPE_USER": "a"})
    for stop, words in (
        (WebThrottled("please wait"), ("WebThrottled) until ", "no operator action does")),
        (LoginRequired("web 200"), ("auth_death) — ", "log in to Instagram")),
    ):
        _charge_scrape_user(cfg, "a", stop)
        (row,) = [c for c in doctor._operational_sensor_checks(cfg) if "Instagram login" in c["label"]]
        assert row["severity"] == "warn" and all(w in row["hint"] for w in words)


def test_operational_sensor_fails_on_a_scrape_cooldown_sensor_error(tmp_path, monkeypatch):
    """A cooldown-sensor error other than an unreadable file is a visible FAIL row.
    Fails on main: except Exception became fail_open(log=debug) and emitted no row."""

    def _boom(cfg, now):
        raise ValueError("sensor blew up")

    monkeypatch.setattr("fanops.hashtag_scrape_policy._read_active_cooldown", _boom)
    checks = doctor._operational_sensor_checks(Config(root=tmp_path))
    row = next((c for c in checks if c["label"] == "hashtag scrape cooldown sensor readable"), None)
    assert row is not None and row["severity"] == "fail" and row["ok"] is False
    assert "ValueError" in row["hint"] and "sensor blew up" in row["hint"]
    assert not any("Instagram login" in c["label"] for c in checks)


def test_approval_backlog_is_info_note_only_not_a_warn(tmp_path, monkeypatch):
    """Approval backlog is EXPECTED (nothing auto-publishes) — it appears as an INFO note, never as a
    warn-tier check, because the human Review gate is deliberately kept."""
    from fanops.models import PostState

    cfg = Config(root=tmp_path)

    led = Ledger(cfg)
    monkeypatch.setattr(led, "state_histogram", lambda **k: {PostState.awaiting_approval: 3})
    monkeypatch.setattr("fanops.ledger.Ledger.load", classmethod(lambda cls, c: led))
    notes = doctor._doctor_notes(cfg, [])
    assert any("approval backlog" in n.lower() and "3" in n for n in notes)
    # ...and it is NOT emitted as an operational (warn) sensor.
    assert not any("approval" in c["label"].lower() for c in doctor._operational_sensor_checks(cfg))


def _routed_live(tmp_path):
    """Publishing is on, and the channels name their provider."""
    cfg = Config(tmp_path, env=LIVE)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@ig",
                        "account_id": "1",
                        "platforms": ["instagram"],
                        "status": "active",
                        "backends": {"instagram": "zernio"},
                        "integrations": {"instagram": "1"},
                    },
                    {
                        "handle": "@tk",
                        "account_id": "2",
                        "platforms": ["tiktok"],
                        "status": "active",
                        "backends": {"tiktok": "zernio"},
                        "integrations": {"tiktok": "2"},
                    },
                ]
            }
        )
    )
    return cfg


def test_doctor_note_names_the_routed_backend(tmp_path):
    """The note names what sends."""
    from fanops.health_types import DepHealth

    cfg = _routed_live(tmp_path)
    deps = [DepHealth("zernio", True, "reachable")]
    assert doctor._doctor_notes(cfg, deps)[0] == "publishing: zernio (LIVE)"


def test_doctor_note_carries_the_sending_dep_detail(tmp_path):
    """A sending provider whose DepHealth row is not ok shows that row's detail; a snapshot-unknown
    `deps` row annotates every sending provider."""
    from fanops.health_types import DepHealth, Severity

    cfg = _routed_live(tmp_path)
    down = [DepHealth("zernio", False, "unreachable")]
    assert doctor._doctor_notes(cfg, down)[0] == "publishing: zernio (unreachable) (LIVE)"
    unknown = [DepHealth("deps", False, "deps unknown (snapshot stale)", severity=Severity.UNKNOWN)]
    assert doctor._doctor_notes(cfg, unknown)[0] == "publishing: zernio (deps unknown (snapshot stale)) (LIVE)"


def test_doctor_note_when_publishing_is_off(tmp_path):
    note = doctor._doctor_notes(Config(tmp_path, env={}), [])[0]
    assert note == "publishing: off (nothing is sent)"


def test_doctor_shows_the_rate_limit_breaker_while_it_holds(tmp_path, mocker):
    """`doctor` names a held breaker (until when, and claude's refusal) and drops it once the window runs out.
    Fails on 00b2777c: there was no breaker, so a quota outage showed only as gates aging."""
    import pytest
    from claude_fakes import claude, expire

    from fanops.llm import claude_json
    from fanops.llm_errors import LlmRateLimitError

    cfg = Config(root=tmp_path)
    label = "LLM calls not held by the breaker"
    assert not any(c["label"] == label for c in doctor._operational_sensor_checks(cfg))
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude([], {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", {"type": "object"}, cfg=cfg)
    row = next(c for c in doctor._operational_sensor_checks(cfg) if c["label"] == label)
    assert row["severity"] == "warn" and "usage limit" in row["hint"] and "wait until" in row["hint"]
    assert row["hint"].startswith("the LLM refused for rate or quota")
    expire(cfg)
    assert not any(c["label"] == label for c in doctor._operational_sensor_checks(cfg))


def test_doctor_names_the_login_when_a_login_failure_holds_the_breaker(tmp_path, mocker):
    """A hold for a login failure says so, never "rate or quota": the fix is a login, not a wait."""
    import pytest
    from claude_fakes import LOGIN_REFUSAL, claude

    from fanops.llm import claude_json
    from fanops.llm_errors import LlmAuthError

    cfg = Config(root=tmp_path)
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude([], {"refuse": True}, refusal=LOGIN_REFUSAL))
    with pytest.raises(LlmAuthError):
        claude_json("q", {"type": "object"}, cfg=cfg)
    row = next(c for c in doctor._operational_sensor_checks(cfg) if c["label"] == "LLM calls not held by the breaker")
    assert row["severity"] == "warn"
    assert row["hint"].startswith("claude is not signed in on your Claude plan (run `claude auth login`)")
    assert "rate" not in row["hint"].lower()


# ---- TikTok / YouTube tag counting, judged on its outcome (Unit: tag-source-health) ----


def _counting(cfg, *, platform="tiktok", state="queued", store=None, names=("#a", "#b", "#c")):
    """One post on `platform` in `state` whose clip names `names`, and tag_activity.json = `store`."""
    from tag_line_fakes import name_tags

    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source

    led = Ledger.load(cfg)
    led.add_source(Source(id="s1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(id="m1", parent_id="s1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped)
    )
    led.add_clip(Clip(id="c1", parent_id="m1", path="/c.mp4", state=ClipState.queued))
    led.add_post(
        Post(
            id="p1",
            parent_id="c1",
            account="a",
            account_id="1",
            platform=Platform(platform),
            caption="x",
            state=PostState(state),
            scheduled_time="2026-12-18T00:00:00Z",
        )
    )
    led.save()
    name_tags(cfg, led, led.posts["p1"], list(names))
    (cfg.control / "tag_activity.json").write_text(json.dumps(store or {}))


def _counting_row(cfg, name="TikTok"):
    return next(
        (c for c in doctor._operational_sensor_checks(cfg) if c["label"].startswith(f"{name} tag counting")), None
    )


def _at(**ago) -> str:
    from datetime import datetime, timedelta

    from fanops.timeutil import iso_z

    return iso_z(datetime.now(UTC) - timedelta(**ago))


def _stop(streak=1, reason="blocked", **kw) -> dict:
    return {
        "holds": {"tiktok": {"until": _at(hours=-11), "reason": reason, "since": _at(hours=1), "streak": streak}},
        **kw,
    }


def test_tag_counting_has_no_row_when_no_unsent_post_needs_a_name(tmp_path):
    """No demand, no row: nothing to count is not a health signal (and the fake-ledger sensor test stays all-FAIL)."""
    cfg = Config(root=tmp_path)
    assert _counting_row(cfg) is None and _counting_row(cfg, "YouTube") is None
    _counting(cfg, platform="instagram", store=_stop(streak=3))
    assert _counting_row(cfg) is None and _counting_row(cfg, "YouTube") is None


def test_tag_counting_is_info_while_the_needed_names_are_fresh(tmp_path):
    cfg = Config(root=tmp_path)
    rec = {"measured_at": _at(hours=1), "videos": 1100.0, "views": 5000.0}
    _counting(
        cfg,
        store={
            "tiktok": dict.fromkeys(("#a", "#b", "#c"), rec),
            "sources": {"tiktok": {"last_success_at": _at(hours=1)}},
        },
    )
    row = _counting_row(cfg)
    assert row["severity"] == "info" and row["ok"] is True
    assert "3 fresh, 0 due, 0 zero of the 3 names unsent posts need" in row["hint"]
    assert "oldest needed count expires" in row["hint"]


def test_tag_counting_warns_on_a_first_stop(tmp_path):
    cfg = Config(root=tmp_path)
    _counting(cfg, store=_stop(streak=1, sources={"tiktok": {"last_success_at": _at(hours=1)}}))
    row = _counting_row(cfg)
    assert row["severity"] == "warn" and row["ok"] is True
    assert "TikTok counting stopped (blocked)" in row["hint"] and "TikTok is refusing" in row["hint"]


def test_tag_counting_fails_only_while_a_queued_post_is_held_for_its_tags(tmp_path):
    """A stop that failed its retry is a FAIL only when it holds a post that would ship: a post still awaiting
    approval is not held, so the row is a WARN, never a FAIL while posts still ship."""
    store = _stop(streak=2, sources={"tiktok": {"last_success_at": _at(hours=1)}})
    queued = Config(root=tmp_path / "queued")
    _counting(queued, store=store)
    row = _counting_row(queued)
    assert row["severity"] == "fail" and row["ok"] is False and "1 queued post(s) held for their tags" in row["hint"]
    waiting = Config(root=tmp_path / "waiting")
    _counting(waiting, state="awaiting_approval", store=store)
    assert _counting_row(waiting)["severity"] == "warn"


def test_tag_counting_unreachable_fails_only_once_unanswered_for_a_whole_hold(tmp_path):
    """NEGATIVE CONTROL. Unreachable stops now retry within the hour, so streak 3 can be an hour old: a WARN that says
    when FanOps tries again. Unanswered for a whole `_HOLD` while a queued post waits on its tags, it is a FAIL."""
    for since, sev in ((1, "warn"), (13, "fail")):
        cfg = Config(root=tmp_path / str(since))
        _counting(
            cfg,
            store={
                "holds": {
                    "tiktok": {
                        "until": _at(minutes=-20),
                        "reason": "unreachable",
                        "since": _at(hours=since),
                        "streak": 3,
                    }
                },
                "sources": {"tiktok": {"last_success_at": _at(hours=since)}},
            },
        )
        row = _counting_row(cfg)
        assert row["severity"] == sev, since
        assert (
            "TikTok could not be reached. FanOps tries again after 30 minutes, twice as long after each retry "
            "that fails, up to 12 hours."
        ) in row["hint"]


def test_tag_counting_fails_on_a_cause_that_will_not_clear_on_its_own(tmp_path):
    shape = Config(root=tmp_path / "shape")
    _counting(shape, store=_stop(reason="shape", sources={"tiktok": {"last_success_at": _at(hours=1)}}))
    row = _counting_row(shape)
    assert row["severity"] == "fail" and "needs a code update" in row["hint"]
    key = Config(root=tmp_path / "key")
    _counting(key, platform="youtube", store={"sources": {"youtube": {"key_missing": True}}})
    row = _counting_row(key, "YouTube")
    assert row["severity"] == "fail" and f"Add YOUTUBE_API_KEY to {key.root / '.env'}" in row["hint"]
    stalled = Config(root=tmp_path / "stalled")
    _counting(stalled, store={"sources": {"tiktok": {"last_success_at": _at(hours=13)}}})
    row = _counting_row(stalled)
    assert row["severity"] == "fail" and "hasn't succeeded since" in row["hint"] and "3 due" in row["hint"]


def test_tag_counting_reads_a_store_from_before_the_last_success_stamp(tmp_path):
    """NEGATIVE CONTROL. A store written before `sources` existed has readings but no last-success stamp; read as
    "never succeeded", a working counter was a FAIL ("hasn't succeeded since it began") as soon as one needed name was
    due and its post held. The newest reading is that platform's last successful count."""
    cfg = Config(root=tmp_path)
    rec = {"measured_at": _at(hours=1), "videos": 1100.0, "views": 5000.0}
    _counting(cfg, store={"tiktok": {"#a": rec, "#b": rec}})  # "#c" never counted
    row = _counting_row(cfg)
    assert row["severity"] != "fail" and "since it began" not in row["hint"]
    assert "1 due" in row["hint"] and "1 queued post(s) held for their tags" in row["hint"]


def test_tag_counting_is_not_a_stall_while_a_failed_name_waits_its_retry(tmp_path):
    """NEGATIVE CONTROL. 21 Dec 2026: one needed name failed its count, and the measuring pass rightly waits
    `_FAILED_WAIT` before trying it again (`_is_due`), so it had nothing to count. The doctor counted that name as
    due and warned "Counting hasn't succeeded since 09:56Z" all day. A name waiting out its failure is not a stall:
    it is named, with its next try."""
    from datetime import datetime

    from fanops.tag_activity import _FAILED_WAIT
    from fanops.timeutil import iso_z, parse_iso

    cfg = Config(root=tmp_path)
    rec = {"measured_at": _at(hours=4), "videos": 1100.0, "views": 5000.0}
    failed_at = _at(hours=1)
    _counting(
        cfg,
        store={
            "tiktok": {"#a": rec, "#b": rec, "#c": {"failed": {"reason": "shape", "at": failed_at}}},
            "sources": {"tiktok": {"last_success_at": _at(hours=4)}},
        },
    )
    row = _counting_row(cfg)
    assert row["severity"] == "info", row["hint"]
    assert "hasn't succeeded" not in row["hint"]
    assert "2 fresh, 0 due, 0 zero of the 3 names unsent posts need" in row["hint"]
    assert f"1 whose last count failed, next try after {iso_z(parse_iso(failed_at) + _FAILED_WAIT)}" in row["hint"]
    assert parse_iso(failed_at) + _FAILED_WAIT > datetime.now(UTC)


def test_tag_counting_stall_without_a_stop_warns_then_fails(tmp_path):
    """Counting judged on its outcome: due names and no successful count is a stall whatever stopped it (an
    unexpected error, a dead tick), with or without a stop record."""
    for hours, sev in ((1, "info"), (3, "warn"), (13, "fail")):
        cfg = Config(root=tmp_path / str(hours))
        _counting(cfg, store={"sources": {"tiktok": {"last_success_at": _at(hours=hours)}}})
        assert _counting_row(cfg)["severity"] == sev, hours


def test_tag_counting_reads_info_while_the_pipeline_is_paused(tmp_path):
    from fanops.pipeline_run import set_paused

    cfg = Config(root=tmp_path)
    _counting(cfg, store=_stop(streak=2))
    set_paused(cfg, True)
    row = _counting_row(cfg)
    assert row["severity"] == "info" and row["hint"].startswith("counting is paused with the pipeline")


def test_tag_counting_sensor_failure_is_an_unknown_row(tmp_path, monkeypatch):
    def torn(_cfg):
        raise ControlFileError("torn tag file")

    monkeypatch.setattr("fanops.tag_line.load_reads", torn)
    row = next(
        c
        for c in doctor._operational_sensor_checks(Config(root=tmp_path))
        if c["label"] == "tag counting sensor readable"
    )
    assert row["severity"] == "unknown" and row["ok"] is False and "torn tag file" in row["hint"]


# ---- Instagram's tags through Meta ----


def test_the_doctor_asks_meta_about_the_current_token(tmp_path):
    """NEGATIVE CONTROL. The doctor row is Meta's answer about the CURRENT token, asked now with one GET /me (no
    hashtag quota), never a stored verdict: a refusal FAILs with Meta's words and never the token; the moment
    Meta accepts the token the row passes; an unreachable Meta WARNs; observe mode asks nothing."""
    import requests
    from fakes import FakeHost
    from instagram_fakes import GRAPH, TOKEN, Meta

    said = f"Error validating access token {TOKEN}: Session has expired on 20-Aug-26."
    expired = {"error": {"code": 190, "error_subcode": 463, "type": "OAuthException", "message": said}}
    lost = requests.exceptions.ConnectionError(f"Max retries exceeded with url: /me?access_token={TOKEN}")

    def row(answer, **how):
        host = FakeHost(http={("GET", f"{GRAPH}/me"): answer} if answer else {})
        return doctor._instagram_graph_check(Config(tmp_path, env=Meta.env, host=host), **how)

    refused = row((400, expired))
    assert refused["severity"] == "fail" and "Session has expired" in refused["hint"]
    assert refused["hint"].startswith("META_GRAPH_TOKEN expired — paste a new long-lived token into ~/FanOps/.env")
    assert row((200, {"id": "1"}))["severity"] == "ok"
    unreachable = row(lost)
    assert unreachable["severity"] == "warn"
    assert TOKEN not in json.dumps([refused, unreachable])
    assert row(None, probe_policy="observe") is None  # any request would end the test


def test_doctor_graph_row_warns_without_credentials_and_is_na_without_any_instagram_source(tmp_path):
    assert doctor._instagram_graph_check(Config(tmp_path, env={})) is None
    row = doctor._instagram_graph_check(Config(tmp_path, env={"FANOPS_IG_SCRAPE_USER": "u"}))
    assert row["severity"] == "warn" and "META_GRAPH_TOKEN and META_IG_USER_ID unset" in row["hint"]
    assert "40 names a day" in row["hint"]
