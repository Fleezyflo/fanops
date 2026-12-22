# tests/test_hook_hold.py — U4b: a post whose clip lacks the hook its renderer meant to burn never ships.
"""The burned on-screen hook is the retention hook. `caption_compose.send_hold` holds a post whose clip rendered
without it (`hook_unburned`), every hold reader shows that hold, the pipeline never captions such a render and
re-renders it once it can, and the post releases after a hooked render. "Meant to burn" is the renderer's own
predicate (`on_screen_hook`), so a decision envelope stored as the hook holds nothing and burns nothing."""

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.ids import child_id
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Clip, ClipState, Fmt, Moment, MomentState, Platform, Post, PostState, Source
from fanops.timeutil import iso_z
from tag_line_fakes import qualify

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
SENTENCE = "He said it in Damascus first."
HOOK = "wait for the beat switch"
BLOB = '{"hook": null, "hook_frames_unread": true, "request_id": null}'  # a decision envelope stored as the hook
CID = child_id("clip", "mom_1", Fmt.r9x16.value)  # the moment's bare clip
UNBURNED = f"hook_unburned: {CID} (rendered without its hook)"
CAPTIONS = {"a/instagram": {"caption": SENTENCE, "hashtags": []}}


class _R:
    def __init__(self, code, body=None):
        self.status_code = code
        self._b = {} if body is None else body
        self.text = ""

    def json(self):
        return self._b


def _live(monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")


def _wire(mocker):
    """Zernio over a `requests` double: every create-post body lands in the returned list."""
    sent = []

    def _post(url, **kw):
        sent.append(kw.get("json") or {})
        return _R(202, {"id": "z_1", "status": "publishing"})

    mocker.patch(
        "requests.get", return_value=_R(200, {"data": [], "pagination": {"nextCursor": None, "hasMore": False}})
    )  # the Studio guard's auth probe
    mocker.patch("requests.post", side_effect=_post)
    return sent


def _ffmpeg(mocker, *, textfilter=True):
    """ffmpeg over a fake: the `-filters` probe answers with or without a text filter, and a render writes its
    output. Returns the render commands (the ones writing a `<clip>.part.mp4`)."""
    renders = []

    def _run(cmd, **kw):
        if cmd[0] == "ffmpeg" and "-filters" in cmd:
            return SimpleNamespace(
                returncode=0,
                stderr="",
                stdout=(" .. subtitles  V->V  Render text subtitles" if textfilter else " .. scale  V->V  Scale"),
            )
        if cmd[0] == "ffmpeg" and str(cmd[-1]).endswith(".part.mp4"):
            renders.append([str(c) for c in cmd])
            Path(cmd[-1]).write_bytes(b"HOOKED")
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    mocker.patch("fanops.clip.subprocess.run", side_effect=_run)
    return renders


def _render_cfg(tmp_path, monkeypatch) -> Config:
    """A root a render can run in: the crop stays centred (no cv2), and the text-filter probe runs fresh."""
    monkeypatch.setenv("FANOPS_SMART_FRAMING", "0")
    monkeypatch.setattr("fanops.overlay._TEXTFILTER_CACHE", None)
    return Config(root=tmp_path)


def _source_file(tmp_path):
    path = tmp_path / "src_1.mp4"
    path.write_bytes(b"SOURCE")
    return path


def _moment(cfg, *, hook=HOOK, state=MomentState.clipped, source="/s.mp4") -> Ledger:
    """Account `a` on Instagram via Zernio, and one moment with `hook` on a 20s source. Not saved."""
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "a",
                        "account_id": "ig_1",
                        "platforms": ["instagram"],
                        "status": "active",
                        "integrations": {"instagram": "ig_1"},
                        "backends": {"instagram": "zernio"},
                    }
                ]
            }
        )
    )
    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="src_1", source_path=str(source), language="en", width=1920, height=1080, duration=20.0, sha256="sha_1"
        )
    )
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="1-8",
            start=1.0,
            end=8.0,
            reason="r",
            state=state,
            hook=hook,
            transcript_excerpt=SENTENCE,
        )
    )
    return led


