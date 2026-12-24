# P9: a new post has no hosted address yet and no variant fields.
import json

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.crosspost import crosspost_clips
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Post, Source


def _seed_accounts(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


def _seed_clip(led, cfg, *, surfaces=("a/instagram",)):
    led.add_source(Source(id="src_1", source_path="/s.mp4", width=1080, height=1920))
    led.add_moment(
        Moment(id="mom_1", parent_id="src_1", start=0, end=7, reason="r", state=MomentState.clipped, hook="HOOK")
    )
    cfg.clips.mkdir(parents=True, exist_ok=True)
    base = cfg.clips / "clip_1_9x16.mp4"
    base.write_bytes(b"BASE")
    clip = Clip(id="clip_1", parent_id="mom_1", path=str(base), state=ClipState.captioned)
    clip.meta_captions = {s: {"caption": f"cap {s}", "hashtags": ["#x"]} for s in surfaces}
    led.add_clip(clip)


def _run(cfg):
    led = Ledger.load(cfg)
    return crosspost_clips(led, cfg, Accounts.load(cfg), base_time="2026-06-02T18:00:00Z")


def test_a_new_post_has_no_address_and_no_variant_fields(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_ACCOUNT_CASTING": "0"})
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    _seed_clip(led, cfg)
    led.save()
    led = _run(cfg)
    p = next(iter(led.posts.values()))
    assert p.media_urls == []
    assert "variant_key" not in Post.model_fields and "variant_hook" not in Post.model_fields
