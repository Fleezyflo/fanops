# tests/test_ledger_wipe.py — ledger-rebuild M4 (MOL-32/33): the fall-away of unbacked rows.
# MACHINERY ONLY — never executed against live 00_control here (tmp-path fixtures only). Two pieces:
#   MOL-32: a mandatory pre-wipe ledger.sqlite SNAPSHOT that is VERIFIED restorable (write -> corrupt ->
#           restore -> byte-identical), and the wipe REFUSES to run without it.
#   MOL-33: the transitive-complement SELECTOR + per-entity disposition. Keep-guard keys on POST STATE
#           (analyzed/has-history), NEVER live-match. Remove ONLY rows whose entire descendant closure
#           contains NO kept post; the kept posts' ancestor chain (clips/moments/source) + their renders
#           survive. _delete_moment_cascade / _PROTECTED_POST_STATES stay byte-identical (asserted).
import pytest
from fanops.config import Config
from fanops.ledger import Ledger
from fanops import ledger_wipe
from fanops.models import (
    Source,
    Moment,
    Clip,
    Post,
    Render,
    StitchPlan,
    StitchState,
    Platform,
    PostState,
    ClipState,
    RenderState,
    LIFT_SCORE,
)


def _live_shaped(cfg):
    """A ledger mirroring the live shape: ONE source, a kept analyzed post + never-shipped awaiting rows
    that SHARE the source but hang off DIFFERENT moments/clips, plus a never-shipped subtree that is
    ENTIRELY unbacked. The kept post's ancestor chain must survive; the fully-unbacked subtree falls away."""
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/v.mp4"))
        # --- KEPT subtree: analyzed post with history (this is the "backed" one) ---
        led.add_moment(Moment(id="m_keep", parent_id="s1", content_token="K", start=0, end=3, reason="k"))
        led.add_clip(Clip(id="c_keep", parent_id="m_keep", path="/c_keep.mp4", state=ClipState.analyzed))
        led.add_render(
            Render(
                id="r_keep",
                clip_id="c_keep",
                account="a",
                surface_key="instagram",
                path="/r_keep.mp4",
                state=RenderState.analyzed,
                source_id="s1",
            )
        )
        led.add_post(
            Post(
                id="p_keep",
                parent_id="c_keep",
                account="a",
                account_id="ig1",
                platform=Platform.instagram,
                caption="kept",
                state=PostState.analyzed,
                public_url="https://ig/reel/keep/",
                metrics={LIFT_SCORE: 0.5, "reach": 900},
            )
        )
        # --- UNBACKED subtree: awaiting_approval never-shipped, off a DIFFERENT moment/clip ---
        led.add_moment(Moment(id="m_drop", parent_id="s1", content_token="D", start=4, end=7, reason="d"))
        led.add_clip(Clip(id="c_drop", parent_id="m_drop", path="/c_drop.mp4", state=ClipState.rendered))
        led.add_render(
            Render(
                id="r_drop",
                clip_id="c_drop",
                account="a",
                surface_key="instagram",
                path="/r_drop.mp4",
                state=RenderState.rendered,
                source_id="s1",
            )
        )
        led.add_post(
            Post(
                id="p_drop",
                parent_id="c_drop",
                account="a",
                account_id="ig1",
                platform=Platform.instagram,
                caption="never",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p_drop/",
            )
        )
        # entity-graph refs on the UNBACKED subtree (must be swept):
        led.add_stitch_plan(StitchPlan(id="st_drop", clip_id="c_drop", strategy_key="k", state=StitchState.suggested))
        led.tag_log["a|c_drop"] = "2026-06-01T00:00:00Z"
        # entity-graph refs on the KEPT subtree (must SURVIVE):
        led.tag_log["a|c_keep"] = "2026-06-02T00:00:00Z"
    return Ledger.load(cfg)


# ---- MOL-33: the transitive-complement selector ----
def test_wipe_set_removes_only_unbacked_closure(tmp_path):
    led = _live_shaped(Config(root=tmp_path))
    plan = ledger_wipe.compute_wipe_set(led)
    assert plan.post_ids == {"p_drop"}  # only the never-shipped post
    assert plan.moment_ids == {"m_drop"}  # only the moment whose closure has no kept post
    assert plan.clip_ids == {"c_drop"}
    assert plan.render_ids == {"r_drop"}


