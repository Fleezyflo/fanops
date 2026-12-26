"""One step per schema version: what each of them makes of the rows that the version before it wrote."""

import json

import pytest

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.ledger import _MIGRATIONS, SCHEMA_VERSION, Ledger
from fanops.ledger_sqlite import SqliteLedgerStore
from fanops.models import ClipState, MomentState, PostState, SourceState
from tests.conftest import migrated


def test_every_version_has_its_step():
    assert sorted(_MIGRATIONS) == list(range(min(_MIGRATIONS), SCHEMA_VERSION + 1))


def test_a_ledger_from_before_the_first_step_is_refused(tmp_path):
    raw = {"schema_version": min(_MIGRATIONS) - 2, "posts": {"p": _row("p", "queued")}}
    with pytest.raises(ControlFileError, match=r"schema v11 is older than this fanops can read"):
        migrated(Config(root=tmp_path), raw)


def test_there_is_one_way_to_cut_a_clip(tmp_path):
    """v20 -> v21. One range has no list. A clip without its hook is cut again, and what was made of it stays. And a moment knows
    how many of the video's peaks it shows."""
    peaks = [{"t": t, "kind": "scene_cut", "score": 0.3} for t in (2.0, 7.0, 7.5, 12.0, 31.0)]
    moment = {"parent_id": "s1", "start": 1.0, "end": 8.0, "reason": "r", "state": "clipped"}
    ranges = {"plain": [], "one": [[1.0, 8.0]], "two": [[1.0, 3.0], [11.0, 13.0]]}
    moments = {mid: {**moment, "id": mid, "segments": segments} for mid, segments in ranges.items()}
    moments |= {mid: {**moment, "id": mid} for mid in ("lost", "retired")} | {
        "other": {**moment, "id": "other", "parent_id": "s2"}
    }
    moments["retired"]["state"] = "retired"
    clip = {"state": "queued", "path": "/c.mp4", "meta_captions": {"a/tiktok": {"caption": "Hear this."}}}
    clips = {f"c_{mid}": {**clip, "id": f"c_{mid}", "parent_id": mid} for mid in moments}
    for cid in ("c_lost", "c_retired"):
        clips[cid]["hook_burn_failed"] = True
    clips["c_one"]["hook_burn_failed"] = False
    sources = {
        "s1": {"id": "s1", "source_path": "/v.mp4", "signal_peaks": peaks},
        "s2": {"id": "s2", "source_path": "/w.mp4"},
    }
    raw = {"schema_version": 20, "sources": sources, "moments": moments, "clips": clips}
    cfg = Config(root=tmp_path)
    led = migrated(cfg, raw)
    assert {mid: (m.segments, m.peaks_in_window) for mid, m in led.moments.items()} == {
        "plain": ([], 3),
        "one": ([], 3),
        "two": ([(1.0, 3.0), (11.0, 13.0)], 2),
        "lost": ([], 3),
        "retired": ([], 3),
        "other": ([], 0),
    }
    assert [mid for mid, m in led.moments.items() if m.state is MomentState.decided] == ["lost"]
    assert led.moments["retired"].state is MomentState.retired
    broken = {c.id: c.error_reason for c in led.clips.values() if c.state is ClipState.error}
    assert broken == dict.fromkeys(("c_lost", "c_retired"), "hook_not_burned")
    assert led.clips["c_lost"].meta_captions == clip["meta_captions"]
    stored = SqliteLedgerStore(cfg).read_raw()
    assert stored is not None and "hook_burn_failed" not in json.dumps(stored)


def test_a_clip_keeps_the_sentence_of_each_channel_alone(tmp_path):
    """v19 -> v20. What else a caption answer held goes, and so do the tags of a post."""
    said = {"a/instagram": "They slept on the pocket.", "a/tiktok": "#rap #bars"}
    old = {"hashtags": ["#rap"], "hook": "H", "axis": "ax", "rationale": "r", "tag_sources": {}, "fallback": True}
    clip = {"id": "c1", "parent_id": "m1", "state": "queued", "path": "/c.mp4"}
    clips = {
        "c1": {**clip, "meta_captions": {on: {"caption": s, **old} for on, s in said.items()}},
        "c2": {**clip, "id": "c2"},
    }
    raw = {"schema_version": 19, "clips": clips, "posts": {"p": _row("p", "queued", hashtags=["#rap"])}}
    cfg = Config(root=tmp_path)
    led = migrated(cfg, raw)
    assert led.clips["c1"].meta_captions == {on: {"caption": s} for on, s in said.items()}
    assert led.clips["c2"].meta_captions == {} and led.posts["p"].caption == "x"
    stored = SqliteLedgerStore(cfg).read_raw()
    assert stored is not None and "hashtags" not in json.dumps(stored)


