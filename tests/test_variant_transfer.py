"""Cross-account/cross-surface transfer scorer (the v2 follow-up). transferred_hooks returns a
SAME-PLATFORM hook style proven on >= TRANSFER_MIN_DONORS distinct OTHER surfaces, as a weak prior
for a COLD recipient (one with no own gated winner). Pure/read-only/deterministic; reuses v2's
best_hooks gate on every donor. The whole anti-homogenization + stricter-gate argument lives here."""

from __future__ import annotations

from fanops.accounts import Account, Accounts, AccountStatus
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, Moment, Platform, Post, PostState, Source, SourceState
from fanops.variant_transfer import transferred_hooks
from tests.fixtures.variant_lineage import validate_learning as _validate


def _accounts(cfg, specs):
    """specs: list of (handle, [platforms], persona). All active so surfaces() yields them."""
    a = Accounts(cfg)
    a.accounts = [
        Account(handle=h, account_id=h.strip("@") or h, platforms=plats, status=AccountStatus.active, persona=persona)
        for (h, plats, persona) in specs
    ]
    return a


def _win_surface(led, account, platform, hook="WIN", *, n=3, win=90.0, lose=10.0, idprefix="", src_id="s1"):
    """Seed `account/platform` with a comparative gated winner `hook` (n WIN posts vs n LOSE posts)."""
    pid = idprefix or f"{account}_{platform.value}_"
    if not led.sources.get(src_id):
        led.add_source(
            Source(
                id=src_id,
                source_path="x.mp4",
                state=SourceState.transcribed,
                duration=10.0,
                transcript=[],
                language="en",
            )
        )
    rows = [(hook, win)] * n + [("LOSE", lose)] * n
    for i, (h, lift) in enumerate(rows):
        mid, cid = f"m_{pid}{i}", f"c_{pid}{i}"
        moment = Moment(id=mid, parent_id=src_id, start=0.0, end=4.0, reason="r", hook=h)
        clip = Clip(id=cid, parent_id=mid, path=f"{cid}.mp4")
        post = Post(
            id=f"{pid}{i}",
            parent_id=cid,
            account=account,
            account_id="x",
            platform=platform,
            caption="x",
            state=PostState.analyzed,
            metrics={"lift_score": lift},
            public_url="https://www.instagram.com/p/clip_1/",
        )
        led.add_moment(moment)
        led.add_clip(clip)
        led.add_post(post)


def test_transfer_is_validation_frozen_until_learning_validated(tmp_path, monkeypatch):
    # B2 (real defect): config.py:variant_transfer DOCSTRING promises the feature "stays inert until
    # learning_validated opens" — transferring a style proven on an UNCONFIRMED lift propagates noise.
    # variant_amplify enforces this (test_apply_amplify_inert_until_learning_validated); transfer did NOT —
    # the caption consumer (_transferred_hooks) gated only on the flag. Pin the contract at the injection
    # point: flag ON + learning UNVALIDATED -> NO borrowed prior reaches a caption.
    from fanops import caption

    monkeypatch.setenv("FANOPS_VARIANT_TRANSFER", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    accts = _accounts(
        cfg,
        [("a", [Platform.instagram], "hype"), ("b", [Platform.instagram], "hype"), ("c", [Platform.instagram], "hype")],
    )
    _win_surface(led, "a", Platform.instagram, "STYLE")  # two donors prove a transferable style
    _win_surface(led, "b", Platform.instagram, "STYLE")
    surfaces = [("c", Platform.instagram)]  # @c is cold (no own winner)
    # the pure scorer still computes the borrowable style (validation-agnostic by design)...
    assert transferred_hooks(led, cfg, accts, "c", Platform.instagram) == ["STYLE"]
    # ...but the CAPTION consumer must withhold it until learning is validated.
    assert caption._transferred_hooks(led, cfg, accts, surfaces) == []  # FROZEN
    _validate(cfg)
    assert caption._transferred_hooks(led, cfg, accts, surfaces) == ["STYLE"]  # OPENS once validated


def test_recipient_with_own_winner_gets_nothing(tmp_path, monkeypatch):
    # own-wins rule: a surface that already has its own gated winner borrows nothing.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    accts = _accounts(
        cfg,
        [("a", [Platform.instagram], "hype"), ("b", [Platform.instagram], "hype"), ("c", [Platform.instagram], "hype")],
    )
    _win_surface(led, "a", Platform.instagram, "STYLE")  # donor 1
    _win_surface(led, "b", Platform.instagram, "STYLE")  # donor 2
    _win_surface(led, "c", Platform.instagram, "OWN")  # recipient HAS its own winner
    assert transferred_hooks(led, cfg, accts, "c", Platform.instagram) == []


def test_single_donor_below_min_donors_returns_empty(tmp_path):
    # one donor wins STYLE but TRANSFER_MIN_DONORS default is 2 -> nothing transfers.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    accts = _accounts(cfg, [("a", [Platform.instagram], "hype"), ("c", [Platform.instagram], "hype")])
    _win_surface(led, "a", Platform.instagram, "STYLE")  # only ONE donor
    # @c is cold (no posts) -> recipient. Only 1 donor won STYLE < 2 -> [].
    assert transferred_hooks(led, cfg, accts, "c", Platform.instagram) == []