def test_wipe_keeps_analyzed_post_ancestor_chain(tmp_path):
    # THE guarantee: the kept post + its clip + its moment + the source + its render ALL survive.
    led = _live_shaped(Config(root=tmp_path))
    plan = ledger_wipe.compute_wipe_set(led)
    for kept in ("p_keep",):
        assert kept not in plan.post_ids
    assert "m_keep" not in plan.moment_ids and "c_keep" not in plan.clip_ids
    assert "r_keep" not in plan.render_ids
    assert "s1" not in plan.source_ids  # the source stays (a kept post descends from it)


def test_wipe_keep_guard_keys_on_state_not_live_match(tmp_path):
    # A published/analyzed post with NO permalink match (single-credential probe can't see it) is STILL
    # kept — the guard keys on POST STATE, never on a live-match. This is the credential-scope invariant.
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/v.mp4"))
        led.add_moment(Moment(id="m1", parent_id="s1", content_token="A", start=0, end=2, reason="a"))
        led.add_clip(Clip(id="c1", parent_id="m1", path="/c1.mp4", state=ClipState.analyzed))
        # analyzed, but public_url is a foreign handle IG can't return under the single credential:
        led.add_post(
            Post(
                id="p_foreign",
                parent_id="c1",
                account="other",
                account_id="ig9",
                platform=Platform.instagram,
                caption="shipped elsewhere",
                state=PostState.analyzed,
                public_url="https://ig/reel/foreign/",
                metrics={LIFT_SCORE: 0.3},
            )
        )
    plan = ledger_wipe.compute_wipe_set(Ledger.load(cfg))
    assert "p_foreign" not in plan.post_ids  # kept on STATE, though unmatchable by the probe
    assert plan.post_ids == set()  # nothing removed — it's all backed history
    with Ledger.transaction(cfg) as led:
        led.add_post(
            Post(
                id="p_published",
                parent_id="c1",
                account="other",
                account_id="ig9",
                platform=Platform.instagram,
                caption="live no metrics yet",
                state=PostState.published,
                public_url="https://ig/reel/live/",
                metrics={},
            )
        )
    plan = ledger_wipe.compute_wipe_set(Ledger.load(cfg))
    assert "p_published" not in plan.post_ids  # live state kept even with empty metrics


def test_wipe_removes_batches_stitch_in_closure(tmp_path):
    led = _live_shaped(Config(root=tmp_path))
    plan = ledger_wipe.compute_wipe_set(led)
    assert "st_drop" in plan.stitch_plan_ids
    assert "a|c_drop" in plan.tag_log_keys and "a|c_keep" not in plan.tag_log_keys


def test_wipe_source_removed_only_when_no_kept_descendant(tmp_path):
    # A source with ONLY never-shipped rows is fully unbacked -> the source falls away too.
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s_dead", source_path="/dead.mp4"))
        led.add_moment(Moment(id="m", parent_id="s_dead", content_token="X", start=0, end=1, reason="x"))
        led.add_clip(Clip(id="c", parent_id="m", path="/c.mp4", state=ClipState.rendered))
        led.add_post(
            Post(
                id="p",
                parent_id="c",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p/",
            )
        )
    plan = ledger_wipe.compute_wipe_set(Ledger.load(cfg))
    assert plan.source_ids == {"s_dead"}


def test_preview_counts_match_plan(tmp_path):
    led = _live_shaped(Config(root=tmp_path))
    prev = ledger_wipe.wipe_preview(led)
    assert prev["counts"]["posts"] == 1 and prev["counts"]["moments"] == 1
    assert prev["counts"]["clips"] == 1 and prev["counts"]["renders"] == 1
    assert set(prev["post_ids"]) == {"p_drop"}
    assert prev["kept_posts"] == 1  # the analyzed post is reported as kept


# ---- MOL-32: snapshot + verified restore ----
def test_snapshot_written_and_restorable(tmp_path):
    cfg = Config(root=tmp_path)
    _live_shaped(cfg)
    original_doc = Ledger.load(cfg)._to_doc()
    snap = Ledger.snapshot(cfg)
    assert snap.exists()
    cfg.ledger_path.write_bytes(b"CORRUPT")
    Ledger.restore_snapshot(cfg, snap)
    assert Ledger.load(cfg)._to_doc() == original_doc


