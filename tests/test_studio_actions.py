# tests/test_studio_actions.py — CREATE
import dataclasses
import pytest
from datetime import datetime, timezone, timedelta
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Source, Moment, Clip, Post, Platform, PostState, ClipState, MomentState, Fmt, ErrorKind
from fanops.studio.actions import release_held_clip
from fanops.studio.actions_common import ActionResult
from fanops.studio.actions_edit import edit_caption
from fanops.studio.actions_schedule import reschedule_post, snooze_clip


# ---- M4.1: ActionResult is frozen (no accidental post-construction mutation) + ergonomic factories ----
def test_action_result_is_frozen():
    r = ActionResult(ok=True, detail={"x": 1})
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.ok = False  # frozen: a result can't be mutated after construction


def test_action_result_success_factory():
    r = ActionResult.success({"sources": 2})
    assert r.ok is True and r.error is None and r.detail == {"sources": 2}
    assert ActionResult.success().detail is None  # detail optional


def test_action_result_failure_factory():
    r = ActionResult.failure("nope")
    assert r.ok is False and r.error == "nope" and r.detail is None


NOW = datetime(2026, 6, 6, 12, 0, tzinfo=timezone.utc)


def _z(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _seed(cfg):
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
    led.add_post(
        Post(
            id="p_edit",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="OLD",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=3)),
        )
    )
    led.save()
    return led