def test_a_stopped_video_says_what_kind_of_error_it_has(tmp_path):
    """v18 -> v19. A kind that it has already stays."""
    was = {
        "timeout": "whisper timed out after 5400s (attempt 3/3)",
        "toolchain": "toolchain missing: ffmpeg (FileNotFoundError)",
        "refused": "all 2 moment picks invalid: end not a cue end",
        "bad_file": "whisper produced no JSON (rc=1): boom",
    }
    row = {"source_path": "/v.mp4", "state": "error"}
    sources = {kind: {**row, "id": kind, "error_reason": why} for kind, why in was.items()}
    given_up = "agent gate moments failed (deterministic ceiling 3/3): LlmSchemaError"
    sources |= {
        "asked": {**row, "id": "asked", "error_reason": given_up},
        "kept": {**row, "id": "kept", "error_reason": "voice", "error_kind": "toolchain"},
        "fine": {**row, "id": "fine", "state": "moments_decided"},
    }
    led = migrated(Config(root=tmp_path), {"schema_version": 18, "sources": sources})
    kinds = {uid: s.error_kind for uid, s in led.sources.items()}
    assert kinds == {**{kind: kind for kind in was}, "asked": "refused", "kept": "toolchain", "fine": None}


def test_nothing_of_postiz_is_left(tmp_path):
    """v17 -> v18. Its channels are not connected, and a post that waits forgets its id there. A copy keeps the old file."""
    cfg = Config(root=tmp_path)
    routes = {"integrations": {"instagram": "old"}, "backends": {"instagram": "Postiz"}}
    zernio = {"integrations": {"tiktok": "z1"}, "backends": {"tiktok": "zernio"}}
    rows = [
        {"handle": "a", "platforms": ["instagram"], "status": "active", "daily_window": [9, 23], **routes},
        {"handle": "b", "platforms": ["tiktok"], "status": "active", **zernio},
    ]
    cfg.accounts_path.parent.mkdir(parents=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": rows}))
    old = "cmqeb1uuv0001o579bjcdj7my"
    ids = {"queued": old, "analyzed": old, "rejected": "6a37eb805f7d1751ab2e89dd"}
    link = {"public_url": "https://www.instagram.com/reel/x/"}
    posts = {s: _row(s, s, submission_id=sid, **link) for s, sid in ids.items()}
    SqliteLedgerStore(cfg).write_raw({**Ledger(cfg)._to_doc(), "schema_version": 17, "posts": posts})
    Ledger.migrate(cfg)
    assert {p.id: p.submission_id for p in Ledger.load(cfg).posts.values()} == {**ids, "queued": None}
    assert json.loads(cfg.accounts_path.read_text())["accounts"] == [
        {
            "handle": "a",
            "platforms": ["instagram"],
            "status": "active",
            "daily_window": [9, 23],
            "integrations": {},
            "backends": {},
        },
        rows[1],
    ]
    (copy,) = cfg.control.glob("ledger.snapshot.*.accounts.json")
    assert json.loads(copy.read_text())["accounts"] == rows


def test_only_a_warning_about_the_file_stays(tmp_path):
    """v17 -> v18. A failed question left its reason on the video, also after it was answered."""
    stored = {"asked": "moments: LlmTimeoutError", "cut": "shard_failed", "file": "probe_failed", "fine": None}
    video = {"source_path": "/v.mp4", "state": "moments_decided"}
    raw = {
        "schema_version": 17,
        "sources": {sid: {"id": sid, **video, "degraded_reason": why} for sid, why in stored.items()},
    }
    led = migrated(Config(root=tmp_path), raw)
    assert {s.id: s.degraded_reason for s in led.sources.values()} == {**stored, "asked": None}


def test_only_states_in_use_stay(tmp_path):
    """v16 -> v17. `published` and `analyzed` belong to a post, a video that was `discovered` waits like any other, and a post
    in `error` is a failed one."""
    clips = {"c1": "published", "c2": "analyzed", "c3": "retired"}
    videos = {"s1": "discovered", "s2": "moments_decided"}
    raw = {
        "schema_version": 16,
        "sources": {sid: {"id": sid, "source_path": "/v.mp4", "state": state} for sid, state in videos.items()},
        "clips": {cid: {"id": cid, "parent_id": "m", "path": "/c", "state": state} for cid, state in clips.items()},
        "posts": {
            "p": _row("p", "analyzed", public_url="https://www.instagram.com/reel/x/"),
            "q": _row("q", "error"),
        },
    }
    led = migrated(Config(root=tmp_path), raw)
    assert {c.id: c.state for c in led.clips.values()} == {
        "c1": ClipState.queued,
        "c2": ClipState.queued,
        "c3": ClipState.retired,
    }
    assert {v.id: v.state for v in led.sources.values()} == {
        "s1": SourceState.pending,
        "s2": SourceState.moments_decided,
    }
    assert [led.posts[i].state for i in ("p", "q")] == [PostState.analyzed, PostState.failed]


def test_dropped_clips_come_back(tmp_path):
    """v15 -> v16. A retired video keeps its clips to itself, and a moment without a clip stays dropped."""
    videos = {"used": "moments_decided", "off": "retired"}
    moments = {"sent": "used", "unsent": "used", "bare": "used", "of_off": "off"}
    clips = {"c_sent": "sent", "c_unsent": "unsent", "c_off": "of_off"}
    link = {"public_url": "https://www.instagram.com/reel/x/"}
    posts = {
        "p_sent": _row("p_sent", "analyzed", parent_id="c_sent", **link),
        "p_again": _row("p_again", "awaiting_approval", parent_id="c_sent"),
        "p_unsent": _row("p_unsent", "retired", parent_id="c_unsent", scheduled_time="2026-08-01T00:00:00Z"),
        "p_off": _row("p_off", "retired", parent_id="c_off"),
    }
    cut = {"start": 0, "end": 7, "reason": "r", "state": "retired"}
    raw = {
        "schema_version": 15,
        "sources": {sid: {"id": sid, "source_path": "/v.mp4", "state": state} for sid, state in videos.items()},
        "moments": {mid: {"id": mid, "parent_id": sid, **cut} for mid, sid in moments.items()},
        "clips": {cid: {"id": cid, "parent_id": mid, "path": "/c", "state": "retired"} for cid, mid in clips.items()},
        "posts": posts,
    }
    led = migrated(Config(root=tmp_path), raw)
    assert {m.id: m.state for m in led.moments.values()} == {
        "sent": MomentState.clipped,
        "unsent": MomentState.clipped,
        "bare": MomentState.retired,
        "of_off": MomentState.retired,
    }
    assert {c.id for c in led.clips.values() if c.state is ClipState.queued} == {"c_sent", "c_unsent"}
    assert {p.id: p.state for p in led.posts.values()} == {
        "p_sent": PostState.analyzed,
        "p_again": PostState.awaiting_approval,
        "p_unsent": PostState.awaiting_approval,
        "p_off": PostState.retired,
    }
    assert led.posts["p_unsent"].scheduled_time is None
    assert {p.id for p in led.posts.values() if not led.is_suppressed(p)} == {"p_sent", "p_again", "p_unsent"}


def test_a_clip_parked_for_a_failed_question_goes_on(tmp_path):
    """v14 -> v15. Clips that are parked for another reason stay where they are."""
    parked = {"parent_id": "m", "path": "/c.mp4", "state": "held", "held": True}
    clips = {
        "said": {**parked, "held_reason": "caption_missing_language", "meta_captions": {"a/tiktok": {"caption": "x"}}},
        "silent": {**parked, "held_reason": "caption_missing_language"},
        "flagged": {**parked, "held_reason": "off-brand: matched 'beg'"},
    }
    raw = {"schema_version": 14, "clips": {cid: {"id": cid, **clip} for cid, clip in clips.items()}}
    led = migrated(Config(root=tmp_path), raw)
    after = {cid: (clip.state, clip.held, clip.held_reason) for cid, clip in led.clips.items()}
    goes_on = ClipState.captioned, False, None
    assert after == {"said": goes_on, "silent": goes_on, "flagged": (ClipState.held, True, "off-brand: matched 'beg'")}
    assert led.clips["said"].meta_captions == {"a/tiktok": {"caption": "x"}}


def test_an_unapproved_post_loses_the_time_it_was_made_with(tmp_path):
    """v12 -> v13. The times of all other posts stay: they are when a post goes out, or went."""
    states = ["awaiting_approval", "queued", "published", "rejected", "retired"]
    made = {"scheduled_time": "2026-09-05T22:00:00Z", "public_url": "https://www.instagram.com/p/x/"}
    raw = {"schema_version": 12, "posts": {s: _row(s, s, **made) for s in states}}
    led = migrated(Config(root=tmp_path), raw)
    assert {s for s in states if led.posts[s].scheduled_time is None} == {"awaiting_approval"}
    assert {led.posts[s].scheduled_time for s in states[1:]} == {made["scheduled_time"]}


def test_newer_schema_still_refused(tmp_path):
    cfg = Config(root=tmp_path)
    raw = {"schema_version": SCHEMA_VERSION + 1, "sources": {}, "moments": {}, "clips": {}, "posts": {}}
    with pytest.raises(ControlFileError, match=r"schema|upgrade"):
        migrated(cfg, raw)


def _row(pid, state, **extra):
    return {
        "id": pid,
        "parent_id": "c1",
        "account": "a",
        "account_id": "1",
        "platform": "instagram",
        "caption": "x",
        "state": state,
        "created_at": "2026-01-01T00:00:00Z",
        **extra,
    }
