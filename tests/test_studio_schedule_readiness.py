# tests/test_studio_schedule_readiness.py — S5: make the Schedule honest. "Publish now" gave no signal the
# artifact actually exists/coheres, and the suggested time was printed with no rationale. publish_readiness()
# is a pure (ready, reason) over already-loaded objects (a real per-account render that's shippable + its burned
# hook matches the shown one, ELSE a reusable shared clip; torn lineage -> not ready); explain_suggested_time()
# is one plain sentence naming the account/platform/lead. Both ADVISORY — neither ever gates publish.
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("flask")
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (
    Clip,
    ClipState,
    Fmt,
    Moment,
    MomentState,
    Platform,
    Post,
    PostState,
    Render,
    RenderState,
    Source,
)
from fanops.studio import views_schedule

NOW = datetime(2026, 6, 24, 12, 0, tzinfo=UTC)
FUTURE = (NOW + timedelta(hours=5)).isoformat()  # safely beyond the imminent threshold -> editable


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _led_with(cfg, *, render=None, clip_state=ClipState.queued, post_over=None, moment_hook=None):
    cfg.clips.mkdir(parents=True, exist_ok=True)
    base = cfg.clips / "b.mp4"
    base.write_bytes(b"\x00ftypmp42")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s", source_path="/v.mp4"))
        mom_kw = {
            "id": "m",
            "parent_id": "s",
            "content_token": "0-7",
            "start": 0,
            "end": 7,
            "reason": "r",
            "state": MomentState.clipped,
        }
        if moment_hook is not None:
            mom_kw["hook"] = moment_hook
        led.add_moment(Moment(**mom_kw))
        led.add_clip(Clip(id="c", parent_id="m", path=str(base), aspect=Fmt.r9x16, state=clip_state))
        if render is not None:
            led.add_render(render)
        po = {
            "id": "p",
            "parent_id": "c",
            "account": "a",
            "account_id": "1",
            "platform": Platform.instagram,
            "caption": "x",
            "state": PostState.queued,
        }
        post_over = dict(post_over or {})
        post_over.pop("variant_hook", None)  # P9: hook lives on moment, not Post
        po.update(post_over)
        # R1: if a test overrides state to a terminal state, also override public_url. Default safe.
        from fanops.models import _POST_TERMINAL_REQUIRES_URL

        if po.get("state") in _POST_TERMINAL_REQUIRES_URL and not po.get("public_url"):
            po["public_url"] = f"https://www.instagram.com/p/{po['id']}/"
        led.add_post(Post(**po))
    return Ledger.load(cfg)


# ── publish_readiness: (ready, reason) ─────────────────────────────────────────────────────────────
def test_ready_when_render_shippable_and_hook_matches(tmp_path):
    cfg = Config(root=tmp_path)
    r = Render(
        id="r1",
        clip_id="c",
        account="a",
        surface_key="a/instagram",
        hook_text="H",
        path=str(cfg.clips / "b.mp4"),
        state=RenderState.rendered,
        is_account_cut=True,
    )
    led = _led_with(cfg, render=r, post_over={"render_id": "r1"}, moment_hook="H")
    ready, reason = views_schedule.publish_readiness(led, led.posts["p"])
    assert ready is True and "cut" in reason


def test_ready_when_no_render_but_clip_reusable(tmp_path):
    cfg = Config(root=tmp_path)
    led = _led_with(cfg, clip_state=ClipState.queued)  # no render_id -> shared clip path
    ready, reason = views_schedule.publish_readiness(led, led.posts["p"])
    assert ready is True and "shared" in reason


def test_not_ready_when_render_record_missing(tmp_path):
    cfg = Config(root=tmp_path)
    led = _led_with(cfg, post_over={"render_id": "ghost"})  # render_id points at nothing
    ready, reason = views_schedule.publish_readiness(led, led.posts["p"])
    assert ready is False and "render" in reason.lower()


def test_not_ready_when_render_not_finished(tmp_path):
    cfg = Config(root=tmp_path)
    r = Render(
        id="r1",
        clip_id="c",
        account="a",
        surface_key="a/instagram",
        hook_text="H",
        path=str(cfg.clips / "b.mp4"),
        state=RenderState.retired,
    )
    led = _led_with(cfg, render=r, post_over={"render_id": "r1"}, moment_hook="H")
    ready, reason = views_schedule.publish_readiness(led, led.posts["p"])
    assert ready is False and reason == "render not finished"