def test_reschedule_persists_tz_aware_z(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    res = reschedule_post(cfg, "p_edit", _z(NOW + timedelta(hours=8)), now=NOW)
    assert res.ok is True
    val = Ledger.load(cfg).posts["p_edit"].scheduled_time
    assert val.endswith("Z") and val == _z(NOW + timedelta(hours=8))


def test_reschedule_naive_input_never_persists_naive(tmp_path):
    # spec §9 fix #5: a naive time would later mark the post failed in publish_due. Must be coerced
    # to tz-aware UTC Z before it touches the ledger.
    cfg = Config(root=tmp_path)
    _seed(cfg)
    res = reschedule_post(cfg, "p_edit", "2026-06-06T20:00:00", now=NOW)  # NAIVE (no Z/offset)
    assert res.ok is True
    val = Ledger.load(cfg).posts["p_edit"].scheduled_time
    assert val.endswith("Z") and val == "2026-06-06T20:00:00Z"  # coerced to UTC Z


def test_reschedule_garbage_time_rejected(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    res = reschedule_post(cfg, "p_edit", "not-a-time", now=NOW)
    assert res.ok is False and res.error
    assert Ledger.load(cfg).posts["p_edit"].scheduled_time == _z(NOW + timedelta(hours=3))  # unchanged


def test_reschedule_unknown_post_rejected(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    res = reschedule_post(cfg, "nope", _z(NOW + timedelta(hours=8)), now=NOW)
    assert res.ok is False and "no such post" in res.error.lower()


def test_reschedule_non_queued_rejected(tmp_path):
    cfg = Config(root=tmp_path)
    led = _seed(cfg)
    led.posts["p_edit"] = led.posts["p_edit"].model_copy(update={"state": PostState.published})
    led.posts["p_edit"].public_url = "https://www.instagram.com/reel/p_edit/"  # R1: a published row carries a permalink
    led.save()
    res = reschedule_post(cfg, "p_edit", _z(NOW + timedelta(hours=8)), now=NOW)
    assert res.ok is False and "queued" in res.error.lower()


def test_reschedule_imminent_rejected(tmp_path):
    cfg = Config(root=tmp_path)
    led = _seed(cfg)
    led.posts["p_edit"].scheduled_time = _z(NOW + timedelta(minutes=1))
    led.save()
    res = reschedule_post(cfg, "p_edit", _z(NOW + timedelta(hours=8)), now=NOW)
    assert res.ok is False and "imminent" in res.error.lower()


def test_reschedule_rejects_past_time(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    orig = Ledger.load(cfg).posts["p_edit"].scheduled_time
    res = reschedule_post(cfg, "p_edit", _z(NOW - timedelta(hours=1)), now=NOW)
    assert res.ok is False and "strictly in the future" in (res.error or "")
    assert Ledger.load(cfg).posts["p_edit"].scheduled_time == orig


def test_reschedule_rejects_now_time(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    orig = Ledger.load(cfg).posts["p_edit"].scheduled_time
    res = reschedule_post(cfg, "p_edit", _z(NOW), now=NOW)
    assert res.ok is False and "strictly in the future" in (res.error or "")
    assert Ledger.load(cfg).posts["p_edit"].scheduled_time == orig


def test_reschedule_accepts_future_time(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    res = reschedule_post(cfg, "p_edit", _z(NOW + timedelta(hours=8)), now=NOW)
    assert res.ok is True
    assert Ledger.load(cfg).posts["p_edit"].scheduled_time == _z(NOW + timedelta(hours=8))


# ---- per-account daily cap removed: fourth+ post on one operator-local day is allowed ----
_FULL_DAY = datetime(2026, 6, 9, tzinfo=timezone.utc)  # 3 days out: never imminent, always future


def _fill_day(cfg, n, *, account="a", day=_FULL_DAY, state=PostState.queued, tag="f"):
    """Seed n posts for `account` on `day` (distinct hours), all parented to clip_1 from _seed."""
    led = Ledger.load(cfg)
    for i in range(n):
        led.add_post(
            Post(
                id=f"p_{tag}_{account}_{i}",
                parent_id="clip_1",
                account=account,
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=state,
                scheduled_time=_z(day + timedelta(hours=i)),
            )
        )
    led.save()


def test_daily_account_cap_constant_is_gone():
    import fanops.studio.views_common as vc

    assert not hasattr(vc, "_DAILY_ACCOUNT_CAP")


def test_reschedule_allows_fourth_post_on_same_local_day(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    _fill_day(cfg, 3)  # three others already on the day
    res = reschedule_post(cfg, "p_edit", _z(_FULL_DAY + timedelta(hours=20)), now=NOW)
    assert res.ok is True
    assert Ledger.load(cfg).posts["p_edit"].scheduled_time == _z(_FULL_DAY + timedelta(hours=20))


def test_reschedule_move_within_same_day_is_allowed(tmp_path):
    cfg = Config(root=tmp_path)
    led = _seed(cfg)
    _fill_day(cfg, 3)  # three others + p_edit on the day
    led = Ledger.load(cfg)
    led.posts["p_edit"].scheduled_time = _z(_FULL_DAY + timedelta(hours=12))
    led.save()
    res = reschedule_post(cfg, "p_edit", _z(_FULL_DAY + timedelta(hours=20)), now=NOW)
    assert res.ok is True
    assert Ledger.load(cfg).posts["p_edit"].scheduled_time == _z(_FULL_DAY + timedelta(hours=20))


def test_reschedule_ignores_awaiting_posts_for_same_account_day(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    _fill_day(cfg, 3, state=PostState.awaiting_approval, tag="aw")
    _fill_day(cfg, 3, account="b", tag="oth")
    res = reschedule_post(cfg, "p_edit", _z(_FULL_DAY + timedelta(hours=20)), now=NOW)
    assert res.ok is True


def test_reschedule_allows_awaiting_post_on_busy_local_day(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    _seed_awaiting(cfg)
    _fill_day(cfg, 3)
    res = reschedule_post(cfg, "p_aw", _z(_FULL_DAY + timedelta(hours=20)), now=NOW)
    assert res.ok is True
    assert Ledger.load(cfg).posts["p_aw"].scheduled_time == _z(_FULL_DAY + timedelta(hours=20))


def test_reschedule_uses_operator_local_days_without_cap_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_OPERATOR_TZ", "Etc/GMT+8")  # UTC-8, no DST
    cfg = Config(root=tmp_path)
    _seed(cfg)
    led = Ledger.load(cfg)
    for i in range(3):
        led.add_post(
            Post(
                id=f"p_loc_{i}",
                parent_id="clip_1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.queued,
                scheduled_time=_z(datetime(2026, 6, 9, 16, tzinfo=timezone.utc) + timedelta(hours=i)),
            )
        )
    led.save()
    res = reschedule_post(cfg, "p_edit", "2026-06-10T04:00:00Z", now=NOW)  # UTC Jun 10 == LOCAL Jun 9
    assert res.ok is True


# ---- P1: clear_time (atomic unapprove-then-clear for queued) ----
def _seed_awaiting(cfg):
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p_aw",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.awaiting_approval,
            scheduled_time=_z(NOW + timedelta(hours=3)),
        )
    )
    led.save()
    return led


def test_clear_time_sets_none_on_awaiting_post(tmp_path):
    from fanops.studio.actions_schedule import clear_time

    cfg = Config(root=tmp_path)
    _seed_awaiting(cfg)
    res = clear_time(cfg, "p_aw", now=NOW)
    assert res.ok is True
    p = Ledger.load(cfg).posts["p_aw"]
    assert p.scheduled_time is None and p.state is PostState.awaiting_approval  # awaiting: just clear


def test_clear_time_on_queued_unapproves_and_clears(tmp_path):
    from fanops.studio.actions_schedule import clear_time

    cfg = Config(root=tmp_path)
    _seed(cfg)  # p_edit is queued, future
    res = clear_time(cfg, "p_edit", now=NOW)
    assert res.ok is True
    p = Ledger.load(cfg).posts["p_edit"]
    assert p.state is PostState.awaiting_approval and p.scheduled_time is None  # back to review AND timeless


def test_clear_time_rejects_imminent_queued(tmp_path):
    from fanops.studio.actions_schedule import clear_time

    cfg = Config(root=tmp_path)
    led = _seed(cfg)
    led.posts["p_edit"].scheduled_time = _z(NOW + timedelta(minutes=1))
    led.save()  # imminent
    res = clear_time(cfg, "p_edit", now=NOW)
    assert res.ok is False and "imminent" in res.error.lower()
    assert Ledger.load(cfg).posts["p_edit"].state is PostState.queued  # untouched — still about to ship


def test_clear_time_unknown_post(tmp_path):
    from fanops.studio.actions_schedule import clear_time

    cfg = Config(root=tmp_path)
    res = clear_time(cfg, "ghost", now=NOW)
    assert res.ok is False and "no such post" in res.error.lower()


def test_clear_time_never_leaves_queued_with_none(tmp_path):
    # INVARIANT: after any successful clear_time, no post is simultaneously queued AND timeless
    # (that combination = silent publish-now in publish_due).
    from fanops.studio.actions_schedule import clear_time

    cfg = Config(root=tmp_path)
    _seed(cfg)
    assert clear_time(cfg, "p_edit", now=NOW).ok
    for p in Ledger.load(cfg).posts.values():
        assert not (p.state is PostState.queued and p.scheduled_time is None)


def test_edit_caption_persists(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    res = edit_caption(cfg, "p_edit", "BRAND NEW CAPTION", now=NOW)
    assert res.ok is True
    assert Ledger.load(cfg).posts["p_edit"].caption == "BRAND NEW CAPTION"


def test_edit_caption_imminent_rejected(tmp_path):
    cfg = Config(root=tmp_path)
    led = _seed(cfg)
    led.posts["p_edit"].scheduled_time = _z(NOW - timedelta(minutes=1))
    led.save()  # already due
    res = edit_caption(cfg, "p_edit", "TOO LATE", now=NOW)
    assert res.ok is False
    assert Ledger.load(cfg).posts["p_edit"].caption == "OLD"


# MOL-86: a manual caption edit runs the SAME brand-risk screen regenerate_caption enforces —
# an off-brand edit is REJECTED and never written (no guardrail bypass).
def test_edit_caption_off_brand_rejected(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    res = edit_caption(cfg, "p_edit", "stream now — link in bio", now=NOW)
    assert res.ok is False
    assert res.error and "off-brand" in res.error
    assert Ledger.load(cfg).posts["p_edit"].caption == "OLD"  # original preserved, edit not written


def test_edit_caption_clean_still_persists(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    res = edit_caption(cfg, "p_edit", "raw energy, all gas no brakes", now=NOW)
    assert res.ok is True
    assert Ledger.load(cfg).posts["p_edit"].caption == "raw energy, all gas no brakes"


def test_snooze_pushes_all_clip_posts_far_out(tmp_path):
    # MOL-870: same-account multi-platform must get DISTINCT times (not one shared z) with gaps ≥
    # cadence floor (30m default). Second editable post shares account "a" so the batch spread applies.
    from fanops.studio.actions_schedule import SNOOZE_DAYS
    from fanops.timeutil import parse_iso

    cfg = Config(root=tmp_path)
    led = _seed(cfg)
    led.add_post(
        Post(
            id="p2",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.tiktok,
            caption="y",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=4)),
        )
    )
    # one imminent post on the same clip should be left alone
    led.add_post(
        Post(
            id="p_imm",
            parent_id="clip_1",
            account="c",
            account_id="3",
            platform=Platform.youtube,
            caption="t",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(minutes=2)),
        )
    )
    led.save()
    res = snooze_clip(cfg, "clip_1", now=NOW)
    assert res.ok is True and res.detail["count"] == 2  # p_edit + p2 (not p_imm)
    out = Ledger.load(cfg)
    horizon = NOW + timedelta(days=SNOOZE_DAYS)
    t_edit, t2 = parse_iso(out.posts["p_edit"].scheduled_time), parse_iso(out.posts["p2"].scheduled_time)
    assert t_edit != t2
    assert t_edit >= horizon and t2 >= horizon
    assert t_edit <= horizon + timedelta(hours=2) and t2 <= horizon + timedelta(hours=2)  # ≈ snooze horizon
    assert abs((t_edit - t2).total_seconds()) / 60.0 >= 30  # cadence floor
    assert out.posts["p_imm"].scheduled_time == _z(NOW + timedelta(minutes=2))  # untouched


# ---- M5.1: release a brand-risk-held clip back into the caption gate (UI twin of `fanops unhold`) ----
def _seed_held(cfg):
    _seed(cfg)
    led = Ledger.load(cfg)
    led.add_clip(
        Clip(
            id="clip_held",
            parent_id="mom_1",
            path="/h.mp4",
            aspect=Fmt.r9x16,
            state=ClipState.held,
            held=True,
            held_reason="brand risk: slur",
        )
    )
    led.save()


def test_release_held_clip_clears_hold(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_held(cfg)
    res = release_held_clip(cfg, "clip_held")
    assert res.ok is True and res.detail["state"] == "captions_requested"
    c = Ledger.load(cfg).clips["clip_held"]
    assert c.held is False and c.held_reason is None and c.state is ClipState.captions_requested


def test_release_unknown_clip_fails(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_held(cfg)
    res = release_held_clip(cfg, "nope")
    assert res.ok is False and "no such clip" in res.error


def test_release_non_held_clip_rejected_state_unchanged(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_held(cfg)  # clip_1 is queued, not held
    res = release_held_clip(cfg, "clip_1")
    assert res.ok is False and "not held" in res.error
    assert Ledger.load(cfg).clips["clip_1"].state is ClipState.queued  # a stray click never churns a live clip


def test_release_held_clip_preserves_existing_posts(tmp_path):
    # a clip held AFTER posts were generated: release re-runs the caption gate but does NOT purge the
    # existing posts (matches the CLI unhold) — they survive and re-surface in the editable bucket.
    cfg = Config(root=tmp_path)
    _seed_held(cfg)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p_held",
            parent_id="clip_held",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="C",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=5)),
        )
    )
    led.save()
    res = release_held_clip(cfg, "clip_held")
    assert res.ok is True
    out = Ledger.load(cfg)
    assert out.clips["clip_held"].state is ClipState.captions_requested
    assert out.posts["p_held"].state is PostState.queued and out.posts["p_held"].parent_id == "clip_held"


# ---- FIX 2: publish_now must not let a NON-auth exception from publish_post escape as a Flask 500 ----
def test_publish_now_non_auth_error_yields_ok_false_not_raise(tmp_path, monkeypatch, mocker):
    from fanops.studio.actions_publish import publish_now
    import json

    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    cfg = Config(root=tmp_path)
    _seed(cfg)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "a",
                        "account_id": "1",
                        "platforms": ["instagram"],
                        "status": "active",
                        "integrations": {"instagram": "1"},
                        "backends": {"instagram": "zernio"},
                    }
                ]
            }
        )
    )
    led = Ledger.load(cfg)
    cpath = cfg.clips / "clip_1.mp4"
    cfg.clips.mkdir(parents=True, exist_ok=True)
    cpath.write_bytes(b"V")
    led.clips["clip_1"] = led.clips["clip_1"].model_copy(update={"path": str(cpath)})
    led.posts["p_edit"] = led.posts["p_edit"].model_copy(update={"post_type": "post"})
    led.save()
    from tag_line_fakes import qualify_all

    qualify_all(cfg)  # U3: shippable, so the send itself raises (not the hold)

    class _R:
        def __init__(self, code, body=None, text=""):
            self.status_code = code
            self._b = body if body is not None else {}
            self.text = text

        def json(self):
            return self._b

    mocker.patch(
        "fanops.post.zernio.requests.get",
        return_value=_R(
            200,
            {
                "data": [{"id": "1", "platform": "instagram", "username": "ig"}],
                "pagination": {"nextCursor": None, "hasMore": False},
            },
        ),
    )
    mocker.patch("fanops.post.zernio.requests.post", side_effect=RuntimeError("media upload boom"))
    res = publish_now(cfg, "p_edit")
    assert res.ok is False  # surfaced cleanly, not a raise (500)
    assert Ledger.load(cfg).posts["p_edit"].state is not PostState.published


# ---- content-lifecycle Phase 4: cross-account reuse (crosspost_to_account / crosspost_all_to_account) ----
def _seed_xacct(cfg, *, accounts=None, ig_caption=True, window=(0.0, 7.0), aspects=(Fmt.r9x16,)):
    # source + moment + clip(s); accounts.json with the given accounts; an optional IG caption on the clip.
    import json

    accounts = accounts or [{"handle": "@b", "account_id": "ig_b", "platforms": ["instagram"], "status": "active"}]
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))
    cfg.clips.mkdir(parents=True, exist_ok=True)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
        led.add_moment(
            Moment(
                id="mom_1",
                parent_id="src_1",
                content_token="0-7",
                start=window[0],
                end=window[1],
                reason="r",
                state=MomentState.clipped,
            )
        )
        for i, asp in enumerate(aspects):
            cpath = cfg.clips / f"c{i}.mp4"
            cpath.write_bytes(b"\x00")  # real render file — #10 guard checks existence
            clip = Clip(id=f"clip_{i}", parent_id="mom_1", path=str(cpath), aspect=asp, state=ClipState.queued)
            if ig_caption and asp is Fmt.r9x16:
                clip.meta_captions = {"b/instagram": {"caption": "reuse me", "hashtags": ["#x"]}}
            led.add_clip(clip)


