"""Whether posts go out is one switch, `FANOPS_LIVE`. While it is off a pass sends nothing and changes nothing."""

import ast
import json
from pathlib import Path

import pytest
from tag_line_fakes import qualify_all

import fanops
from fanops.accounts import Accounts
from fanops.config import Config
from fanops.errors import PosterConfigError
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source, SourceState
from fanops.pipeline import advance
from fanops.post.run import _publish_one, publish_due, publish_post
from fanops.timeutil import parse_iso
from tests.conftest import on_zernio
from tests.fakes import FakeHost

NOW = "2026-06-02T18:00:00Z"


@pytest.fixture
def cfg(tmp_path, zernio):
    """A channel Zernio publishes, its key, and two approved posts that may go out: one is due, one is not."""
    cfg = Config(tmp_path, env={**zernio.env, "FANOPS_LIVE": "0"}, host=FakeHost(now=parse_iso(NOW)))
    on_zernio(cfg, "a/instagram", account_id="z_a")
    video = cfg.clips / "c1.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/v.mp4", state=SourceState.moments_decided))
        led.add_moment(Moment(id="m1", parent_id="s1", start=0, end=7, reason="r", state=MomentState.clipped))
        led.add_clip(Clip(id="c1", parent_id="m1", path=str(video), state=ClipState.queued))
        for pid, when in (("due", NOW), ("later", "2999-01-01T00:00:00Z")):
            led.add_post(
                Post(
                    id=pid,
                    parent_id="c1",
                    account="a",
                    account_id="z_a",
                    platform=Platform.instagram,
                    caption="a line about the clip",
                    state=PostState.queued,
                    created_at="2026-06-01T00:00:00Z",
                    scheduled_time=when,
                )
            )
    qualify_all(cfg, now=NOW)
    return cfg


def _said(cfg: Config) -> list[tuple[str, str | None]]:
    """What the publish stage logged, with the number of due posts."""
    lines = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    return [(e["outcome"], e.get("due")) for e in lines if e["stage"] == "publish"]


def test_nothing_leaves_while_publishing_is_off(cfg, zernio):
    before = Ledger.load(cfg).posts
    advance(cfg)
    assert publish_post(cfg, "due") is None
    assert zernio.asked == []
    assert Ledger.load(cfg).posts == before
    assert _said(cfg) == [("not_live", "1"), ("not_live", None)]

    cfg.env["FANOPS_LIVE"] = "1"
    publish_due(cfg, now=NOW)
    assert [p["content"].splitlines()[0] for p in zernio.created] == ["a line about the clip"]


def test_a_pass_that_is_switched_off_midway_leaves_the_post_queued(cfg, zernio):
    # A post is claimed before it is sent. The refusal comes before the claim, so nothing is left half way.
    before = Ledger.load(cfg).posts
    with pytest.raises(PosterConfigError, match="publishing is off"):
        _publish_one(cfg, "due", "zernio", accounts=Accounts.load(cfg), account_id="z_a", due_cutoff=parse_iso(NOW))
    assert zernio.asked == []
    assert Ledger.load(cfg).posts == before


def test_only_go_live_turns_publishing_on():
    """Who writes the switch, read from the code: `go_live`, and `go_dryrun`, which turns it off."""
    writers = set()
    for path in Path(fanops.__file__).parent.rglob("*.py"):
        for f in ast.walk(ast.parse(path.read_text())):
            if isinstance(f, ast.FunctionDef):
                for n in ast.walk(f):
                    given = (
                        n.args
                        if isinstance(n, ast.Call)
                        else [t.slice for t in getattr(n, "targets", []) if isinstance(t, ast.Subscript)]
                    )
                    reads = isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
                    if not reads and any(isinstance(a, ast.Constant) and a.value == "FANOPS_LIVE" for a in given):
                        writers.add(f"{path.stem}.{f.name}")
    assert writers == {"golive.go_live", "golive.go_dryrun"}