def _seed(cfg, *, hook=HOOK, burn_failed=True, clip_state=ClipState.queued, source="/s.mp4", when=None, clock=NOW):
    """One queued Instagram post on the moment's bare clip, saved. Its three tags qualify, so any hold is the
    clip's. `clock=None` measures them on the real clock (publish_now, Studio, doctor, Go Live)."""
    led = _moment(cfg, hook=hook, source=source)
    f = cfg.clips / f"{CID}.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"HOOKLESS")
    led.add_clip(
        Clip(
            id=CID,
            parent_id="mom_1",
            path=str(f),
            aspect=Fmt.r9x16,
            state=clip_state,
            hook_burn_failed=burn_failed,
            meta_captions=json.loads(json.dumps(CAPTIONS)),
            media_url="https://h/old.mp4",
        )
    )
    led.add_post(
        Post(
            id="p1",
            parent_id=CID,
            account="a",
            account_id="ig_1",
            platform=Platform.instagram,
            caption=SENTENCE,
            state=PostState.queued,
            post_type="post",
            created_at=iso_z(NOW - timedelta(days=1)),
            scheduled_time=iso_z(when or NOW - timedelta(seconds=60)),
            media_urls=["https://h/v.mp4"],
        )
    )
    led.save()
    qualify(cfg, led, led.posts["p1"], now=clock)
    return led, led.posts["p1"]


def _tick(cfg):
    """The pipeline's render stage over the saved ledger (no decided moments: only the self-heal can act)."""
    from fanops.pipeline import _stage_render_and_caption

    with Ledger.transaction(cfg) as led:
        _stage_render_and_caption(led, cfg, Accounts.load(cfg), {Fmt.r9x16}, get_logger(cfg))
    return Ledger.load(cfg).clips[CID]


def _outcomes(cfg) -> list[str]:
    if not cfg.log_path.exists():
        return []
    return [json.loads(ln)["outcome"] for ln in cfg.log_path.read_text().splitlines() if ln.strip()]


# ---- the hold: every publish path, every surface ----


def test_publish_due_holds_a_post_whose_clip_lost_its_hook(tmp_path, monkeypatch, mocker):
    """Its three tags qualify; only the media holds it. Before U4b the hookless file shipped."""
    from fanops.post.run import publish_due

    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    _seed(cfg)
    sent = _wire(mocker)
    summary = publish_due(cfg, now=iso_z(NOW))
    assert sent == [] and summary["published"] == 0
    assert summary["hook_unburned"] == 1 and summary["tags_incomplete"] == 0
    held = Ledger.load(cfg).posts["p1"]
    assert held.state is PostState.queued and held.error_reason == UNBURNED and held.error_kind is None
    assert "hook_unburned" in _outcomes(cfg)


def test_the_claim_holds_it_and_tallies_the_hook(tmp_path, monkeypatch, mocker):
    from fanops.post.run import _publish_one

    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    _seed(cfg)
    sent = _wire(mocker)
    tally = {}
    assert _publish_one(cfg, "p1", "zernio", accounts=Accounts.load(cfg), _tally=tally, due_cutoff=NOW) is None
    assert sent == [] and tally == {"hook_unburned": 1}
    held = Ledger.load(cfg).posts["p1"]
    assert held.state is PostState.queued and held.error_reason == UNBURNED


def test_publish_now_refuses_a_post_whose_clip_lost_its_hook(tmp_path, monkeypatch, mocker):
    from fanops.studio.actions_publish import publish_now

    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    _seed(cfg, clock=None)
    sent = _wire(mocker)
    res = publish_now(cfg, "p1", confirmed=True)
    assert not res.ok and res.error == f"post p1 is held — {UNBURNED}"
    assert sent == [] and Ledger.load(cfg).posts["p1"].state is PostState.queued


def test_a_post_under_a_failed_render_is_held(tmp_path, monkeypatch, mocker):
    """A failed render replaces the clip row (no hook_burn_failed) while the earlier file stays at its path."""
    from fanops.post.run import publish_due

    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    _seed(cfg, burn_failed=False, clip_state=ClipState.error)
    sent = _wire(mocker)
    summary = publish_due(cfg, now=iso_z(NOW))
    assert sent == [] and summary["hook_unburned"] == 1
    assert Ledger.load(cfg).posts["p1"].error_reason == f"hook_unburned: {CID} (render failed)"