def test_crosspost_to_account_mints_awaiting(tmp_path):
    from fanops.studio.actions_crosspost import crosspost_to_account

    cfg = Config(root=tmp_path)
    _seed_xacct(cfg)
    r = crosspost_to_account(cfg, "clip_0", "b", "instagram", now=NOW)
    assert r.ok and r.detail["already_exists"] is False
    led = Ledger.load(cfg)
    p = led.posts[r.detail["post_id"]]
    assert p.state is PostState.awaiting_approval and p.scheduled_time is None
    assert p.account == "b" and p.account_id == "ig_b" and p.created_at
    assert led.clips["clip_0"].state is ClipState.queued  # clip state UNCHANGED (no pipeline re-open)


def test_crosspost_to_account_inherits_clip_batch_lineage(tmp_path):
    # AUDIT M2: a cross-account reuse post must inherit its clip's ingest-batch lineage (Source.batch_id), so
    # it groups + approves with its batched siblings. Born batch_id=None it showed in the ?batch= drill-in (the
    # Review card derives bid from a batched sibling) but approve_account(batch=Y) silently SKIPPED it. The
    # batch targets @a (NOT @b) — reuse fans freely; the post still belongs to the clip's source-batch lineage.
    from fanops.studio.actions_approve import approve_account
    from fanops.studio.actions_crosspost import crosspost_to_account
    from fanops.models import Batch
    import json

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {"accounts": [{"handle": "@b", "account_id": "ig_b", "platforms": ["instagram"], "status": "active"}]}
        )
    )
    cfg.clips.mkdir(parents=True, exist_ok=True)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/s.mp4", batch_id="batch_y"))
        led.add_batch(Batch(id="batch_y", name="launch", target_accounts=["a"]))
        led.add_moment(
            Moment(
                id="mom_1",
                parent_id="src_1",
                content_token="0-7",
                start=0,
                end=7,
                reason="r",
                state=MomentState.clipped,
            )
        )
        cpath = cfg.clips / "c0.mp4"
        cpath.write_bytes(b"\x00")
        led.add_clip(Clip(id="clip_0", parent_id="mom_1", path=str(cpath), aspect=Fmt.r9x16, state=ClipState.queued))
    r = crosspost_to_account(cfg, "clip_0", "b", "instagram", now=NOW)
    assert r.ok
    p = Ledger.load(cfg).posts[r.detail["post_id"]]
    assert p.batch_id == "batch_y"  # inherits the clip's source-batch lineage
    res = approve_account(cfg, "b", batch="batch_y", now=NOW)  # the batch-scoped approve now clears it...
    assert res.detail["approved"] == 1  # ...instead of silently under-approving
    assert Ledger.load(cfg).posts[r.detail["post_id"]].state is PostState.queued


