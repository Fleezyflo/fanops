# tests/test_reconcile.py
"""AUDIT H4 — reconcile posts stranded in `submitting` (crash mid-publish) or `needs_reconcile`
(ambiguous 5xx/timeout after the body was sent). The ONLY Blotato lookup is
GET /v2/posts/{postSubmissionId} (verified: returns status in-progress|failed|published|scheduled
+ publicUrl/errorMessage), which REQUIRES the submission id. So reconcile_posts polls only posts
that HAVE a submission_id; a post without one is visited, never polled. reconcile_posts:
  - status 'published'   -> PostState.published (+ public_url), so track can later measure it
  - status 'failed'      -> PostState.failed (definitely not live -> safe to re-queue) on PENDING posts
  - 'in-progress'/'scheduled' -> leave pending as-is (not yet resolved), except an aged
    submitted_awaiting_permalink row that still has no https URL (missing-url terminal)
  - no real submission_id -> not polled; back to a future slot a day after its last send
  - a TikTok failed + real sid -> still observed: 'scheduled' recovers it to queued; 'published'
    promotes; resting published is never re-decided
"""

import itertools
from datetime import UTC

import pytest

from fanops.config import Config
from fanops.errors import ZernioAuthError
from fanops.ledger import Ledger
from fanops.models import ErrorKind, Platform, Post, PostState
from fanops.reconcile import reconcile_due, reconcile_posts


def _post(led, pid, state, sub=None):
    # R1: stamp a synthetic https permalink when state is terminal-with-URL so the invariant
    # holds. Reconcile tests then exercise the reconciler's URL back-fill (real https) on top.
    from fanops.models import _POST_TERMINAL_REQUIRES_URL

    url = f"https://www.instagram.com/p/{pid}/" if state in _POST_TERMINAL_REQUIRES_URL else None
    led.add_post(
        Post(
            id=pid,
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=state,
            submission_id=sub,
            public_url=url,
        )
    )


def test_reconcile_promotes_published(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p1", PostState.needs_reconcile, sub="sub_1")

    def get_status(sid):
        return {"postSubmissionId": sid, "status": "published", "publicUrl": "https://ig.com/p/1"}

    led = reconcile_posts(led, cfg, get_status=get_status)
    assert led.posts["p1"].state is PostState.published
    assert led.posts["p1"].public_url == "https://ig.com/p/1"


def test_reconcile_replaces_post_immutably_not_in_place(tmp_path):
    # immutability (the user's CRITICAL principle + the ledger's own set_*_state pattern): reconcile_posts
    # REPLACES led.posts[id] with a model_copy — it never mutates the existing Post object in place, so it is
    # safe even if Post is later frozen. The ledger holds the new object; the original reference is untouched.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p1", PostState.needs_reconcile, sub="sub_1")
    orig = led.posts["p1"]
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "published", "publicUrl": "https://ig.com/p/1"})
    assert led.posts["p1"].state is PostState.published  # the ledger now holds the UPDATED post
    assert led.posts["p1"] is not orig  # ...as a NEW object (immutable update)
    assert orig.state is PostState.needs_reconcile  # the ORIGINAL object is untouched
    assert orig.public_url is None


def test_an_unresolved_observation_leaves_the_row_byte_identical(tmp_path):
    # The `stuck …` breadcrumb is GONE, at EVERY age. A post the backend has not settled is LATE, not
    # failed, and lateness is DERIVED by the digest from the row and the schedule on every read — a
    # stamped "stuck 12h" is wrong an hour later, and while it existed it doubled as the do-not-look-again
    # latch that made a strand silent. So an unresolved observation writes nothing at all: both a 12h-late
    # post and a fresh one come out of the pass byte-for-byte as they went in.
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    for pid, hours in (("late", 12), ("fresh", 0)):
        led.add_post(
            Post(
                id=pid,
                parent_id="c",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.needs_reconcile,
                submission_id=f"s_{pid}",
                scheduled_time=(datetime.now(UTC) - timedelta(hours=hours)).isoformat(),
            )
        )
    before = {pid: led.posts[pid].model_dump() for pid in ("late", "fresh")}
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "scheduled"})
    for pid in ("late", "fresh"):
        assert led.posts[pid].model_dump() == before[pid], f"{pid} was rewritten by an unresolved observation"


def test_reconcile_marks_failed_when_not_live(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p2", PostState.needs_reconcile, sub="sub_2")

    def get_status(sid):
        return {"postSubmissionId": sid, "status": "failed", "errorMessage": "platform rejected"}

    led = reconcile_posts(led, cfg, get_status=get_status)
    assert led.posts["p2"].state is PostState.failed
    assert "platform rejected" in (led.posts["p2"].error_reason or "")
    assert led.posts["p2"].submission_id == "sub_2"  # non-TikTok keeps the sid


def test_tiktok_failed_poll_without_candidate_remints_transient(tmp_path):
    # D1: TikTok vendor-failed poll with no candidate remints — transient + clear sid.
    # Observation is what get_status emits after folding live platforms[].errorMessage.
    capacity = "TikTok direct posting is at capacity right now."
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tt",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="z_mine",
        )
    )
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "failed", "errorMessage": capacity})
    p = led.posts["tt"]
    assert p.state is PostState.failed
    assert p.error_kind is ErrorKind.transient
    assert p.submission_id is None
    assert capacity in (p.error_reason or "")


def test_reconcile_leaves_in_progress_parked(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p3", PostState.submitting, sub="sub_3")

    def get_status(sid):
        return {"postSubmissionId": sid, "status": "in-progress"}

    led = reconcile_posts(led, cfg, get_status=get_status)
    assert led.posts["p3"].state is PostState.submitting  # unresolved -> untouched


def test_reconcile_skips_posts_without_submission_id(tmp_path):
    # The crux of H4: a submitting/needs_reconcile post with NO submission_id cannot be looked up
    # (GET requires the id). This row does not say when it was sent either, so it stays parked, never guessed.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p4", PostState.needs_reconcile, sub=None)
    calls = []

    def get_status(sid):
        calls.append(sid)
        return {"status": "published"}

    led = reconcile_posts(led, cfg, get_status=get_status)
    assert calls == []  # never polled (no id to poll by)
    assert led.posts["p4"].state is PostState.needs_reconcile  # still parked


def test_reconcile_does_not_redecide_resting_posts_via_get_status(tmp_path):
    # published/analyzed are never re-decided: a get_status published observation must not move them,
    # and must not even be consulted.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    for pid, st in [("pub", PostState.published), ("an", PostState.analyzed)]:
        _post(led, pid, st, sub=f"sub_{pid}")
    calls = []

    def get_status(sid):
        calls.append(sid)
        return {"status": "published"}

    led = reconcile_posts(led, cfg, get_status=get_status)
    assert calls == []
    assert led.posts["pub"].state is PostState.published
    assert led.posts["an"].state is PostState.analyzed


def _tiktok_failed(led, pid="f", sub="z_1", reason="reconciled: poster reports failed (Refresh channel needed)"):
    led.add_post(
        Post(
            id=pid,
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.failed,
            submission_id=sub,
            error_kind=ErrorKind.unknown,
            error_reason=reason,
        )
    )


def test_failed_with_real_sid_queue_observation_returns_to_queued(tmp_path):
    # Vendor recovered (scheduled). failed is not _RECONCILABLE, but a TikTok real sid is still
    # observed: promote OUT of failed to queued, keep the sid (skip_resubmit), clear the stamp.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tiktok_failed(led)
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "scheduled"})
    p = led.posts["f"]
    assert p.state is PostState.queued
    assert p.submission_id == "z_1"
    assert p.error_reason is None
    assert p.error_kind is None


def test_failed_with_real_sid_published_observation_promotes(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tiktok_failed(led)
    url = "https://www.tiktok.com/@tt/video/1"
    led = reconcile_posts(
        led,
        cfg,
        get_status=lambda sid: {
            "postSubmissionId": sid,
            "status": "published",
            "liveness": {"captured_url": url, "tiktok_ok": True},
        },
    )
    p = led.posts["f"]
    assert p.state is PostState.published
    assert p.public_url == url
    assert p.error_reason is None


def test_failed_with_real_sid_error_observation_stays_failed(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tiktok_failed(led, reason="reconciled: poster reports failed (x)")
    before = led.posts["f"].model_dump()
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "failed", "errorMessage": "still blocked"})
    p = led.posts["f"]
    assert p.state is PostState.failed
    assert p.submission_id == "z_1"
    assert p.model_dump() == before  # a still-failed observation writes nothing


def test_failed_with_real_sid_unknown_observation_is_byte_identical(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tiktok_failed(led, reason="reconciled: poster reports failed (x)")
    before = led.posts["f"].model_dump()
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "unknown"})
    assert led.posts["f"].model_dump() == before


def test_failed_with_real_sid_raising_poll_is_byte_identical(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tiktok_failed(led, reason="reconciled: poster reports failed (x)")
    before = led.posts["f"].model_dump()

    def boom(sid):
        raise RuntimeError("transport")

    led = reconcile_posts(led, cfg, get_status=boom)
    assert led.posts["f"].model_dump() == before


def test_held_non_tiktok_rows_are_not_observed(tmp_path):
    # Only a TikTok `failed` row is polled. An Instagram failed/queued row holding a real sid has no
    # observation source, so the apply never consults get_status for it and writes nothing.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="f",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.failed,
            submission_id="z_1",
            error_kind=ErrorKind.unknown,
            error_reason="reconciled: poster reports failed (x)",
        )
    )
    led.add_post(
        Post(
            id="q",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.queued,
            submission_id="z_2",
        )
    )
    before = {k: v.model_dump() for k, v in led.posts.items()}
    calls = []
    led = reconcile_posts(led, cfg, get_status=lambda sid: calls.append(sid) or {"status": "published"})
    assert calls == []
    assert {k: v.model_dump() for k, v in led.posts.items()} == before


def test_failed_no_sid_retry_capped_with_published_sibling_is_rejected(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="husk",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.failed,
            submission_id=None,
            error_kind=ErrorKind.rate_limit,
            error_reason="vendor 429 (body withheld)",
            daemon_transient_retry=3,
        )
    )
    led.add_post(
        Post(
            id="live",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            submission_id="z_live",
            public_url="https://ig.com/p/1",
        )
    )
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "published"})
    assert led.posts["husk"].state is PostState.rejected
    assert led.posts["live"].state is PostState.published


def test_failed_no_sid_retry_capped_on_retired_account_is_rejected(tmp_path):
    from fanops.accounts import add_account

    cfg = Config(root=tmp_path)
    add_account(cfg, "@gone", [Platform.youtube], status="retired")
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="husk",
            parent_id="clip_1",
            account="gone",
            account_id="1",
            platform=Platform.youtube,
            caption="x",
            state=PostState.failed,
            submission_id=None,
            error_kind=ErrorKind.rate_limit,
            error_reason="vendor 429 (body withheld)",
            daemon_transient_retry=3,
        )
    )
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "unknown"})
    assert led.posts["husk"].state is PostState.rejected


def test_failed_no_sid_retry_capped_on_retired_account_is_rejected_via_reconcile_due(tmp_path, mocker):
    # Empty fetch (no sids) still visits: husk reject is local-only. No ensure_up, no Graph.
    from fanops.accounts import add_account

    cfg = Config(root=tmp_path)
    add_account(cfg, "@gone", [Platform.youtube], status="retired")
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="husk",
            parent_id="clip_1",
            account="gone",
            account_id="1",
            platform=Platform.youtube,
            caption="x",
            state=PostState.failed,
            submission_id=None,
            error_kind=ErrorKind.rate_limit,
            error_reason="vendor 429 (body withheld)",
            daemon_transient_retry=3,
        )
    )
    led.save()
    reconcile_due(cfg)
    assert Ledger.load(cfg).posts["husk"].state is PostState.rejected


