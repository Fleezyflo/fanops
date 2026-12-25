# tests/test_doctor.py — Phase 3b: `fanops doctor` read-only first-run health screen. Asserts only
# on env-controlled checks (key/claude/notes), never host-dependent toolchain presence.
import json
import logging
import re
from datetime import UTC
from pathlib import Path

import pytest

from fanops import daemon, doctor
from fanops.agentstep import request_path, write_request
from fanops.config import Config
from fanops.health import DepHealth, Severity
from fanops.ledger import Ledger
from fanops.models import Platform, Post, PostState, Source, SourceState
from tests.claude_fakes import Claude
from tests.conftest import doctor_report, run_cli
from tests.fakes import FakeHost, FakeMac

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


def test_doctor_fails_on_a_misspelled_live_switch(tmp_path, caplog):
    # The program goes on with publishing off and warns; the doctor FAILS and names the setting (W4).
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "ture"})
    with caplog.at_level(logging.WARNING):
        assert cfg.is_live is False
    assert any("FANOPS_LIVE" in r.getMessage() for r in caplog.records)
    (ec,) = [c for c in doctor_report(cfg)["checks"] if "strict Settings" in c["label"]]
    assert ec["ok"] is False
    assert "FANOPS_LIVE" in ec["hint"]


def _login_row(tmp_path, **reported) -> dict:
    """The report's row for a claude that reports this login."""
    rep = doctor_report(Config(tmp_path, host=FakeHost(run={"claude": Claude("a question", **reported)})))
    return next(d for d in rep["deps"] if d["name"] == "claude")


def _row(cfg, label: str) -> dict:
    """The one row of the report with this in its label."""
    (row,) = [c for c in doctor_report(cfg)["checks"] if label in c["label"]]
    return row


def _ends_in(days: int) -> str:
    from datetime import timedelta

    return (FakeHost().now() + timedelta(days=days)).isoformat().replace("+00:00", "Z")


def test_doctor_claude_signed_in_is_a_pass(tmp_path):
    path = _login_row(tmp_path)
    assert path["severity"] == "ok" and path["detail"] == "signed in with claude.ai"


def test_doctor_not_logged_in_is_a_fail_check(tmp_path):
    path = _login_row(tmp_path, loggedIn=False, authMethod="none")
    assert path["ok"] is False and "claude auth login" in path["detail"] and "claude setup-token" in path["detail"]


def test_doctor_names_a_login_that_bills_the_api(tmp_path):
    # The same refusal as before a question: claude signed in some way that bills the Anthropic API.
    path = _login_row(tmp_path, authMethod="api_key")
    assert path["ok"] is False
    assert "api_key" in path["detail"] and "bills the Anthropic API" in path["detail"]


def test_doctor_passes_a_setup_token_login(tmp_path):
    # The `claude setup-token` token is the plan.
    path = _login_row(tmp_path, authMethod="oauth_token", loginExpiresAt=None)
    assert path["severity"] == "ok" and path["detail"] == "signed in with oauth_token"


def test_doctor_warns_within_a_week_of_a_stored_login_ending(tmp_path):
    # The pump asks nothing once the stored login has ended. Three days before, a WARN names the login that lasts; nothing
    # personal reaches the row.
    ends = _ends_in(3)
    path = _login_row(
        tmp_path,
        loginExpiresAt=ends,
        email="someone@example.invalid",
        orgName="Acme Org",
        accountUuid="acct-1",
    )
    assert path["ok"] is True and path["severity"] == "warn"
    hint = path["detail"]
    assert hint.startswith(f"signed in with claude.ai; this login ends by {ends[:10]}")
    assert f"`claude setup-token` and CLAUDE_CODE_OAUTH_TOKEN in {tmp_path / '.env'}" in hint
    assert not [p for p in ("someone@example.invalid", "Acme Org", "acct-1") if p in hint]