def test_approve_moment_approves_all_channels_and_clips_of_one_moment(tmp_path):
    # Matrix 'approve row': one moment may span multiple clips (aspects) and multiple (handle×platform) channels.
    # approve_moment promotes EVERY awaiting post under that moment — and ONLY that moment — to queued.
    from fanops.studio.actions_approve import approve_moment
    import json

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"},
                    {"handle": "@b", "account_id": "2", "platforms": ["instagram", "tiktok"], "status": "active"},
                ]
            }
        )
    )
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src1", source_path="/s.mp4"))
        led.add_moment(
            Moment(
                id="m1", parent_id="src1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
            )
        )
        led.add_moment(
            Moment(
                id="m2",
                parent_id="src1",
                content_token="10-20",
                start=10,
                end=20,
                reason="r2",
                state=MomentState.clipped,
            )
        )
        led.add_clip(Clip(id="c1a", parent_id="m1", path="/c1a.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
        led.add_clip(
            Clip(id="c1b", parent_id="m1", path="/c1b.mp4", aspect=Fmt.r9x16, state=ClipState.queued)
        )  # 2nd clip, same moment
        led.add_clip(Clip(id="c2", parent_id="m2", path="/c2.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
        led.add_post(
            Post(
                id="p_a_ig",
                parent_id="c1a",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="A",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p_a_ig/",
            )
        )
        led.add_post(
            Post(
                id="p_b_ig",
                parent_id="c1a",
                account="b",
                account_id="2",
                platform=Platform.instagram,
                caption="B",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p_b_ig/",
            )
        )
        led.add_post(
            Post(
                id="p_b_tt",
                parent_id="c1b",
                account="b",
                account_id="2",
                platform=Platform.tiktok,
                caption="Bt",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p_b_tt/",
            )
        )  # 2nd clip of m1
        led.add_post(
            Post(
                id="p_a_done",
                parent_id="c1a",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="X",
                state=PostState.queued,
                public_url="https://www.instagram.com/p/p_a_done/",
            )
        )  # already approved → not re-counted
        led.add_post(
            Post(
                id="p_m2",
                parent_id="c2",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="M2",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p_m2/",
            )
        )  # other moment
    res = approve_moment(cfg, "m1", now=NOW)
    assert res.ok and res.detail["approved"] == 3 and res.detail["moment"] == "m1"
    led = Ledger.load(cfg)
    assert all(led.posts[pid].state is PostState.queued for pid in ("p_a_ig", "p_b_ig", "p_b_tt"))
    assert (
        led.posts["p_m2"].state is PostState.awaiting_approval
    )  # a DIFFERENT moment is never touched (source-implicit scope)


def test_approve_account_platform_scopes_to_one_channel(tmp_path):
    # Matrix 'approve column': a column is a (handle × platform) CHANNEL. approve_account(platform=...) must
    # clear ONLY that channel — @b's IG posts — and leave @b's TikTok column awaiting (else one click clears two columns).
    from fanops.studio.actions_approve import approve_account
    import json

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "@b", "account_id": "2", "platforms": ["instagram", "tiktok"], "status": "active"}
                ]
            }
        )
    )
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src1", source_path="/s.mp4"))
        led.add_moment(
            Moment(
                id="m1", parent_id="src1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
            )
        )
        led.add_clip(Clip(id="c1", parent_id="m1", path="/c1.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
        led.add_post(
            Post(
                id="p_ig",
                parent_id="c1",
                account="b",
                account_id="2",
                platform=Platform.instagram,
                caption="ig",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p_ig/",
            )
        )
        led.add_post(
            Post(
                id="p_tt",
                parent_id="c1",
                account="b",
                account_id="2",
                platform=Platform.tiktok,
                caption="tt",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p_tt/",
            )
        )
    res = approve_account(cfg, "b", platform="instagram", source="src1", now=NOW)
    assert res.ok and res.detail["approved"] == 1 and res.detail["platform"] == "instagram"
    led = Ledger.load(cfg)
    assert led.posts["p_ig"].state is PostState.queued  # the IG channel cleared...
    assert led.posts["p_tt"].state is PostState.awaiting_approval  # ...the TikTok channel untouched


def test_approve_account_no_platform_is_byte_identical(tmp_path):
    # platform=None (the default) keeps the legacy whole-account behavior — both channels approve.
    from fanops.studio.actions_approve import approve_account
    import json

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "@b", "account_id": "2", "platforms": ["instagram", "tiktok"], "status": "active"}
                ]
            }
        )
    )
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src1", source_path="/s.mp4"))
        led.add_moment(
            Moment(
                id="m1", parent_id="src1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
            )
        )
        led.add_clip(Clip(id="c1", parent_id="m1", path="/c1.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
        led.add_post(
            Post(
                id="p_ig",
                parent_id="c1",
                account="b",
                account_id="2",
                platform=Platform.instagram,
                caption="ig",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p_ig/",
            )
        )
        led.add_post(
            Post(
                id="p_tt",
                parent_id="c1",
                account="b",
                account_id="2",
                platform=Platform.tiktok,
                caption="tt",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p_tt/",
            )
        )
    res = approve_account(cfg, "b", source="src1", now=NOW)
    assert res.ok and res.detail["approved"] == 2


def test_approve_moment_unknown_is_clean_noop(tmp_path):
    # An unknown/dangling moment id matches no clip → no post → idempotent no-op, never a 500.
    from fanops.studio.actions_approve import approve_moment

    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src1", source_path="/s.mp4"))
    res = approve_moment(cfg, "nope", now=NOW)
    assert res.ok and res.detail["approved"] == 0


def test_crosspost_to_account_no_collision_and_already_exists(tmp_path):
    from fanops.studio.actions_crosspost import crosspost_to_account

    cfg = Config(root=tmp_path)
    _seed_xacct(
        cfg,
        accounts=[
            {"handle": "@b", "account_id": "ig_b", "platforms": ["instagram"], "status": "active"},
            {"handle": "@c", "account_id": "ig_c", "platforms": ["instagram"], "status": "active"},
        ],
    )
    id_b = crosspost_to_account(cfg, "clip_0", "b", "instagram", now=NOW).detail["post_id"]
    id_c = crosspost_to_account(cfg, "clip_0", "c", "instagram", now=NOW).detail["post_id"]
    assert id_b != id_c  # distinct surface -> distinct content-addressed id
    n_before = len(Ledger.load(cfg).posts)
    r2 = crosspost_to_account(cfg, "clip_0", "b", "instagram", now=NOW)  # re-mint to B
    assert r2.ok and r2.detail["already_exists"] is True and r2.detail["post_id"] == id_b
    assert len(Ledger.load(cfg).posts) == n_before  # no duplicate (setdefault + honest report)


def test_crosspost_to_account_repost_freely(tmp_path):
    # a clip already posted to @a can ALSO post to @b — no "already posted to N accounts" guard, no supersede.
    from fanops.studio.actions_crosspost import crosspost_to_account
    import json

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {"accounts": [{"handle": "@b", "account_id": "ig_b", "platforms": ["instagram"], "status": "active"}]}
        )
    )
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/s.mp4"))
        led.add_moment(
            Moment(
                id="mom_1",
                parent_id="src_1",
                content_token="0-7",
                start=0,
                end=7,
                reason="r",
                state=MomentState.clipped,
            )
        )
        cfg.clips.mkdir(parents=True, exist_ok=True)
        cpath = cfg.clips / "c.mp4"
        cpath.write_bytes(b"\x00")  # real render file — #10 guard checks existence
        c = Clip(id="clip_0", parent_id="mom_1", path=str(cpath), aspect=Fmt.r9x16, state=ClipState.queued)
        c.meta_captions = {"b/instagram": {"caption": "x", "hashtags": []}}
        led.add_clip(c)
        led.add_post(
            Post(
                id="p_a",
                parent_id="clip_0",
                account="a",
                account_id="ig_a",
                platform=Platform.instagram,
                caption="on A",
                state=PostState.published,
                public_url="https://www.instagram.com/p/p_a/",
            )
        )
    r = crosspost_to_account(cfg, "clip_0", "b", "instagram", now=NOW)
    assert r.ok and r.detail["already_exists"] is False  # the A post does NOT block fanning to B
    assert Ledger.load(cfg).posts["p_a"].state is PostState.published  # A untouched (no supersede)