def test_every_surface_shows_the_hook_hold(tmp_path, monkeypatch):
    """Schedule, Publish due, tag exposure, the publish queue, Review, the dryrun preview, doctor and Go Live
    all ask `send_hold`: the post is held, sends no tags, and is not due or past-due work."""
    from fanops import doctor
    from fanops.post.dryrun import write_preview
    from fanops.studio import golive
    from fanops.studio.views_review import _surface
    from fanops.studio.views_run import publish_queue
    from fanops.studio.views_schedule import due_publish_plan, schedule_rows, tag_exposure

    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    now = datetime.now(timezone.utc)
    led, post = _seed(cfg, when=now - timedelta(hours=6), clock=None)
    row = next(r for r in schedule_rows(led, cfg, now=now) if r.post_id == "p1")
    assert row.blocked_reason == UNBURNED
    assert due_publish_plan(cfg, now=now).due == 0
    assert tag_exposure(led, cfg) == {"a": []}
    assert next(r for r in publish_queue(cfg, now=now) if r["post_id"] == "p1")["held"] == UNBURNED
    assert _surface(post, persona=None, now=now, cfg=cfg, led=led).held == UNBURNED
    write_preview(cfg, post, led)
    assert json.loads((cfg.scheduled / "p1.json").read_text())["held"] == UNBURNED
    check = doctor._daemon_liveness_check(
        cfg, status_reader=lambda _c, _i: {"installed": True, "loaded": True, "verdict": "ok", "heartbeat_age_s": 30}
    )
    assert check["ok"] is True
    res = golive.go_live(cfg, confirmed=False, now=now)
    assert not res.ok and "past-due" not in res.error and "tick the confirm box" in res.error


def test_a_hook_held_post_is_never_read_as_a_failure(tmp_path, monkeypatch, mocker):
    """The hook hold rides error_reason on a QUEUED post, like the tags hold. No error surface may count it,
    bucket it, retry it or reconcile it."""
    from fanops import digest
    from fanops.post.publish_requeue import _requeue_rate_limited_for_daemon, _requeue_transient_failed_for_daemon
    from fanops.post.run import publish_due
    from fanops.reconcile import reconcile_due
    from fanops.studio.views_common import is_transient_failure
    from fanops.studio.views_posted import classify_post_delivery, posted_library
    from fanops.studio.views_schedule import inflight_watch

    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    _seed(cfg)
    _wire(mocker)
    publish_due(cfg, now=iso_z(NOW))
    led = Ledger.load(cfg)
    held = led.posts["p1"]
    assert held.state is PostState.queued and held.error_reason == UNBURNED
    assert held.error_kind is None and not is_transient_failure(held)
    assert classify_post_delivery(held) == "queued"
    assert digest._failures(led) == [] and digest._needs_reconcile(led) == []
    assert posted_library(led, cfg, delivery="failed") == [] and posted_library(led, cfg, delivery="all") == []
    assert inflight_watch(led, cfg, now=NOW) == []
    assert _requeue_transient_failed_for_daemon(cfg) == 0 and _requeue_rate_limited_for_daemon(cfg) == 0
    poll = mocker.patch("requests.get", side_effect=AssertionError("a held post is never polled"))
    reconcile_due(cfg)
    assert poll.call_count == 0
    after = Ledger.load(cfg).posts["p1"]
    assert (after.state, after.error_reason, after.error_kind) == (held.state, held.error_reason, None)


# ---- the pipeline: never captioned, re-rendered once it can, released after ----


def test_a_render_without_its_hook_is_never_captioned(tmp_path, monkeypatch, mocker):
    """ffmpeg without a text filter renders the decided moment hookless. Before U4b both caption stages asked
    for its captions, and the captions minted posts."""
    from fanops.agentstep import request_path
    from fanops.pipeline import _stage_refresh_caption_requests, _stage_render_and_caption

    cfg = _render_cfg(tmp_path, monkeypatch)
    _moment(cfg, state=MomentState.decided, source=_source_file(tmp_path)).save()
    renders = _ffmpeg(mocker, textfilter=False)
    accts = Accounts.load(cfg)
    with Ledger.transaction(cfg) as led:
        _stage_render_and_caption(led, cfg, accts, {Fmt.r9x16}, get_logger(cfg))
        _stage_refresh_caption_requests(led, cfg, accts, get_logger(cfg))
    clip = Ledger.load(cfg).clips[CID]
    assert len(renders) == 1 and clip.hook_burn_failed is True and clip.state is ClipState.rendered
    assert not request_path(cfg, "captions", CID).exists()