def test_failed_no_sid_retry_capped_without_sibling_on_active_account_stays_failed(tmp_path):
    from fanops.accounts import add_account

    cfg = Config(root=tmp_path)
    add_account(cfg, "@a", [Platform.instagram], status="active")
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="husk",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.failed,
            submission_id=None,
            error_kind=ErrorKind.rate_limit,
            error_reason="vendor 429 (body withheld)",
            daemon_transient_retry=3,
        )
    )
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "unknown"})
    assert led.posts["husk"].state is PostState.failed


def test_reconcile_does_not_poll_a_client_token_post(tmp_path, monkeypatch):
    # fanops_ is a birth idempotency token, not a backend row id.
    # GET /posts/fanops_* 400s (Invalid post ID) and can never resolve the row.
    # A leftover Postiz cuid on a Zernio TikTok channel is the same miss:
    # GET /posts/cm… 400s Invalid post ID format — do not poll it.
    from fanops.accounts import add_account, set_backend
    from fanops.reconcile_mirror import _reconcile_reads

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "pt", PostState.needs_reconcile, sub="fanops_deadbeefcafe")
    polled = []

    def get_status(sid):
        polled.append(sid)
        return {"postSubmissionId": sid, "status": "published", "publicUrl": "https://ig.com/p/tok"}

    led = reconcile_posts(led, cfg, get_status=get_status)
    assert polled == []
    assert led.posts["pt"].state is PostState.needs_reconcile
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    led.add_post(
        Post(
            id="pz",
            parent_id="c",
            account="tt",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="cmqeb1uuv0001o579bjcdj7my",
        )
    )
    _token_only, zpolled = _reconcile_reads(cfg, led, lambda *a, **k: None)
    assert zpolled == []
    assert "pz" in [p.id for p in _token_only]
    assert led.posts["pz"].state is PostState.needs_reconcile


def test_reconcile_due_zernio_leftover_cuid_escalates_submitting_without_get(tmp_path, monkeypatch, mocker):
    # Leftover Postiz cuid on a Zernio channel is unpollable (GET 400s) but still visited.
    # Real-id submitting past 24h -> needs_reconcile; do not auto-failed. GET never called.
    from datetime import datetime, timedelta

    from fanops.accounts import add_account, set_backend

    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
    seen = []

    def _get(url, **kw):
        seen.append(url)
        raise AssertionError(f"must not GET leftover cuid: {url}")

    mocker.patch("requests.get", side_effect=_get)
    cfg = Config(root=tmp_path)
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pz",
            parent_id="c",
            account="tt",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.submitting,
            submission_id="cmqeb1uuv0001o579bjcdj7my",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=25)).isoformat(),
        )
    )
    led.save()
    reconcile_due(cfg)
    p = Ledger.load(cfg).posts["pz"]
    assert p.state is PostState.needs_reconcile
    assert p.state is not PostState.failed
    assert seen == []


def test_reconcile_durable_across_save(tmp_path):
    # R1: a malformed publicUrl ("u") fails safe_public_url AND triggers the published_no_url_parked
    # branch (R1/D2 fail-closed). Pass a real https URL for the durability assertion.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p5", PostState.submitting, sub="sub_5")
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "published", "publicUrl": "https://insta/p/abc"})
    led.save()
    again = Ledger.load(cfg)
    assert again.posts["p5"].state is PostState.published


def test_reconcile_poll_error_on_one_post_does_not_abort_the_pass(tmp_path):
    # A fanops_ birth token is not a GET key. Inserted FIRST in iteration order so a skip-bug that
    # still GET+raises would abort before the real-id post. The real id must still resolve.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "tok", PostState.needs_reconcile, sub="fanops_deadbeef")  # FIRST in iteration order
    _post(led, "real", PostState.needs_reconcile, sub="sub_real")  # SECOND — must still resolve
    polled = []

    def get_status(sid):
        polled.append(sid)
        if sid.startswith("fanops_"):
            raise RuntimeError("blotato status 404: postSubmissionId not found")
        return {"postSubmissionId": sid, "status": "published", "publicUrl": "https://ig.com/p/real"}

    led = reconcile_posts(led, cfg, get_status=get_status)
    assert polled == ["sub_real"]
    assert led.posts["tok"].state is PostState.needs_reconcile
    assert led.posts["tok"].state is not PostState.failed  # MUST NOT guess it failed
    # the genuinely-published post is reconciled in the SAME pass despite the earlier error
    assert led.posts["real"].state is PostState.published
    assert led.posts["real"].public_url == "https://ig.com/p/real"


def test_reconcile_read_error_writes_nothing_and_only_logs(tmp_path):
    # A contained read error is not evidence ABOUT the post — it is evidence about the network. It buys a
    # log line and nothing else. The `reconcile poll error: …` stamp this used to write went into
    # error_reason, a field three substring parsers read, and it was also the latch that suppressed the
    # post from every later pass: the breadcrumb that said "stuck" was the mechanism that kept it stuck.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "tok", PostState.submitting, sub="sub_cafe")
    before = led.posts["tok"].model_dump()

    def get_status(sid):
        raise RuntimeError("zernio status 404: postSubmissionId not found")

    led = reconcile_posts(led, cfg, get_status=get_status)
    assert led.posts["tok"].model_dump() == before  # the row is untouched, error_reason included
    log = cfg.log_path.read_text() if cfg.log_path.exists() else ""
    assert "poll-error" in log and "404" in log  # the detail rides the log stream only


def test_reconcile_logs_each_post(tmp_path):
    # Phase E4: a reconcile pass must leave an audit trail in run.log so a cron+mail/PagerDuty
    # monitor can see which parked posts were touched and how they resolved. Seed one post that
    # resolves to 'published' (https permalink — not a comment claiming published for url "u")
    # and assert the run log records both the stage ('reconcile') and the post id ('p1').
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p1", PostState.needs_reconcile, sub="sub_t")
    led = reconcile_posts(
        led, cfg, get_status=lambda sid: {"status": "published", "publicUrl": "https://instagram.com/p/abc"}
    )
    assert led.posts["p1"].state is PostState.published
    log = cfg.log_path.read_text() if cfg.log_path.exists() else ""
    assert "reconcile" in log
    assert "p1" in log


def _reconcile_log_line_for(cfg, pid):
    # Return the single run.log line whose unit_id == pid, or "" if absent.
    # Matching the id field (not substring) prevents one post's keyword leaking into another's
    # assertion when several posts are reconciled in the same pass / same log file.
    import json

    if not cfg.log_path.exists():
        return ""
    for raw in cfg.log_path.read_text().splitlines():
        try:
            rec = json.loads(raw)
            if rec.get("stage") == "reconcile" and rec.get("unit_id") == pid:
                return raw
        except json.JSONDecodeError:
            cols = raw.split("\t")  # legacy TAB layout
            if len(cols) >= 4 and cols[1] == "reconcile" and cols[2] == pid:
                return raw
    return ""


def test_reconcile_logs_every_branch(tmp_path):
    # E4 HARDEN: test_reconcile_logs_each_post above drives ONLY the 'published' branch, so the
    # audit-log emit on the OTHER four branches (skipped-no-id / poll-error / failed / in-progress
    # 'left') is unpinned — deleting any of those log() calls keeps the suite green and a monitor
    # goes blind to the very residue a human must look at. Drive ALL of them in one pass and pin,
    # per post id, that a 'reconcile' line exists AND carries that branch's outcome keyword. Each
    # post gets a distinct id so the positional matcher binds each assertion to exactly one branch.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "noid", PostState.needs_reconcile, sub=None)  # (a) skipped: no submission_id
    _post(led, "boom", PostState.needs_reconcile, sub="sub_boom")  # (b) poll raises -> poll-error
    _post(led, "fail", PostState.needs_reconcile, sub="sub_fail")  # (c) status failed
    _post(led, "prog", PostState.submitting, sub="sub_prog")  # (d) in-progress -> left
    _post(led, "tok", PostState.needs_reconcile, sub="fanops_x")  # birth token: never GET

    def get_status(sid):
        if sid.startswith("fanops_"):
            raise AssertionError(f"must not GET a birth token: {sid}")
        if sid == "sub_boom":
            raise RuntimeError("blotato status 404: postSubmissionId not found")
        if sid == "sub_fail":
            return {"postSubmissionId": sid, "status": "failed", "errorMessage": "platform rejected"}
        if sid == "sub_prog":
            return {"postSubmissionId": sid, "status": "in-progress"}
        raise AssertionError(f"unexpected poll for {sid}")  # noid must NEVER be polled

    reconcile_posts(led, cfg, get_status=get_status)

    # (a) skipped-no-id: the id-less post is logged as skipped (THE branch the old test never bound).
    noid_line = _reconcile_log_line_for(cfg, "noid")
    assert noid_line, "no reconcile log line for the skipped-no-id post 'noid'"
    assert "skipped" in noid_line

    # (b) poll-error: a raising poll is contained AND audit-logged as poll-error (not silently parked).
    boom_line = _reconcile_log_line_for(cfg, "boom")
    assert boom_line, "no reconcile log line for the poll-error post 'boom'"
    assert "poll-error" in boom_line

    # (c) failed: a 'failed' resolution is audit-logged.
    fail_line = _reconcile_log_line_for(cfg, "fail")
    assert fail_line, "no reconcile log line for the failed post 'fail'"
    assert "failed" in fail_line

    # (d) left: an in-progress post left parked is still audit-logged (monitor sees it was visited).
    prog_line = _reconcile_log_line_for(cfg, "prog")
    assert prog_line, "no reconcile log line for the in-progress post 'prog'"
    assert "left" in prog_line

    # birth token: visited for the age ladder, never GET, never poll-error.
    tok_line = _reconcile_log_line_for(cfg, "tok")
    assert tok_line, "no reconcile log line for the client-token post 'tok'"
    assert "skipped" in tok_line and "poll-error" not in tok_line


def test_reconcile_halts_on_fatal_auth_error(tmp_path):
    # Mirror publish_due (run.py:71-72): a poster auth failure means EVERY poll will 401, so
    # grinding through the whole ledger is pointless — an AuthError from get_status propagates
    # (halt the pass) rather than being recorded per-post on every parked post. Distinct from a
    # per-post RuntimeError (a single 404), which is contained. Type-matched on the AuthError BASE
    # (the halt is backend-agnostic — ZernioAuthError stands in for the base).
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p", PostState.needs_reconcile, sub="sub_x")

    def get_status(sid):
        raise ZernioAuthError("Zernio 401 on post status — check ZERNIO_API_KEY (response body withheld)")

    with pytest.raises(ZernioAuthError):
        reconcile_posts(led, cfg, get_status=get_status)


# ---- P2 Task 4: backend dispatch in _default_get_status ----
def test_status_client_unknown_backend_fails_closed(tmp_path):
    # An unknown backend must never silently construct a status poller. Message names only the
    # backends `_status_client_for` can serve (zernio). A stale FANOPS_POSTER=rest already degrades
    # to dryrun at cfg (W4), so this raise is reachable only via a direct unknown backend.
    from fanops.reconcile_mirror import _status_client_for

    with pytest.raises(ValueError, match=r"expected zernio"):
        _status_client_for(Config(root=tmp_path), "rest", None)


def test_reconcile_persists_ig_media_id_from_releaseId(tmp_path):
    # MOL-112 foundation: reconcile stamps media_id from the observation's releaseId (Zernio's
    # platformPostId) at promote time.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "pp", PostState.needs_reconcile, sub="z_99")
    url = "https://www.instagram.com/reel/DZvZ8Itkaxz/"
    rid = "17841456789012345"
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "published", "publicUrl": url, "releaseId": rid})
    assert led.posts["pp"].state is PostState.published
    assert led.posts["pp"].media_id == rid