def test_crosspost_to_account_caption_fallback(tmp_path):
    # no per-surface caption -> EMPTY caption + empty hashtags (operator edits in Review), NOT a skip.
    from fanops.studio.actions_crosspost import crosspost_to_account

    cfg = Config(root=tmp_path)
    _seed_xacct(cfg, ig_caption=False)
    r = crosspost_to_account(cfg, "clip_0", "b", "instagram", now=NOW)
    assert r.ok and r.detail["already_exists"] is False
    p = Ledger.load(cfg).posts[r.detail["post_id"]]
    assert p.caption == "" and p.hashtags == []  # minted with an empty caption, not dropped


def test_crosspost_to_account_rejects_over_cap(tmp_path):
    # a clip whose moment window exceeds the platform cap (IG 90s) -> clean ok=False, no post minted.
    from fanops.studio.actions_crosspost import crosspost_to_account

    cfg = Config(root=tmp_path)
    _seed_xacct(cfg, window=(0.0, 120.0))  # 120s > IG 90s
    r = crosspost_to_account(cfg, "clip_0", "b", "instagram", now=NOW)
    assert not r.ok and "exceeds" in (r.error or "")
    assert not Ledger.load(cfg).posts  # nothing minted


def test_crosspost_to_account_aspect_correct(tmp_path):
    # cross-post to a 16:9 surface (twitter) when both a 9:16 and a 16:9 render exist -> the minted post
    # binds the 16:9 clip + aspect (via _clip_for_aspect), NOT the 9:16 input. No render needed (16:9
    # reusable). (youtube is now 9:16 Shorts; twitter is the surviving 16:9 surface for this case.)
    from fanops.studio.actions_crosspost import crosspost_to_account

    cfg = Config(root=tmp_path)
    _seed_xacct(
        cfg,
        accounts=[{"handle": "@b", "account_id": "tw_b", "platforms": ["twitter"], "status": "active"}],
        ig_caption=False,
        window=(0.0, 30.0),
        aspects=(Fmt.r9x16, Fmt.r16x9),
    )
    r = crosspost_to_account(cfg, "clip_0", "b", "twitter", now=NOW)  # clip_0 is the 9:16; twitter wants 16:9
    assert r.ok
    p = Ledger.load(cfg).posts[r.detail["post_id"]]
    assert p.aspect is Fmt.r16x9 and p.parent_id == "clip_1"  # bound the 16:9 render, not the 9:16 input


