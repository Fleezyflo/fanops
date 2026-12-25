# tests/test_per_persona_e2e.py — P15 capstone: single-owner per-persona E2E + closed-loop metric proof.
# N personas → per-account pick gates → owner-attributed picks → one hook/clip/caption per owner-moment →
# crosspost mints ONLY on owner surfaces. Deterministic (injected time, faked ffmpeg, stub backends).
import json
import subprocess
from datetime import UTC, datetime

from fanops import persona_store
from fanops import personas as P
from fanops.accounts import Accounts, link_persona, set_backend
from fanops.agentstep import latest_request_id, response_path
from fanops.config import Config
from fanops.crosspost import crosspost_clips
from fanops.ledger import Ledger
from fanops.models import (
    Clip,
    ClipState,
    Moment,
    MomentDecision,
    MomentHookDecision,
    MomentPick,
    MomentState,
    PostState,
    Source,
    SourceState,
)
from fanops.moments import _hook_gate_key, ingest_moment_hooks, ingest_moments, request_moment_hooks, request_moments
from fanops.post.run import publish_due
from fanops.responder import screen_model_text
from fanops.studio.actions_approve import approve_posts
from fanops.timeutil import parse_iso
from fanops.track import pull_metrics
from tests.reconcile_fakes import one_pass

FIXED_DT = datetime(2026, 6, 21, tzinfo=UTC)


def _archetypes(cfg: Config) -> Accounts:
    """Two divergent archetypes + a third account for negative crosspost assertions."""
    cfg.control.mkdir(parents=True, exist_ok=True)
    if not cfg.personas_path.exists():
        # the two must stay DIVERGENT: the tests compare their prompts
        specs = (
            (
                "Credibility First",
                "restraint is the product; pass on the sensational cut",
                "Favor clear and accurate over sensational; pass on cuts that misrepresent the source.",
                ["emotional", "storytelling"],
            ),
            (
                "Controversy",
                "pick the cut that starts the argument",
                "Prefer the most inflammatory or rivalry-coded statement in the source.",
                ["bold-statement"],
            ),
        )
        for name, voice, scope, policy in specs:
            persona_store.add_persona(
                cfg,
                name=name,
                voice=voice,
                selection_scope=scope,
                cut_policy=policy,
            )
    pids = {p.name: p.id for p in P.Personas.load(cfg).personas}
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    if not cfg.accounts_path.exists():
        cfg.accounts_path.write_text(
            json.dumps(
                {
                    "accounts": [
                        {"handle": "@trust", "account_id": "1", "platforms": ["instagram"], "status": "active"},
                        {"handle": "@drama", "account_id": "2", "platforms": ["instagram"], "status": "active"},
                        {"handle": "@extra", "account_id": "3", "platforms": ["instagram"], "status": "active"},
                    ]
                }
            )
        )
    link_persona(cfg, "@trust", pids["Credibility First"])
    link_persona(cfg, "@drama", pids["Controversy"])
    return Accounts.load(cfg)