def test_reconcile_poll_error_log_carries_the_error_detail(tmp_path):
    # OBSERVABILITY: a persistent reconcile failure (API shape change, 404-on-every-token) must be
    # diagnosable from the log STREAM, not only by loading the ledger and reading each post's
    # error_reason. The poll-error log line must carry the err= detail.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "pp", PostState.needs_reconcile, sub="sub_1")

    def boom(sid):
        raise RuntimeError("connreset SENTINEL-ERR")

    reconcile_posts(led, cfg, get_status=boom)
    log = cfg.log_path.read_text() if cfg.log_path.exists() else ""
    assert "poll-error" in log and "SENTINEL-ERR" in log  # the error detail rides the log line


def test_reconcile_published_captures_real_id_over_fanops_token(tmp_path):
    # A fanops_ birth token is not a GET key, so a published poll body cannot overwrite it.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p1", PostState.needs_reconcile, sub="fanops_deadbeef")
    polled = []
    info = {"postSubmissionId": "blotato_99", "status": "published", "publicUrl": "https://ig.com/p/1"}

    def get_status(sid):
        polled.append(sid)
        return info

    led = reconcile_posts(led, cfg, get_status=get_status)
    assert polled == []
    assert led.posts["p1"].state is PostState.needs_reconcile
    assert led.posts["p1"].submission_id == "fanops_deadbeef"


def test_reconcile_published_without_real_id_keeps_token_not_none(tmp_path):
    # No real id in the poll body -> never overwrite the existing real backend id with None.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p1", PostState.needs_reconcile, sub="blotato_deadbeef")
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "published", "publicUrl": "https://insta/p/keep"})
    assert led.posts["p1"].state is PostState.published
    assert led.posts["p1"].submission_id == "blotato_deadbeef"  # NOT overwritten by None


def test_reconcile_published_post_is_archived(tmp_path):
    # CULM-Q3: a reconcile-recovered published post must land in the day-bucketed Posted archive too.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p1", PostState.needs_reconcile, sub="blotato_7")
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "published", "publicUrl": "https://ig/p/7"})
    assert list(cfg.published.rglob("p1.json")), "reconcile-recovered published post must be archived"


# ---- WS-R1 XC-1/XC-2/XC-6: bounded escalation out of submit/reconcile limbo ----------------------


def test_submitting_escalate_to_needs_reconcile_past_deadline_with_fake_token(tmp_path):
    # I5: a `submitting` post crash-stranded >24h on a never-real fanops_ token cannot be polled.
    # Parks needs_reconcile (no error_kind) so auto-heal can still bind. Never GET. Never failed.
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="ps",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.submitting,
            submission_id="fanops_abc",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=30)).isoformat(),
        )
    )
    polled = []
    led = reconcile_posts(led, cfg, get_status=lambda sid: polled.append(sid) or {"status": "in-progress"})
    p = led.posts["ps"]
    assert polled == []  # age ladder must not depend on a GET
    assert p.state is PostState.needs_reconcile
    assert p.error_kind is None
    assert "unpollable" in (p.error_reason or "")


def test_unpollable_age_close_stays_out_of_studio_rearm(tmp_path):
    # An aged birth token must not become failed/unknown: recover_posts rearms that bucket and
    # clears submission_id. needs_reconcile is the park; the real-id submitting rung stays.
    from datetime import datetime, timedelta

    from fanops import reconcile as rec_mod
    from fanops.studio.actions_recover import recover_posts
    from fanops.studio.views_posted import _RETRYABLE_FAILURES

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    old = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
    now = datetime.now(UTC)
    for pid, state in (("sub", PostState.submitting), ("sent", PostState.submitted)):
        led.add_post(
            Post(
                id=pid,
                parent_id="c",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=state,
                submission_id=f"fanops_{pid}",
                error_kind=ErrorKind.unknown,
                scheduled_time=old,
            )
        )
    led.add_post(
        Post(
            id="parked",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="fanops_parked",
            error_kind=ErrorKind.unknown,
            scheduled_time=old,
        )
    )
    led.add_post(
        Post(
            id="real",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.submitting,
            submission_id="blotato_REAL_1",
            scheduled_time=old,
        )
    )
    for pid in ("sub", "sent"):
        term = rec_mod._apply_age_terminal(led.posts[pid], now)
        assert term["update"]["state"] is PostState.needs_reconcile
        assert term["update"]["error_kind"] is None
        assert "submission_id" not in term["update"]
    assert rec_mod._apply_age_terminal(led.posts["parked"], now) is None
    real_term = rec_mod._apply_age_terminal(led.posts["real"], now)
    assert real_term["update"]["state"] is PostState.needs_reconcile
    assert real_term["update"].get("error_kind") is not ErrorKind.unknown
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "in-progress"})
    for pid in ("sub", "sent"):
        p = led.posts[pid]
        assert p.state is PostState.needs_reconcile
        assert p.error_kind is None
        assert p.submission_id == f"fanops_{pid}"
        assert "unpollable" in (p.error_reason or "")
    assert led.posts["parked"].state is PostState.rejected
    assert led.posts["parked"].submission_id == "fanops_parked"
    assert led.posts["parked"].state is not PostState.queued
    assert led.posts["real"].state is PostState.needs_reconcile
    assert led.posts["real"].submission_id == "blotato_REAL_1"
    assert "escalated" in (led.posts["real"].error_reason or "")
    led.save()
    recover_posts(cfg, ["sub", "sent", "parked", "real"], action="retry", reason="probe")
    after = Ledger.load(cfg)
    for pid in ("sub", "sent"):
        assert after.posts[pid].state is PostState.needs_reconcile
        assert after.posts[pid].state is not PostState.queued
        assert after.posts[pid].submission_id == led.posts[pid].submission_id
    assert after.posts["parked"].state is PostState.rejected
    assert after.posts["parked"].state is not PostState.queued
    assert after.posts["parked"].submission_id == "fanops_parked"
    assert after.posts["real"].submission_id == "blotato_REAL_1"
    assert after.posts["real"].state is not PostState.queued
    assert "unknown" in _RETRYABLE_FAILURES


def test_submitting_not_escalated_when_fresh(tmp_path):
    # A submitting post only a few hours past schedule is left untouched (slow submit, not crash-stranded).
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pf",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.submitting,
            submission_id="fanops_abc",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=2)).isoformat(),
        )
    )
    polled = []
    led = reconcile_posts(led, cfg, get_status=lambda sid: polled.append(sid) or {"status": "in-progress"})
    assert polled == []
    assert led.posts["pf"].state is PostState.submitting


def test_submitting_real_token_ALSO_escalates_past_deadline(tmp_path):
    # RC-2/S04: a submitting post >24h past schedule escalates REGARDLESS of token provenance. The old code
    # left a REAL-token post submitting forever on the false assumption 'its status WILL resolve'
    # (reconcile.py:76) — false when the platform deleted the post or the integration was removed. PD-2 (a):
    # the SAME age ladder applies to a real id. (Escalation moves it to needs_reconcile — still polled, NOT
    # a re-queueable state, so it cannot double-post.) This INVERTS the pre-S04 characterization test.
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pr",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.submitting,
            submission_id="blotato_REAL_1",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=30)).isoformat(),
        )
    )
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "in-progress"})
    assert led.posts["pr"].state is PostState.needs_reconcile  # real token -> ALSO escalates (RC-2)
    assert "escalated" in (led.posts["pr"].error_reason or "")


def test_no_age_makes_an_unresolved_post_terminal(tmp_path):
    # Aged needs_reconcile birth token, no live lineage: not in-flight. One terminal reason.
    # A second pass does not rewrite it. Never GET. Not queued — can_promote is false.
    from datetime import datetime, timedelta

    from fanops.post.publish_requeue import _requeue_rate_limited_for_daemon
    from fanops.reconcile import _BIRTH_NOT_PROMOTABLE
    from fanops.studio.views_schedule import inflight_watch

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pg",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="fanops_abc",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=80)).isoformat(),
        )
    )
    polled = []
    led = reconcile_posts(led, cfg, get_status=lambda sid: polled.append(sid) or {"status": "unknown"})
    p = led.posts["pg"]
    assert polled == []
    assert p.state is PostState.rejected
    assert p.submission_id == "fanops_abc"
    assert p.error_reason == _BIRTH_NOT_PROMOTABLE
    assert p.error_kind is None
    assert [r.post_id for r in inflight_watch(led, cfg)] == []
    snap = p.model_dump()
    led = reconcile_posts(led, cfg, get_status=lambda sid: polled.append(sid) or {"status": "unknown"})
    assert polled == []
    assert led.posts["pg"].model_dump() == snap
    led.save()
    assert _requeue_rate_limited_for_daemon(cfg) == 0
    assert Ledger.load(cfg).posts["pg"].state is PostState.rejected


@pytest.mark.parametrize(
    "legacy",
    [
        "reconcile poll error: connreset SENTINEL",  # the deleted transient stamp
        "stuck unknown ~80h past schedule — check the channel",  # the deleted lateness breadcrumb
        "unresolved 96h past schedule; verify on the channel manually",  # the deleted terminal label
    ],
)
def test_no_legacy_reason_latches_a_post_out_of_the_pass(tmp_path, legacy):
    # THE DISPOSAL PROOF for every row the deleted machinery already wrote. Those rows are still in the
    # live ledger and no operator step exists to clear them; the labeled ones were skipped at the loop head
    # FOREVER, so the label was its own latch and an outage the backend had long since resolved could never
    # be observed away. No value of error_reason is read by this module any more, so the first pass that
    # sees the row PUBLISHED promotes the post — permalink and media_id included — and clears the stale
    # reason. (The exact deleted sentinel is deliberately not reproduced here: the acceptance grep for its
    # vocabulary must come back empty, and the property proven is the stronger one — NO string latches.)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    url, rid = "https://www.instagram.com/reel/DZvZ8Itkaxz/", "17841456789012345"
    led.add_post(
        Post(
            id="pg",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="z_real_1",
            error_reason=legacy,
            public_url="https://www.instagram.com/p/pg/",
        )
    )
    calls = []

    def get_status(sid):
        calls.append(sid)
        return {"status": "published", "publicUrl": url, "releaseId": rid}

    led = reconcile_posts(led, cfg, get_status=get_status)
    p = led.posts["pg"]
    assert calls == ["z_real_1"]  # visited — the reason no longer suppresses it
    assert p.state is PostState.published
    assert p.public_url == url and p.media_id == rid  # promotion carries permalink + media_id, same pass
    assert p.error_reason is None  # the stale reason does not survive the resolution


def test_a_real_token_past_the_old_horizon_is_also_untouched(tmp_path):
    # The other half of the inversion, on the axis the OLD ladder was widened over: token provenance. A
    # real backend id 80h past schedule was given up exactly like a fake one. Now neither is: the token
    # kind never mattered to the question, and the question is no longer asked by an age.
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pr",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="z_REAL_1",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=80)).isoformat(),
        )
    )
    before = led.posts["pr"].model_dump()
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "in-progress"})
    assert led.posts["pr"].model_dump() == before