def test_doctor_passes_a_stored_login_a_month_out(tmp_path):
    ends = _ends_in(30)
    path = _login_row(tmp_path, loginExpiresAt=ends)
    assert path["severity"] == "ok"
    assert path["detail"] == f"signed in with claude.ai; this login ends by {ends[:10]}"


def test_cli_doctor_runs_and_prints(tmp_path, capsys):

    rc = run_cli(Config(tmp_path), "doctor")
    assert rc in (0, 1)
    assert "doctor" in capsys.readouterr().out.lower()


# --- Zernio key hygiene + Blotato-string fixes ---


def test_doctor_zernio_deployment_checks_zernio_and_lists_no_retired_deps(tmp_path, zernio):
    """A Zernio-only live deployment: Zernio auth is checked, and the dependency rows hold nothing else that publishes."""
    cfg = Config(tmp_path, env={**zernio.env, "ZERNIO_API_KEY": _KEY})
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

    rep = doctor_report(cfg)
    assert {"name": "zernio", "ok": True, "detail": "reachable", "severity": "ok"} in rep["deps"]
    assert {d["name"] for d in rep["deps"]} == {"zernio", "claude"}
    assert _KEY not in json.dumps(rep)  # the key must never reach a label, a hint or a note


# --- T12: permanent daemon-liveness + past-due-backlog guard (fail-closed) ---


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


def _pumping(tmp_path, *, mute=False) -> FakeMac:
    """A Mac whose pump runs the code that is checked out. A mute one does not say which it runs."""
    mac = FakeMac(Config(tmp_path, env={"HOME": str(tmp_path)}))
    mac.mute = mute
    daemon.install(mac.cfg, interval=600)
    mac.sleep(86400)
    return mac


def test_deploy_code_check_fails_on_sha_drift(tmp_path):
    """The new code is on disk, but it could not migrate the ledger, so the pump goes on with the old one."""
    mac, label = _pumping(tmp_path), "the pump runs the merged code"
    assert _row(mac.cfg, label)["ok"] is True
    mac.github, mac.fails["migrate"] = "2" * 40, "the disk is full"
    with pytest.raises(daemon.DeployRefused):
        daemon.ensure(mac.cfg)
    row = _row(mac.cfg, label)
    assert row["ok"] is False and "1" * 12 in row["hint"] and "2" * 12 in row["hint"]
    assert "`fanops daemon ensure`" in row["hint"]
    daemon.stop(mac.cfg)  # no pump runs, and its own row says so
    assert not [c for c in doctor_report(mac.cfg)["checks"] if c["label"] == label]


def test_deploy_code_check_fails_when_the_pump_does_not_say_its_code(tmp_path):
    row = _row(_pumping(tmp_path, mute=True).cfg, "the pump runs the merged code")
    assert row["ok"] is False and "pump SHA" in row["hint"]


_DESTINATION_LABEL = "every queued post has a live destination"


def test_queued_non_active_destination_warns_with_handle_count_and_oldest(tmp_path):
    """A future queued post on a non-active account warns; an active queued post does not count."""
    older = "2026-01-15T08:00:00Z"
    future = "2027-06-01T00:00:00Z"
    cfg = Config(root=tmp_path)
    _write_accounts_for_daemon(cfg, [_acct_row("@gone", "retired"), _acct_row("@live", "active")])
    _seed_queued_post(cfg, when=future, account="gone", pid="p_future", cid="c_future")
    _seed_queued_post(cfg, when=older, account="gone", pid="p_old", cid="c_old")
    _seed_queued_post(cfg, when="2027-04-01T00:00:00Z", account="live", pid="p_live", cid="c_live")
    c = _row(cfg, _DESTINATION_LABEL)
    assert c["severity"] == "warn" and c["ok"] is True
    assert "gone" in c["hint"] and "2 queued" in c["hint"] and older in c["hint"]
    assert future not in c["hint"] and "live" not in c["hint"]