def test_snapshot_verify_restorable_catches_bad_snapshot(tmp_path):
    cfg = Config(root=tmp_path)
    _live_shaped(cfg)
    # a snapshot that doesn't load must be detected as NOT verified-restorable
    assert ledger_wipe.snapshot_is_restorable(cfg.ledger_path, cfg) is True
    bad = tmp_path / "bad.sqlite"
    bad.write_bytes(b"not a db")
    assert ledger_wipe.snapshot_is_restorable(bad, cfg) is False
    legacy = tmp_path / "legacy.json"
    legacy.write_text('{"schema_version": 11, "posts": {}}')
    assert ledger_wipe.snapshot_is_restorable(legacy, cfg) is False


def test_execute_wipe_refuses_json_snapshot(tmp_path):
    cfg = Config(root=tmp_path)
    _live_shaped(cfg)
    legacy = tmp_path / "legacy.json"
    legacy.write_text('{"schema_version": 11, "posts": {}}')
    with pytest.raises(ledger_wipe.SnapshotRequired):
        ledger_wipe.execute_wipe(cfg, confirmed=True, snapshot_path=legacy)


# ---- MOL-75: same-second snapshots must not clobber the pre-wipe rollback point ----
def test_two_same_second_snapshots_yield_two_distinct_surviving_files(tmp_path):
    # A UI double-click / fast retry inside confirm_wipe calls Ledger.snapshot(cfg) twice within the
    # SAME wall-clock second. The first (pristine, pre-wipe) image must NOT be silently overwritten:
    # both paths distinct, both files survive, each with its own content, each verified-restorable.
    from datetime import datetime, timezone

    cfg = Config(root=tmp_path)
    _live_shaped(cfg)
    fixed = datetime(2026, 7, 3, 12, 0, 0, tzinfo=timezone.utc)  # identical second for both calls

    snap1 = Ledger.snapshot(cfg, now=fixed)
    first_image = snap1.read_bytes()
    # mutate the live ledger between the two snapshots so a clobber would be detectable as content-loss
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s_between", source_path="/between.mp4"))
    snap2 = Ledger.snapshot(cfg, now=fixed)

    assert snap1 != snap2  # structurally-unique dest paths
    assert snap1.exists() and snap2.exists()  # neither clobbered
    assert snap1.read_bytes() == first_image
    assert snap2.read_bytes() != first_image
    # both remain valid rollback points (the wipe gate still accepts them)
    assert ledger_wipe.snapshot_is_restorable(snap1, cfg) is True
    assert ledger_wipe.snapshot_is_restorable(snap2, cfg) is True
    # timestamp prefix retained -> sortable/recognizable
    assert snap1.name.startswith("ledger.snapshot.2026") and snap2.name.startswith("ledger.snapshot.2026")


def test_snapshot_refuses_to_overwrite_an_existing_path(tmp_path, monkeypatch):
    # Belt-and-suspenders per the operator decision: even if two mint calls somehow collide on the same
    # dest, the copy REFUSES rather than clobbering the pristine snapshot silently.
    from fanops import ledger as ledger_mod
    from fanops.errors import ControlFileError

    cfg = Config(root=tmp_path)
    _live_shaped(cfg)
    # force both snapshots onto ONE fixed destination path to exercise the existence check directly
    fixed_dest = cfg.control / "ledger.snapshot.COLLIDE.sqlite"
    monkeypatch.setattr(ledger_mod, "_snapshot_dest", lambda cfg, now: fixed_dest)
    first = Ledger.snapshot(cfg)
    assert first == fixed_dest and first.exists()
    with pytest.raises(ControlFileError):
        Ledger.snapshot(cfg)  # must refuse, not overwrite
    assert ledger_wipe.snapshot_is_restorable(first, cfg) is True  # the original survives untouched


def test_execute_wipe_refuses_without_snapshot(tmp_path):
    # the wipe CANNOT run unless a verified snapshot was taken first (enforced in code, not just doc).
    _live_shaped(Config(root=tmp_path))
    with pytest.raises(ledger_wipe.SnapshotRequired):
        ledger_wipe.execute_wipe(Config(root=tmp_path), confirmed=True, snapshot_path=None)


def test_execute_wipe_refuses_without_confirm(tmp_path):
    cfg = Config(root=tmp_path)
    _live_shaped(cfg)
    snap = Ledger.snapshot(cfg)
    with pytest.raises(ledger_wipe.WipeNotConfirmed):
        ledger_wipe.execute_wipe(cfg, confirmed=False, snapshot_path=snap)


