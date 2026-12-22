# tests/test_moment_hook_learning.py — P4(c): proven hook STYLES into the moment (vision author) prompt.
import json
from fanops.agentstep import request_path
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Post, Platform, PostState, Source, SourceState, Moment, Clip
from fanops.accounts import Accounts, Account, AccountStatus
from fanops.moment_hook_learning import proven_hook_styles
from fanops.moments import request_moments, ingest_moments, request_moment_hooks
from fanops.models import MomentDecision, MomentPick
from fanops.agentstep import response_path, latest_request_id
from fanops.prompts import moment_hook_prompt
from tests.fixtures.speech_segments import talk_seg


def _vpost(led, pid, account, hook, lift, platform=Platform.instagram):
    moment_id, clip_id = f"m_{pid}", f"c_{pid}"
    led.add_moment(Moment(id=moment_id, parent_id="s1", start=0.0, end=4.0, reason="r", hook=hook))
    led.add_clip(Clip(id=clip_id, parent_id=moment_id, path=f"{clip_id}.mp4"))
    led.add_post(
        Post(
            id=pid,
            parent_id=clip_id,
            account=account,
            account_id="1",
            platform=platform,
            caption="x",
            state=PostState.analyzed,
            metrics={"lift_score": lift},
            public_url="https://www.instagram.com/p/c1/",
        )
    )


def _gated_winner(led, account, hook, platform=Platform.instagram):
    # 3 posts of `hook` (>= variant_min_posts) at high lift + 2 LOSE far below -> best_hooks fires.
    for i in range(3):
        _vpost(led, f"{account}{platform.value}w{i}", account, hook, 100.0, platform)
    for i in range(2):
        _vpost(led, f"{account}{platform.value}l{i}", account, "LOSE", 5.0, platform)


def _accts(cfg, *specs):
    a = Accounts(cfg)
    a.accounts = [
        Account(handle=h, account_id="1", platforms=list(plats), status=AccountStatus.active) for h, plats in specs
    ]
    return a


def _on(monkeypatch):
    monkeypatch.setenv("FANOPS_VARIANT_LEARNING", "on")
    monkeypatch.setenv("FANOPS_MOMENT_HOOK_LEARNING", "on")


def _signalled_source(led, sid="s1"):
    led.add_source(
        Source(
            id=sid,
            source_path="x.mp4",
            state=SourceState.signalled,
            duration=30.0,
            transcript=[talk_seg("they slept on me here", start=10.0, end=28.0)],
            signal_peaks=[],
            language="en",
            meta={"transcribed": True},
        )
    )


