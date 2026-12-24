"""An audit line that cannot be written."""

import json

import pytest

pytest.importorskip("flask")

from fanops.audit import write_audit
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source, SourceState
from fanops.studio.app import create_app


def _waiting_post(cfg: Config) -> None:
    row = {"handle": "a", "account_id": "1", "platforms": ["instagram"], "status": "active"}
    cfg.control.mkdir(parents=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": [row]}))
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s", source_path="/v.mp4", state=SourceState.moments_decided))
        led.add_moment(Moment(id="m", parent_id="s", start=0, end=7, reason="r", state=MomentState.clipped))
        led.add_clip(Clip(id="c", parent_id="m", path="/c.mp4", state=ClipState.queued))
        led.add_post(
            Post(
                id="p",
                parent_id="c",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.awaiting_approval,
            )
        )


def _said(cfg: Config, stage: str) -> list[dict]:
    return [x for x in map(json.loads, cfg.log_path.read_text().splitlines()) if x["stage"] == stage]


def test_an_unwritable_audit_file_does_not_undo_an_approval(tmp_path):
    """The post is approved when the line is due. Until December 2026 the operator got an error page for it."""
    cfg = Config(tmp_path, env={})
    _waiting_post(cfg)
    (cfg.control / "studio_audit.log").mkdir()  # a folder where the file belongs
    answer = create_app(cfg).test_client().post("/posts/approve", data={"ids": ["p"]})
    assert answer.status_code == 200 and "This request failed" not in answer.text
    assert Ledger.load(cfg).posts["p"].state is PostState.queued
    (line,) = _said(cfg, "audit")
    assert (line["level"], line["outcome"], line["action"]) == ("warning", "write_failed", "approve")


def test_the_warning_names_the_action_and_how_many_posts(tmp_path):
    cfg = Config(tmp_path, env={})
    cfg.control.mkdir(parents=True)
    (cfg.control / "studio_audit.log").mkdir()
    write_audit(cfg, "reject", ["p1", "p2"], reason="test")
    (line,) = _said(cfg, "audit")
    assert (line["action"], line["posts"]) == ("reject", "2") and "Is a directory" in line["err"]
