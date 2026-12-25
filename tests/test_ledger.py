# tests/test_ledger.py
import hashlib
import inspect
import os
import sys
from datetime import UTC, datetime

import pytest

from fanops import ledger as ledger_mod
from fanops.cli import main
from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.ledger import Ledger, snapshot_is_restorable
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source, SourceState
from tests.conftest import migrated


def test_empty(tmp_path):
    led = Ledger.load(Config(root=tmp_path))
    assert led.sources == {} and led.moments == {} and led.clips == {} and led.posts == {}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file mode bits")
def test_ledger_written_owner_only(tmp_path):
    # audit: the ledger carries captions/URLs/submission ids (+ now-redacted error reasons) — it must
    # NOT be group/world-readable at rest. The atomic tmp is chmod'd 0600 before the replace.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/x.mp4", sha256="d"))
    led.save()
    assert os.stat(cfg.ledger_path).st_mode & 0o077 == 0  # no group/other access


def test_roundtrip(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/x.mp4", sha256="d"))
    led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="0-5", start=0, end=5, reason="r"))
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4"))
    led.add_post(
        Post(id="post_1", parent_id="clip_1", account="a", account_id="1", platform=Platform.instagram, caption="x")
    )
    led.save()
    again = Ledger.load(cfg)
    assert again.sources["src_1"].sha256 == "d"
    assert again.moments["mom_1"].reason == "r"
    assert again.posts["post_1"].platform is Platform.instagram


def test_save_is_atomic_no_partial(tmp_path):
    # After save, the file is valid JSON (temp+replace guarantees no partial doc).
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="s", source_path="/x"))
    led.save()
    assert Ledger.load(cfg).sources  # round-trip loadable


def test_add_idempotent(tmp_path):
    led = Ledger.load(Config(root=tmp_path))
    led.add_source(Source(id="src_1", source_path="/x.mp4"))
    led.add_source(Source(id="src_1", source_path="/x.mp4"))
    assert len(led.sources) == 1


def test_already_seen_by_sha(tmp_path):
    led = Ledger.load(Config(root=tmp_path))
    led.add_source(Source(id="src_1", source_path="/x.mp4", sha256="d"))
    assert led.already_seen(sha256="d") and not led.already_seen(sha256="e")


def test_reconcile_moments_upserts_and_deletes_cascade(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="s", source_path="/x"))
    # two moments + a clip + a post hanging off the first moment
    led.add_moment(Moment(id="m_a", parent_id="s", content_token="A", start=0, end=2, reason="a"))
    led.add_moment(Moment(id="m_b", parent_id="s", content_token="B", start=3, end=5, reason="b"))
    led.add_clip(Clip(id="c_a", parent_id="m_a", path="/c"))
    # a REJECTED post (a deletable state — NOT a protected awaiting/queued/retired worklist) so the
    # cascade still deletes A's lineage; protected-state survival is covered in test_ledger_cascade_protect.
    led.add_post(
        Post(
            id="p_a",
            parent_id="c_a",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.rejected,
            public_url="https://www.instagram.com/p/p_a/",
        )
    )
    # new decision keeps B, drops A, adds C
    keep = {
        "m_b": Moment(id="m_b", parent_id="s", content_token="B", start=3, end=5, reason="b2"),
        "m_c": Moment(id="m_c", parent_id="s", content_token="C", start=6, end=8, reason="c"),
    }
    led.reconcile_moments("s", keep)
    assert set(led.moments) == {"m_b", "m_c"}  # A gone
    assert led.moments["m_b"].reason == "b2"  # B updated in place
    assert "c_a" not in led.clips and "p_a" not in led.posts  # cascade deleted A's lineage


def test_cascade_preserves_needs_reconcile_post(tmp_path):
    # AUDIT C1: a needs_reconcile post MAY be live on the platform (ambiguous publish). A new pick without its
    # moment must NOT delete it — that would orphan a possibly-live post (untrackable, the exact class C1 guards
    # against). Its moment stays in use, the same as for published/submitting.
    from fanops.models import MomentState, Post, PostState

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="s", source_path="/x"))
    led.add_moment(Moment(id="m_r", parent_id="s", content_token="R", start=0, end=2, reason="r"))
    led.add_clip(Clip(id="c_r", parent_id="m_r", path="/c", state=ClipState.queued))
    led.add_post(
        Post(
            id="p_r",
            parent_id="c_r",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            public_url="https://www.instagram.com/p/p_r/",
        )
    )
    led._delete_moment_cascade("m_r")
    assert "p_r" in led.posts, "a possibly-live needs_reconcile post must survive the cascade"
    assert led.moments["m_r"].state is MomentState.decided