def _fake_ffmpeg(mocker):
    real_run = subprocess.run

    def fake_run(cmd, **kw):
        if not (isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "ffmpeg"):
            return real_run(cmd, **kw)
        from pathlib import Path

        if not str(cmd[-1]).startswith("-"):
            out = Path(cmd[-1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"X")

        class R:
            returncode = 0
            stderr = ""
            stdout = ""

        return R()

    mocker.patch("fanops.clip.subprocess.run", side_effect=fake_run)


def _ingest_picks(led, cfg, source_id, picks_by_owner):
    """Per-account pick ingest — `picks_by_owner` maps handle -> picks list; unanswered gates get []."""
    from fanops.agentstep import gate_keys_for

    keys = gate_keys_for(cfg, "moments", f"{source_id}.")
    if not keys:
        key = source_id
        picks = next(iter(picks_by_owner.values()))
        rid = latest_request_id(cfg, "moments", key)
        dec = screen_model_text(MomentDecision(source_id=source_id, request_id=rid, picks=picks))
        response_path(cfg, "moments", key).write_text(dec.model_dump_json())
        return ingest_moments(led, cfg, source_id)
    for key in keys:
        handle = key.split(".", 1)[1]
        picks = picks_by_owner.get(handle, [])
        rid = latest_request_id(cfg, "moments", key)
        dec = screen_model_text(MomentDecision(source_id=source_id, request_id=rid, picks=picks))
        response_path(cfg, "moments", key).write_text(dec.model_dump_json())
    return ingest_moments(led, cfg, source_id)


def _decide_hooks(led, cfg, source_id, hooks, accounts):
    led = request_moment_hooks(led, cfg, source_id, accounts=accounts)
    for m in [m for m in led.moments.values() if m.parent_id == source_id and m.state is MomentState.picked]:
        key = _hook_gate_key(source_id, m)
        rid = latest_request_id(cfg, "moment_hooks", key)
        dec = screen_model_text(MomentHookDecision(request_id=rid, hook=hooks.get(m.content_token)))
        response_path(cfg, "moment_hooks", key).write_text(dec.model_dump_json())
    return ingest_moment_hooks(led, cfg, source_id, accounts=accounts)


def _seed_persona_accounts(cfg):
    return _archetypes(cfg)


def test_per_persona_single_owner_e2e_through_crosspost(tmp_path, mocker):
    cfg = Config(tmp_path, env={"FANOPS_ACCOUNT_CASTING": "1"})
    accts = _seed_persona_accounts(cfg)
    _fake_ffmpeg(mocker)
    cfg.clips.mkdir(parents=True, exist_ok=True)

    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="src_1",
            source_path=str(cfg.sources / "src_1.mp4"),
            state=SourceState.signalled,
            duration=60.0,
            language="en",
            transcript=[
                {"start": 0, "end": 8, "text": "facts matter", "avg_logprob": -0.2, "compression_ratio": 1.0},
                {
                    "start": 20,
                    "end": 28,
                    "text": "they started the beef",
                    "avg_logprob": -0.2,
                    "compression_ratio": 1.0,
                },
            ],
            signal_peaks=[
                {"t": 4.0, "kind": "scene_cut", "score": 0.5},
                {"t": 24.0, "kind": "scene_cut", "score": 0.8},
            ],
            meta={"transcribed": True},
        )
    )

    # PASS 1: per-account gates, owner-attributed picks
    led = request_moments(led, cfg, "src_1", accounts=accts)
    led = _ingest_picks(
        led,
        cfg,
        "src_1",
        {
            "trust": [MomentPick(start=0, end=8, reason="credible window", personas=["trust"])],
            "drama": [MomentPick(start=20, end=28, reason="rivalry window", personas=["drama"])],
        },
    )
    moms = led.moments_of("src_1")
    assert len(moms) == 2
    for m in moms:
        assert len(m.affinities) == 1  # single-owner: exactly one handle
        assert m.hook is None and m.state is MomentState.picked

    # PASS 2: one hook per owner-moment (hook gate sends ONLY the owner)
    hooks = {"0.00-8.00": "pass on the sensational cut", "20.00-28.00": "who started it though"}
    led = _decide_hooks(led, cfg, "src_1", hooks, accts)
    for m in led.moments_of("src_1"):
        assert m.state is MomentState.decided and m.hook

    # owner-scoped captions (owner × platform — no AccountSelection fan-out)
    for m in led.moments_of("src_1"):
        owner = m.affinities[0]
        clip = Clip(
            id=f"clip_{owner}",
            parent_id=m.id,
            path=str(cfg.clips / f"{owner}.mp4"),
            state=ClipState.captioned,
        )
        clip.meta_captions = {
            f"{owner}/instagram": {"caption": f"cap for {owner}"},
            "extra/instagram": {"caption": "should not ship"},  # wrong owner surface
        }
        led.add_clip(clip)
    led.save()

    # crosspost: posts ONLY on each moment's owner — @extra never gets a post
    led = crosspost_clips(Ledger.load(cfg), cfg, accts)
    led.save()
    assert {p.account for p in led.posts.values()} == {"trust", "drama"}
    for p in led.posts.values():
        m = led.moments[led.clips[p.parent_id].parent_id]
        assert p.account == m.affinities[0]
        assert p.state is PostState.awaiting_approval

    # approve → strictly-future queued
    pids = list(led.posts)
    assert approve_posts(cfg, pids, now=FIXED_DT).ok is True
    for pid in pids:
        ap = Ledger.load(cfg).posts[pid]
        assert ap.state is PostState.queued and parse_iso(ap.scheduled_time) > FIXED_DT