def test_crosspost_to_account_rejects_unknown_surface_platform_and_held(tmp_path):
    from fanops.studio.actions_crosspost import crosspost_to_account

    cfg = Config(root=tmp_path)
    _seed_xacct(cfg)
    # unknown platform string
    assert not crosspost_to_account(cfg, "clip_0", "b", "myspace", now=NOW).ok
    # unknown (account, platform) surface
    r = crosspost_to_account(cfg, "clip_0", "nope", "instagram", now=NOW)
    assert not r.ok and "no active surface" in (r.error or "")
    # missing clip
    assert not crosspost_to_account(cfg, "clip_missing", "b", "instagram", now=NOW).ok
    # held clip
    with Ledger.transaction(cfg) as led:
        led.clips["clip_0"] = led.clips["clip_0"].model_copy(update={"held": True})
    assert not crosspost_to_account(cfg, "clip_0", "b", "instagram", now=NOW).ok


def test_crosspost_all_to_account_bulk(tmp_path):
    # three clips posted to A -> three minted on B; a re-run reports already_exists; empty source -> failure.
    from fanops.studio.actions_crosspost import crosspost_all_to_account
    import json

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {"accounts": [{"handle": "@b", "account_id": "ig_b", "platforms": ["instagram"], "status": "active"}]}
        )
    )
    cfg.clips.mkdir(parents=True, exist_ok=True)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/s.mp4"))
        for i in range(3):  # 3 distinct moments -> 3 distinct target clips
            led.add_moment(
                Moment(
                    id=f"mom_{i}",
                    parent_id="src_1",
                    content_token=f"{i}",
                    start=i,
                    end=i + 5,
                    reason="r",
                    state=MomentState.clipped,
                )
            )
            cpath = cfg.clips / f"c{i}.mp4"
            cpath.write_bytes(b"\x00")  # real render file — #10 guard checks existence
            c = Clip(id=f"clip_{i}", parent_id=f"mom_{i}", path=str(cpath), aspect=Fmt.r9x16, state=ClipState.queued)
            c.meta_captions = {"b/instagram": {"caption": f"c{i}", "hashtags": []}}
            led.add_clip(c)
            led.add_post(
                Post(
                    id=f"p_a{i}",
                    parent_id=f"clip_{i}",
                    account="a",
                    account_id="ig_a",
                    platform=Platform.instagram,
                    caption="on A",
                    state=PostState.published,
                    public_url="https://www.instagram.com/p/ig_a/",
                )
            )
    r = crosspost_all_to_account(cfg, "a", "b", "instagram", now=NOW)
    assert r.ok and r.detail["minted"] == 3 and r.detail["already_exists"] == 0
    r2 = crosspost_all_to_account(cfg, "a", "b", "instagram", now=NOW)  # idempotent
    assert r2.ok and r2.detail["minted"] == 0 and r2.detail["already_exists"] == 3
    r3 = crosspost_all_to_account(cfg, "nobody", "b", "instagram", now=NOW)
    assert not r3.ok  # empty source -> clean failure


def test_crosspost_refuses_when_render_file_missing(tmp_path):
    # #10: a reused clip whose .mp4 was gc-swept (retired/analyzed sweep) still passes the STATE check,
    # so without a guard a post is minted on a missing file and fails only later AT PUBLISH. Refuse at mint.
    import os
    from fanops.studio.actions_crosspost import crosspost_to_account

    cfg = Config(root=tmp_path)
    _seed_xacct(cfg)
    os.remove(Ledger.load(cfg).clips["clip_0"].path)  # simulate the gc sweep (#10 trigger)
    r = crosspost_to_account(cfg, "clip_0", "b", "instagram", now=NOW)
    assert not r.ok and "render missing" in (r.error or "")
    assert not Ledger.load(cfg).posts  # nothing minted (would have died at publish)


def test_crosspost_all_skips_missing_render_files(tmp_path):
    # #10 bulk: a missing render counts as a clean skip, never a mint. minted==0, skipped>0, ok False.
    import json
    from fanops.studio.actions_crosspost import crosspost_all_to_account

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {"accounts": [{"handle": "@b", "account_id": "ig_b", "platforms": ["instagram"], "status": "active"}]}
        )
    )
    cfg.clips.mkdir(parents=True, exist_ok=True)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/s.mp4"))
        for i in range(2):
            led.add_moment(
                Moment(
                    id=f"mom_{i}",
                    parent_id="src_1",
                    content_token=f"{i}",
                    start=i,
                    end=i + 5,
                    reason="r",
                    state=MomentState.clipped,
                )
            )
            led.add_clip(
                Clip(
                    id=f"clip_{i}",
                    parent_id=f"mom_{i}",
                    path=str(cfg.clips / f"gone_{i}.mp4"),
                    aspect=Fmt.r9x16,
                    state=ClipState.queued,
                )
            )  # path never written
            led.add_post(
                Post(
                    id=f"p_a{i}",
                    parent_id=f"clip_{i}",
                    account="a",
                    account_id="ig_a",
                    platform=Platform.instagram,
                    caption="A",
                    state=PostState.published,
                    public_url="https://www.instagram.com/p/ig_a/",
                )
            )
    r = crosspost_all_to_account(cfg, "a", "b", "instagram", now=NOW)
    assert not r.ok and r.detail["minted"] == 0 and r.detail["skipped"] == 2