def test_queued_destination_ok_when_active_or_empty(tmp_path):
    empty = _row(Config(root=tmp_path / "empty"), _DESTINATION_LABEL)
    assert empty["severity"] == "ok" and empty["ok"] is True and empty["hint"] == ""
    cfg = Config(root=tmp_path / "active")
    _write_accounts_for_daemon(cfg, [_acct_row("@live", "active")])
    _seed_queued_post(cfg, when="2027-04-01T00:00:00Z", account="live")
    active = _row(cfg, _DESTINATION_LABEL)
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
    c = _row(cfg, "every source file is on disk")
    assert c["severity"] == "warn" and c["ok"] is True
    assert c["hint"] == (
        "s_gone (10 min, 2.50 GB): 2 moments to render, 1 clip to re-render with its hook; "
        "s_old (25 min, 0.32 GB): nothing waits on it now"
        " — drop each original file into the inbox again to put it back"
    )


def test_source_files_check_is_ok_when_every_file_is_on_disk(tmp_path):
    from fanops.ledger import Ledger
    from fanops.models import Source

    cfg = Config(root=tmp_path)
    assert _row(cfg, "every source file is on disk")["severity"] == "ok"
    here = tmp_path / "here.mp4"
    here.write_bytes(b"V")
    led = Ledger.load(cfg)
    led.add_source(Source(id="s_here", source_path=str(here)))
    led.save()
    assert _row(cfg, "every source file is on disk")["severity"] == "ok"


def test_daemon_backlog_ignores_retired_account_past_due(tmp_path):
    """Past-due queued posts on non-active accounts must not inflate drainable backlog (publish_due parity)."""
    from datetime import datetime, timedelta

    PAST = (datetime.now(UTC) - timedelta(hours=6)).isoformat()
    cfg = Config(root=tmp_path)
    _write_accounts_for_daemon(cfg, [_acct_row("@gone", "retired")])
    _seed_queued_post(cfg, when=PAST, account="gone")
    assert _row(cfg, "due posts go out")["ok"] is True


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
    assert _row(cfg, "due posts go out")["ok"] is True


def test_daemon_backlog_ignores_past_due_on_a_channel_with_no_provider(tmp_path, zernio):
    """publish_due never sends a post whose channel has no provider (it logs `no_provider` and leaves it queued), so it is
    counted apart from what the pump should have sent."""
    from datetime import datetime, timedelta

    PAST = (datetime.now(UTC) - timedelta(hours=6)).isoformat()
    cfg = Config(tmp_path, env=zernio.env)
    unconnected = {**_acct_row("@ig", "active", account_id="9"), "backends": {}}
    _write_accounts_for_daemon(cfg, [unconnected])
    _seed_queued_post(cfg, when=PAST, account="ig", pid="p_ig", cid="c_ig")
    assert _row(cfg, "due posts go out")["ok"] is True
    _write_accounts_for_daemon(cfg, [unconnected, _acct_row("@live", "active")])
    _seed_queued_post(cfg, when=PAST, account="live", pid="p_live", cid="c_live")
    c = _row(cfg, "due posts go out")
    assert c["ok"] is False
    assert c["hint"].startswith("1 should have gone out") and "1 have a channel without a provider" in c["hint"]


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
    c = _row(cfg, "due posts go out")
    assert c["ok"] is False
    assert c["hint"] == (
        "1 should have gone out (up to 6.0h ago); of the 3 queued, 1 wait for an account that is not in use, 1 belong to a "
        "retired clip, 0 stand behind a refused login, 0 are held and 0 have a channel without a provider"
    )


def _question(cfg, sid="s1") -> Path:
    """A video whose moments the model was asked for. Returns the file of the question."""
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id=sid, source_path="/s.mp4", duration=30.0, state=SourceState.moments_requested))
    write_request(cfg, kind="moments", key=sid, payload={"source_id": sid})
    return request_path(cfg, "moments", sid)