def test_closed_loop_single_owner_lift_round_trip(tmp_path, mocker):
    """P15 closed-loop: crosspost mint → approve → publish (real ZernioPoster, mocked HTTP) → metrics."""
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "zk"})
    accts = _seed_persona_accounts(cfg)
    set_backend(cfg, "trust", "instagram", "zernio")
    cfg.clips.mkdir(parents=True, exist_ok=True)
    base = cfg.clips / "trust.mp4"
    base.write_bytes(b"X")

    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", width=1080, height=1920))
    led.add_moment(
        Moment(
            id="mom_trust",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            state=MomentState.clipped,
            hook="one owner hook",
            affinities=["trust"],
        )
    )
    clip = Clip(id="clip_trust", parent_id="mom_trust", path=str(base), state=ClipState.captioned)
    clip.meta_captions = {"trust/instagram": {"caption": "owner cap"}}
    led.add_clip(clip)
    led.save()

    led = crosspost_clips(Ledger.load(cfg), cfg, accts)
    led.save()
    assert len(led.posts) == 1 and led.posts[next(iter(led.posts))].account == "trust"
    pid = next(iter(led.posts))
    approve_posts(cfg, [pid], now=FIXED_DT)
    p = Ledger.load(cfg).posts[pid]
    p.scheduled_time = "2020-01-01T00:50:00Z"
    with Ledger.transaction(cfg) as tx:
        tx.posts[pid] = p
        tx.clips["clip_trust"].media_url = "https://media.zernio.com/m/v.mp4"  # uploaded already

    class _R:
        def __init__(self, code, body=None):
            self.status_code = code
            self._body = body or {}
            self.text = ""

        def json(self):
            return self._body

    def _http(url, **kw):
        u = str(url)
        if u.endswith("/posts") and kw.get("json") is not None:
            return _R(
                201,
                {
                    "id": "sub_trust",
                    "status": "published",
                    "platforms": [
                        {
                            "platform": "instagram",
                            "status": "published",
                            "platformPostUrl": "https://www.instagram.com/reel/TRUST/",
                        }
                    ],
                },
            )
        raise AssertionError(f"unexpected HTTP {u}")

    mocker.patch("fanops.post.zernio.requests.post", side_effect=_http)
    from tag_line_fakes import qualify_all

    qualify_all(cfg, now="2020-01-01T01:00:00Z")  # U3: a complete tag line, measured on this test's clock
    publish_due(cfg, now="2020-01-01T01:00:00Z")
    led = Ledger.load(cfg)
    assert led.posts[pid].state is PostState.published
    assert led.posts[pid].account == "trust"
    assert "instagram.com" in (led.posts[pid].public_url or "")

    def _status(sid):
        return {"status": "published", "publicUrl": "https://www.instagram.com/reel/TRUST/"}

    led = one_pass(led, cfg, get_status=lambda sid: _status(sid))
    p = led.posts[pid]
    assert p.public_url and "instagram.com" in p.public_url
    p.media_id = "M_trust"
    p.cut_seconds = 7.0
    with Ledger.transaction(cfg) as tx:
        tx.posts[pid] = p

    rows = [{"postSubmissionId": "sub_trust", "metrics": {"reach": 4200, "saves": 30, "shares": 12, "retention": 0.62}}]
    led = pull_metrics(led, cfg, list_posts=lambda w: rows)
    p = led.posts[pid]
    assert p.state is PostState.analyzed
    assert p.account == "trust"
    assert "lift_score" in p.metrics and p.metrics["lift_score"] > 0
    assert p.metrics.get("reach") == 4200