def test_not_ready_on_hook_drift(tmp_path):
    cfg = Config(root=tmp_path)
    r = Render(
        id="r1",
        clip_id="c",
        account="a",
        surface_key="a/instagram",
        hook_text="BURNED",
        path=str(cfg.clips / "b.mp4"),
        state=RenderState.rendered,
        is_account_cut=True,
    )
    led = _led_with(cfg, render=r, post_over={"render_id": "r1"}, moment_hook="SHOWN")
    ready, reason = views_schedule.publish_readiness(led, led.posts["p"])
    assert ready is False and "drift" in reason.lower()


def test_not_ready_when_clip_not_shippable(tmp_path):
    cfg = Config(root=tmp_path)
    led = _led_with(cfg, clip_state=ClipState.held)  # held clip is not reusable
    ready, reason = views_schedule.publish_readiness(led, led.posts["p"])
    assert ready is False and "held" in reason and "not shippable" in reason


def test_ready_when_render_is_queued_state(tmp_path):
    # audit LOW: RenderState.queued is a legit pre-ship state (mirrors ClipState.queued) -> shippable, not a warn
    cfg = Config(root=tmp_path)
    r = Render(
        id="r1",
        clip_id="c",
        account="a",
        surface_key="a/instagram",
        hook_text="H",
        path=str(cfg.clips / "b.mp4"),
        state=RenderState.queued,
        is_account_cut=True,
    )
    led = _led_with(cfg, render=r, post_over={"render_id": "r1"}, moment_hook="H")
    ready, _ = views_schedule.publish_readiness(led, led.posts["p"])
    assert ready is True


def test_not_ready_when_render_file_absent(tmp_path):
    # audit LOW: the chip must not say "ready" when the artifact file is gone — the publish would fail downstream
    cfg = Config(root=tmp_path)
    r = Render(
        id="r1",
        clip_id="c",
        account="a",
        surface_key="a/instagram",
        hook_text="H",
        path=str(cfg.clips / "GONE.mp4"),
        state=RenderState.rendered,
        is_account_cut=True,
    )  # no such file
    led = _led_with(cfg, render=r, post_over={"render_id": "r1"}, moment_hook="H")
    ready, reason = views_schedule.publish_readiness(led, led.posts["p"])
    assert ready is False and "disk" in reason.lower()


def test_not_ready_when_shared_clip_file_absent(tmp_path):
    # the shared-clip path gets the same honesty: a missing clip file is not "ready"
    cfg = Config(root=tmp_path)
    led = _led_with(cfg, clip_state=ClipState.queued)
    # blow away the clip file on disk after the ledger was built
    (cfg.clips / "b.mp4").unlink()
    ready, reason = views_schedule.publish_readiness(led, led.posts["p"])
    assert ready is False and "disk" in reason.lower()


def test_publish_readiness_is_unverified_when_the_file_cannot_be_checked(tmp_path, monkeypatch):
    def denied(_self):
        raise PermissionError("denied")

    led = _led_with(Config(root=tmp_path))
    monkeypatch.setattr(views_schedule.Path, "exists", denied)
    assert views_schedule.publish_readiness(led, led.posts["p"]) == (False, "unverified")


