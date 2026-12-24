# MOL-150 (P9): owner-moment render spec — no variant_hook / creative_variation / per-account re-resolve.
import json

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.crosspost import crosspost_clips
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.studio.actions_approve import approve_posts
from tests.fakes import FakeHost


def _seed_accounts(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


def _surf(handle):
    return f"{handle.lstrip('@')}/instagram"


def _moment(**kw):
    base = {
        "id": "mom_1",
        "parent_id": "src_1",
        "content_token": "0-7",
        "start": 0,
        "end": 7,
        "reason": "r",
        "state": MomentState.clipped,
        "hook": "HOOK",
    }
    base.update(kw)
    return Moment(**base)


def _seed_captioned_clip(led, cfg, moment, surfaces=None):
    if surfaces is None:
        surfaces = (_surf("a"),)
    led.add_source(Source(id="src_1", source_path="/s.mp4", width=1080, height=1920, duration=120.0))
    led.add_moment(moment)
    cfg.clips.mkdir(parents=True, exist_ok=True)
    base = cfg.clips / "clip_1_9x16.mp4"
    base.write_bytes(b"BASE")
    clip = Clip(id="clip_1", parent_id="mom_1", path=str(base), state=ClipState.captioned)
    clip.meta_captions = {s: {"caption": f"cap {s}", "hashtags": ["#x"]} for s in surfaces}
    led.add_clip(clip)


def test_post_stamp_from_moment_not_account(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_ACCOUNT_CASTING": "0"})
    _seed_accounts(
        cfg,
        [
            {
                "handle": "a",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
                "clip_profile": "short",
                "framing": "center",
            }
        ],
    )
    led = Ledger.load(cfg)
    _seed_captioned_clip(led, cfg, _moment(clip_profile="long", framing="top", hook="SHARED"))
    led.save()
    led = crosspost_clips(led, cfg, Accounts.load(cfg), base_time="2026-06-02T18:00:00Z")
    p = next(iter(led.posts.values()))
    assert p.clip_profile == "long" and p.top_bias is True


def test_no_approval_reclip_stamp(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_ACCOUNT_CASTING": "0"})
    _seed_accounts(cfg, [{"handle": "a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    _seed_captioned_clip(led, cfg, _moment(clip_profile="long", framing="top", hook="H"))
    led.save()
    led = crosspost_clips(led, cfg, Accounts.load(cfg), base_time="2026-06-02T18:00:00Z")
    led.save()
    p = next(iter(led.posts.values()))
    assert p.clip_profile == "long"
    approve_posts(cfg, [p.id])
    p2 = Ledger.load(cfg).posts[p.id]
    assert p2.clip_profile == "long" and p2.state is PostState.queued


def test_post_has_no_variant_fields():
    assert "variant_key" not in Post.model_fields
    assert "variant_hook" not in Post.model_fields


def test_no_creative_variation(tmp_path):
    cfg = Config(root=tmp_path)
    assert not hasattr(cfg, "creative_variation")


def test_all_posts_of_a_moment_are_made_of_its_one_clip(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost())  # no ffmpeg on this Mac: a render would end the test
    _seed_accounts(cfg, [{"handle": "a", "account_id": "1", "platforms": list(Platform), "status": "active"}])
    led = Ledger.load(cfg)
    _seed_captioned_clip(led, cfg, _moment(hook="H"), surfaces=[f"a/{p}" for p in Platform])
    led = crosspost_clips(led, cfg, Accounts.load(cfg), base_time="2026-06-02T18:00:00Z")
    assert {p.platform for p in led.posts.values()} == set(Platform)
    assert {p.parent_id for p in led.posts.values()} == {"clip_1"} == set(led.clips)