# --- the Instagram logins in Safari ---
def test_doctor_hashtag_scrape_check_is_na_without_a_scrape_user(tmp_path):
    """MOL-965: FANOPS_IG_SCRAPE_USER unset is N/A (omitted) — never ok=True pretend PASS. Listed and not held
    is a PASS: the seat is the account's Safari profile, which leaves no file to look for."""
    cfg = Config(root=tmp_path)
    rep = doctor_report(cfg)
    assert not any("Instagram logins in Safari" in c["label"] for c in rep["checks"])
    assert doctor._hashtag_scrape_check(cfg) is None
    row = doctor._hashtag_scrape_check(Config(root=tmp_path, env={"FANOPS_IG_SCRAPE_USER": "u"}))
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


def test_doctor_hashtag_scrape_check_fails_an_unreadable_cooldown_file(tmp_path):
    from fanops.hashtag_scrape_policy import _cooldown_path

    cfg = Config(root=tmp_path, env={"FANOPS_IG_SCRAPE_USER": "u"})
    _cooldown_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    _cooldown_path(cfg).write_text("not-json{{{")
    row = doctor._hashtag_scrape_check(cfg)
    assert row["ok"] is False and "cannot tell whether Instagram refused" in row["hint"]


# ---- Wave 4: doctor operational sensors (WARN unless fatal) + honesty guards ----


def test_a_failed_video_fails_the_report_and_a_parked_winner_does_not(tmp_path):
    parked = {"pending_reopen": {"origin": "amplify"}}
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s2", source_path="/s.mp4", state=SourceState.error, error_reason="ffmpeg"))
        led.add_source(Source(id="s3", source_path="/s.mp4", state=SourceState.moments_decided, meta=parked))
    assert _row(cfg, "no video has failed")["severity"] == "fail"
    assert _row(cfg, "no winner waits")["severity"] == "warn"  # nothing stands still for it


def test_a_fresh_question_is_not_a_failure(tmp_path):
    cfg = Config(tmp_path, host=FakeHost())
    label = "claude answers the open questions"
    _question(cfg)
    cfg.host.sleep(20 * 60)
    assert _row(cfg, label)["severity"] == "info"
    cfg.host.sleep(60)  # the pump has had two turns to put it to claude
    row = _row(cfg, label)
    assert row["severity"] == "fail" and row["hint"].startswith("1 open, the oldest for 21 min")


def test_a_question_without_its_time_is_an_unknown_row(tmp_path):
    cfg = Config(tmp_path, host=FakeHost())
    file = _question(cfg)
    file.write_text(json.dumps({k: v for k, v in json.loads(file.read_text()).items() if k != "opened_at"}))
    row = _row(cfg, "claude answers the open questions")
    assert row["severity"] == "unknown" and "nobody can say how long they wait" in row["hint"]


def test_one_ledger_load_per_report(tmp_path, opened):
    """Each check reads the ledger this report loaded; none loads it again."""
    cfg = Config(root=tmp_path)
    _question(cfg)

    def reads(do) -> int:
        opened.clear()
        do(cfg)
        return sum(cfg.ledger_path.name in path for path, _ in opened)

    assert reads(doctor_report) == reads(Ledger.load) > 0


def test_a_ledger_that_cannot_be_read_is_one_row(tmp_path):
    cfg = Config(root=tmp_path)
    cfg.control.mkdir(parents=True)
    cfg.ledger_path.write_text("not a ledger")
    row = _row(cfg, "ledger")
    assert row["severity"] == "fail" and row["hint"]


def test_what_fails_comes_first_and_what_is_fine_only_on_request(tmp_path, capsys):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s2", source_path="/s.mp4", state=SourceState.error, error_reason="ffmpeg"))
    assert run_cli(cfg, "doctor") == 1
    short = capsys.readouterr().out
    assert run_cli(cfg, "doctor", "--all") == 1
    whole = capsys.readouterr().out
    marks = re.findall(r"^  \[(\w+)\]", short, re.M)
    assert marks == sorted(marks) and set(marks) == {"FAIL", "WARN"}  # the worst first
    assert "[PASS]" in whole and "[FAIL] no video has failed" in short