def test_execute_wipe_removes_closure_keeps_history(tmp_path):
    cfg = Config(root=tmp_path)
    _live_shaped(cfg)
    snap = Ledger.snapshot(cfg)
    result = ledger_wipe.execute_wipe(cfg, confirmed=True, snapshot_path=snap)
    led = Ledger.load(cfg)
    # unbacked closure gone:
    assert "p_drop" not in led.posts and "m_drop" not in led.moments and "c_drop" not in led.clips
    assert "r_drop" not in led.renders
    assert "st_drop" not in led.stitch_plans
    assert "a|c_drop" not in led.tag_log
    # kept history intact:
    assert "p_keep" in led.posts and "m_keep" in led.moments and "c_keep" in led.clips
    assert "r_keep" in led.renders and "s1" in led.sources
    assert "a|c_keep" in led.tag_log
    assert result["removed"]["posts"] == 1


def test_execute_wipe_restore_recovers_everything(tmp_path):
    # after a wipe, restoring the snapshot brings the removed rows BACK (rollback works end-to-end).
    cfg = Config(root=tmp_path)
    _live_shaped(cfg)
    snap = Ledger.snapshot(cfg)
    ledger_wipe.execute_wipe(cfg, confirmed=True, snapshot_path=snap)
    assert "p_drop" not in Ledger.load(cfg).posts
    Ledger.restore_snapshot(cfg, snap)
    led = Ledger.load(cfg)
    assert "p_drop" in led.posts and "m_drop" in led.moments  # the wipe is reversible


def test_keep_history_false_empties_all_entities(tmp_path):
    led = _live_shaped(Config(root=tmp_path))
    plan = ledger_wipe.compute_wipe_set(led, keep_history=False)
    assert plan.kept_post_ids == set()
    assert "p_keep" in plan.post_ids and "p_drop" in plan.post_ids
    assert plan.moment_ids == {"m_keep", "m_drop"}
    assert plan.clip_ids == {"c_keep", "c_drop"}
    assert plan.source_ids == {"s1"}


def test_restore_snapshot_round_trips_total_wipe(tmp_path):
    cfg = Config(root=tmp_path)
    _live_shaped(cfg)
    original_doc = Ledger.load(cfg)._to_doc()
    snap = Ledger.snapshot(cfg)
    ledger_wipe.execute_wipe(cfg, confirmed=True, snapshot_path=snap, keep_history=False)
    assert Ledger.load(cfg).posts == {}
    Ledger.restore_snapshot(cfg, snap)
    assert Ledger.load(cfg)._to_doc() == original_doc


def test_execute_wipe_plan_ceiling_preserves_post_previewed_set(tmp_path):
    """Preview ceiling (M17): a post added after preview survives; previewed ids still removed; restore round-trips."""
    cfg = Config(root=tmp_path)
    led = _live_shaped(cfg)
    ceiling = ledger_wipe.compute_wipe_set(led)
    snap = Ledger.snapshot(cfg)
    with Ledger.transaction(cfg) as led2:
        led2.add_post(
            Post(
                id="p_new",
                parent_id="c_drop",
                account="a",
                account_id="ig1",
                platform=Platform.instagram,
                caption="injected",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p_new/",
            )
        )
    result = ledger_wipe.execute_wipe(cfg, confirmed=True, snapshot_path=snap, plan_ceiling=ceiling)
    after = Ledger.load(cfg)
    assert "p_new" in after.posts  # injected after preview survives
    assert "p_drop" not in after.posts and "m_drop" not in after.moments
    assert result["removed"]["posts"] == 1
    Ledger.restore_snapshot(cfg, snap)
    restored = Ledger.load(cfg)
    assert "p_drop" in restored.posts and "p_new" not in restored.posts


def test_execute_wipe_writes_file_manifest(tmp_path):
    cfg = Config(root=tmp_path)
    _live_shaped(cfg)
    snap = Ledger.snapshot(cfg)
    result = ledger_wipe.execute_wipe(cfg, confirmed=True, snapshot_path=snap)
    led = Ledger.load(cfg)
    assert "p_drop" not in led.posts
    manifest = __import__("pathlib").Path(result["manifest"])
    assert manifest.exists()
    lines = [ln for ln in manifest.read_text().splitlines() if ln]
    assert "/c_drop.mp4" in lines and "/r_drop.mp4" in lines
    assert "/c_keep.mp4" not in lines and "/r_keep.mp4" not in lines


