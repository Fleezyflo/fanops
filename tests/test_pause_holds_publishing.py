"""The operator pause holds every send, by every path (`fanops pause`, the 00_control/paused marker).

`publish_due` and `publish_post` own the hold: while the marker exists they make no claim, no media upload
and no network call. Stepping still works — `fanops advance` and Studio Run move the pipeline and say the
publish was held — and both Studio publish buttons refuse with a reason naming the marker. Every paused test
fails on a tree without the hold: the positive control shows this same root, unpaused, ships its post."""
from __future__ import annotations
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import fanops.pipeline as pipeline
import fanops.post.run as run
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState
from fanops.pipeline_run import _paused_path, set_paused
from fanops.timeutil import iso_z
from tag_line_fakes import qualify_all

_LIVE_URL = "https://www.instagram.com/reel/AAA/"


def _live_root(tmp_path, monkeypatch):
    """A live Postiz root with one approved post due now and three qualifying tags, every send seam recorded:
    the poster, the media upload, the Postiz wake-up and the Studio health probe. Reconcile is recorded and
    does nothing: it only polls posts already submitted, and this file is about the send."""
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "postiz")
    monkeypatch.setenv("POSTIZ_URL", "https://postiz.example.com")
    monkeypatch.setenv("POSTIZ_API_KEY", "pk")
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": [
        {"handle": "@a", "account_id": "98432", "platforms": ["instagram"], "status": "active"}]}))
    f = cfg.clips / "c1.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_moment(Moment(id="mom_1", parent_id="src_1", start=0.0, end=7.0, reason="worth posting",
                              state=MomentState.clipped))
        led.add_clip(Clip(id="c1", parent_id="mom_1", path=str(f), state=ClipState.queued))
        led.add_post(Post(id="p1", parent_id="c1", account="a", account_id="98432",
                          platform=Platform.instagram, caption="ship it", media_urls=["https://h/v.mp4"],
                          scheduled_time=iso_z(datetime.now(timezone.utc)), state=PostState.queued))
    qualify_all(cfg)                                     # U3: real clock — advance and the Studio read it
    seen = SimpleNamespace(sent=[], uploads=[], woke=[], probed=[], reconciled=[])

    class _Poster:
        def publish(self, led, post_id):
            seen.sent.append(post_id)
            led.posts[post_id] = led.posts[post_id].model_copy(update={
                "state": PostState.submitted, "submission_id": "sub_1", "public_url": _LIVE_URL})
            return led

    monkeypatch.setattr(run, "get_poster", lambda cfg, backend=None: _Poster())
    monkeypatch.setattr(run, "_ensure_media", lambda led, cfg, post, backend, **kw: seen.uploads.append(post.id))
    monkeypatch.setattr("fanops.postiz_lifecycle.ensure_up", lambda cfg: seen.woke.append(True))
    monkeypatch.setattr("fanops.post.postiz.postiz_health_probe",
                        lambda cfg: seen.probed.append(True) or SimpleNamespace(healthy=True, status_code=200))
    monkeypatch.setattr(pipeline, "_reconcile_safe", lambda cfg, log: seen.reconciled.append(True))
    return cfg, seen


def _nothing_sent(cfg, seen) -> None:
    """No poster call, no media upload, no Postiz wake-up, and no claim (the claim flips queued to submitting)."""
    assert seen.sent == [] and seen.uploads == [] and seen.woke == []
    assert Ledger.load(cfg).posts["p1"].state is PostState.queued


def _paused_lines(cfg) -> list[dict]:
    """run.log's `publish paused` records."""
    if not cfg.log_path.exists():
        return []
    recs = (json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip())
    return [r for r in recs if r.get("stage") == "publish" and r.get("outcome") == "paused"]


def test_publish_due_holds_every_send_while_paused(tmp_path, monkeypatch):
    cfg, seen = _live_root(tmp_path, monkeypatch)
    set_paused(cfg, True)
    assert run.publish_due(cfg) == {"paused": True}
    _nothing_sent(cfg, seen)
    [line] = _paused_lines(cfg)                          # one `publish paused` line, naming the marker
    assert line["unit_id"] == "-" and line["marker"] == str(_paused_path(cfg))


def test_publish_post_refuses_while_paused(tmp_path, monkeypatch):
    cfg, seen = _live_root(tmp_path, monkeypatch)
    set_paused(cfg, True)
    assert run.publish_post(cfg, "p1") is None
    _nothing_sent(cfg, seen)
    [line] = _paused_lines(cfg)
    assert line["unit_id"] == "p1" and line["marker"] == str(_paused_path(cfg))


def test_fanops_advance_steps_but_sends_nothing_while_paused(tmp_path, monkeypatch, capsys):
    import fanops.cli as cli
    cfg, seen = _live_root(tmp_path, monkeypatch)
    monkeypatch.setenv("FANOPS_ROOT", str(tmp_path))
    set_paused(cfg, True)
    cli.main(["advance"])                                # exit 1 only flags a gate left open; not this test's point
    _nothing_sent(cfg, seen)
    assert seen.reconciled                               # the pass ran on past the held publish
    assert "'publish_paused': True" in capsys.readouterr().out    # the printed summary says the pause held it


def test_studio_run_steps_but_sends_nothing_while_paused(tmp_path, monkeypatch):
    from fanops.studio.app import create_app
    cfg, seen = _live_root(tmp_path, monkeypatch)
    set_paused(cfg, True)
    app = create_app(cfg); app.config.update(TESTING=True)
    r = app.test_client().post("/run/advance", data={"confirm": "1"})    # a live pass needs the confirm box
    assert r.status_code == 200
    assert "Publishing is paused" in r.get_data(as_text=True)            # the Run panel says the pause held it
    _nothing_sent(cfg, seen)
    assert seen.reconciled


def test_studio_publish_all_due_refuses_while_paused(tmp_path, monkeypatch):
    from fanops.studio import actions_schedule
    cfg, seen = _live_root(tmp_path, monkeypatch)
    set_paused(cfg, True)
    res = actions_schedule.publish_due_bucket(cfg, confirmed=True)
    assert res.ok is False and str(_paused_path(cfg)) in res.error
    _nothing_sent(cfg, seen)
    assert seen.probed == []                             # refused before the live health probe


def test_studio_publish_now_refuses_with_the_pause_reason(tmp_path, monkeypatch):
    from fanops.studio import actions_publish
    cfg, seen = _live_root(tmp_path, monkeypatch)
    set_paused(cfg, True)
    res = actions_publish.publish_now(cfg, "p1", confirmed=True)
    assert res.ok is False and "paused" in res.error and str(_paused_path(cfg)) in res.error
    _nothing_sent(cfg, seen)
    assert seen.probed == []                             # refused before the probe, the media shrink and the claim


def test_advance_publishes_as_before_without_the_pause(tmp_path, monkeypatch):
    # The positive control: the same root, unpaused, ships its post — so each test above fails on a tree
    # without the hold because the hold is missing, not because the post could never send.
    cfg, seen = _live_root(tmp_path, monkeypatch)
    summary = pipeline.advance(cfg, base_time=iso_z(datetime.now(timezone.utc)))
    assert seen.sent == ["p1"] and summary["publish_paused"] is False
    assert Ledger.load(cfg).posts["p1"].state is PostState.published