# ── S04 / RC-2: the terminal ladder is a pure function of (state, age) ───────────────────────────
@pytest.mark.parametrize(
    "backend,poll,token,reason",
    list(
        itertools.product(
            ["zernio"],
            ["published", "failed", "unknown", "raises"],
            ["fanops_FAKE", "blotato_REAL"],
            ["", "stuck 9h past schedule — check the channel"],
        )
    ),
)
def test_terminal_ladder_matrix(tmp_path, backend, poll, token, reason, monkeypatch):
    # A needs_reconcile post 73h past schedule. A real id is decided by the OBSERVATION: published/failed
    # resolves it; unknown or a raising read leaves the row BYTE-IDENTICAL (never guessed failed). A
    # fanops_ birth token is not polled. Past the escalate window, with no live lineage, it leaves the
    # in-flight strip as rejected — not queued, not failed, birth token kept.
    monkeypatch.setenv("FANOPS_POSTER", backend)
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="m",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id=token,
            error_reason=(reason or None),
            scheduled_time=(datetime.now(UTC) - timedelta(hours=73)).isoformat(),
        )
    )
    before = led.posts["m"].model_dump()
    polled = []

    def get_status(sid):
        polled.append(sid)
        if poll == "raises":
            raise RuntimeError(f"{backend} 404")
        if poll == "published":
            return {"status": "published", "publicUrl": "https://x/p/1", "postSubmissionId": "z_REAL"}
        if poll == "failed":
            return {"status": "failed", "errorMessage": "rejected"}
        return {"status": "unknown"}

    led = reconcile_posts(led, cfg, get_status=get_status)
    p = led.posts["m"]
    assert p.state is not PostState.submitting  # NEVER stranded — the point of the fix, in every cell
    if token.startswith("fanops_"):
        assert polled == []  # birth token is not a GET key
        assert p.state is PostState.rejected  # aged, no live lineage: off the strip
        assert p.state is not PostState.queued  # cannot promote — not a second send
        assert p.state is not PostState.failed
        assert p.submission_id == token  # birth token kept; no vendor id invented
        assert p.error_kind is None
        assert p.error_reason == "no vendor id past escalate window: lineage cannot promote"
    elif poll == "published":
        assert polled == [token]
        assert p.state is PostState.published  # the observation RESOLVES it — never discarded
    elif poll == "failed":
        assert polled == [token]
        assert p.state is PostState.failed
    else:  # unknown / raises -> no observation to act on...
        assert polled == [token]
        assert p.model_dump() == before  # ...so ZERO ledger bytes, in every one of the cells
        assert p.state is not PostState.failed  # ...and never GUESSED re-queueable (double-post)


def test_needs_reconcile_poll_promotes_within_the_window_before_giveup(tmp_path):
    # Ladder does not blind the reconciler: a needs_reconcile post WITHIN the give-up window (age < 72h) is
    # still POLLED, and a published poll promotes it. The terminal only pre-empts the poll ONCE past 72h — so
    # a genuine resolution before the deadline is never discarded (this is why escalation at 24h -> the still-
    # polled needs_reconcile column recovers a real post in the 24h..72h window).
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pw",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="blotato_REAL",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=48)).isoformat(),
        )
    )
    led = reconcile_posts(
        led,
        cfg,
        get_status=lambda sid: {
            "postSubmissionId": "blotato_REAL",
            "status": "published",
            "publicUrl": "https://ig.com/p/x",
        },
    )
    assert led.posts["pw"].state is PostState.published


def test_an_unresolved_observation_never_writes_a_re_queueable_state(tmp_path):
    # PRESERVATION — the double-post safety the whole design rests on, restated for the per-post read. `failed` is
    # RE-QUEUEABLE (_requeue_transient_failed_for_daemon reads posts_in_state(failed)), so anything able to
    # write it from an ABSENCE of evidence licences a second publish of a post that may well be live. An
    # unresolved observation therefore writes no state at all — not `failed`, not a label, nothing.
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pl",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="blotato_REAL",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=80)).isoformat(),
        )
    )
    before = led.posts["pl"].model_dump()
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "unknown"})
    p = led.posts["pl"]
    assert p.state is PostState.needs_reconcile  # state UNCHANGED
    assert p.state is not PostState.failed  # explicitly NOT re-queueable
    assert p.model_dump() == before  # and not a byte of anything else, either


def test_reconcile_visits_a_post_carrying_a_transient_reason(tmp_path, mocker):
    # A post carrying a pre-existing reason must STILL be visited — the any-non-empty-error_reason latch made
    # it silent from pass one. It is visited AND its reason is left alone: the visit no longer overwrites the
    # field, because nothing in this pass has anything true to say about why the post is unresolved.
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    reason = "reconcile poll error: transient boom"
    led.add_post(
        Post(
            id="pt",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.submitting,
            submission_id="fanops_x",
            error_reason=reason,
            scheduled_time=(datetime.now(UTC) - timedelta(hours=10)).isoformat(),
        )
    )
    polled = []
    led = reconcile_posts(led, cfg, get_status=lambda sid: polled.append(sid) or {"status": "scheduled"})
    assert polled == []
    log = cfg.log_path.read_text() if cfg.log_path.exists() else ""
    assert "client token is not a backend id" in log, "a transient-reason client-token post was NOT visited"
    assert led.posts["pt"].error_reason == reason  # visited, and NOT re-stamped


def test_reconcile_never_guesses_a_fate_on_error(tmp_path):
    # CONTRACT — the prime directive. A RAISING poll is not evidence a post failed/published. Within the
    # deadlines, such a post is PARKED (state untouched), never guessed into a terminal.
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pu",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="blotato_REAL",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=10)).isoformat(),
        )
    )

    def raises(sid):
        raise RuntimeError("boom")

    led = reconcile_posts(led, cfg, get_status=raises)
    assert led.posts["pu"].state is PostState.needs_reconcile  # parked, NOT guessed
    assert led.posts["pu"].state not in (PostState.failed, PostState.published)


def test_report_terminals_previews_the_escalation_and_the_lateness_and_writes_nothing(tmp_path):
    # MOL-791: the preview carries TWO row kinds in ONE shape, told apart by would_set_state vs state.
    #   esc   — 30h `submitting`, CLIENT token: I5 unpollable close fires (would_set_state MOVES to
    #           needs_reconcile). No lateness row: a fanops_ token can never match a backend row.
    #   old   — 80h `needs_reconcile`, REAL id, never resolved: the deleted give-up rung would have
    #           declared it lost; now it previews as LATENESS ONLY (would_set_state == state).
    #   fresh — 2h `submitting`, client token: previews nothing at all.
    # And, as before, the whole call WRITES NOTHING.
    from datetime import datetime, timedelta

    from fanops.reconcile import report_terminals

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="esc",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.submitting,
            submission_id="fanops_y",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=30)).isoformat(),
        )
    )
    led.add_post(
        Post(
            id="old",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="blotato_REAL",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=80)).isoformat(),
        )
    )
    led.add_post(
        Post(
            id="fresh",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.submitting,
            submission_id="fanops_z",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=2)).isoformat(),
        )
    )
    rows = report_terminals(led)
    writes = [r for r in rows if r["would_set_state"] != r["state"]]
    late = [r for r in rows if r["would_set_state"] == r["state"]]
    assert [r["post_id"] for r in writes] == ["esc"]  # the unpollable close, and only it, would write
    assert writes[0]["would_set_state"] == "needs_reconcile" and "unpollable" in writes[0]["reason"]
    assert [r["post_id"] for r in late] == ["old"]  # esc (client token) + fresh (on time) are silent
    assert late[0]["state"] == "needs_reconcile" and late[0]["event"] == "note lateness"
    assert late[0]["reason"] == "80h past scheduled_time"
    assert set(late[0]) == set(writes[0])  # ONE row shape — cli.py's loop renders both
    assert led.posts["esc"].error_reason is None  # WROTE NOTHING — pure preview
    assert led.posts["esc"].state is PostState.submitting
    assert led.posts["old"].error_reason is None and led.posts["old"].state is PostState.needs_reconcile


def test_pending_lateness_lists_only_overdue_pending_posts(tmp_path):
    # MOL-791: lateness is "the backend has not published by the schedule": a pending post past its
    # scheduled_time is late; one scheduled in the future is not, and neither is a resting post.
    # When it was sent does not matter: Publish now sent both an hour ago.
    from datetime import datetime, timedelta

    from fanops.reconcile import pending_lateness

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    stale = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
    sent = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    led.add_post(
        Post(
            id="silent",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="z_1",
            scheduled_time=stale,
            submission_started_at=sent,
        )
    )
    led.add_post(
        Post(
            id="future",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.submitting,
            submission_id="z_3",
            scheduled_time=(datetime.now(UTC) + timedelta(hours=3)).isoformat(),
            submission_started_at=sent,
        )
    )
    led.add_post(
        Post(
            id="done",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            submission_id="z_2",
            scheduled_time=stale,
            public_url="https://www.instagram.com/p/done/",
        )
    )
    rows = pending_lateness(led)
    assert [r["post_id"] for r in rows] == ["silent"]
    assert rows[0] == {"post_id": "silent", "platform": "instagram", "hours_late": 30}


def test_a_parked_post_is_re_visited_and_re_logged_every_pass(tmp_path, mocker):
    # The XC-6 dedup is GONE, and it should be. It keyed on the stuck breadcrumb: the stamp WAS the
    # suppression key, so the very act of recording that a post was stuck stopped the log stream ever
    # mentioning it again. With nothing stamped, nothing suppresses — a post that is still unresolved is
    # visited and logged on EVERY pass (which is what a monitor needs), while the ledger row does not move
    # a byte across either of them.
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pk",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="fanops_abc",
            scheduled_time=(datetime.now(UTC) - timedelta(hours=10)).isoformat(),
        )
    )
    before = led.posts["pk"].model_dump()
    polled = []

    def gs(sid):
        polled.append(sid)
        return {"status": "scheduled"}

    led = reconcile_posts(led, cfg, get_status=gs)  # pass 1
    led = reconcile_posts(led, cfg, get_status=gs)  # pass 2
    assert polled == []
    log = cfg.log_path.read_text() if cfg.log_path.exists() else ""
    skips = [ln for ln in log.splitlines() if "client token is not a backend id" in ln]
    assert len(skips) == 2  # visible on both passes, not silenced by pass 1
    assert led.posts["pk"].model_dump() == before  # ...and neither pass wrote a ledger byte


# ---- Sprint 4: heal crash-stranded submitting (no submission_id) ----
def test_heal_stranded_submitting_no_sid_back_to_queued(tmp_path):
    from datetime import datetime, timedelta

    from fanops.reconcile import heal_stranded_submitting
    from fanops.timeutil import iso_z

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    old = iso_z(datetime.now(UTC) - timedelta(hours=2))
    led.add_post(
        Post(
            id="stuck",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.submitting,
            scheduled_time=old,
            submission_id=None,
        )
    )
    led.save()
    assert heal_stranded_submitting(cfg) == 1
    assert Ledger.load(cfg).posts["stuck"].state is PostState.needs_reconcile


@pytest.mark.parametrize(("claimed_min", "slot_h", "healed"), [(1, -2, 0), (20, 24 * 14, 1)])
def test_the_heal_grace_counts_from_the_claim(tmp_path, claimed_min, slot_h, healed):
    # One minute into a Publish now of an overdue post the send is still running: healing it would discard its answer.
    from datetime import datetime, timedelta

    from fanops.reconcile import heal_stranded_submitting

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    now = datetime(2026, 12, 23, tzinfo=UTC)
    _post(led, "p", PostState.submitting, sub=None)
    led.posts["p"] = led.posts["p"].model_copy(
        update={
            "submission_started_at": (now - timedelta(minutes=claimed_min)).isoformat(),
            "scheduled_time": (now + timedelta(hours=slot_h)).isoformat(),
        }
    )
    led.save()
    assert heal_stranded_submitting(cfg, now=now) == healed