def test_a_clipped_hookless_clip_re_renders_with_its_hook(tmp_path, monkeypatch, mocker):
    """Once its source is on disk and ffmpeg has the text filter, the clip renders again with the hook burned.
    The row keeps its captions, state and holds; its upload cache goes with the old file."""
    cfg = _render_cfg(tmp_path, monkeypatch)
    _seed(cfg, source=_source_file(tmp_path))
    renders = _ffmpeg(mocker)
    clip = _tick(cfg)
    assert len(renders) == 1 and any("subtitles=" in arg for arg in renders[0])
    assert clip.hook_burn_failed is False and clip.state is ClipState.queued
    assert clip.meta_captions == CAPTIONS and clip.media_url is None and clip.held is False
    assert "hook_rerendered" in _outcomes(cfg)


def test_the_hold_releases_after_a_hooked_render(tmp_path, monkeypatch, mocker):
    from fanops.post.run import publish_due

    _live(monkeypatch)
    cfg = _render_cfg(tmp_path, monkeypatch)
    _seed(cfg, source=_source_file(tmp_path))
    sent = _wire(mocker)
    assert publish_due(cfg, now=iso_z(NOW))["hook_unburned"] == 1 and sent == []
    _ffmpeg(mocker)
    _tick(cfg)
    summary = publish_due(cfg, now=iso_z(NOW + timedelta(seconds=30)))
    assert summary["hook_unburned"] == 0 and len(sent) == 1
    assert Ledger.load(cfg).posts["p1"].state is not PostState.queued


@pytest.mark.parametrize("on_disk, textfilter", [(False, True), (True, False)])
def test_no_re_render_without_the_source_or_the_text_filter(tmp_path, monkeypatch, mocker, on_disk, textfilter):
    """The bound before ffmpeg: a missing source file or an ffmpeg without a text filter runs nothing and logs
    nothing, every tick, and the post stays held."""
    cfg = _render_cfg(tmp_path, monkeypatch)
    _seed(cfg, source=_source_file(tmp_path) if on_disk else tmp_path / "gone.mp4")
    renders = _ffmpeg(mocker, textfilter=textfilter)
    assert _tick(cfg).hook_burn_failed is True and _tick(cfg).hook_burn_failed is True
    assert renders == [] and not [o for o in _outcomes(cfg) if o.startswith("hook_rerender")]


def test_one_heal_per_tick_soonest_due_first(tmp_path, monkeypatch, mocker):
    """The heal encodes under the ledger lock, so one clip per tick: the one whose earliest unsent post is due
    soonest. A restored source with many hookless clips must not hold the lock for all of them at once."""
    cfg = _render_cfg(tmp_path, monkeypatch)
    _seed(cfg, source=_source_file(tmp_path), when=NOW + timedelta(hours=2))
    cid2 = child_id("clip", "mom_2", Fmt.r9x16.value)
    with Ledger.transaction(cfg) as led:
        led.add_moment(
            Moment(
                id="mom_2",
                parent_id="src_1",
                content_token="10-17",
                start=10.0,
                end=17.0,
                reason="r",
                state=MomentState.clipped,
                hook=HOOK,
            )
        )
        f = cfg.clips / f"{cid2}.mp4"
        f.write_bytes(b"HOOKLESS")
        led.add_clip(
            Clip(
                id=cid2, parent_id="mom_2", path=str(f), aspect=Fmt.r9x16, state=ClipState.queued, hook_burn_failed=True
            )
        )
        led.add_post(
            Post(
                id="p2",
                parent_id=cid2,
                account="a",
                account_id="ig_1",
                platform=Platform.instagram,
                caption=SENTENCE,
                state=PostState.queued,
                post_type="post",
                scheduled_time=iso_z(NOW + timedelta(hours=1)),
            )
        )
    renders = _ffmpeg(mocker)
    _tick(cfg)
    clips = Ledger.load(cfg).clips
    assert len(renders) == 1 and clips[cid2].hook_burn_failed is False and clips[CID].hook_burn_failed is True
    _tick(cfg)
    assert len(renders) == 2 and Ledger.load(cfg).clips[CID].hook_burn_failed is False