def test_crosspost_common_path_never_renders(tmp_path, monkeypatch):
    # #6: when a present same-aspect render exists, crosspost must NOT invoke ffmpeg at all (neither in the
    # warm nor under the lock). Capture subprocess.run at the OS edge — ffmpeg must not appear.
    import subprocess
    from fanops.studio.actions_crosspost import crosspost_to_account

    cfg = Config(root=tmp_path)
    _seed_xacct(cfg)  # clip_0 9:16 file present; IG wants 9:16 -> reuse
    bins = []
    real = subprocess.run

    def fake(cmd, **kw):
        if cmd:
            bins.append(str(cmd[0]))
        return real(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", fake)
    r = crosspost_to_account(cfg, "clip_0", "b", "instagram", now=NOW)
    assert r.ok and r.detail["already_exists"] is False
    assert "ffmpeg" not in bins


# dryrun-boundary M3: test_publish_now_live_dryrun_url_rejected DELETED. It pinned the "LIVE publish
# accidentally produced a dryrun:// url -> reject" guard, which M3 removed — post-boundary nothing writes
# a dryrun:// url and a dryrun provider is boundary-skipped before _publish_one, so a published row with
# a dryrun:// url is unconstructable. The guarded-against state can no longer exist.


# ---- Sprint 1: recover_posts (failed-tab bulk recovery) ----
def _fail_post(pid, reason, *, kind=None):
    return Post(
        id=pid,
        parent_id="clip_1",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="x",
        state=PostState.failed,
        error_reason=reason,
        error_kind=kind,
    )


def _live_lineage(led):
    """Give `clip_1` the moment/source rows it always named but never had. `Ledger.is_suppressed` (T3.1)
    fails CLOSED, so a post whose parent clip row is MISSING now reads as suppressed and the re-arm verbs
    refuse it — these fixtures were asserting recovery against a ledger shape production prevents
    (`_delete_moment_cascade` never pops a clip while a protected post hangs off it). Assertions unchanged."""
    led.add_source(Source(id="src_1", source_path="/v.mp4", duration=10.0))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/clip_1.mp4", aspect=Fmt.r9x16, state=ClipState.captioned))


def test_recover_posts_retry_requeues_retryable(tmp_path):
    from fanops.studio.actions_recover import recover_posts

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _live_lineage(led)
    led.add_post(_fail_post("ok", "zernio 429", kind=ErrorKind.rate_limit))
    led.posts["ok"].submission_id = "old_sub"
    big = _fail_post("big", "zernio 413", kind=ErrorKind.oversize)
    big.platform = Platform.tiktok
    led.add_post(big)
    led.save()
    res = recover_posts(cfg, ["ok", "big"], action="retry", reason="studio_retry")
    assert res.ok
    led2 = Ledger.load(cfg)
    assert led2.posts["ok"].state is PostState.queued
    assert led2.posts["ok"].submission_id is None and led2.posts["ok"].error_reason is None
    assert led2.posts["big"].state is PostState.failed
    assert res.detail["retried"] == 1 and res.detail["skipped"] == 1


def test_recover_posts_retry_dedupes_duplicate_ids(tmp_path):
    from fanops.studio.actions_recover import recover_posts

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _live_lineage(led)
    for pid in ("a", "b", "c"):
        led.add_post(_fail_post(pid, "zernio 429", kind=ErrorKind.rate_limit))
    led.save()
    dupes = ["a", "b", "c", "a", "b", "c"]
    res = recover_posts(cfg, dupes, action="retry", reason="studio_retry")
    assert res.ok
    led2 = Ledger.load(cfg)
    for pid in ("a", "b", "c"):
        assert led2.posts[pid].state is PostState.queued
    assert res.detail["retried"] == 3 and res.detail["skipped"] == 0


def test_recover_posts_retry_lands_a_schedule_when_timeless(tmp_path):
    # timeless-queued: recover_posts (retry) set queued but never guaranteed scheduled_time. A recovered post
    # whose scheduled_time was cleared/corrupt lands in queued but TIMELESS -> _due_or_fail parks it forever
    # (silent, invisible in the UI). The recovery must land a strictly-future time so it publishes on the lead
    # cycle instead of never.
    from fanops.studio.actions_recover import recover_posts
    from fanops.timeutil import parse_iso

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _live_lineage(led)
    p = _fail_post("t", "zernio 429", kind=ErrorKind.rate_limit)
    p.scheduled_time = None
    led.add_post(p)  # a TIMELESS failed post
    led.save()
    res = recover_posts(cfg, ["t"], action="retry", reason="studio_retry")
    assert res.ok
    p2 = Ledger.load(cfg).posts["t"]
    assert p2.state is PostState.queued
    assert p2.scheduled_time  # NOT timeless -> the daemon publishes it, never parks it forever
    assert parse_iso(p2.scheduled_time) is not None  # ...a valid ISO time the scheduler can act on


def test_recover_posts_discard_terminal(tmp_path):
    from fanops.studio.actions_recover import recover_posts

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _live_lineage(led)
    led.add_post(_fail_post("gone", "zernio 413", kind=ErrorKind.oversize))
    led.save()
    res = recover_posts(cfg, ["gone"], action="discard", reason="oversize discard")
    assert res.ok
    assert Ledger.load(cfg).posts["gone"].state is PostState.rejected


def test_recover_posts_bad_payload_strips_post_media_urls(tmp_path):
    from fanops.studio.actions_recover import recover_posts

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _live_lineage(led)
    stale_clip = "https://cdn.example.com/stale-clip.mp4"
    led.clips["clip_1"] = led.clips["clip_1"].model_copy(update={"media_url": stale_clip})
    p = _fail_post("bad", "zernio 400 bad media url", kind=ErrorKind.bad_payload)
    p.media_urls = ["https://cdn.example.com/stale-post.mp4", "file:///local/clip.mp4"]
    led.add_post(p)
    led.save()
    res = recover_posts(cfg, ["bad"], action="retry", reason="studio_retry")
    assert res.ok and res.detail["retried"] == 1
    led2 = Ledger.load(cfg)
    assert led2.posts["bad"].state is PostState.queued
    assert led2.posts["bad"].media_urls == ["file:///local/clip.mp4"]
    assert led2.clips["clip_1"].media_url == stale_clip  # clip cache healed on next publish finalize


def test_recover_posts_review_clears_publish_fields(tmp_path):
    from fanops.studio.actions_recover import recover_posts

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _live_lineage(led)
    p = _fail_post("back", "zernio 429", kind=ErrorKind.rate_limit)
    p.public_url = "https://example.com/x"
    p.scheduled_time = _z(NOW + timedelta(hours=1))
    led.add_post(p)
    led.save()
    res = recover_posts(cfg, ["back"], action="review", reason="oversize re-render")
    assert res.ok
    q = Ledger.load(cfg).posts["back"]
    assert q.state is PostState.awaiting_approval
    assert q.public_url == "" and q.scheduled_time is None


def test_retry_oversize_failures_requeues_when_shrink_ok(tmp_path, monkeypatch):
    from fanops.studio.actions_recover import retry_oversize_failures
    from fanops.accounts import add_account, set_backend

    monkeypatch.setenv("FANOPS_ZERNIO_MAX_UPLOAD_MB", "4")
    cfg = Config(root=tmp_path)
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    led = Ledger.load(cfg)
    _live_lineage(led)
    vid = tmp_path / "big.mp4"
    vid.write_bytes(b"Z" * 100)  # under the 4 MB cap — real apply_shrink_to_post is a no-op True
    led.add_post(
        Post(
            id="big",
            parent_id="clip_1",
            account="tt",
            account_id="z1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.failed,
            error_reason="zernio upload 413 entity too large",
            error_kind=ErrorKind.oversize,
            media_urls=[f"file://{vid}"],
        )
    )
    led.save()
    res = retry_oversize_failures(cfg)
    assert res.ok and res.detail["retried"] == 1
    p = Ledger.load(cfg).posts["big"]
    assert p.state is PostState.queued and p.error_reason is None and p.submission_id is None


def test_retry_oversize_skips_when_shrink_fails(tmp_path, monkeypatch):
    from fanops.studio.actions_recover import retry_oversize_failures
    from fanops.accounts import add_account, set_backend

    monkeypatch.setenv("FANOPS_ZERNIO_MAX_UPLOAD_MB", "4")
    cfg = Config(root=tmp_path)
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    led = Ledger.load(cfg)
    _live_lineage(led)
    vid = tmp_path / "big.mp4"
    vid.write_bytes(b"Z" * (5 * 1024 * 1024))  # over cap; no ffmpeg in unit CI → shrink fail-open, still oversize
    led.add_post(
        Post(
            id="big",
            parent_id="clip_1",
            account="tt",
            account_id="z1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.failed,
            error_reason="zernio 413",
            error_kind=ErrorKind.oversize,
            media_urls=[f"file://{vid}"],
        )
    )
    led.save()
    res = retry_oversize_failures(cfg)
    assert res.ok and res.detail["retried"] == 0 and res.detail["skipped"] == 1
    assert Ledger.load(cfg).posts["big"].state is PostState.failed


# ---- MOL-726: the schedule-shift `hours` value is validated BEFORE the lock ------------------------
# `timedelta(hours=hours)` used to run OUTSIDE shift_account_schedule's try, so `nan` (ValueError),
# `±inf`/`1e400` and a big finite value like `1e18` (OverflowError) raised straight out of the action
# and 500'd `/schedule/shift/<handle>`; unparseable text was coerced to 0.0 and reported OK.
def _seed_shift(cfg):
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_s", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_s", parent_id="src_s", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="clip_s", parent_id="mom_s", path="/c.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
    led.add_post(
        Post(
            id="p_a1",
            parent_id="clip_s",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="A1",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=3)),
        )
    )
    led.add_post(
        Post(
            id="p_a2",
            parent_id="clip_s",
            account="a",
            account_id="1",
            platform=Platform.tiktok,
            caption="A2",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=7)),
        )
    )
    led.add_post(
        Post(
            id="p_a_wait",
            parent_id="clip_s",
            account="a",
            account_id="1",
            platform=Platform.youtube,
            caption="AW",
            state=PostState.awaiting_approval,
            scheduled_time=_z(NOW + timedelta(hours=5)),
        )
    )
    led.add_post(
        Post(
            id="p_b1",
            parent_id="clip_s",
            account="b",
            account_id="2",
            platform=Platform.instagram,
            caption="B1",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=4)),
        )
    )
    led.save()
    return led