def test_heal_submitting_with_real_sid_unchanged(tmp_path):
    from datetime import datetime, timedelta

    from fanops.reconcile import heal_stranded_submitting
    from fanops.timeutil import iso_z

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    old = iso_z(datetime.now(UTC) - timedelta(hours=2))
    led.add_post(
        Post(
            id="real",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.submitting,
            scheduled_time=old,
            submission_id="cmqz_real_abc",
        )
    )
    led.save()
    assert heal_stranded_submitting(cfg) == 0
    assert Ledger.load(cfg).posts["real"].state is PostState.submitting


# ---- reconcile_due over the Zernio per-post read ----------------------------------------------------------

_IG_URL = "https://www.instagram.com/reel/DZvZ8Itkaxz/"
_IG_RID = "17841456789012345"


def _zernio_env(monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)


def _seed(cfg, pid, state, sub, *, url=None, hours_ago=1, account="a", platform=Platform.instagram, error_reason=None):
    from datetime import datetime, timedelta

    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id=pid,
            parent_id="c",
            account=account,
            account_id="1",
            platform=platform,
            caption="x",
            state=state,
            submission_id=sub,
            public_url=url,
            error_reason=error_reason,
            scheduled_time=(datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat(),
        )
    )
    led.save()
    return led


def _serve_posts(monkeypatch, bodies, *, code=200, gets=None):
    """Answer Zernio's GET /posts/{id} from `bodies` (keyed by id); `gets` collects every id asked for."""
    from types import SimpleNamespace

    def fake_get(url, **kw):
        sid = str(url).rstrip("/").rsplit("/", 1)[-1]
        if gets is not None:
            gets.append(sid)
        body = bodies.get(sid, {}) if code == 200 else {"error": "nope"}
        return SimpleNamespace(status_code=code, text="{}", json=lambda: body)

    monkeypatch.setattr("fanops.post.metrics.zernio_read.requests.get", fake_get)


def test_a_post_long_past_schedule_is_still_polled_and_promoted(tmp_path, monkeypatch):
    # THE OUTAGE REGRESSION, end to end. A post 100h past schedule is far past the horizon at which the
    # deleted ladder declared it lost and stopped looking. The pass asks the one question that can be
    # answered — what does the backend say — and it says published, so the post is promoted with its real
    # permalink and platform media id in the SAME pass.
    _zernio_env(monkeypatch)
    cfg = Config(root=tmp_path)
    _seed(cfg, "pg", PostState.needs_reconcile, "z_1", hours_ago=100)
    gets = []
    _serve_posts(
        monkeypatch,
        {
            "z_1": {
                "status": "published",
                "platforms": [{"platform": "instagram", "platformPostUrl": _IG_URL, "platformPostId": _IG_RID}],
            }
        },
        gets=gets,
    )
    reconcile_due(cfg)
    p = Ledger.load(cfg).posts["pg"]
    assert p.state is PostState.published
    assert p.public_url == _IG_URL and p.media_id == _IG_RID
    assert p.error_reason is None
    assert gets == ["z_1"]


def test_reconcile_due_polls_the_zernio_id_never_the_token(tmp_path, monkeypatch):
    # Both posts are pending. The TikTok one is a per-post Zernio GET; a `fanops_` token names no row and is
    # never asked about.
    from fanops.accounts import add_account, set_backend

    _zernio_env(monkeypatch)
    cfg = Config(root=tmp_path)
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    _seed(cfg, "tt", PostState.needs_reconcile, "6aa2bb24bf207c028b657feb", account="tt", platform=Platform.tiktok)
    _seed(cfg, "tok", PostState.needs_reconcile, "fanops_deadbeef")
    gets = []
    _serve_posts(monkeypatch, {"6aa2bb24bf207c028b657feb": {"status": "processing"}}, gets=gets)
    reconcile_due(cfg)
    assert gets == ["6aa2bb24bf207c028b657feb"]


def test_a_failed_observation_without_detail_stamps_exactly_no_detail(tmp_path):
    # The stamp other readers pin: a failed observation with no message lands the unknown kind and the
    # exact "(no detail)" reason — never a half-invented cause — and a non-TikTok row keeps its sid.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "pn", PostState.needs_reconcile, sub="z_1")
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "failed"})
    p = led.posts["pn"]
    assert p.state is PostState.failed
    assert p.error_kind is ErrorKind.unknown
    assert p.error_reason == "reconciled: poster reports failed (no detail)"
    assert p.submission_id == "z_1"


def test_a_401_on_the_status_read_halts_the_pass(tmp_path, monkeypatch):
    # A bad key makes every read fail — grinding the whole corpus against it is pointless and the halt is
    # what the CLI turns into "reconcile skipped".
    _zernio_env(monkeypatch)
    cfg = Config(root=tmp_path)
    _seed(cfg, "pn", PostState.needs_reconcile, "z_1")
    _serve_posts(monkeypatch, {}, code=401)
    with pytest.raises(ZernioAuthError):
        reconcile_due(cfg)


def test_a_client_token_post_is_never_polled_but_still_escalates(tmp_path, monkeypatch):
    # A `fanops_` idempotency token is not a backend id, so no read can answer it. It is still VISITED,
    # because the (state, age) ladder un-strands a crash-stranded submit claim — I5 parks an unpollable
    # token past 24h as needs_reconcile (never GET, no error_kind).
    _zernio_env(monkeypatch)
    cfg = Config(root=tmp_path)
    _seed(cfg, "tok", PostState.submitting, "fanops_deadbeef", hours_ago=30)
    gets = []
    _serve_posts(monkeypatch, {}, gets=gets)
    reconcile_due(cfg)
    p = Ledger.load(cfg).posts["tok"]
    assert gets == []
    assert p.state is PostState.needs_reconcile
    assert p.error_kind is None
    assert "unpollable" in (p.error_reason or "")


def test_reconcile_reads_puts_zernio_fanops_token_on_token_only_never_polled(tmp_path, monkeypatch):
    # I4: GET /posts/fanops_* 400s. A Zernio-backed birth token is token_only; a real id is still polled.
    from fanops.accounts import add_account, set_backend
    from fanops.reconcile_mirror import _reconcile_reads

    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
    cfg = Config(root=tmp_path)
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tok",
            parent_id="c",
            account="tt",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="fanops_deadbeef",
        )
    )
    led.add_post(
        Post(
            id="real",
            parent_id="c",
            account="tt",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="zernio_real_1",
        )
    )
    token_only, polled = _reconcile_reads(cfg, led, lambda *a, **k: None)
    assert [p.id for p in token_only] == ["tok"]
    assert [p.id for p in polled] == ["real"]


def _zernio_reads(monkeypatch, *, bodies, lists=None, list_boom=False, oembed="wahed_bared", seen=None):
    from types import SimpleNamespace

    lists = [] if lists is None else lists
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")

    def fake_get(url, **kw):
        u = str(url)
        params = kw.get("params") or {}
        if "tiktok.com/oembed" in u:
            return SimpleNamespace(status_code=200, text="{}", json=lambda: {"author_unique_id": oembed})
        if params.get("accountId") or "search" in params or params.get("cursor"):
            if list_boom:
                raise AssertionError("zernio_list_posts must not run when candidate auto-bind succeeds")
            if seen is not None:
                seen.append(dict(params))
            payload = {"data": lists, "pagination": {"nextCursor": None, "hasMore": False}}  # v2 GET /posts
            return SimpleNamespace(status_code=200, text="{}", json=lambda: payload)
        sid = u.rstrip("/").rsplit("/", 1)[-1]
        body = bodies[sid]
        return SimpleNamespace(status_code=200, text="{}", json=lambda: body)

    monkeypatch.setattr("fanops.post.metrics.zernio_read.requests.get", fake_get)


def test_auto_bind_promotes_verified_candidate(tmp_path, monkeypatch):
    # A body with no parsed content is not this post. The same caption text the list search
    # already accepts still auto-binds, and that pass does not call the list client.
    from fanops import reconcile as rec_mod

    cap = "unique caption for vendor lookup test"
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tiktok_unbound(led, "bare", candidate="z_bare")
    _zernio_reads(monkeypatch, bodies={"z_bare": _zernio_published_body()}, lists=[])
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    bare = out.posts["bare"]
    assert bare.state is PostState.needs_reconcile
    assert bare.submission_id == "fanops_tok"
    assert bare.caption == "beat drop #fyp"

    win = tmp_path / "win"
    win.mkdir()
    cfg2 = Config(root=win)
    led2 = Ledger.load(cfg2)
    _tiktok_unbound(led2, "p1", caption=cap, candidate="z_real")
    body = {**_zernio_published_body("https://www.tiktok.com/@wahed_bared/video/1"), "content": cap}
    _zernio_reads(monkeypatch, bodies={"z_real": body}, list_boom=True)
    out2 = rec_mod.reconcile_posts(led2, cfg2, get_status=lambda sid: {"status": "pending"})
    p = out2.posts["p1"]
    assert p.state is PostState.published
    assert p.submission_id == "z_real"
    assert p.reconcile_candidate_id is None


def test_reopen_http_207_failed_for_sid_recovery(tmp_path):
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "p207", PostState.failed, sub="fanops_x")
    led.posts["p207"] = led.posts["p207"].model_copy(update={"error_reason": "zernio http_207: (207) body withheld"})
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    assert out.posts["p207"].state is PostState.needs_reconcile
    assert "sid recovery" in (out.posts["p207"].error_reason or "")


def test_reopen_tiktok_no_detail_and_unpollable_without_candidate(tmp_path):
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _post(led, "tt_nd", PostState.failed, sub="z_hex")
    led.posts["tt_nd"] = led.posts["tt_nd"].model_copy(
        update={"platform": Platform.tiktok, "error_reason": "reconciled: poster reports failed (no detail)"}
    )
    _post(led, "tt_up", PostState.failed, sub="fanops_x")
    led.posts["tt_up"] = led.posts["tt_up"].model_copy(
        update={
            "platform": Platform.tiktok,
            "reconcile_candidate_id": None,
            "error_reason": "unpollable fanops_* after 30h: GET 400 Invalid post ID; remint maybe-sent",
        }
    )
    _post(led, "ig_nd", PostState.failed, sub="z_ig_1")
    led.posts["ig_nd"] = led.posts["ig_nd"].model_copy(
        update={"error_kind": ErrorKind.unknown, "error_reason": "reconciled: poster reports failed (no detail)"}
    )
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    assert out.posts["tt_nd"].state is PostState.needs_reconcile
    assert "poster reports failed (no detail)" in (out.posts["tt_nd"].error_reason or "")
    assert out.posts["tt_up"].state is PostState.needs_reconcile
    assert "unpollable fanops_*" in (out.posts["tt_up"].error_reason or "")
    assert "GET 400" in (out.posts["tt_up"].error_reason or "")
    assert "maybe-sent" in (out.posts["tt_up"].error_reason or "")
    assert "sid recovery" not in (out.posts["tt_up"].error_reason or "")
    assert out.posts["ig_nd"].state is PostState.failed


def test_no_detail_without_sid_is_not_stolen_from_remint(tmp_path):
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tt_ns",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.failed,
            submission_id=None,
            error_kind=ErrorKind.transient,
            error_reason="reconciled: poster reports failed (no detail)",
        )
    )
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    p = out.posts["tt_ns"]
    assert p.state is PostState.failed
    assert p.error_kind is ErrorKind.transient
    assert p.submission_id is None


def test_restore_heal_stamp_on_tiktok_birth_token(tmp_path):
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tt_heal",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="fanops_deadbeef",
            error_reason="healed: reopening misclassified failed for sid recovery",
        )
    )
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    p = out.posts["tt_heal"]
    assert p.state is PostState.needs_reconcile
    assert p.submission_id == "fanops_deadbeef"
    assert p.error_reason == "unpollable fanops_* after 24h: GET 400 Invalid post ID; remint maybe-sent"