def test_two_donors_same_style_transfers(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    accts = _accounts(
        cfg,
        [("a", [Platform.instagram], "hype"), ("b", [Platform.instagram], "hype"), ("c", [Platform.instagram], "hype")],
    )
    _win_surface(led, "a", Platform.instagram, "STYLE")
    _win_surface(led, "b", Platform.instagram, "STYLE")  # 2 distinct donors won STYLE
    # @c cold -> receives STYLE.
    assert transferred_hooks(led, cfg, accts, "c", Platform.instagram) == ["STYLE"]


def test_other_platform_donor_does_not_contribute(tmp_path):
    # same-platform HARD gate: a tiktok winner must not inform an instagram recipient.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    accts = _accounts(
        cfg, [("a", [Platform.tiktok], "hype"), ("b", [Platform.tiktok], "hype"), ("c", [Platform.instagram], "hype")]
    )
    _win_surface(led, "a", Platform.tiktok, "STYLE")
    _win_surface(led, "b", Platform.tiktok, "STYLE")  # both donors are TIKTOK
    assert transferred_hooks(led, cfg, accts, "c", Platform.instagram) == []


def test_donor_below_v2_gate_contributes_nothing(tmp_path):
    # a donor whose surface fails v2's own gate (lone variant, no comparative runner-up) is not a
    # winner -> best_hooks returns [] for it -> it cannot seed transfer.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    accts = _accounts(
        cfg,
        [("a", [Platform.instagram], "hype"), ("b", [Platform.instagram], "hype"), ("c", [Platform.instagram], "hype")],
    )
    # @a and @b each have ONLY a single "STYLE" variant (no runner-up) -> best_hooks -> [].
    for acct in ("a", "b"):
        for i in range(3):
            mid, cid = f"m_{acct}{i}", f"c_{acct}{i}"
            moment = Moment(id=mid, parent_id="s1", start=0.0, end=4.0, reason="r", hook="STYLE")
            clip = Clip(id=cid, parent_id=mid, path=f"{cid}.mp4")
            led.add_source(
                Source(
                    id="s1",
                    source_path="x.mp4",
                    state=SourceState.transcribed,
                    duration=10.0,
                    transcript=[],
                    language="en",
                )
            )
            led.add_moment(moment)
            led.add_clip(clip)
            led.add_post(
                Post(
                    id=f"{acct}{i}",
                    parent_id=cid,
                    account=acct,
                    account_id="x",
                    platform=Platform.instagram,
                    caption="x",
                    state=PostState.analyzed,
                    metrics={"lift_score": 90.0},
                    public_url="https://www.instagram.com/p/clip_1/",
                )
            )
    assert transferred_hooks(led, cfg, accts, "c", Platform.instagram) == []


def test_cap_limits_returned_styles(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_VARIANT_TRANSFER_MAX_HOOKS", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    # two distinct winning styles, each on 2 donors -> both qualify, but cap=1 -> only one returned.
    accts = _accounts(
        cfg,
        [
            ("a", [Platform.instagram], "hype"),
            ("b", [Platform.instagram], "hype"),
            ("d", [Platform.instagram], "hype"),
            ("e", [Platform.instagram], "hype"),
            ("c", [Platform.instagram], "hype"),
        ],
    )
    _win_surface(led, "a", Platform.instagram, "ALPHA")
    _win_surface(led, "b", Platform.instagram, "ALPHA")
    _win_surface(led, "d", Platform.instagram, "BETA")
    _win_surface(led, "e", Platform.instagram, "BETA")
    out = transferred_hooks(led, cfg, accts, "c", Platform.instagram)
    assert len(out) == 1


def test_persona_ranking_is_deterministic_and_prefers_overlap(tmp_path, monkeypatch):
    # When more styles qualify than the cap, prefer donors whose persona token-overlaps the
    # recipient's. ALPHA donors share the recipient's "hype cinematic" words; BETA donors don't.
    monkeypatch.setenv("FANOPS_VARIANT_TRANSFER_MAX_HOOKS", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    accts = _accounts(
        cfg,
        [
            ("a", [Platform.instagram], "hype cinematic edits"),
            ("b", [Platform.instagram], "hype cinematic energy"),
            ("d", [Platform.instagram], "calm lyric reading"),
            ("e", [Platform.instagram], "calm lyric reading"),
            ("c", [Platform.instagram], "hype cinematic"),
        ],
    )  # recipient
    _win_surface(led, "a", Platform.instagram, "ALPHA")
    _win_surface(led, "b", Platform.instagram, "ALPHA")
    _win_surface(led, "d", Platform.instagram, "BETA")
    _win_surface(led, "e", Platform.instagram, "BETA")
    out = transferred_hooks(led, cfg, accts, "c", Platform.instagram)
    assert out == ["ALPHA"]  # persona-closer style wins the single slot
    # determinism: identical inputs -> identical output.
    assert transferred_hooks(led, cfg, accts, "c", Platform.instagram) == out


def test_no_accounts_or_empty_ledger_returns_empty(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    accts = _accounts(cfg, [("c", [Platform.instagram], "hype")])
    assert transferred_hooks(led, cfg, accts, "c", Platform.instagram) == []  # cold + no donors


def test_recipient_excluded_from_its_own_donor_pool(tmp_path):
    # The recipient surface must never count itself as a donor. @c has a (losing-runner-up) winner
    # of its own -> own-wins short-circuit returns [] anyway; this asserts no self-donation path.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    accts = _accounts(cfg, [("a", [Platform.instagram], "hype"), ("c", [Platform.instagram], "hype")])
    _win_surface(led, "a", Platform.instagram, "STYLE")  # 1 donor
    _win_surface(led, "c", Platform.instagram, "STYLE")  # @c also "won" STYLE itself
    # @c has its own winner -> own-wins rule returns []; STYLE is NOT double-counted via @c.
    assert transferred_hooks(led, cfg, accts, "c", Platform.instagram) == []


def test_none_accounts_returns_empty(tmp_path):
    # accounts=None (backward-compat / no registry) -> [] (nothing to borrow), never a crash.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    assert transferred_hooks(led, cfg, None, "c", Platform.instagram) == []