@contextmanager
def _render_locked(cfg, kind):
    """Another process holds this render: a reframe migration's lock, or the clip's render stage lock."""
    from fanops import reframe_apply, stage_lock

    with pytest.MonkeyPatch.context() as mp:
        if kind == "migration":
            mp.setattr(reframe_apply, "migration_holder", lambda _cfg: {"run_id": "r1", "alive": True})
            yield
        else:
            mp.setattr(stage_lock, "_DEFAULT_STAGE_TIMEOUT", 0.05)
            with stage_lock.stage_lock(cfg, stage="render", key=CID):
                yield


@pytest.mark.parametrize("kind", ["migration", "stage"])
def test_a_lock_that_refuses_before_ffmpeg_is_tried_again_next_tick(tmp_path, monkeypatch, mocker, kind):
    """Positive control for the bound: the two refusals made before ffmpeg starts record nothing, so the clip is
    tried again on the next tick, and heals once the lock is gone."""
    cfg = _render_cfg(tmp_path, monkeypatch)
    _seed(cfg, source=_source_file(tmp_path))
    renders = _ffmpeg(mocker)
    with _render_locked(cfg, kind):
        assert _tick(cfg).hook_burn_failed is True and _tick(cfg).hook_burn_failed is True
    assert renders == [] and _outcomes(cfg).count("hook_rerender_deferred") == 2
    assert not (cfg.control / "hook_rerender.json").exists()
    assert _tick(cfg).hook_burn_failed is False and len(renders) == 1


# ---- negative controls ----


def test_a_decision_envelope_stored_as_the_hook_wants_no_hook(tmp_path, monkeypatch, mocker):
    """A moment whose hook is a raw decision envelope (clip_f79dea3e8414's) ships clean: the renderer reads
    no text from it (`on_screen_hook`). Its clip's stale hook_burn_failed neither holds the post nor drives a
    re-render, so the envelope is never burned. `bool(moment.hook)` would do both."""
    from fanops.caption_compose import send_hold

    cfg = _render_cfg(tmp_path, monkeypatch)
    led, post = _seed(cfg, hook=BLOB, source=_source_file(tmp_path))
    assert send_hold(cfg, led, post, now=NOW) is None
    renders = _ffmpeg(mocker)
    assert _tick(cfg).hook_burn_failed is True and renders == []


def test_a_re_render_that_comes_back_hookless_is_not_retried(tmp_path, monkeypatch, mocker):
    """ffmpeg has the text filter, yet the burn still fails (here: nothing burnable). The clip is re-rendered
    once and keeps its row; the next tick does not try again. A changed input (the source) re-arms one try."""
    from fanops import overlay

    cfg = _render_cfg(tmp_path, monkeypatch)
    _seed(cfg, source=_source_file(tmp_path))
    monkeypatch.setattr(overlay, "build_ass", lambda *a, **k: "")
    renders = _ffmpeg(mocker)
    clip = _tick(cfg)
    assert len(renders) == 1 and _outcomes(cfg).count("hook_rerender_failed") == 1
    assert clip.hook_burn_failed is True and clip.state is ClipState.queued and clip.meta_captions == CAPTIONS
    assert _tick(cfg).hook_burn_failed is True
    assert len(renders) == 1 and _outcomes(cfg).count("hook_rerender_failed") == 1
    with Ledger.transaction(cfg) as led:
        led.sources["src_1"] = led.sources["src_1"].model_copy(update={"sha256": "sha_2"})
    _tick(cfg)
    assert _outcomes(cfg).count("hook_rerender_failed") == 2


def test_a_raise_after_the_encode_is_one_attempt(tmp_path, monkeypatch, mocker):
    """Any raise but the two lock refusals may follow the encode (here: an OSError once ffmpeg has run), so it is
    the attempt for these inputs: the old row stays, and the next tick does not encode again."""
    import fanops.pipeline as pipeline

    cfg = _render_cfg(tmp_path, monkeypatch)
    _seed(cfg, source=_source_file(tmp_path))
    renders = _ffmpeg(mocker)
    encode = pipeline.render_moment

    def _encode_then_raise(*a, **k):
        encode(*a, **k)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(pipeline, "render_moment", _encode_then_raise)
    clip = _tick(cfg)
    assert len(renders) == 1 and _outcomes(cfg).count("hook_rerender_failed") == 1
    assert clip.hook_burn_failed is True and clip.state is ClipState.queued and clip.meta_captions == CAPTIONS
    assert _tick(cfg).hook_burn_failed is True
    assert len(renders) == 1 and _outcomes(cfg).count("hook_rerender_failed") == 1