# ── explain_suggested_time: one plain why-sentence ─────────────────────────────────────────────────
def test_explain_suggested_time_names_account_platform_lead(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_PUBLISH_LEAD_MINUTES", "45")
    cfg = Config(root=tmp_path)
    row = views_schedule.ScheduleRow(
        post_id="p",
        scheduled_time=None,
        account="a",
        platform="instagram",
        clip_id="c",
        state="queued",
        imminent=False,
        editable=True,
    )
    why = views_schedule.explain_suggested_time(cfg, row)
    assert "a" in why and "instagram" in why and "45" in why


# ── rows carry readiness/why only on editable rows ─────────────────────────────────────────────────
def test_editable_row_carries_readiness_and_why(tmp_path):
    cfg = Config(root=tmp_path)
    led = _led_with(cfg, clip_state=ClipState.queued, post_over={"scheduled_time": FUTURE})  # future -> editable
    rows = views_schedule.schedule_rows(led, cfg, now=NOW)
    row = next(r for r in rows if r.post_id == "p")
    assert row.editable and row.ready is True and row.why_suggested and "a" in row.why_suggested


def test_readonly_past_row_has_no_readiness(tmp_path):
    cfg = Config(root=tmp_path)
    # a published (recent, read-only) row -> not editable -> readiness/why stay None
    led = _led_with(
        cfg, clip_state=ClipState.published, post_over={"state": PostState.published, "scheduled_time": NOW.isoformat()}
    )
    rows = views_schedule.schedule_rows(led, cfg, now=NOW)
    row = next(r for r in rows if r.post_id == "p")
    assert row.editable is False and row.ready is None and row.why_suggested is None


# ── route renders both the ready chip and the why-string ───────────────────────────────────────────
def test_schedule_route_shows_ready_and_why(tmp_path):
    cfg = Config(root=tmp_path)
    # the route reads REAL wall-clock now (no now injection), so seed a future RELATIVE to real now — the
    # fixed module-level FUTURE time-bombs once wall-clock passes it (row stops being editable -> no chip).
    route_future = (datetime.now(UTC) + timedelta(hours=5)).isoformat()
    _led_with(cfg, clip_state=ClipState.queued, post_over={"scheduled_time": route_future})
    html = _client(cfg).get("/schedule?account=a").data.decode()
    assert ">ready<" in html  # visible ready text, not the class shared with "fix clip"
    assert "fix clip" not in html


def test_cv_off_row_is_ready_not_warn(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_CREATIVE_VARIATION", "0")
    monkeypatch.setenv("FANOPS_ACCOUNT_CASTING", "0")
    cfg = Config(root=tmp_path)
    led = _led_with(
        cfg, clip_state=ClipState.queued, post_over={"scheduled_time": FUTURE}
    )  # CV OFF -> shared clip -> READY
    rows = views_schedule.schedule_rows(led, cfg, now=NOW)
    row = next(r for r in rows if r.post_id == "p")
    assert row.ready is True  # a shared clip is the expected OFF artifact


def test_not_ready_when_oversize_zernio_tiktok(tmp_path, monkeypatch):
    from fanops.accounts import add_account, set_backend

    monkeypatch.setenv("FANOPS_ZERNIO_MAX_UPLOAD_MB", "4")
    cfg = Config(root=tmp_path)
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    cfg.clips.mkdir(parents=True, exist_ok=True)
    big = cfg.clips / "big.mp4"
    big.write_bytes(b"Z" * (5 * 1024 * 1024))
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s", source_path="/v.mp4"))
        led.add_moment(
            Moment(id="m", parent_id="s", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped)
        )
        led.add_clip(Clip(id="c", parent_id="m", path=str(big), aspect=Fmt.r9x16, state=ClipState.queued))
        led.add_post(
            Post(
                id="p",
                parent_id="c",
                account="tt",
                account_id="z1",
                platform=Platform.tiktok,
                caption="x",
                state=PostState.awaiting_approval,
            )
        )
    led = Ledger.load(cfg)
    ready, reason = views_schedule.publish_readiness(led, led.posts["p"], cfg)
    assert ready is False and "too large" in reason.lower()


def test_review_surface_carries_oversize_readiness(tmp_path, monkeypatch):
    from fanops.accounts import Accounts, add_account, set_backend
    from fanops.studio.views_review import _surface

    monkeypatch.setenv("FANOPS_ZERNIO_MAX_UPLOAD_MB", "4")
    cfg = Config(root=tmp_path)
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    cfg.clips.mkdir(parents=True, exist_ok=True)
    big = cfg.clips / "big.mp4"
    big.write_bytes(b"Z" * (5 * 1024 * 1024))
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s", source_path="/v.mp4"))
        led.add_moment(
            Moment(id="m", parent_id="s", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped)
        )
        led.add_clip(Clip(id="c", parent_id="m", path=str(big), aspect=Fmt.r9x16, state=ClipState.queued))
        led.add_post(
            Post(
                id="p",
                parent_id="c",
                account="tt",
                account_id="z1",
                platform=Platform.tiktok,
                caption="x",
                state=PostState.awaiting_approval,
            )
        )
    led = Ledger.load(cfg)
    accts = Accounts.load(cfg)
    post = led.posts["p"]
    acct = next(a for a in accts.accounts if a.handle == "tt")
    surf = _surface(post, persona=None, now=NOW, cfg=cfg, led=led, acct=acct, affinities=[])
    assert surf.ready is False and surf.ready_reason and "too large" in surf.ready_reason.lower()