# ---- M22: cascade file unlinks defer until commit (abort rolls back rows AND files) ----
def test_cascade_abort_preserves_rows_and_files(tmp_path):
    cfg = Config(root=tmp_path)
    clip_path = tmp_path / "cascade.mp4"
    clip_path.write_bytes(b"video")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/v.mp4"))
        led.add_moment(Moment(id="m1", parent_id="s1", content_token="X", start=0, end=1, reason="x"))
        led.add_clip(Clip(id="c1", parent_id="m1", path=str(clip_path), state=ClipState.queued))
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.failed,
                public_url="https://www.instagram.com/p/p1/",
            )
        )
    with pytest.raises(RuntimeError, match="abort"):
        with Ledger.transaction(cfg) as led:
            led._delete_moment_cascade("m1")
            raise RuntimeError("abort")
    again = Ledger.load(cfg)
    assert "m1" in again.moments and "c1" in again.clips and "p1" in again.posts
    assert clip_path.exists()


def test_cascade_commit_removes_rows_and_files(tmp_path):
    cfg = Config(root=tmp_path)
    clip_path = tmp_path / "cascade.mp4"
    clip_path.write_bytes(b"video")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/v.mp4"))
        led.add_moment(Moment(id="m1", parent_id="s1", content_token="X", start=0, end=1, reason="x"))
        led.add_clip(Clip(id="c1", parent_id="m1", path=str(clip_path), state=ClipState.queued))
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.failed,
                public_url="https://www.instagram.com/p/p1/",
            )
        )
    with Ledger.transaction(cfg) as led:
        led._delete_moment_cascade("m1")
    again = Ledger.load(cfg)
    assert "m1" not in again.moments and "c1" not in again.clips and "p1" not in again.posts
    assert not clip_path.exists()


# ---- the routine cascade guard must stay BYTE-IDENTICAL (MOL-33 acceptance) ----
def test_delete_moment_cascade_and_protected_states_byte_identical():
    import inspect, hashlib

    # the exact source of the routine cascade path is pinned — M4 must not touch it.
    src = inspect.getsource(Ledger._delete_moment_cascade)
    h = hashlib.sha256(src.encode()).hexdigest()
    # if this fails, _delete_moment_cascade was edited — the M4 wipe MUST be a separate verb, never a
    # change to the routine cascade. Re-verify the change is intended, then update this pin.
    # Repinned MOL-358: cascade unlink warning routes through get_logger (fail-open posture unchanged).
    # Repinned (stranded-posts fix): preserve-and-retire now carries DOWN to the never-shipped posts
    # (_UNSHIPPED_POST_STATES -> PostState.retired). DELETION posture is unchanged — _PROTECTED_POST_STATES is
    # byte-identical below, nothing new is erased, and live/ambiguous posts keep their state. This closes the
    # hole where a preserved awaiting_approval post outlived its moment and stayed bulk-approvable.
    # Repinned (retire-the-clip-once-nothing-live-remains): the retirement now also carries to the CLIP —
    # a clip preserved by `survived` is flipped to ClipState.retired when NO _LIVE_POST_STATES post remains
    # under it. DELETION posture is still unchanged: nothing new is erased (the flip lives in the `survived`
    # branch, which by definition deletes nothing), _PROTECTED_POST_STATES is byte-identical below, and a
    # live post still pins its clip. This closes the residue where a preserved clip outlived every post on
    # it and stayed ClipState.queued — counted as live work and unreachable by gc.
    # Repinned (derive-not-copy-in-the-cascade): the preserve-and-retire COPY-DOWN to posts and clips is deleted —
    # lineage suppression is now DERIVED at read time by `Ledger.is_suppressed`. DELETION posture is unchanged:
    # _PROTECTED_POST_STATES is byte-identical below, the delete/preserve loop above is untouched, and nothing new
    # is erased.
    assert h == "2e1f7e08eb5ebe10a5bd61a29e010bce7704f067108165292a2e07b270d62e3c", (
        f"cascade source changed; new sha256={h}"
    )
    assert Ledger._PROTECTED_POST_STATES == (
        PostState.published,
        PostState.analyzed,
        PostState.submitted,
        PostState.submitting,
        PostState.needs_reconcile,
        PostState.awaiting_approval,
        PostState.queued,
        PostState.retired,
    )