def test_operational_sensor_fails_on_an_unreadable_scrape_cooldown(tmp_path):
    """While the file cannot be read no login is asked, until the operator acts: the row names the file, the cause and a
    remedy that clears it."""
    from fanops.hashtag_scrape_policy import _cooldown_path

    cfg = Config(root=tmp_path)
    p = _cooldown_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("[]")
    row = _row(cfg, "an Instagram login can be asked")
    assert row["severity"] == "fail" and row["ok"] is False
    assert ".hashtag_scrape_cooldown.json invalid: top-level must be an object, got list" in row["hint"]
    assert "delete it" in row["hint"] and "auth hold" in row["hint"] and "UTC-day request count" in row["hint"]
    assert "scrape-login does not clear it" in row["hint"]
    p.unlink()  # the remedy
    assert _row(cfg, "an Instagram login can be asked")["severity"] == "ok"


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
        row = _row(cfg, "an Instagram login can be asked")
        assert row["severity"] == "warn" and all(w in row["hint"] for w in words)


def test_a_sensor_that_cannot_read_its_value_is_an_unknown_row(tmp_path):
    """The row names the error. The checks after it are made all the same."""
    from fanops.hashtag_scrape_policy import _cooldown_path

    cfg = Config(root=tmp_path, env={"FANOPS_IG_SCRAPE_USER": "u"})
    _cooldown_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    _cooldown_path(cfg).write_text('{"accounts": {"u": {"until": "soon"}}}')
    row = _row(cfg, "the wait of the Instagram logins can be read")
    assert row["severity"] == "unknown" and "ValueError" in row["hint"] and "soon" in row["hint"]
    assert _row(cfg, "calls to claude are not held")["ok"] is True


def test_approval_backlog_is_info_note_only_not_a_warn(tmp_path):
    """Approval backlog is EXPECTED (nothing auto-publishes) — it appears as an INFO note, never as a
    warn-tier check, because the human Review gate is deliberately kept."""
    cfg = Config(root=tmp_path)
    waits = {"account": "a", "account_id": "1", "platform": Platform.instagram, "caption": "c"}
    with Ledger.transaction(cfg) as led:
        for n in range(3):
            led.add_post(Post(id=f"p{n}", parent_id="c", state=PostState.awaiting_approval, **waits))
    report = doctor_report(cfg)
    assert any("approval backlog" in n.lower() and "3" in n for n in report["notes"])
    assert not any("approval" in c["label"].lower() for c in report["checks"])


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
    cfg = _routed_live(tmp_path)
    deps = [DepHealth("zernio", True, "reachable")]
    assert doctor._publishing_note(cfg, deps) == "publishing: zernio (LIVE)"


def test_doctor_note_carries_the_sending_dep_detail(tmp_path):
    """A sending provider whose DepHealth row is not ok shows that row's detail; a snapshot-unknown
    `deps` row annotates every sending provider."""
    cfg = _routed_live(tmp_path)
    down = [DepHealth("zernio", False, "unreachable")]
    assert doctor._publishing_note(cfg, down) == "publishing: zernio (unreachable) (LIVE)"
    unknown = [DepHealth("deps", False, "deps unknown (snapshot stale)", severity=Severity.UNKNOWN)]
    assert doctor._publishing_note(cfg, unknown) == "publishing: zernio (deps unknown (snapshot stale)) (LIVE)"


def test_doctor_note_when_publishing_is_off(tmp_path):
    assert doctor._publishing_note(Config(tmp_path, env={}), []) == "publishing: off (nothing is sent)"