def _times(cfg):
    return {k: v.scheduled_time for k, v in Ledger.load(cfg).posts.items()}


@pytest.mark.parametrize(
    "bad",
    ["nan", "inf", "-inf", "1e400", "1e18", "banana", "", "  ", float("nan"), float("inf"), float("-inf"), 1e18, None],
)
def test_shift_account_schedule_rejects_unrepresentable_hours(tmp_path, bad):
    from fanops.studio.actions_schedule import shift_account_schedule

    cfg = Config(root=tmp_path)
    _seed_shift(cfg)
    before = _times(cfg)
    res = shift_account_schedule(cfg, "a", bad, now=NOW)
    assert res.ok is False and res.error and res.error.startswith("bad shift")
    assert _times(cfg) == before  # rejected before mutation — schedule semantically unchanged


def test_shift_account_schedule_rejects_before_the_handle_noop(tmp_path):
    # bad hours loses to nothing: even the empty-handle no-op branch must not report OK on garbage.
    from fanops.studio.actions_schedule import shift_account_schedule

    res = shift_account_schedule(Config(root=tmp_path), "", "nan", now=NOW)
    assert res.ok is False and res.error.startswith("bad shift")


def test_shift_account_schedule_positive_preserves_spacing_and_scope(tmp_path):
    from fanops.studio.actions_schedule import shift_account_schedule

    cfg = Config(root=tmp_path)
    _seed_shift(cfg)
    res = shift_account_schedule(cfg, "a", "5", now=NOW)  # raw form string, +5h
    assert res.ok is True and res.detail == {"shifted": 2, "handle": "a", "hours": 5.0}
    out = _times(cfg)
    assert out["p_a1"] == _z(NOW + timedelta(hours=8))
    assert out["p_a2"] == _z(NOW + timedelta(hours=12))  # 4h gap preserved
    assert out["p_a_wait"] == _z(NOW + timedelta(hours=5))  # awaiting_approval untouched (state scope)
    assert out["p_b1"] == _z(NOW + timedelta(hours=4))  # other account untouched (account scope)


def test_shift_account_schedule_negative_preserves_spacing_and_scope(tmp_path):
    from fanops.studio.actions_schedule import shift_account_schedule

    cfg = Config(root=tmp_path)
    _seed_shift(cfg)
    res = shift_account_schedule(cfg, "a", -2.5, now=NOW)
    assert res.ok is True and res.detail == {"shifted": 2, "handle": "a", "hours": -2.5}
    out = _times(cfg)
    assert out["p_a1"] == _z(NOW + timedelta(hours=0.5))
    assert out["p_a2"] == _z(NOW + timedelta(hours=4.5))  # 4h gap preserved
    assert out["p_a_wait"] == _z(NOW + timedelta(hours=5)) and out["p_b1"] == _z(NOW + timedelta(hours=4))


def test_shift_account_schedule_bound_is_the_timedelta_range_not_a_constant(tmp_path):
    # The representable edge is the CONSTRUCTOR's, not `timedelta.max.total_seconds()/3600` — that exact
    # value still raises, so a derived-constant bound would have re-admitted the 500 at the boundary.
    from fanops.studio.actions_schedule import shift_account_schedule

    edge = timedelta.max.total_seconds() / 3600
    with pytest.raises(OverflowError):
        timedelta(hours=edge)
    cfg = Config(root=tmp_path)
    _seed_shift(cfg)
    assert shift_account_schedule(cfg, "a", edge, now=NOW).ok is False
    assert shift_account_schedule(cfg, "a", -edge, now=NOW).ok is False
    assert timedelta(hours=edge * (1 - 1e-15))  # just inside: still constructible
