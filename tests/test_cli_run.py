"""One pass of the pump, `cli_run.cmd_run_pass`."""

import json

from fanops import cli_run
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source, SourceState
from tests.fakes import FakeHost


def _one_measured_post(cfg: Config) -> None:
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/v.mp4", duration=30.0, state=SourceState.moments_decided))
        led.add_moment(
            Moment(
                id="m1", parent_id="s1", content_token="14-21", start=14, end=21, reason="r", state=MomentState.clipped
            )
        )
        caption = {"a/tiktok": {"caption": "x", "hashtags": []}}
        led.add_clip(Clip(id="c1", parent_id="m1", path="/c.mp4", state=ClipState.queued, meta_captions=caption))
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.tiktok,
                caption="x",
                state=PostState.analyzed,
                metrics={"lift_score": 4.0, "saves": 1, "views": 300},
                public_url="https://www.tiktok.com/@a/video/1",
            )
        )


def _one_live_account(cfg: Config) -> None:
    account = {
        "handle": "a",
        "platforms": ["tiktok"],
        "status": "active",
        "integrations": {"tiktok": "z1"},
        "backends": {"tiktok": "zernio"},
    }
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": [account]}))
    cfg.account_stats_path.write_text("{}")  # fresh, so nobody asks Zernio for the followers


def _what_a_pass_says(tmp_path, *, live: str) -> list[tuple[str, str]]:
    cfg = Config(tmp_path, env={"FANOPS_LIVE": live, "ZERNIO_API_KEY": "k"}, host=FakeHost())
    _one_live_account(cfg)
    _one_measured_post(cfg)
    cli_run.cmd_run_pass(cfg, "2026-01-05T12:00:00Z")
    said = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    return [(e["stage"], e["outcome"]) for e in said]


def test_a_pass_logs_only_steps_that_exist(tmp_path):
    assert _what_a_pass_says(tmp_path, live="1") == [
        ("source_tags", "no_transcript"),
        ("learn", "amplify_skipped"),
        ("hashtags", "store_refresh_skipped"),
    ]


def test_a_pass_that_is_not_live_pulls_no_numbers(tmp_path):
    assert "learn" not in [stage for stage, _ in _what_a_pass_says(tmp_path, live="0")]
