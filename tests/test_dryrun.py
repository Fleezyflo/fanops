import json

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Platform, Post, PostState
from fanops.post import get_poster
from fanops.post.dryrun import DryRunPoster


def test_factory_defaults_dryrun(tmp_path, monkeypatch):
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    monkeypatch.delenv("FANOPS_LIVE", raising=False)  # don't inherit a leaked live flag from a prior test
    assert isinstance(get_poster(Config(root=tmp_path)), DryRunPoster)


def test_dryrun_writes_payload_but_no_distribution_artifacts(tmp_path):
    # dryrun-boundary M2: DryRunPoster.publish is now a PREVIEW writer — it writes the would-send
    # sidecar and touches NOTHING else. A dry run does not distribute, so it fabricates no state/id/url.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p1",
            parent_id="c1",
            account="a",
            account_id="98432",
            platform=Platform.instagram,
            caption="hello",
            media_urls=["https://h/v.mp4"],
            scheduled_time="2026-06-02T18:00:00Z",
            state=PostState.queued,
        )
    )
    led = DryRunPoster(cfg).publish(led, "p1")
    body = json.loads((cfg.scheduled / "p1.json").read_text())
    # Backend-neutral would-send preview: flat fields, the honest record of what a real poster WOULD send.
    assert body["text"] == "hello"
    assert body["media_urls"] == ["https://h/v.mp4"]
    assert body["account_id"] == "98432"
    assert body["platform"] == "instagram"
    # No distribution artifacts: state unchanged, no synthetic id, no synthetic url.
    assert led.posts["p1"].state is PostState.queued
    assert led.posts["p1"].submission_id is None
    assert led.posts["p1"].public_url is None


def test_dryrun_stamps_no_synthetic_submission_id(tmp_path):
    # dryrun-boundary M2 (was: AUDIT C4 synthetic id). Post-M1 a dryrun post halts `queued` at the
    # publish_due boundary and never reaches a distribution state, so it is never in track.py's pollable
    # set — the old `dryrun_` learning loop is dead. The preview writer therefore stamps NO submission_id.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p9",
            parent_id="c1",
            account="a",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            media_urls=["https://h/v.mp4"],
            state=PostState.queued,
        )
    )
    led = DryRunPoster(cfg).publish(led, "p9")
    assert led.posts["p9"].submission_id is None
    assert led.posts["p9"].state is PostState.queued


def test_dryrun_preview_text_is_posted_text_for(tmp_path):
    from fanops.caption_compose import posted_text_for
    from fanops.models import Clip, ClipState, Moment, MomentState, Source
    from fanops.source_tags_sidecar import source_tag_locks_path

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4"))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="c1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "src_1": {
                    "pile": ["#keep", "#also"],
                    "lock": ["#keep", "#also"],
                    "researched_at": "2026-08-17T00:00:00Z",
                },
            }
        )
    )
    led.add_post(
        Post(
            id="p1",
            parent_id="c1",
            account="a",
            account_id="98432",
            platform=Platform.instagram,
            caption="hello there",
            hashtags=["#keep", "#invented"],
            media_urls=["https://h/v.mp4"],
            scheduled_time="2026-06-02T18:00:00Z",
            state=PostState.queued,
        )
    )
    from tag_line_fakes import line, qualify

    qualify(cfg, led, led.posts["p1"])  # U3: the line is tag_line's three, never the lock's
    DryRunPoster(cfg).publish(led, "p1")
    body = json.loads((cfg.scheduled / "p1.json").read_text())
    want = posted_text_for(cfg, led, led.posts["p1"])
    assert want == "hello there\n" + line()
    assert body["text"] == want
    assert led.posts["p1"].caption == "hello there"