# ---- C1: proven_hook_styles — gated cross-surface union, dual-flag, fail-open ----
def test_proven_hook_styles_unions_gated_winners(tmp_path, monkeypatch):
    _on(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _gated_winner(led, "a", "WIN_A")
    _gated_winner(led, "b", "WIN_B")
    accts = _accts(cfg, ("a", [Platform.instagram]), ("b", [Platform.instagram]))
    assert proven_hook_styles(led, cfg, accts) == ["WIN_A", "WIN_B"]  # ordered, de-duped union


def test_proven_hook_styles_drops_third_person_winners(tmp_path, monkeypatch):
    # RF5 (viewer-POV at the source): a historically-WINNING but third-person hook is a poisoned example —
    # priming the generator with it re-teaches the exact anti-pattern. Filter proven styles through the
    # read-only viewer-POV METER (narration_signature) BEFORE injection: a third-person narration winner is
    # dropped, a viewer-POV winner survives. Both learning flags forced ON or the filter is never exercised.
    _on(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _gated_winner(led, "a", "you don't expect this")  # viewer-POV winner -> survives
    _gated_winner(led, "b", "he stopped answering for a reason")  # third-person narration winner -> dropped
    accts = _accts(cfg, ("a", [Platform.instagram]), ("b", [Platform.instagram]))
    out = proven_hook_styles(led, cfg, accts)
    assert "you don't expect this" in out  # viewer-POV survives the filter
    assert "he stopped answering for a reason" not in out  # third-person winner starved from priming


def test_proven_hook_styles_master_flag_off(tmp_path, monkeypatch):
    monkeypatch.delenv("FANOPS_VARIANT_LEARNING", raising=False)
    monkeypatch.setenv("FANOPS_MOMENT_HOOK_LEARNING", "on")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _gated_winner(led, "a", "WIN_A")
    assert proven_hook_styles(led, cfg, _accts(cfg, ("a", [Platform.instagram]))) == []


def test_proven_hook_styles_moment_flag_off(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_VARIANT_LEARNING", "on")
    monkeypatch.delenv("FANOPS_MOMENT_HOOK_LEARNING", raising=False)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _gated_winner(led, "a", "WIN_A")
    assert proven_hook_styles(led, cfg, _accts(cfg, ("a", [Platform.instagram]))) == []


def test_proven_hook_styles_none_accounts(tmp_path, monkeypatch):
    _on(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    assert proven_hook_styles(led, cfg, None) == []


def test_proven_hook_styles_uses_ucb_when_variant_ucb_on(tmp_path, monkeypatch):
    # Real scorers, not patched: seed a surface where greedy and UCB disagree, then pin that
    # FANOPS_VARIANT_UCB selects ucb_rank's winner (and off selects best_hooks).
    from fanops.variant_learning import best_hooks, ucb_rank

    _on(monkeypatch)
    monkeypatch.setenv("FANOPS_VARIANT_UCB_C", "50")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    greedy, explore, runner = "you already know this", "watch this next", "keep going then"
    plat = Platform.instagram
    for i in range(3):
        _vpost(led, f"ag{i}", "a", greedy, 100.0, plat)
    for i in range(3):
        _vpost(led, f"ar{i}", "a", runner, 50.0, plat)
    _vpost(led, "ax0", "a", explore, 80.0, plat)
    accts = _accts(cfg, ("a", [plat]))
    assert best_hooks(led, cfg, "a", plat) == [greedy]
    assert ucb_rank(led, cfg, "a", plat) == [explore]
    monkeypatch.delenv("FANOPS_VARIANT_UCB", raising=False)
    assert proven_hook_styles(led, cfg, accts) == [greedy]
    monkeypatch.setenv("FANOPS_VARIANT_UCB", "on")
    assert proven_hook_styles(led, cfg, accts) == [explore]


# ---- C3: the HOOK prompt ignores learned_hooks; presence of the key is a no-op ----
# Winning styles re-primed the formula bait. Payload may still carry the key; the author does not see it.
_HBASE = {
    "start": 10.0,
    "end": 28.0,
    "reason": "r",
    "transcript_excerpt": "",
    "language": "en",
    "guidance": "",
    "frames": [],
    "signal_peaks": [],
}


def test_moment_hook_prompt_ignores_learned_hooks_block():
    withh = moment_hook_prompt({**_HBASE, "learned_hooks": ["WIN_A"]})
    assert "WIN_A" not in withh
    assert "do NOT copy verbatim" not in withh
    assert withh == moment_hook_prompt(_HBASE)


def test_moment_hook_prompt_absent_or_empty_learned_hooks_is_byte_identical():
    base = moment_hook_prompt(_HBASE)
    assert moment_hook_prompt({**_HBASE, "learned_hooks": []}) == base
    assert moment_hook_prompt({**_HBASE, "learned_hooks": None}) == base


# ---- C5: request_moment_hooks injects the learned_hooks KEY; off/None -> no key (byte-identical) ----
def _pick_and_request_hooks(led, cfg, accounts=None, sid="s1"):
    """Drive PASS 1 (pick) then open the PASS-2 hook gate, where learned hook styles ride."""
    led = request_moments(led, cfg, sid)
    rid = latest_request_id(cfg, "moments", sid)
    response_path(cfg, "moments", sid).write_text(
        MomentDecision(
            source_id=sid, request_id=rid, picks=[MomentPick(start=10.0, end=28.0, reason="r")]
        ).model_dump_json()
    )
    led = ingest_moments(led, cfg, sid)
    return request_moment_hooks(led, cfg, sid, accounts=accounts)


def test_request_moment_hooks_injects_learned_hooks_key(tmp_path, monkeypatch):
    _on(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _gated_winner(led, "a", "WIN_A")
    _signalled_source(led)
    led = _pick_and_request_hooks(led, cfg, accounts=_accts(cfg, ("a", [Platform.instagram])))
    payload = json.loads(request_path(cfg, "moment_hooks", "s1.10.00-28.00").read_text())
    assert payload["learned_hooks"] == ["WIN_A"]
    assert "guidance" in payload  # base guidance key untouched (learned_hooks is separate)


def test_request_moment_hooks_no_key_when_flag_off(tmp_path, monkeypatch):
    monkeypatch.delenv("FANOPS_MOMENT_HOOK_LEARNING", raising=False)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _gated_winner(led, "a", "WIN_A")
    _signalled_source(led)
    led = _pick_and_request_hooks(led, cfg, accounts=_accts(cfg, ("a", [Platform.instagram])))
    assert "learned_hooks" not in json.loads(request_path(cfg, "moment_hooks", "s1.10.00-28.00").read_text())


def test_request_moment_hooks_no_key_when_accounts_none(tmp_path, monkeypatch):
    _on(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _signalled_source(led)
    led = _pick_and_request_hooks(led, cfg)  # accounts=None default
    assert "learned_hooks" not in json.loads(request_path(cfg, "moment_hooks", "s1.10.00-28.00").read_text())