def test_doctor_shows_the_rate_limit_breaker_while_it_holds(tmp_path, mocker):
    """`doctor` names a held breaker (until when, and claude's refusal) and drops it once the window runs out.
    Fails on 00b2777c: there was no breaker, so a quota outage showed only as gates aging."""
    from claude_fakes import claude, expire

    from fanops.llm import claude_json_meta
    from fanops.llm_errors import LlmRateLimitError

    cfg = Config(root=tmp_path)
    label = "calls to claude are not held"
    assert _row(cfg, label)["severity"] == "ok"
    cfg.host.run = mocker.Mock(side_effect=claude([], {"refuse": True}))
    cfg.host.sleep = mocker.Mock()
    with pytest.raises(LlmRateLimitError):
        claude_json_meta("q", {"type": "object"}, cfg=cfg)
    row = _row(cfg, label)
    assert row["severity"] == "warn" and "usage limit" in row["hint"] and "wait until" in row["hint"]
    assert row["hint"].startswith("the LLM refused for rate or quota")
    expire(cfg)
    assert _row(cfg, label)["severity"] == "ok"


def test_doctor_names_the_login_when_a_login_failure_holds_the_breaker(tmp_path, mocker):
    """A hold for a login failure says so, never "rate or quota": the fix is a login, not a wait."""
    from claude_fakes import LOGIN_REFUSAL, claude

    from fanops.llm import claude_json_meta
    from fanops.llm_errors import LlmAuthError

    cfg = Config(root=tmp_path)
    cfg.host.run = mocker.Mock(side_effect=claude([], {"refuse": True}, refusal=LOGIN_REFUSAL))
    with pytest.raises(LlmAuthError):
        claude_json_meta("q", {"type": "object"}, cfg=cfg)
    row = _row(cfg, "calls to claude are not held")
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
    return next((c for c in doctor_report(cfg)["checks"] if c["label"].startswith(f"{name} tag counting")), None)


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


def test_tag_counting_sensor_failure_is_an_unknown_row(tmp_path):
    from fanops.tag_line import relevance_path

    cfg = Config(root=tmp_path)
    relevance_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    relevance_path(cfg).write_text("{")
    row = _row(cfg, "the hashtag counts can be read")
    assert row["severity"] == "unknown" and row["ok"] is False and relevance_path(cfg).name in row["hint"]


# ---- Instagram's tags through Meta ----


def test_the_doctor_asks_meta_about_the_current_token(tmp_path):
    """NEGATIVE CONTROL. The doctor row is Meta's answer about the CURRENT token, asked now with one GET /me (no
    hashtag quota), never a stored verdict: a refusal FAILs with Meta's words and never the token; the moment
    Meta accepts the token the row passes; an unreachable Meta WARNs; observe mode asks nothing."""
    import requests
    from instagram_fakes import GRAPH, TOKEN, Meta

    from tests.fakes import FakeHost

    said = f"Error validating access token {TOKEN}: Session has expired on 20-Aug-26."
    expired = {"error": {"code": 190, "error_subcode": 463, "type": "OAuthException", "message": said}}
    lost = requests.exceptions.ConnectionError(f"Max retries exceeded with url: /me?access_token={TOKEN}")

    def row(answer):
        host = FakeHost(http={("GET", f"{GRAPH}/me"): answer})
        return doctor._instagram_graph_check(Config(tmp_path, env=Meta.env, host=host))

    refused = row((400, expired))
    assert refused["severity"] == "fail" and "Session has expired" in refused["hint"]
    assert refused["hint"].startswith("META_GRAPH_TOKEN expired — paste a new long-lived token into ~/FanOps/.env")
    assert row((200, {"id": "1"}))["severity"] == "ok"
    unreachable = row(lost)
    assert unreachable["severity"] == "warn"
    assert TOKEN not in json.dumps([refused, unreachable])


def test_doctor_graph_row_warns_without_credentials_and_is_na_without_any_instagram_source(tmp_path):
    assert doctor._instagram_graph_check(Config(tmp_path, env={})) is None
    row = doctor._instagram_graph_check(Config(tmp_path, env={"FANOPS_IG_SCRAPE_USER": "u"}))
    assert row["severity"] == "warn" and "META_GRAPH_TOKEN and META_IG_USER_ID unset" in row["hint"]
    assert "40 names a day" in row["hint"]