def test_retired_lineage_is_queryable(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_clip(Clip(id="c1", parent_id="m1", path="/c"))
    led.set_clip_state("c1", ClipState.retired)
    assert led.clips["c1"].state is ClipState.retired


def test_set_state_typed(tmp_path):
    led = Ledger.load(Config(root=tmp_path))
    led.add_source(Source(id="src_1", source_path="/x.mp4"))
    led.set_source_state("src_1", SourceState.transcribed)
    assert led.sources["src_1"].state is SourceState.transcribed


def test_reconcile_does_not_unretire_a_retired_moment(tmp_path):
    # AUDIT M1: reconcile_moments' upsert overwrote self.moments[mid] unconditionally. If `keep`
    # carried a moment whose existing copy is `retired`, a fresh `decided`
    # copy resurrected it -> re-rendered, re-posted, undoing the retirement. Guard: skip the upsert
    # when the prior moment is MomentState.retired.
    from fanops.models import MomentState

    led = Ledger.load(Config(root=tmp_path))
    led.add_moment(
        Moment(id="m1", parent_id="s1", content_token="1-2", start=1, end=2, reason="r", state=MomentState.retired)
    )  # already retired
    # a fresh decision tries to upsert the same id as `decided`
    keep = {
        "m1": Moment(
            id="m1", parent_id="s1", content_token="1-2", start=1, end=2, reason="r", state=MomentState.decided
        )
    }
    led.reconcile_moments("s1", keep)
    assert led.moments["m1"].state is MomentState.retired  # stays retired, not resurrected


def test_reconcile_still_updates_a_non_retired_moment(tmp_path):
    # The retire guard must NOT block legitimate re-decision of a NON-retired moment: a `decided`
    # (or any non-retired) prior moment must still be upserted/updated by reconcile.
    from fanops.models import MomentState

    led = Ledger.load(Config(root=tmp_path))
    led.add_moment(
        Moment(id="m2", parent_id="s2", content_token="1-2", start=1, end=2, reason="old", state=MomentState.decided)
    )
    keep = {
        "m2": Moment(
            id="m2", parent_id="s2", content_token="3-4", start=3, end=4, reason="new", state=MomentState.decided
        )
    }
    led.reconcile_moments("s2", keep)
    assert led.moments["m2"].reason == "new"  # updated in place (not blocked by the guard)
    assert led.moments["m2"].start == 3


def test_variant_streaks_roundtrips_and_defaults_empty(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    assert led.variant_streaks == {}  # default empty on a fresh ledger
    led.variant_streaks["a|instagram"] = {"hook": "WIN", "fingerprint": "abc", "streak": 2}
    led.save()
    led2 = Ledger.load(cfg)
    assert led2.variant_streaks == {"a|instagram": {"hook": "WIN", "fingerprint": "abc", "streak": 2}}


def test_old_ledger_without_variant_streaks_loads(tmp_path):
    # Rows from before v3 have no "variant_streaks" map -> must load as {} (no crash).
    led = migrated(Config(root=tmp_path), {"sources": {}, "moments": {}, "clips": {}, "posts": {}})
    assert led.variant_streaks == {}


# ---- M1 (structural-hooks): retire_source (cascade, file kept) + rebuild_catalog ----
def test_retire_source_cascades_non_live_children(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_x", source_path="/x.mp4", sha256="d"))
    led.add_moment(Moment(id="m", parent_id="src_x", content_token="A", start=0, end=2, reason="a"))
    led.add_clip(Clip(id="c", parent_id="m", path="/c.mp4", state=ClipState.rendered))
    led.retire_source("src_x")
    assert led.is_retired_source("src_x") and led.sources["src_x"].state is SourceState.retired
    assert "m" not in led.moments and "c" not in led.clips  # non-live lineage cascade-dropped


def test_retire_source_preserves_live_descendants(tmp_path):
    from fanops.models import PostState

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_y", source_path="/y.mp4", sha256="e"))
    led.add_moment(Moment(id="m", parent_id="src_y", content_token="A", start=0, end=2, reason="a"))
    led.add_clip(Clip(id="c", parent_id="m", path="/c.mp4", state=ClipState.published))
    led.add_post(
        Post(
            id="p",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            public_url="https://www.instagram.com/p/LIVEPERM/",
        )
    )
    led.retire_source("src_y")
    assert led.is_retired_source("src_y")
    assert led.is_suppressed(led.moments["m"])  # kept, but out of use with its video
    assert "c" in led.clips and "p" in led.posts  # the performance record survives
    assert led.posts["p"].public_url.startswith("https://")  # genuinely live: https permalink, not leftover file://


def test_retire_source_a_file_url_is_not_live():
    # leftover file:// must NOT count as published/live — unconstructible at Post(), so it
    # cannot be a live descendant of retire_source. Owner: Post._enforce_published_url_invariant.
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Post(
            id="p",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            public_url="file://p",
        )


def test_retire_source_leaves_file_on_disk(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    f = cfg.sources / "src_0123456789ab.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    led.add_source(Source(id="src_0123456789ab", source_path=str(f), sha256="d"))
    led.retire_source("src_0123456789ab")
    assert f.exists()  # file kept — a live media_url may point at it


def test_rebuild_surfaces_orphan_as_discovered(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cfg.sources.mkdir(parents=True, exist_ok=True)
    (cfg.sources / "src_aabbccddeeff.mp4").write_bytes(b"V")  # on disk, no ledger row
    led.rebuild_catalog(cfg)
    assert led.sources["src_aabbccddeeff"].state is SourceState.discovered


def test_rebuild_skips_non_source_files(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cfg.sources.mkdir(parents=True, exist_ok=True)
    for name in (".gitkeep", ".DS_Store", "notes.txt", "random.mp4"):  # junk / non-src-named
        (cfg.sources / name).write_bytes(b"x")
    led.rebuild_catalog(cfg)
    assert led.sources == {}  # nothing bogus catalogued


def test_rebuild_never_resurrects_retired(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    f = cfg.sources / "src_0123456789ab.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    led.add_source(Source(id="src_0123456789ab", source_path=str(f), sha256="d", state=SourceState.retired))
    led.rebuild_catalog(cfg)
    assert led.sources["src_0123456789ab"].state is SourceState.retired  # not flipped to discovered


def test_rebuild_idempotent_and_keeps_missing_file_sources(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cfg.sources.mkdir(parents=True, exist_ok=True)
    led.add_source(
        Source(
            id="src_111111111111",
            source_path="/gone.mp4",
            sha256="d",  # file missing on disk
            state=SourceState.catalogued,
        )
    )
    (cfg.sources / "src_aabbccddeeff.mp4").write_bytes(b"V")
    led.rebuild_catalog(cfg)
    first = set(led.sources)
    led.rebuild_catalog(cfg)  # re-run is a no-op
    assert set(led.sources) == first
    assert led.sources["src_111111111111"].state is SourceState.catalogued  # missing-file source NOT dropped
    assert led.sources["src_aabbccddeeff"].state is SourceState.discovered


def test_rebuild_discovered_has_created_at(tmp_path):
    # content-lifecycle Phase 2 (H4): a discovered orphan carries created_at == its file's mtime DAY, so it
    # isn't silently "undated" in the Phase-3 day-bucketing. Parseable + aware.
    import os
    import time

    from fanops.timeutil import parse_iso

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cfg.sources.mkdir(parents=True, exist_ok=True)
    f = cfg.sources / "src_ffeeddccbbaa.mp4"
    f.write_bytes(b"V")
    mtime = time.mktime((2026, 2, 14, 12, 0, 0, 0, 0, -1))
    os.utime(f, (mtime, mtime))
    led.rebuild_catalog(cfg)
    s = led.sources["src_ffeeddccbbaa"]
    assert s.created_at and parse_iso(s.created_at).tzinfo is not None
    assert parse_iso(s.created_at).date().isoformat() == "2026-02-14"


def _picked(tmp_path, *states: PostState) -> Ledger:
    """A video with one moment, clip and post for each state."""
    led = Ledger.load(Config(root=tmp_path))
    led.add_source(Source(id="s", source_path="/v.mp4"))
    for state in states:
        led.add_moment(Moment(id=f"m_{state}", parent_id="s", start=0, end=7, reason="r", state=MomentState.clipped))
        led.add_clip(Clip(id=f"c_{state}", parent_id=f"m_{state}", path="/c.mp4", state=ClipState.queued))
        led.add_post(
            Post(
                id=f"p_{state}",
                parent_id=f"c_{state}",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=state,
                public_url="https://www.instagram.com/reel/x/",
            )
        )
    return led


@pytest.mark.parametrize("state", [PostState.queued, PostState.submitted, PostState.analyzed])
def test_a_new_pick_keeps_an_approved_post(tmp_path, state):
    led = _picked(tmp_path, state)
    counts = led.reconcile_moments("s", {})
    assert counts == {"new": 0, "kept": 1, "dropped": 0, "waiting": 0}
    assert led.posts[f"p_{state}"].state is state and led.can_promote(led.posts[f"p_{state}"])


def test_a_new_pick_drops_what_only_waits(tmp_path):
    led = _picked(tmp_path, PostState.awaiting_approval, PostState.rejected)
    pick = {"m_new": Moment(id="m_new", parent_id="s", start=9, end=16, reason="r")}
    assert led.reconcile_moments("s", pick) == {"new": 1, "kept": 0, "dropped": 2, "waiting": 1}
    assert led.is_suppressed(led.posts["p_awaiting_approval"]) and "p_rejected" not in led.posts
    # the next pick has nothing left to drop
    assert led.reconcile_moments("s", pick) == {"new": 0, "kept": 1, "dropped": 0, "waiting": 0}


def test_a_retired_video_takes_its_sent_clips_along(tmp_path):
    led = _picked(tmp_path, PostState.analyzed, PostState.queued)
    led.retire_source("s")
    assert set(led.posts) == {"p_analyzed", "p_queued"}
    assert all(led.is_suppressed(p) for p in led.posts.values())


# ---- the copy that is made before anything is retired ----
def _one_video(cfg):
    """One video with one clip whose file is there."""
    cfg.clips.mkdir(parents=True, exist_ok=True)
    (cfg.clips / "c1.mp4").write_bytes(b"video")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/v.mp4", state=SourceState.catalogued))
        led.add_moment(Moment(id="m1", parent_id="s1", content_token="X", start=0, end=1, reason="x"))
        led.add_clip(Clip(id="c1", parent_id="m1", path=str(cfg.clips / "c1.mp4"), state=ClipState.rendered))


def test_a_snapshot_brings_back_what_was_there(tmp_path):
    cfg = Config(root=tmp_path)
    _one_video(cfg)
    before = Ledger.load(cfg)._to_doc()
    snap = Ledger.snapshot(cfg)
    cfg.ledger_path.write_bytes(b"CORRUPT")
    Ledger.restore_snapshot(cfg, snap)
    assert Ledger.load(cfg)._to_doc() == before


def test_a_snapshot_is_read_back_before_a_source_is_retired(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cfg = Config(root=tmp_path)
    _one_video(cfg)
    assert snapshot_is_restorable(cfg, cfg.ledger_path) is True
    unreadable = tmp_path / "copy.sqlite"
    unreadable.write_bytes(b"not a db")
    monkeypatch.setattr(Ledger, "snapshot", lambda _cfg: unreadable)
    assert main(["retire-source", "s1", "--i-understand-this-deletes-unshipped-media"]) == 2
    assert "cannot be read back; nothing was changed" in capsys.readouterr().err
    assert Ledger.load(cfg).sources["s1"].state is SourceState.catalogued and (cfg.clips / "c1.mp4").exists()
    assert not (cfg.control / "studio_audit.log").exists()


def test_two_same_second_snapshots_yield_two_distinct_surviving_files(tmp_path):
    # Two copies within the SAME wall-clock second: the first must NOT be silently overwritten. Both paths distinct,
    # both files survive, each with its own content, each readable.
    cfg = Config(root=tmp_path)
    _one_video(cfg)
    fixed = datetime(2026, 7, 3, 12, 0, 0, tzinfo=UTC)  # identical second for both calls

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
    assert snapshot_is_restorable(cfg, snap1) is True
    assert snapshot_is_restorable(cfg, snap2) is True
    # timestamp prefix retained -> sortable/recognizable
    assert snap1.name.startswith("ledger.snapshot.2026") and snap2.name.startswith("ledger.snapshot.2026")


def test_snapshot_refuses_to_overwrite_an_existing_path(tmp_path, monkeypatch):
    # Belt-and-suspenders per the operator decision: even if two mint calls somehow collide on the same
    # dest, the copy REFUSES rather than clobbering the pristine snapshot silently.
    cfg = Config(root=tmp_path)
    _one_video(cfg)
    # force both snapshots onto ONE fixed destination path to exercise the existence check directly
    fixed_dest = cfg.control / "ledger.snapshot.COLLIDE.sqlite"
    monkeypatch.setattr(ledger_mod, "_snapshot_dest", lambda cfg, now: fixed_dest)
    first = Ledger.snapshot(cfg)
    assert first == fixed_dest and first.exists()
    with pytest.raises(ControlFileError):
        Ledger.snapshot(cfg)  # must refuse, not overwrite
    assert snapshot_is_restorable(cfg, first) is True  # the original survives untouched


# ---- files go when the rows are saved, never before ----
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
    with pytest.raises(RuntimeError, match="abort"), Ledger.transaction(cfg) as led:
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


def test_what_a_retirement_deletes_is_pinned():
    """Whoever changes what a retirement deletes or keeps changes this pin too, on purpose."""
    source = inspect.getsource(Ledger._delete_moment_cascade)
    assert (
        hashlib.sha256(source.encode()).hexdigest()
        == "e556176c8b329c445215a5ade107e15661c4d9d438775c9ff210335057ac8465"
    )
    assert (
        PostState.published,
        PostState.analyzed,
        PostState.submitted,
        PostState.submitting,
        PostState.needs_reconcile,
        PostState.awaiting_approval,
        PostState.queued,
        PostState.retired,
    ) == Ledger._PROTECTED_POST_STATES
