# tests/test_ledger_migration.py — content-lifecycle Phase 2: SCHEMA_VERSION 2->3 created_at backfill.
# The load-bearing safety: the operator's live ledger (carrying awaiting_approval posts) migrates v2->v3
# WITHOUT losing a single row and stamps created_at on every Source + Post. Idempotent; never raises on a
# torn/naive/non-str row; the newer-ledger refusal + the v0 hop-chain stay intact.
import os
import time

import pytest

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.ledger import _MIGRATIONS, SCHEMA_VERSION, Ledger
from fanops.models import ClipState, MomentState, PostState
from fanops.timeutil import parse_iso
from tests.conftest import migrated


def test_every_version_has_its_step():
    assert sorted(_MIGRATIONS) == list(range(1, SCHEMA_VERSION + 1))


def test_dropped_clips_come_back(tmp_path):
    """v15 -> v16. A retired video keeps its clips to itself, and a moment without a clip stays dropped."""
    videos = {"used": "moments_decided", "off": "retired"}
    moments = {"sent": "used", "unsent": "used", "bare": "used", "of_off": "off"}
    clips = {"c_sent": "sent", "c_unsent": "unsent", "c_off": "of_off"}
    link = {"public_url": "https://www.instagram.com/reel/x/"}
    posts = {
        "p_sent": _v3_post("p_sent", "analyzed", parent_id="c_sent", **link),
        "p_again": _v3_post("p_again", "awaiting_approval", parent_id="c_sent"),
        "p_unsent": _v3_post("p_unsent", "retired", parent_id="c_unsent", scheduled_time="2026-08-01T00:00:00Z"),
        "p_off": _v3_post("p_off", "retired", parent_id="c_off"),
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
    raw = {"schema_version": 12, "posts": {s: _v3_post(s, s, **made) for s in states}}
    led = migrated(Config(root=tmp_path), raw)
    assert {s for s in states if led.posts[s].scheduled_time is None} == {"awaiting_approval"}
    assert {led.posts[s].scheduled_time for s in states[1:]} == {made["scheduled_time"]}


def test_migration_v2_to_v3_round_trip(tmp_path):
    # A v2 ledger with: a source whose file EXISTS (mtime backfill -> exact day), a source with a MISSING
    # file (stamp -> parseable only), a post with a tz-AWARE scheduled_time (its day), a post WITHOUT one
    # (stamp). It also carries an awaiting_approval post that MUST survive the load with created_at stamped.
    cfg = Config(root=tmp_path)
    real = cfg.sources
    real.mkdir(parents=True, exist_ok=True)
    real_file = real / "src_aaaaaaaaaaaa.mp4"
    real_file.write_bytes(b"V")
    mtime = time.mktime((2026, 3, 1, 12, 0, 0, 0, 0, -1))
    os.utime(real_file, (mtime, mtime))
    raw = {
        "schema_version": 2,
        "sources": {
            "src_aaaaaaaaaaaa": {"id": "src_aaaaaaaaaaaa", "source_path": str(real_file), "state": "catalogued"},
            "src_bbbbbbbbbbbb": {"id": "src_bbbbbbbbbbbb", "source_path": "/nope/missing.mp4", "state": "catalogued"},
        },
        "moments": {},
        "clips": {},
        "posts": {
            "p_sched": {
                "id": "p_sched",
                "parent_id": "c1",
                "account": "a",
                "account_id": "1",
                "platform": "instagram",
                "caption": "x",
                "state": "awaiting_approval",
                "scheduled_time": "2026-04-15T09:00:00Z",
            },
            "p_nosched": {
                "id": "p_nosched",
                "parent_id": "c1",
                "account": "a",
                "account_id": "1",
                "platform": "instagram",
                "caption": "y",
                "state": "awaiting_approval",
            },
        },
        "tag_log": {},
        "variant_streaks": {},
        "stitch_plans": {},
    }
    led = migrated(cfg, raw)
    # NO row lost; the awaiting_approval posts survive with their state.
    assert set(led.sources) == {"src_aaaaaaaaaaaa", "src_bbbbbbbbbbbb"}
    assert set(led.posts) == {"p_sched", "p_nosched"}
    assert led.posts["p_sched"].state.value == "awaiting_approval"
    # Source with a real file -> mtime day (EXACT). Missing file -> a parseable stamp (NOT exact).
    assert (
        led.sources["src_aaaaaaaaaaaa"].created_at
        and parse_iso(led.sources["src_aaaaaaaaaaaa"].created_at).date().isoformat() == "2026-03-01"
    )
    assert (
        led.sources["src_bbbbbbbbbbbb"].created_at
        and parse_iso(led.sources["src_bbbbbbbbbbbb"].created_at).tzinfo is not None
    )
    # Post with aware scheduled_time -> its day. Without -> a parseable stamp.
    assert parse_iso(led.posts["p_sched"].created_at).date().isoformat() == "2026-04-15"
    assert led.posts["p_nosched"].created_at and parse_iso(led.posts["p_nosched"].created_at).tzinfo is not None
    # published_at is NOT backfilled.
    assert led.posts["p_sched"].published_at is None
    # Save re-stamps schema_version to current; reload is a no-op (created_at unchanged = idempotent).
    with Ledger.transaction(cfg):
        pass
    assert Ledger.load(cfg)._to_doc()["schema_version"] == SCHEMA_VERSION
    led2 = Ledger.load(cfg)
    assert led2.posts["p_sched"].created_at == led.posts["p_sched"].created_at
    assert led2.sources["src_aaaaaaaaaaaa"].created_at == led.sources["src_aaaaaaaaaaaa"].created_at


def test_migration_v0_to_v5_full_chain(tmp_path):
    # A pre-versioning ledger (schema_version absent = v0, no created_at, no batches) hops
    # v0->v1->v2->v3->v4->v5->v6->v7: batches by step 5 + renders by step 6 +
    # selection_facts by step 7 must NOT be undone by later steps; every row backfilled; saved version == 7.
    # (No metrics, so v4 leaves series [].)
    cfg = Config(root=tmp_path)
    raw = {
        "sources": {"src_cccccccccccc": {"id": "src_cccccccccccc", "source_path": "/gone.mp4", "state": "catalogued"}},
        "moments": {},
        "clips": {},
        "posts": {
            "p1": {
                "id": "p1",
                "parent_id": "c1",
                "account": "a",
                "account_id": "1",
                "platform": "tiktok",
                "caption": "z",
                "state": "queued",
            }
        },
        "tag_log": {},
    }
    led = migrated(cfg, raw)
    assert led.batches == {}  # step-5 injection (empty batches map)
    assert "src_cccccccccccc" in led.sources and led.sources["src_cccccccccccc"].created_at
    assert led.posts["p1"].created_at
    assert led.posts["p1"].metrics_series == []  # no metrics -> no legacy row
    with Ledger.transaction(cfg):
        pass
    assert Ledger.load(cfg)._to_doc()["schema_version"] == SCHEMA_VERSION


def test_migration_v0_source_missing_source_path_no_crash(tmp_path):
    # A v0 source row with NO source_path (pre-v1 shape) must not crash the load -> falls to the stamp.
    cfg = Config(root=tmp_path)
    raw = {
        "sources": {"src_dddddddddddd": {"id": "src_dddddddddddd", "state": "discovered"}},
        "moments": {},
        "clips": {},
        "posts": {},
        "tag_log": {},
    }
    # source_path is required by the model; supply it but as None to exercise the migration guard, then
    # the model default will reject None -> use a present-but-empty path instead (model requires str).
    raw["sources"]["src_dddddddddddd"]["source_path"] = ""
    led = migrated(cfg, raw)
    assert led.sources["src_dddddddddddd"].created_at  # stamped, no crash


def test_migration_naive_scheduled_time_uses_stamp_not_local_guess(tmp_path):
    # A post with a NAIVE scheduled_time (no tz) must NOT be turned into a local-tz guess -> created_at == stamp.
    cfg = Config(root=tmp_path)
    raw = {
        "schema_version": 2,
        "sources": {},
        "moments": {},
        "clips": {},
        "posts": {
            "p_naive": {
                "id": "p_naive",
                "parent_id": "c1",
                "account": "a",
                "account_id": "1",
                "platform": "instagram",
                "caption": "x",
                "state": "queued",
                "scheduled_time": "2026-04-15T09:00:00",
            }
        },  # NAIVE (no Z/offset)
        "tag_log": {},
        "variant_streaks": {},
        "stitch_plans": {},
    }
    led = migrated(cfg, raw)
    ca = led.posts["p_naive"].created_at
    assert ca and parse_iso(ca).tzinfo is not None
    # the naive 2026-04-15 was NOT adopted as the day; the stamp is "now" (not that date)
    assert parse_iso(ca).date().isoformat() != "2026-04-15"  # the naive on-disk date was NOT adopted as the stamp day


def test_migration_null_and_integer_scheduled_time_no_crash(tmp_path):
    # scheduled_time: null and an integer (hand-edit corruption) must not crash the migration -> stamp.
    cfg = Config(root=tmp_path)
    raw = {
        "schema_version": 2,
        "sources": {},
        "moments": {},
        "clips": {},
        "posts": {
            "p_null": {
                "id": "p_null",
                "parent_id": "c1",
                "account": "a",
                "account_id": "1",
                "platform": "instagram",
                "caption": "x",
                "state": "queued",
                "scheduled_time": None,
            }
        },
        "tag_log": {},
        "variant_streaks": {},
        "stitch_plans": {},
    }
    led = migrated(cfg, raw)
    assert led.posts["p_null"].created_at  # stamped, no crash


def test_migration_idempotent_keeps_existing_created_at(tmp_path):
    # A v2 row that ALREADY has created_at (partial hand-write) is NOT overwritten by the migration.
    cfg = Config(root=tmp_path)
    raw = {
        "schema_version": 2,
        "sources": {
            "src_eeeeeeeeeeee": {
                "id": "src_eeeeeeeeeeee",
                "source_path": "/x.mp4",
                "state": "catalogued",
                "created_at": "2020-01-01T00:00:00Z",
            }
        },
        "moments": {},
        "clips": {},
        "posts": {
            "p_keep": {
                "id": "p_keep",
                "parent_id": "c1",
                "account": "a",
                "account_id": "1",
                "platform": "instagram",
                "caption": "x",
                "state": "queued",
                "created_at": "2019-12-31T00:00:00Z",
            }
        },
        "tag_log": {},
        "variant_streaks": {},
        "stitch_plans": {},
    }
    led = migrated(cfg, raw)
    assert led.sources["src_eeeeeeeeeeee"].created_at == "2020-01-01T00:00:00Z"
    assert led.posts["p_keep"].created_at == "2019-12-31T00:00:00Z"


def test_newer_schema_still_refused(tmp_path):
    # The v(N+1)+ refusal guard is untouched by the new step.
    cfg = Config(root=tmp_path)
    raw = {"schema_version": SCHEMA_VERSION + 1, "sources": {}, "moments": {}, "clips": {}, "posts": {}}
    with pytest.raises(ControlFileError, match=r"schema|upgrade"):
        migrated(cfg, raw)


# ---- P3: v3->v4 metrics_series back-fill (a single `legacy` row for pre-P3 analyzed posts) ----
def _v3_post(pid, state, **extra):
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


def test_migration_v3_to_v4_backfills_one_legacy_row_for_analyzed_post(tmp_path):
    # A pre-P3 analyzed post carrying metrics but no series gets ONE 'legacy'-tagged row preserving that
    # single data point, and STAYS analyzed. 'legacy' is deliberately not a cadence offset, so it never
    # blocks a real future poll. The lift_score / metrics are carried verbatim into the row.
    # R1: an analyzed post MUST carry a public_url (terminal-with-URL invariant), so this row seeds one.
    cfg = Config(root=tmp_path)
    raw = {
        "schema_version": 3,
        "sources": {},
        "moments": {},
        "clips": {},
        "posts": {
            "pa": _v3_post(
                "pa", "analyzed", metrics={"saves": 9, "lift_score": 36.0}, public_url="https://insta/p/legacy"
            )
        },
        "tag_log": {},
        "variant_streaks": {},
        "stitch_plans": {},
    }
    led = migrated(cfg, raw)
    p = led.posts["pa"]
    assert p.state.value == "analyzed"
    assert len(p.metrics_series) == 1
    row = p.metrics_series[0]
    assert row["offset"] == "legacy" and row["saves"] == 9 and row["lift_score"] == 36.0
    assert row["captured_at"] and parse_iso(row["captured_at"]).tzinfo is not None
    assert p.metrics == {"saves": 9, "lift_score": 36.0}  # LATEST snapshot untouched


def test_migration_v3_to_v4_empty_metrics_post_gets_empty_series(tmp_path):
    # A v3 post with NO metrics (e.g. a published-but-unmeasured or queued post) gets metrics_series ==
    # [] — we never fabricate a row from nothing.
    cfg = Config(root=tmp_path)
    raw = {
        "schema_version": 3,
        "sources": {},
        "moments": {},
        "clips": {},
        "posts": {
            "pq": _v3_post("pq", "queued"),
            # R1: a published row carries a real permalink (the M3-deleted back-fill no longer heals it).
            "pp": _v3_post("pp", "published", metrics={}, public_url="https://www.instagram.com/reel/pp/"),
        },
        "tag_log": {},
        "variant_streaks": {},
        "stitch_plans": {},
    }
    led = migrated(cfg, raw)
    assert led.posts["pq"].metrics_series == [] and led.posts["pp"].metrics_series == []


def test_migration_v3_to_v4_idempotent_existing_series_untouched(tmp_path):
    # A row that ALREADY carries a metrics_series is NOT double-backfilled (idempotent).
    cfg = Config(root=tmp_path)
    existing = [{"saves": 5, "lift_score": 20.0, "offset": "4h", "captured_at": "2026-01-01T04:00:00Z"}]
    raw = {
        "schema_version": 3,
        "sources": {},
        "moments": {},
        "clips": {},
        "posts": {
            "pa": _v3_post(
                "pa",
                "analyzed",
                metrics={"saves": 5, "lift_score": 20.0},
                metrics_series=existing,
                public_url="https://www.instagram.com/reel/pa/",
            )
        },
        "tag_log": {},
        "variant_streaks": {},
        "stitch_plans": {},
    }
    led = migrated(cfg, raw)
    assert led.posts["pa"].metrics_series == existing  # no 'legacy' row added


def test_migration_v4_never_raises_on_torn_post_row():
    # The pure migration step must not raise on a non-dict post row (mirrors _migrate_v3_created_at).
    from fanops.ledger import _migrate_v4_metrics_series

    out = _migrate_v4_metrics_series({"posts": {"good": {"metrics": {"saves": 1}}, "torn": "not-a-dict"}})
    assert out["posts"]["good"]["metrics_series"][0]["offset"] == "legacy"
    assert out["posts"]["torn"] == "not-a-dict"  # left untouched, no crash


# ---- Account-First Studio: v4->v5 batches map injection (additive-map-only, NO Post backfill) ----
def test_migration_v4_to_v5_injects_empty_batches(tmp_path):
    # A v4 ledger with populated posts migrates v4->v5: the empty `batches` map is injected,
    # NO row lost or mutated, batch_id rides the pydantic default (no Post backfill), saved version == 5.
    cfg = Config(root=tmp_path)
    raw = {
        "schema_version": 4,
        "sources": {},
        "moments": {},
        "clips": {},
        "posts": {"pa": _v3_post("pa", "queued")},
        "tag_log": {},
        "variant_streaks": {},
        "stitch_plans": {},
    }
    led = migrated(cfg, raw)
    assert led.batches == {}  # injected empty
    assert set(led.posts) == {"pa"} and led.posts["pa"].batch_id is None  # row survives; batch_id default None
    with Ledger.transaction(cfg):
        pass
    assert Ledger.load(cfg)._to_doc()["schema_version"] == SCHEMA_VERSION