def _zernio_due_cfg(tmp_path, monkeypatch):
    from fanops.accounts import add_account, set_backend

    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
    cfg = Config(root=tmp_path)
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    return cfg


def test_reconcile_due_tiktok_failed_hex_husk_remints_same_pass(tmp_path, monkeypatch):
    from types import SimpleNamespace

    capacity = "TikTok direct posting is at capacity right now."
    body = {"post": {"platforms": [{"status": "failed", "errorMessage": capacity}]}}
    monkeypatch.setattr(
        "fanops.post.metrics.zernio_read.requests.get",
        lambda *a, **k: SimpleNamespace(status_code=200, text="{}", json=lambda: body),
    )
    cfg = _zernio_due_cfg(tmp_path, monkeypatch)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tt_hex",
            parent_id="c",
            account="tt",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.failed,
            submission_id="6aa2bb24bf207c028b657feb",
            error_kind=ErrorKind.unknown,
            error_reason="reconciled: poster reports failed (no detail)",
        )
    )
    led.save()
    reconcile_due(cfg)
    p = Ledger.load(cfg).posts["tt_hex"]
    assert p.state is PostState.failed
    assert p.error_kind is ErrorKind.transient
    assert p.submission_id is None
    assert capacity in (p.error_reason or "")
    log = cfg.log_path.read_text() if cfg.log_path.exists() else ""
    assert "stale poll" not in log


def test_reconcile_due_tiktok_failed_fanops_parks_not_reminted(tmp_path, monkeypatch):
    _zernio_reads(monkeypatch, bodies={}, lists=[])
    cfg = _zernio_due_cfg(tmp_path, monkeypatch)
    unpollable = "unpollable fanops_* after 24h: GET 400 Invalid post ID; remint maybe-sent"
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tt_tok",
            parent_id="c",
            account="tt",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.failed,
            submission_id="fanops_dd1d40908f62",
            error_kind=ErrorKind.unknown,
            error_reason=unpollable,
        )
    )
    led.save()
    reconcile_due(cfg)
    p = Ledger.load(cfg).posts["tt_tok"]
    assert p.state is PostState.needs_reconcile
    assert p.submission_id == "fanops_dd1d40908f62"
    assert p.error_reason == unpollable


def test_reconcile_reads_zernio_queued_real_sid_not_polled(tmp_path, monkeypatch):
    from fanops.reconcile_mirror import _reconcile_reads

    cfg = _zernio_due_cfg(tmp_path, monkeypatch)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tt_q",
            parent_id="c",
            account="tt",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.queued,
            submission_id="6aa2bb24bf207c028b657feb",
        )
    )
    token_only, polled = _reconcile_reads(cfg, led, lambda *a, **k: None)
    assert [p.id for p in polled] == []
    assert [p.id for p in token_only] == []


def test_reconcile_reads_skips_a_channel_still_routed_to_the_retired_backend(tmp_path, monkeypatch):
    # accounts.json still routes the channel to Postiz (retired): it resolves to no provider, and a live
    # FANOPS_POSTER never re-bridges it — its id belongs to the retired backend. Logged as work not done; the
    # unregistered handle beside it still bridges to the global and is polled.
    import json

    from fanops.reconcile_mirror import _reconcile_reads

    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "a",
                        "account_id": "",
                        "platforms": ["instagram"],
                        "status": "active",
                        "integrations": {"instagram": "i1"},
                        "backends": {"instagram": "postiz"},
                    }
                ]
            }
        )
    )
    led = Ledger.load(cfg)
    _post(led, "pr", PostState.needs_reconcile, sub="real_1")  # account "a": the retired route
    led.add_post(
        Post(
            id="pb",
            parent_id="c",
            account="b",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="real_2",
        )
    )
    logs = []
    token_only, polled = _reconcile_reads(cfg, led, lambda *a, **k: logs.append(a))
    assert token_only == [] and [p.id for p in polled] == ["pb"]
    assert ("reconcile", "pr", "skipped: no live provider") in logs


def _tiktok_unbound(
    led, pid, *, sub="fanops_tok", caption="beat drop #fyp", account_id="integ-1", scheduled_time=None, candidate=None
):
    from datetime import datetime

    led.add_post(
        Post(
            id=pid,
            parent_id="c",
            account="tt",
            account_id=account_id,
            platform=Platform.tiktok,
            caption=caption,
            state=PostState.needs_reconcile,
            submission_id=sub,
            scheduled_time=scheduled_time or datetime.now(UTC).isoformat(),
            reconcile_candidate_id=candidate,
        )
    )


def _zernio_published_body(url="https://www.tiktok.com/@wahed_bared/video/9"):
    return {
        "status": "published",
        "platforms": [
            {"platform": "tiktok", "accountId": "integ-1", "username": "wahed_bared", "platformPostUrl": url}
        ],
    }


def test_vendor_lookup_follows_the_cursor_and_stops_at_its_page_bound(tmp_path, monkeypatch):
    # v2 GET /posts pages by cursor, and a search page can be short or empty while hasMore holds: the caption match
    # on page 2 is found, and a list whose hasMore never clears is read at most _VENDOR_LOOKUP_MAX_PAGES times.
    from types import SimpleNamespace

    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cap = "unique caption for vendor lookup test"
    _tiktok_unbound(led, "pv", caption=cap)
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
    cursors = []

    def fake_get(url, params=None, **kw):
        u, params = str(url), params or {}
        if "tiktok.com/oembed" in u:
            return SimpleNamespace(status_code=200, text="{}", json=lambda: {"author_unique_id": "wahed_bared"})
        if "search" in params:
            cursors.append(params.get("cursor"))
            page = len(cursors)
            body = {
                "data": [{"id": "z_vendor", "content": cap}] if page == 2 else [],
                "pagination": {"nextCursor": f"c{page + 1}", "hasMore": True},
            }
            return SimpleNamespace(status_code=200, text="{}", json=lambda: body)
        return SimpleNamespace(status_code=200, text="{}", json=lambda: _zernio_published_body())

    monkeypatch.setattr("fanops.post.metrics.zernio_read.requests.get", fake_get)
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    assert rec_mod._VENDOR_LOOKUP_MAX_PAGES == 3
    assert cursors == [None, "c2", "c3"]
    assert out.posts["pv"].state is PostState.published and out.posts["pv"].submission_id == "z_vendor"


def test_vendor_lookup_promotes_unique_caption_match(tmp_path, monkeypatch):
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cap = "unique caption for vendor lookup test"
    _tiktok_unbound(led, "pv", caption=cap)
    _zernio_reads(
        monkeypatch, bodies={"z_vendor": _zernio_published_body()}, lists=[{"id": "z_vendor", "content": cap}]
    )
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    p = out.posts["pv"]
    assert p.state is PostState.published
    assert p.submission_id == "z_vendor"


def test_vendor_lookup_searches_the_days_around_the_send(tmp_path, monkeypatch):
    # Publish now sent the post two weeks ahead of its slot and the answer was lost. Zernio lists it on the day it was
    # sent, so that is where to look: a search around the slot finds nothing, and the post would be sent again.
    from datetime import datetime, timedelta

    from fanops.timeutil import parse_iso

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _live_lineage(led)
    cap, sent = "unique caption for vendor lookup test", datetime(2026, 12, 22, 4, tzinfo=UTC)
    _tiktok_unbound(led, "pv", sub=None, caption=cap, scheduled_time=(sent + timedelta(days=15)).isoformat())
    led.posts["pv"] = led.posts["pv"].model_copy(update={"submission_started_at": sent.isoformat()})
    seen = []
    _zernio_reads(
        monkeypatch,
        seen=seen,
        bodies={"z_vendor": _zernio_published_body()},
        lists=[{"id": "z_vendor", "content": cap}],
    )
    out = reconcile_posts(led, cfg, now=sent + timedelta(hours=25), get_status=lambda sid: {"status": "pending"})
    assert seen and all(parse_iso(q["fromDate"]) <= sent <= parse_iso(q["toDate"]) for q in seen)
    assert (out.posts["pv"].state, out.posts["pv"].submission_id) == (PostState.published, "z_vendor")


def test_vendor_lookup_search_ignores_rows_that_are_not_this_caption(tmp_path, monkeypatch):
    # One search page can return someone else's post. Only the caption match is admitted.
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cap = "unique caption for vendor lookup test"
    _tiktok_unbound(led, "pv", caption=cap)
    _zernio_reads(
        monkeypatch,
        bodies={"z_mine": _zernio_published_body()},
        lists=[
            {"id": "z_other", "content": "someone else's post"},
            {"id": "z_mine", "content": cap},
        ],
    )
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    p = out.posts["pv"]
    assert p.state is PostState.published
    assert p.submission_id == "z_mine"


@pytest.mark.parametrize("extra", [{}, {"caption": "unique caption for vendor lookup test"}])
def test_vendor_lookup_search_without_parsed_caption_does_not_promote(tmp_path, monkeypatch, extra):
    # ONE hit, published on this account, with nothing under `content` (bare, or the text under
    # another key). A second row would refuse as ambiguous and never reach the caption read.
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cap = "unique caption for vendor lookup test"
    _tiktok_unbound(led, "pv", caption=cap)
    _zernio_reads(monkeypatch, bodies={"z_vendor": _zernio_published_body()}, lists=[{"id": "z_vendor", **extra}])
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    p = out.posts["pv"]
    assert p.state is PostState.needs_reconcile
    assert p.submission_id == "fanops_tok"


def test_vendor_lookup_nested_content_match_promotes(tmp_path, monkeypatch):
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cap = "unique caption for vendor lookup test"
    _tiktok_unbound(led, "pv", caption=cap)
    _zernio_reads(
        monkeypatch, bodies={"z_vendor": _zernio_published_body()}, lists=[{"id": "z_vendor", "post": {"content": cap}}]
    )
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    assert out.posts["pv"].state is PostState.published
    assert out.posts["pv"].submission_id == "z_vendor"


def test_vendor_lookup_wrong_caption_does_not_promote(tmp_path, monkeypatch):
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tiktok_unbound(led, "pv", caption="unique caption for vendor lookup test")
    _zernio_reads(
        monkeypatch,
        bodies={"z_vendor": _zernio_published_body()},
        lists=[{"id": "z_vendor", "content": "a different tiktok"}],
    )
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    assert out.posts["pv"].state is PostState.needs_reconcile
    assert out.posts["pv"].submission_id == "fanops_tok"


def test_vendor_lookup_searches_and_matches_sent_content_over_the_current_caption(tmp_path, monkeypatch):
    # Zernio holds what was sent. The caption moved after the send: the row carrying the moved
    # caption is another post, the row carrying the stamped sent_content is this one.
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    sent, moved = "what zernio was sent #fyp", "caption edited after the send"
    _tiktok_unbound(led, "pv", caption=moved)
    led.posts["pv"] = led.posts["pv"].model_copy(update={"sent_content": sent})
    mine, other = "https://www.tiktok.com/@wahed_bared/video/9", "https://www.tiktok.com/@wahed_bared/video/8"
    seen = []
    _zernio_reads(
        monkeypatch,
        seen=seen,
        bodies={"z_sent": _zernio_published_body(mine), "z_moved": _zernio_published_body(other)},
        lists=[{"id": "z_moved", "content": moved}, {"id": "z_sent", "content": sent}],
    )
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    p = out.posts["pv"]
    assert p.state is PostState.published
    assert p.submission_id == "z_sent"
    assert p.public_url == mine
    assert {q.get("search") for q in seen} == {sent}


def test_vendor_lookup_does_not_promote_id_another_post_holds(tmp_path, monkeypatch):
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cap = "unique caption for vendor lookup test"
    _tiktok_unbound(led, "pv", caption=cap)
    led.add_post(
        Post(
            id="other",
            parent_id="c",
            account="tt",
            account_id="integ-2",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.published,
            submission_id="z_vendor",
            public_url="https://www.tiktok.com/@other/video/1",
        )
    )
    _zernio_reads(
        monkeypatch, bodies={"z_vendor": _zernio_published_body()}, lists=[{"id": "z_vendor", "content": cap}]
    )
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    assert out.posts["pv"].state is PostState.needs_reconcile
    assert out.posts["pv"].submission_id == "fanops_tok"
    assert out.posts["other"].submission_id == "z_vendor"
    assert out.posts["other"].state is PostState.published


def test_vendor_lookup_permalink_promotes_without_caption(tmp_path, monkeypatch):
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    url = "https://www.tiktok.com/@wahed_bared/video/9"
    _tiktok_unbound(led, "pv", caption="unique caption for vendor lookup test")
    led.posts["pv"] = led.posts["pv"].model_copy(update={"public_url": url})
    _zernio_reads(
        monkeypatch,
        bodies={"z_vendor": _zernio_published_body(url)},
        lists=[{"id": "z_vendor", "platforms": [{"platformPostUrl": url}]}],
    )
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    assert out.posts["pv"].state is PostState.published
    assert out.posts["pv"].submission_id == "z_vendor"


def test_promote_bound_publish_refuses_held_id(tmp_path):
    # Both binds (candidate and vendor lookup) promote here, so a held id is refused on either.
    from datetime import datetime

    from fanops import reconcile as rec_mod
    from fanops.log import get_logger

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tiktok_unbound(led, "pv", caption="unique caption for vendor lookup test")
    led.add_post(
        Post(
            id="other",
            parent_id="c",
            account="tt",
            account_id="integ-2",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.published,
            submission_id="z_held",
            public_url="https://www.tiktok.com/@other/video/2",
        )
    )
    post = led.posts["pv"]
    log = get_logger(cfg)
    now = datetime.now(UTC)
    url = "https://www.tiktok.com/@wahed_bared/video/9"
    assert rec_mod._promote_bound_publish(cfg, led, post, log, now, captured_url=url, new_sub="z_held") is False
    assert led.posts["pv"].state is PostState.needs_reconcile
    assert led.posts["pv"].submission_id == "fanops_tok"
    assert rec_mod._promote_bound_publish(cfg, led, post, log, now, captured_url=url, new_sub="z_new") is True
    assert led.posts["pv"].state is PostState.published
    assert led.posts["pv"].submission_id == "z_new"
    assert led.posts["other"].submission_id == "z_held"


def test_vendor_lookup_ambiguous_refuses_bind(tmp_path, monkeypatch):
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cap = "shared hashtag caption"
    _tiktok_unbound(led, "pamb", caption=cap)
    _zernio_reads(monkeypatch, bodies={}, lists=[{"id": "z_a", "content": cap}, {"id": "z_b", "content": cap}])
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    assert out.posts["pamb"].state is PostState.needs_reconcile
    assert out.posts["pamb"].submission_id == "fanops_tok"


def test_vendor_lookup_skipped_when_candidate_auto_bind_wins(tmp_path, monkeypatch):
    # No parsed content does not publish (heal falls through; an empty list still is not this post).
    # Content equal to the caption search text auto-binds, so the list client is not called.
    from fanops import reconcile as rec_mod

    cap = "unique caption for vendor lookup test"
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tiktok_unbound(led, "bare", candidate="z_bare")
    _zernio_reads(monkeypatch, bodies={"z_bare": _zernio_published_body()}, lists=[])
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    bare = out.posts["bare"]
    assert bare.state is PostState.needs_reconcile
    assert bare.submission_id == "fanops_tok"
    assert bare.caption == "beat drop #fyp"

    win = tmp_path / "win"
    win.mkdir()
    cfg2 = Config(root=win)
    led2 = Ledger.load(cfg2)
    _tiktok_unbound(led2, "pcand", caption=cap, candidate="z_cand")
    body = {**_zernio_published_body("https://www.tiktok.com/@wahed_bared/video/1"), "content": cap}
    _zernio_reads(monkeypatch, bodies={"z_cand": body}, list_boom=True)
    out2 = rec_mod.reconcile_posts(led2, cfg2, get_status=lambda sid: {"status": "pending"})
    assert out2.posts["pcand"].state is PostState.published
    assert out2.posts["pcand"].submission_id == "z_cand"


def test_bound_publish_writes_body_permalink_not_public_url_hint(tmp_path, monkeypatch):
    # post.public_url is a different live video on the same account. The written URL is the body permalink.
    from fanops import reconcile as rec_mod

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cap = "unique caption for vendor lookup test"
    hint = "https://www.tiktok.com/@wahed_bared/video/1"
    body_url = "https://www.tiktok.com/@wahed_bared/video/9"
    _tiktok_unbound(led, "pv", caption=cap)
    led.posts["pv"] = led.posts["pv"].model_copy(update={"public_url": hint})
    _zernio_reads(
        monkeypatch,
        bodies={"z_vendor": {**_zernio_published_body(body_url), "content": cap}},
        lists=[{"id": "z_vendor", "content": cap}],
    )
    out = rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {"status": "pending"})
    p = out.posts["pv"]
    assert p.state is PostState.published
    assert p.submission_id == "z_vendor"
    assert p.public_url == body_url


def _live_lineage(led):
    from fanops.models import Clip, Moment

    led.moments["m1"] = Moment(id="m1", parent_id="src", start=0.0, end=1.0, reason="worth posting")
    led.clips["c"] = Clip(id="c", parent_id="m1", path="c.mp4")


def test_aged_birth_token_remints_onto_a_future_slot(tmp_path):
    # can_promote: clear the unpollable reason, queued, future slot, birth token kept.
    # A real vendor id on a live lineage is not queued. A birth token inside the window stays.
    from datetime import datetime, timedelta

    from fanops.studio.views_schedule import inflight_watch
    from fanops.timeutil import parse_iso

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _live_lineage(led)
    now = datetime(2026, 11, 1, tzinfo=UTC)
    old = (now - timedelta(hours=40)).isoformat()
    fresh = (now - timedelta(hours=2)).isoformat()
    reason = "unpollable fanops_* after 40h: GET 400 Invalid post ID; remint maybe-sent"
    for pid in ("b1", "b2"):
        led.add_post(
            Post(
                id=pid,
                parent_id="c",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.needs_reconcile,
                submission_id=f"fanops_{pid}",
                error_reason=reason,
                scheduled_time=old,
            )
        )
    led.add_post(
        Post(
            id="young",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="fanops_young",
            error_reason=reason,
            scheduled_time=fresh,
        )
    )
    led.add_post(
        Post(
            id="real",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="blotato_REAL_9",
            error_reason=reason,
            scheduled_time=old,
        )
    )
    polled = []
    led = reconcile_posts(led, cfg, now=now, get_status=lambda sid: polled.append(sid) or {"status": "in-progress"})
    assert "fanops_b1" not in polled and "fanops_b2" not in polled
    assert polled == ["blotato_REAL_9"]
    times = set()
    for pid in ("b1", "b2"):
        p = led.posts[pid]
        assert p.state is PostState.queued
        assert p.submission_id == f"fanops_{pid}"
        assert p.error_reason is None
        assert p.error_kind is None
        when = parse_iso(p.scheduled_time)
        assert when > now
        times.add(p.scheduled_time)
    assert len(times) == 2
    assert led.posts["young"].state is PostState.needs_reconcile
    assert led.posts["young"].scheduled_time == fresh
    real = led.posts["real"]
    assert real.state is PostState.needs_reconcile
    assert real.submission_id == "blotato_REAL_9"
    assert real.scheduled_time == old
    assert real.state is not PostState.queued
    watch = {r.post_id for r in inflight_watch(led, cfg, now=now)}
    assert "b1" not in watch and "b2" not in watch
    assert "young" in watch and "real" in watch


def test_submitting_birth_token_remints_on_the_next_pass(tmp_path):
    # First pass still parks submitting -> needs_reconcile. The pass that finds it already
    # needs_reconcile, past the window, and promotable, returns it to a future queued slot.
    from datetime import datetime, timedelta

    from fanops.timeutil import parse_iso

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _live_lineage(led)
    now = datetime(2026, 11, 1, tzinfo=UTC)
    led.add_post(
        Post(
            id="ps",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.submitting,
            submission_id="fanops_ps",
            scheduled_time=(now - timedelta(hours=30)).isoformat(),
        )
    )
    led = reconcile_posts(led, cfg, now=now, get_status=lambda sid: {"status": "in-progress"})
    p = led.posts["ps"]
    assert p.state is PostState.needs_reconcile
    assert "unpollable" in (p.error_reason or "")
    assert p.submission_id == "fanops_ps"
    led = reconcile_posts(led, cfg, now=now, get_status=lambda sid: {"status": "in-progress"})
    p = led.posts["ps"]
    assert p.state is PostState.queued
    assert p.submission_id == "fanops_ps"
    assert p.error_reason is None
    assert parse_iso(p.scheduled_time) > now


@pytest.mark.parametrize("sub", [None, "fanops_p"])
@pytest.mark.parametrize(
    ("sent_h", "slot_h", "released"),
    [
        (25, -25, True),
        (23, -23, False),
        (25, 24 * 14, True),  # Publish now, two weeks ahead of its slot
        (1, -72, False),  # Publish now, three days after its slot
    ],
)
def test_a_post_with_no_vendor_id_is_queued_again_a_day_after_its_send(tmp_path, sub, sent_h, slot_h, released):
    # A re-queue clears the birth token, so a retried post parks with no id at all. It is released like one that still
    # has its token, a day after the send: Publish now sends a post outside its slot, so the slot says nothing.
    from datetime import datetime, timedelta

    from fanops.timeutil import parse_iso

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _live_lineage(led)
    now = datetime(2026, 12, 23, tzinfo=UTC)
    _post(led, "p", PostState.needs_reconcile, sub=sub)
    led.posts["p"] = led.posts["p"].model_copy(
        update={
            "error_reason": "zernio rate_limited_may_be_live: 429 and the retry budget (240s) is spent",
            "submission_started_at": (now - timedelta(hours=sent_h)).isoformat(),
            "scheduled_time": (now + timedelta(hours=slot_h)).isoformat(),
        }
    )
    before = led.posts["p"]
    polled = []
    led = reconcile_posts(led, cfg, now=now, get_status=lambda sid: polled.append(sid) or {"status": "published"})
    p = led.posts["p"]
    assert polled == []
    if released:
        assert (p.state, p.error_reason, p.submission_id) == (PostState.queued, None, sub)
        assert parse_iso(p.scheduled_time) > now and p.scheduled_time != before.scheduled_time
    else:
        assert p == before


def test_reconcile_due_releases_a_lone_post_with_no_id_and_leaves_a_channel_with_no_provider(tmp_path, monkeypatch):
    # The post is the only thing in flight, so the pass has nothing to poll and must still visit it. A channel no
    # provider serves is work not done: its post is not put back in a queue nothing sends.
    import json
    from datetime import datetime, timedelta

    _zernio_reads(monkeypatch, bodies={}, lists=[])
    cfg = _zernio_due_cfg(tmp_path, monkeypatch)
    rows = json.loads(cfg.accounts_path.read_text())
    rows["accounts"].append(
        {
            "handle": "a",
            "account_id": "1",
            "platforms": ["instagram"],
            "status": "active",
            "backends": {"instagram": "postiz"},
        }
    )
    cfg.accounts_path.write_text(json.dumps(rows))
    led = Ledger.load(cfg)
    _live_lineage(led)
    sent = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    _tiktok_unbound(led, "served", sub=None, scheduled_time=sent)
    _post(led, "unserved", PostState.needs_reconcile, sub=None)
    led.posts["unserved"] = led.posts["unserved"].model_copy(update={"scheduled_time": sent})
    led.save()
    reconcile_due(cfg)
    after = Ledger.load(cfg).posts
    assert after["served"].state is PostState.queued
    assert after["unserved"].state is PostState.needs_reconcile


def test_published_no_url_terminal_after_age_window(tmp_path):
    # No https URL after the window: one terminal reason, off the strip, not rewritten next pass.
    # Inside the window the row stays needs_reconcile. A non-https body is not turned into a URL.
    from datetime import datetime, timedelta

    from fanops.reconcile import _MISSING_URL_TERMINAL
    from fanops.studio.views_schedule import inflight_watch

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    now = datetime(2026, 11, 1, tzinfo=UTC)
    old = (now - timedelta(hours=80)).isoformat()
    fresh = (now - timedelta(hours=3)).isoformat()

    def _row(pid, when, url=""):
        led.add_post(
            Post(
                id=pid,
                parent_id="c",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.needs_reconcile,
                submission_id=f"z_{pid}",
                scheduled_time=when,
                public_url=url or None,
            )
        )

    _row("old", old)
    _row("young", fresh)
    _row("junk", old)
    bodies = {
        "z_old": {"status": "published", "liveness": {"published_no_url": True, "captured_url": None}},
        "z_young": {"status": "published", "liveness": {"published_no_url": True, "captured_url": None}},
        "z_junk": {
            "status": "published",
            "publicUrl": "javascript:alert(1)",
            "liveness": {"published_no_url": True, "captured_url": None},
        },
    }
    led = reconcile_posts(led, cfg, now=now, get_status=lambda sid: bodies[sid])
    old_p = led.posts["old"]
    assert old_p.state is PostState.rejected
    assert old_p.error_reason == _MISSING_URL_TERMINAL
    assert old_p.public_url is None
    assert old_p.submission_id == "z_old"
    young = led.posts["young"]
    assert young.state is PostState.needs_reconcile
    assert "publish_missing_url_at_reconcile" in (young.error_reason or "")
    junk = led.posts["junk"]
    assert junk.state is PostState.rejected
    assert junk.public_url is None
    watch = {r.post_id for r in inflight_watch(led, cfg, now=now)}
    assert "old" not in watch and "junk" not in watch
    assert "young" in watch
    snap = old_p.model_dump()
    led = reconcile_posts(led, cfg, now=now, get_status=lambda sid: bodies[sid])
    assert led.posts["old"].model_dump() == snap


def test_published_no_url_captures_body_permalink(tmp_path):
    # Cached published_no_url does not ignore a permalink safe_public_url accepts.
    # TikTok stays needs_reconcile only while the verdict is not already proven.
    from fanops.reconcile import _UNVERIFIED_TIKTOK

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    ig = "https://www.instagram.com/p/captured/"
    tt = "https://www.tiktok.com/@h/video/9"
    led.add_post(
        Post(
            id="ig",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="z_ig",
        )
    )
    led.add_post(
        Post(
            id="nest",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="z_nest",
        )
    )
    led.add_post(
        Post(
            id="tt",
            parent_id="c",
            account="tt",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="zernio_tt",
        )
    )
    led.add_post(
        Post(
            id="ttok",
            parent_id="c",
            account="tt",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="zernio_ok",
        )
    )
    no = {"published_no_url": True, "captured_url": None}
    bodies = {
        "z_ig": {"status": "published", "publicUrl": ig, "liveness": {**no, "new_sub": "z_ig"}},
        "z_nest": {
            "status": "published",
            "platforms": [{"platformPostUrl": "https://www.instagram.com/p/nested/"}],
            "liveness": dict(no),
        },
        "zernio_tt": {"status": "published", "publicUrl": tt, "liveness": {**no, "new_sub": "zernio_tt"}},
        "zernio_ok": {
            "status": "published",
            "publicUrl": tt,
            "liveness": {**no, "new_sub": "zernio_ok", "tiktok_ok": True},
        },
    }
    led = reconcile_posts(led, cfg, get_status=lambda sid: bodies[sid])
    assert led.posts["ig"].state is PostState.published
    assert led.posts["ig"].public_url == ig
    assert led.posts["nest"].state is PostState.published
    assert led.posts["nest"].public_url == "https://www.instagram.com/p/nested/"
    held = led.posts["tt"]
    assert held.state is PostState.needs_reconcile
    assert held.public_url == tt
    assert held.error_reason == _UNVERIFIED_TIKTOK
    assert "publish_missing_url" not in (held.error_reason or "")
    assert led.posts["ttok"].state is PostState.published
    assert led.posts["ttok"].public_url == tt


_AWAITING_PERMALINK = (
    "submitted_awaiting_permalink: backend accepted without a public URL — "
    "reconcile will back-fill on next pass (R1/D2 gate)"
)


def test_awaiting_permalink_captures_https_even_past_the_window(tmp_path):
    # Later pass with a real https permalink promotes. The age window does not win.
    # A non-https body is not copied onto the post.
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    now = datetime(2026, 11, 1, tzinfo=UTC)
    old = (now - timedelta(hours=80)).isoformat()
    url = "https://www.instagram.com/p/backfill/"
    led.add_post(
        Post(
            id="cap",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="z_cap",
            error_reason=_AWAITING_PERMALINK,
            scheduled_time=old,
        )
    )
    led.add_post(
        Post(
            id="junk",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="z_junk",
            error_reason=_AWAITING_PERMALINK,
            scheduled_time=old,
        )
    )
    bodies = {
        "z_cap": {"status": "published", "publicUrl": url},
        "z_junk": {"status": "in-progress", "publicUrl": "javascript:alert(1)"},
    }
    led = reconcile_posts(led, cfg, now=now, get_status=lambda sid: bodies[sid])
    cap = led.posts["cap"]
    assert cap.state is PostState.published
    assert cap.public_url == url
    assert cap.error_reason is None
    assert cap.submission_id == "z_cap"
    junk = led.posts["junk"]
    assert junk.state is PostState.rejected
    assert junk.public_url is None
    assert "javascript:" not in (junk.public_url or "")


def test_awaiting_permalink_terminal_after_age_window(tmp_path):
    # No https after the window: one missing-url terminal, off the strip, not rewritten.
    # Inside the window the awaiting reason is left alone. A different reason is not this path.
    # Published with no https uses that same terminal. A permalink still on the body is kept.
    from datetime import datetime, timedelta

    from fanops.post.publish_requeue import _requeue_rate_limited_for_daemon
    from fanops.reconcile import _MISSING_URL_TERMINAL
    from fanops.studio.views_schedule import inflight_watch

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    now = datetime(2026, 11, 1, tzinfo=UTC)
    old = (now - timedelta(hours=80)).isoformat()
    fresh = (now - timedelta(hours=3)).isoformat()

    def _row(pid, when, reason=_AWAITING_PERMALINK):
        led.add_post(
            Post(
                id=pid,
                parent_id="c",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.needs_reconcile,
                submission_id=f"z_{pid}",
                error_reason=reason,
                scheduled_time=when,
            )
        )

    _row("old", old)
    _row("young", fresh)
    _row("pub", old)
    _row("other", old, reason="zernio network error, may be live")
    held_url = "https://www.instagram.com/p/still-pending/"
    _row("held", old)
    before_other = led.posts["other"].model_dump()
    before_young = led.posts["young"].model_dump()
    bodies = {
        "z_old": {"status": "in-progress"},
        "z_young": {"status": "scheduled"},
        "z_pub": {"status": "published", "liveness": {"published_no_url": True, "captured_url": None}},
        "z_other": {"status": "in-progress"},
        "z_held": {"status": "in-progress", "publicUrl": held_url},
    }
    led = reconcile_posts(led, cfg, now=now, get_status=lambda sid: bodies[sid])
    old_p = led.posts["old"]
    assert old_p.state is PostState.rejected
    assert old_p.error_reason == _MISSING_URL_TERMINAL
    assert old_p.error_kind is None
    assert old_p.public_url is None
    assert old_p.submission_id == "z_old"
    assert old_p.state is not PostState.queued
    assert old_p.state is not PostState.failed
    assert led.posts["pub"].state is PostState.rejected
    assert led.posts["pub"].error_reason == _MISSING_URL_TERMINAL
    assert led.posts["pub"].public_url is None
    young = led.posts["young"]
    assert young.state is PostState.needs_reconcile
    assert young.error_reason == _AWAITING_PERMALINK
    assert young.model_dump() == before_young
    assert led.posts["other"].model_dump() == before_other
    held = led.posts["held"]
    assert held.state is PostState.needs_reconcile
    assert held.public_url is None
    assert held.error_reason == _AWAITING_PERMALINK
    watch = {r.post_id for r in inflight_watch(led, cfg, now=now)}
    assert "old" not in watch and "pub" not in watch
    assert "young" in watch and "other" in watch and "held" in watch
    snap = old_p.model_dump()
    pub_snap = led.posts["pub"].model_dump()
    led = reconcile_posts(led, cfg, now=now, get_status=lambda sid: bodies[sid])
    assert led.posts["old"].model_dump() == snap
    assert led.posts["pub"].model_dump() == pub_snap
    assert led.posts["young"].error_reason == _AWAITING_PERMALINK
    led.save()
    assert _requeue_rate_limited_for_daemon(cfg) == 0
    assert Ledger.load(cfg).posts["old"].state is PostState.rejected


def test_awaiting_permalink_poll_error_is_not_a_terminal(tmp_path):
    # A failed read is not "still no https". The row stays for a later pass that can capture.
    from datetime import datetime, timedelta

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    now = datetime(2026, 11, 1, tzinfo=UTC)
    led.add_post(
        Post(
            id="down",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="z_down",
            error_reason=_AWAITING_PERMALINK,
            scheduled_time=(now - timedelta(hours=80)).isoformat(),
        )
    )
    before = led.posts["down"].model_dump()

    def boom(_sid):
        raise RuntimeError("status down")

    led = reconcile_posts(led, cfg, now=now, get_status=boom)
    assert led.posts["down"].model_dump() == before
    assert led.posts["down"].state is PostState.needs_reconcile


def test_awaiting_permalink_birth_token_keeps_remint(tmp_path):
    # This reason on a birth token is still 1344's remint, or the not-promotable reject.
    from datetime import datetime, timedelta

    from fanops.reconcile import _BIRTH_NOT_PROMOTABLE
    from fanops.timeutil import parse_iso

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _live_lineage(led)
    now = datetime(2026, 11, 1, tzinfo=UTC)
    old = (now - timedelta(hours=40)).isoformat()
    led.add_post(
        Post(
            id="birth",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="fanops_birth",
            error_reason=_AWAITING_PERMALINK,
            scheduled_time=old,
        )
    )
    led.add_post(
        Post(
            id="dead",
            parent_id="missing",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="fanops_dead",
            error_reason=_AWAITING_PERMALINK,
            scheduled_time=old,
        )
    )
    polled = []
    led = reconcile_posts(led, cfg, now=now, get_status=lambda sid: polled.append(sid) or {"status": "in-progress"})
    assert polled == []
    birth = led.posts["birth"]
    assert birth.state is PostState.queued
    assert birth.submission_id == "fanops_birth"
    assert birth.error_reason is None
    assert parse_iso(birth.scheduled_time) > now
    dead = led.posts["dead"]
    assert dead.state is PostState.rejected
    assert dead.error_reason == _BIRTH_NOT_PROMOTABLE
    assert dead.submission_id == "fanops_dead"
    assert dead.state is not PostState.queued
