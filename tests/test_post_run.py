import json
import pytest
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import ErrorKind, Post, Clip, Moment, PostState, ClipState, MomentState, Platform
from fanops.post.run import publish_due as _publish_due
from tag_line_fakes import line, qualify_all


def publish_due(cfg, **kw):
    """The real publish_due over posts that each carry a complete tag line (U3): this file tests the publish
    mechanism; the tag decision and its hold are tests/test_tag_line.py's."""
    qualify_all(cfg, now=kw.get("now"))              # measured on the clock this call reads
    return _publish_due(cfg, **kw)

# publish-out-of-lock: publish_due(cfg, *, now) self-loads the ledger and publishes each due post via a
# per-post claim->network->finalize discipline (network OUTSIDE the flock). So the unit setup must PERSIST
# the queued posts to disk before calling, and assertions reload from disk (the source of truth).


def _mom1(led, mid="mom_1"):
    """Materialize the moment a clip in this file names as its parent (`mom_1`, or `m1` for a few sites). It was never added:
    the fixtures described a clip with a dangling ancestor, a lineage production cannot build
    (_delete_moment_cascade refuses to drop an ancestor while a protected post hangs off it). It went
    unnoticed only because every retirement predicate failed OPEN on a missing row. publish_due now asks
    Ledger.can_promote, which fails CLOSED, so the fixture must describe a lineage that could exist.
    add_moment is setdefault, so repeat calls within one test are a no-op on the first row."""
    led.add_moment(Moment(id=mid, parent_id="src_1", start=0.0, end=7.0, reason="worth posting",
                          state=MomentState.clipped))


def _queued(led, cfg, pid="p1", cid="clip_1", when="2026-06-02T18:00:00Z", account="a"):
    f = cfg.clips / f"{cid}.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"V")
    _mom1(led)
    led.add_clip(Clip(id=cid, parent_id="mom_1", path=str(f), state=ClipState.queued))
    led.add_post(Post(id=pid, parent_id=cid, account=account, account_id="98432",
                      platform=Platform.instagram, caption="ship it", post_type="post",
                      scheduled_time=when, state=PostState.queued, public_url="dryrun://98432"))
    led.save()                                          # persist so the self-loading publish_due sees it


# dryrun-boundary (fix/dryrun-boundary-m1): publish_due now SKIPS a dryrun post (system NOT live) — it stays
# `queued`, never `published` (dryrun must never enter the distribution rail / mint a phantom-published row).
# Tests that exercise a general PUBLISH MECHANISM (published_at stamp, 06_published archive, only-due,
# idempotency) drive the real Postiz poster over a `requests` double. A 201 WITH releaseURL is the honest
# way to reach published. A 201 WITHOUT a permalink leaves leftover dryrun:// on the row — that must NOT
# become published (expected-red pin).
_LIVE_PERMALINK = "https://www.instagram.com/reel/AAA/"


def _live(monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "postiz"); monkeypatch.setenv("POSTIZ_URL", "https://p.example.com")
    monkeypatch.setenv("POSTIZ_API_KEY", "pk")


def _stub_ok_poster(mocker, cfg):
    import fanops.post.run as run
    class _OkPoster:
        def __init__(self, cfg): pass
        def publish(self, led_, post_id):
            led_.posts[post_id] = led_.posts[post_id].model_copy(update={"state": PostState.submitted}); led_.posts[post_id].submission_id = "s"
            led_.posts[post_id].public_url = _LIVE_PERMALINK   # real permalink -> submitted promotes to published
            return led_
    mocker.patch.object(run, "get_poster", return_value=_OkPoster(cfg))


def _http_media(led, *pids):
    for pid in pids:
        led.posts[pid].media_urls = ["https://h/v.mp4"]   # already-http -> passes through, no live upload
    led.save()


class _R:
    def __init__(self, code, body=None, text=""):
        self.status_code = code
        self._b = {} if body is None else body
        self.text = text
    def json(self):
        return self._b


_POSTIZ_INTGS = [
    {"id": "98432", "name": "a", "identifier": "instagram-standalone"},
    {"id": "1", "name": "a", "identifier": "instagram-standalone"},
    {"id": "ig_1", "name": "ig", "identifier": "instagram-standalone"},
    {"id": "98", "name": "a", "identifier": "instagram-standalone"},
    {"id": "NEW_IG_ID", "name": "a", "identifier": "instagram-standalone"},
    {"id": "other_ig", "name": "b", "identifier": "instagram-standalone"},
]


def _wire_vendor(mocker, *, on_post=None, on_upload=None, permalink=None):
    """Vendor-edge HTTP double on the `requests` library — not a fanops.* patch.

    permalink=None: 201 with id only (leftover dryrun:// is not a permalink — expected-red).
    permalink=https: honest live POST; _publish_one may promote submitted→published."""
    log = {"post_urls": [], "uploads": 0, "jsons": []}
    def _get(url, **kw):
        if "integrations" in str(url):
            return _R(200, _POSTIZ_INTGS)
        return _R(200, {"posts": []})
    def _post(url, **kw):
        u = str(url)
        log["post_urls"].append(u)
        if "/upload" in u:
            log["uploads"] += 1
            if on_upload is not None:
                return on_upload(url, **kw)
            return _R(201, {"id": "img1", "path": "https://uploads.postiz.com/v.mp4"})
        log["jsons"].append(kw.get("json"))
        if on_post is not None:
            return on_post(url, **kw)
        if "zernio.com" in u:
            body = {"_id": "z_1"}
            if permalink:
                body["permalink"] = permalink
            return _R(201, body)
        body = {"id": "postiz_1"}
        if permalink:
            body["releaseURL"] = permalink
        return _R(201, body)
    mocker.patch("requests.get", side_effect=_get)
    mocker.patch("requests.post", side_effect=_post)
    mocker.patch("requests.put", return_value=_R(200, {}))
    return log


def _wire_live(mocker, **kw):
    return _wire_vendor(mocker, permalink=_LIVE_PERMALINK, **kw)


def _posted(log):
    return [u for u in log["post_urls"] if "/posts" in u and "/upload" not in u]


def _assert_not_published(*posts):
    for p in posts:
        assert p.state is not PostState.published, (
            f"{p.id} leftover dryrun:// must not become published (state={p.state} url={p.public_url!r})"
        )


def test_is_fatal_auth_error_matches_by_type_not_substring():
    # AUDIT H8: the halt decision is now a TYPE check (PostizAuthError), not "401"/"API_KEY"
    # in the message. So it fires on a reworded auth error (under-fire fixed) and does NOT fire on a
    # non-auth error whose text happens to contain "401" (over-fire fixed).
    from fanops.errors import PostizAuthError
    from fanops.post.publish_errors import _is_fatal_auth_error
    assert _is_fatal_auth_error(PostizAuthError("invalid credentials")) is True       # no "401" text
    assert _is_fatal_auth_error(RuntimeError("postiz 503: upstream 401abc")) is False  # "401" but not auth
    assert _is_fatal_auth_error(RuntimeError("POSTIZ_API_KEY missing")) is False       # substring, not the type

def test_publishes_only_due_posts(tmp_path, monkeypatch, mocker):
    _live(monkeypatch)                                  # live backend so a due post actually enters the rail
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="due", cid="c_due", when="2026-06-02T18:00:00Z")     # past => due
    _queued(led, cfg, pid="future", cid="c_future", when="2999-01-01T00:00:00Z")  # not due
    _http_media(led, "due", "future"); _wire_live(mocker)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    led = Ledger.load(cfg)
    assert led.posts["due"].state is PostState.published
    assert led.posts["future"].state is PostState.queued       # held back (FIX F12)

def test_publish_stamps_published_at(tmp_path, monkeypatch, mocker):
    # content-lifecycle Phase 2: the submitted->published transition stamps a TRUE publish time (aware).
    # approve_post must NOT touch it (published_at is immutable after the stamp).
    from fanops.timeutil import parse_iso, iso_z
    from datetime import datetime, timezone
    _live(monkeypatch)                                  # live backend so the post reaches the published stamp
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="pp", cid="c_pp", when="2026-06-02T18:00:00Z")
    _http_media(led, "pp"); _wire_live(mocker)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    led = Ledger.load(cfg)
    p = led.posts["pp"]
    assert p.state is PostState.published
    assert p.published_at and parse_iso(p.published_at).tzinfo is not None
    before = p.published_at
    led.approve_post("pp", now_iso=iso_z(datetime.now(timezone.utc)))   # a no-op on a non-awaiting post
    assert led.posts["pp"].published_at == before                       # untouched by approve

def test_publish_persists_timing_buckets(tmp_path, monkeypatch, mocker):
    # submitted->published with a permalink stamps publish_hour/dow on the throwaway ledger.
    # Finalize merges only _NET_POST_FIELDS; omit the pair and the committed row stays None.
    from fanops.timeutil import publish_buckets
    _live(monkeypatch)
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="ph", cid="c_ph", when="2026-06-02T18:00:00Z")
    _http_media(led, "ph"); _stub_ok_poster(mocker, cfg)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    p = Ledger.load(cfg).posts["ph"]
    assert p.state is PostState.published
    hour, dow = publish_buckets(p.published_at, cfg)
    assert hour is not None and dow is not None
    assert p.publish_hour == hour and p.publish_dow == dow


def test_publish_writes_06_published_archive(tmp_path, monkeypatch, mocker):
    # content-lifecycle Phase 3: a published post writes 06_published/<day>/<id>.json with expected fields;
    # the day == the post's published_at day.
    import json
    from fanops.timeutil import parse_iso
    _live(monkeypatch)                                  # live backend so the publish (and its archive) fires
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="pa", cid="c_pa", when="2026-06-02T18:00:00Z")
    _http_media(led, "pa"); _wire_live(mocker)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    led = Ledger.load(cfg)
    day = parse_iso(led.posts["pa"].published_at).date().isoformat()
    rec_path = cfg.published / day / "pa.json"
    assert rec_path.exists()
    rec = json.loads(rec_path.read_text())
    assert rec["post_id"] == "pa" and rec["clip_id"] == "c_pa" and rec["published_at"]
    assert rec["account"] == "a" and rec["caption"] == "ship it\n" + line()   # the network-phase post carried real fields

def test_archive_fail_open_when_published_dir_is_a_file(tmp_path, monkeypatch, mocker):
    # A record-write failure must NOT strand the live post: it still reaches published (archive swallowed)
    # AND the failure is LOGGED — fail-open with a breadcrumb, never a silent swallow. Drive the fault via
    # a real unwritable archive path (06_published is a file), not a fanops.* writer patch.
    _live(monkeypatch)
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="pw", cid="c_pw", when="2026-06-02T18:00:00Z")
    _http_media(led, "pw"); _wire_live(mocker)
    cfg.published.parent.mkdir(parents=True, exist_ok=True)
    cfg.published.write_bytes(b"blocked")
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    assert Ledger.load(cfg).posts["pw"].state is PostState.published
    assert "archive_error" in cfg.log_path.read_text()

def test_publish_uploads_clip_media_once_across_posts_live(tmp_path, monkeypatch, mocker):
    # F44: two posts on ONE clip must trigger EXACTLY ONE real upload. Leftover dryrun:// plus a
    # poster that only acknowledges submitted (Postiz 201, no permalink) must not become published.
    _live(monkeypatch)
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="p1", cid="shared", when="2026-06-02T18:00:00Z")
    _queued(led, cfg, pid="p2", cid="shared", when="2026-06-02T18:00:00Z")
    log = _wire_vendor(mocker)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    led = Ledger.load(cfg)
    assert log["uploads"] == 1
    _assert_not_published(led.posts["p1"], led.posts["p2"])
    assert led.posts["p1"].media_urls == led.posts["p2"].media_urls == ["img1|https://uploads.postiz.com/v.mp4"]

def test_publish_idempotent_skips_already_submitted(tmp_path, monkeypatch, mocker):
    _live(monkeypatch)                                  # live backend so the 1st pass actually publishes
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, when="2026-06-02T18:00:00Z")
    _http_media(led, "p1"); _wire_live(mocker)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    publish_due(cfg, now="2026-06-02T18:00:00Z")        # 2nd pass: p1 is published, not queued -> no-op
    assert Ledger.load(cfg).posts["p1"].state is PostState.published

def test_publish_failed_poster_marks_failed_durable(tmp_path, monkeypatch, mocker):
    # A 422 from Postiz -> post.state failed (not analyzed, not published), durable.
    _live(monkeypatch)
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="pf", cid="c_pf", when="2026-06-02T18:00:00Z")
    _http_media(led, "pf")
    _wire_vendor(mocker, on_post=lambda url, **kw: _R(422, {}, text="bad"))
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    led2 = Ledger.load(cfg)
    assert led2.posts["pf"].state is PostState.failed

def test_publish_failure_redacts_api_key_from_error_reason(tmp_path, monkeypatch, mocker):
    # opsec follow-up: a network/library exception text can embed the presented key; it must be SCRUBBED
    # before it lands in the durable error_reason (defense-in-depth; mirrors _safe on response bodies).
    monkeypatch.setenv("FANOPS_POSTER", "postiz"); monkeypatch.setenv("POSTIZ_URL", "https://p.example.com")
    monkeypatch.setenv("POSTIZ_API_KEY", "SUPERSECRETKEY")
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    f = cfg.clips / "c_k.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"V")
    _mom1(led)
    led.add_clip(Clip(id="c_k", parent_id="mom_1", path=str(f), state=ClipState.queued))
    led.add_post(Post(id="pk", parent_id="c_k", account="a", account_id="1",
                      platform=Platform.instagram, caption="x", post_type="post",
                      scheduled_time="2026-06-02T18:00:00Z", state=PostState.queued, public_url="dryrun://pk"))
    led.save()
    _http_media(led, "pk")
    def _post(url, **kw):
        if "/posts" in str(url) and "/upload" not in str(url):
            raise RuntimeError("postiz presign 503: token=SUPERSECRETKEY rejected")
        return _R(201, {"id": "img1", "path": "https://uploads.postiz.com/v.mp4"})
    _wire_vendor(mocker, on_post=_post)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    er = Ledger.load(cfg).posts["pk"].error_reason or ""
    assert "SUPERSECRETKEY" not in er           # the key is scrubbed from the durable record
    assert "***" in er and "503" in er          # redaction marker present; the diagnostic detail survives

def test_publish_no_schedule_parks_not_publishes(tmp_path, monkeypatch):
    # CULM-4: a queued post with NO scheduled_time must NOT auto-publish via publish_due (no-auto-publish
    # defense-in-depth) — it parks (stays queued). publish_post (manual Publish-now) still ships a timeless post.
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    f = cfg.clips / "c_ns.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"V")
    _mom1(led)
    led.add_clip(Clip(id="c_ns", parent_id="mom_1", path=str(f), state=ClipState.queued))
    led.add_post(Post(id="pns", parent_id="c_ns", account="a", account_id="1",
                      platform=Platform.instagram, caption="x", state=PostState.queued, public_url="https://www.instagram.com/p/pns/"))  # no scheduled_time
    led.save()
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    assert Ledger.load(cfg).posts["pns"].state is PostState.queued   # CULM-4: parked, never auto-published

def test_publish_refreshes_account_id_from_current_mapping(tmp_path, monkeypatch, mocker):
    # #1 resolve-at-publish: account_id is FROZEN onto the post at crosspost; a later Go-Live integration
    # REMAP must still reach the post — publish re-resolves the CURRENT integration id before sending,
    # rather than shipping the stale frozen id (which the backend would reject / route wrong).
    import json
    _live(monkeypatch)                                  # dryrun-boundary: live env so the post enters the rail
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)  # (the account_id-refresh only happens on a real backend)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": [
        {"handle": "@a", "account_id": "", "platforms": ["instagram"], "status": "active",
         "integrations": {"instagram": "NEW_IG_ID"}}]}))
    f = cfg.clips / "c_a.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"V")
    _mom1(led)
    led.add_clip(Clip(id="c_a", parent_id="mom_1", path=str(f), state=ClipState.queued))
    led.add_post(Post(id="pa", parent_id="c_a", account="a", account_id="OLD_STALE_ID",   # frozen-at-crosspost id
                      platform=Platform.instagram, caption="x", post_type="post",
                      media_urls=["https://h/v.mp4"],  # http -> no live upload
                      scheduled_time="2026-06-02T18:00:00Z", state=PostState.queued, public_url="dryrun://pa"))
    led.save()
    log = _wire_live(mocker)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    sent_ids = [(j or {}).get("posts", [{}])[0].get("integration", {}).get("id") for j in log["jsons"]]
    assert "NEW_IG_ID" in sent_ids                                      # sent with the CURRENT mapping, not the frozen one
    assert Ledger.load(cfg).posts["pa"].account_id == "NEW_IG_ID"       # and persisted for the Posted record

def test_publish_does_not_redrive_submitting_post(tmp_path, monkeypatch, mocker):
    # F11 crash-sim regression lock: a post stranded in 'submitting' is NOT re-published.
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    f = cfg.clips / "c_sub.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"V")
    _mom1(led)
    led.add_clip(Clip(id="c_sub", parent_id="mom_1", path=str(f), state=ClipState.queued))
    led.add_post(Post(id="psub", parent_id="c_sub", account="a", account_id="1",
                      platform=Platform.instagram, caption="x",
                      scheduled_time="2026-06-02T18:00:00Z", state=PostState.submitting, public_url="https://www.instagram.com/p/psub/"))
    led.save()
    log = _wire_vendor(mocker)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    assert Ledger.load(cfg).posts["psub"].state is PostState.submitting    # untouched — not re-driven
    assert _posted(log) == []                                              # no vendor POST either

def test_publish_one_bad_upload_does_not_block_others(tmp_path, monkeypatch, mocker):
    # HTTP 503 is transient but not vendor_unreachable: pa stays queued; pb still publishes.
    _live(monkeypatch)
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    for pid, cid in [("pa", "c_a"), ("pb", "c_b")]:
        f = cfg.clips / f"{cid}.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"V")
        _mom1(led)
        led.add_clip(Clip(id=cid, parent_id="mom_1", path=str(f), state=ClipState.queued))
        led.add_post(Post(id=pid, parent_id=cid, account="a", account_id="1",
                          platform=Platform.instagram, caption="x", post_type="post",
                          scheduled_time="2026-06-02T18:00:00Z", state=PostState.queued, public_url="dryrun://1"))
    led.posts["pb"].media_urls = ["https://uploads.postiz.com/ok.mp4"]
    led.save()
    _wire_live(mocker, on_upload=lambda url, **kw: _R(503, {}, text="server down"))
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    led = Ledger.load(cfg)
    assert led.posts["pa"].state is PostState.queued
    assert led.posts["pa"].error_kind is None
    assert (led.posts["pa"].error_reason or "").startswith("publish deferred:")
    assert led.posts["pb"].state is PostState.published


def test_publish_due_connection_error_trips_provider_circuit(tmp_path, monkeypatch, mocker):
    # Never-sent ConnectionError trips (provider, "*"): first stays queued; second is never claimed.
    import requests as _rq
    _live(monkeypatch)
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="pa", cid="c_a", when="2026-06-02T18:00:00Z")
    _queued(led, cfg, pid="pb", cid="c_b", when="2026-06-02T18:00:00Z")
    def boom(url, **kw):
        raise _rq.exceptions.ConnectionError("connection refused")
    _wire_vendor(mocker, on_upload=boom)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    led = Ledger.load(cfg)
    assert led.posts["pa"].state is PostState.queued
    assert led.posts["pa"].error_kind is None
    assert not led.posts["pa"].submission_id
    assert led.posts["pa"].daemon_transient_retry == 0
    assert (led.posts["pa"].error_reason or "").startswith("publish deferred:")
    assert led.posts["pb"].state is PostState.queued
    assert led.posts["pb"].error_reason == (
        "publish skipped: postiz unreachable earlier this pass — retried next pass")
    log = cfg.log_path.read_text() if cfg.log_path.exists() else ""
    assert "skip_rate_limited_circuit" in log

def test_publish_needs_reconcile_does_not_halt_loop(tmp_path, monkeypatch, mocker):
    # AUDIT C1: a 5xx park is not an exception — the rest of the due queue still runs. Leftover
    # dryrun:// on the healthy post is not a permalink.
    _live(monkeypatch)
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    for pid, cid in [("prec", "c_rec"), ("pok", "c_ok")]:
        f = cfg.clips / f"{cid}.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"V")
        _mom1(led)
        led.add_clip(Clip(id=cid, parent_id="mom_1", path=str(f), state=ClipState.queued))
        led.add_post(Post(id=pid, parent_id=cid, account="a", account_id="1",
                          platform=Platform.instagram, caption=pid, post_type="post",
                          media_urls=["https://uploads.postiz.com/ok.mp4"],
                          scheduled_time="2026-06-02T18:00:00Z", state=PostState.queued, public_url="dryrun://1"))
    led.save()
    n = {"posts": 0}
    def on_post(url, **kw):
        n["posts"] += 1
        if n["posts"] == 1:
            return _R(503, {}, text="boom")
        return _R(201, {"id": "postiz_ok"})
    _wire_vendor(mocker, on_post=on_post)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    led2 = Ledger.load(cfg)
    assert led2.posts["prec"].state is PostState.needs_reconcile
    _assert_not_published(led2.posts["pok"])


def test_publish_auth_error_halts_run(tmp_path, monkeypatch, mocker):
    # AUDIT H8: a fatal auth failure must HALT (raise), not mark one post failed and grind on.
    # The trigger is now the TYPE (PostizAuthError), not a substring in the message — so it fires
    # even when the message doesn't literally contain "401" (fixes the F52 under-fire).
    from fanops.errors import PostizAuthError
    monkeypatch.setenv("FANOPS_POSTER", "postiz"); monkeypatch.setenv("POSTIZ_URL", "https://p.example.com"); monkeypatch.setenv("POSTIZ_API_KEY", "badkey")
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    f = cfg.clips / "c_auth.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"V")
    _mom1(led)
    led.add_clip(Clip(id="c_auth", parent_id="mom_1", path=str(f), state=ClipState.queued))
    led.add_post(Post(id="pauth", parent_id="c_auth", account="a", account_id="1",
                      platform=Platform.instagram, caption="x", post_type="post",
                      scheduled_time="2026-06-02T18:00:00Z", state=PostState.queued, public_url="dryrun://pauth"))
    led.save()
    _http_media(led, "pauth")
    _wire_vendor(mocker, on_post=lambda url, **kw: _R(401, {}, text="invalid credentials"))
    import pytest
    with pytest.raises(PostizAuthError):
        publish_due(cfg, now="2026-06-02T18:00:00Z")


def test_publish_non_auth_error_with_401_in_text_does_not_halt(tmp_path, monkeypatch, mocker):
    # AUDIT H8 over-fire: a NON-auth error whose message merely CONTAINS "401" must NOT halt the
    # queue. Leftover dryrun:// on the healthy post is not a permalink.
    _live(monkeypatch)
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    for pid, cid in [("pbad", "c_bad"), ("pok", "c_ok2")]:
        f = cfg.clips / f"{cid}.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"V")
        _mom1(led)
        led.add_clip(Clip(id=cid, parent_id="mom_1", path=str(f), state=ClipState.queued))
        led.add_post(Post(id=pid, parent_id=cid, account="a", account_id="1",
                          platform=Platform.instagram, caption=pid, post_type="post",
                          media_urls=["https://uploads.postiz.com/ok.mp4"],
                          scheduled_time="2026-06-02T18:00:00Z", state=PostState.queued, public_url="dryrun://1"))
    led.save()
    def on_post(url, **kw):
        if "pbad" in str(kw.get("json") or {}):
            raise RuntimeError("postiz 503: upstream request 401abc timed out")
        return _R(201, {"id": "s_ok"})
    _wire_vendor(mocker, on_post=on_post)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    led = Ledger.load(cfg)
    assert led.posts["pbad"].state is PostState.failed
    _assert_not_published(led.posts["pok"])


def test_publish_due_no_deadlock_self_manages_its_lock(tmp_path, monkeypatch, mocker):
    # publish-out-of-lock: publish_due owns its locking (per-post claim/finalize transactions) and is
    # called STANDALONE — never inside a caller-held Ledger.transaction (advance/publish_now both moved
    # the publish OUT of their lock). A normal call must acquire/release cleanly and complete (no hang).
    # dryrun-boundary: run LIVE (with a stubbed poster) so the post actually publishes through the rail.
    _live(monkeypatch)
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    f = cfg.clips / "c1.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"x")
    _mom1(led, "m1")
    led.add_clip(Clip(id="c1", parent_id="m1", path=str(f), state=ClipState.captioned))
    led.add_post(Post(id="p1", parent_id="c1", account="a", account_id="1",
                      platform=Platform.instagram, caption="x", post_type="post",
                      state=PostState.queued, media_urls=["https://h/v.mp4"],
                      scheduled_time="2020-01-02T00:00:00Z", public_url="dryrun://p1"))
    led.save()
    _wire_live(mocker)
    publish_due(cfg, now="2020-01-02T00:00:00Z")
    assert Ledger.load(cfg).posts["p1"].state is PostState.published


def test_publish_due_malformed_scheduled_time_is_per_post_failure_not_escape(tmp_path, monkeypatch):
    # M07: parseable naive past is due (canonical UTC); only truly unparseable times fail the post.
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    f = cfg.clips / "c1.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"V")
    _mom1(led, "m1")
    led.add_clip(Clip(id="c1", parent_id="m1", path=str(f), state=ClipState.captioned))
    led.add_post(Post(id="bad", parent_id="c1", account="a", account_id="1",
                      platform=Platform.instagram, caption="x", state=PostState.queued,
                      scheduled_time="2026-06-01 09:00", public_url="https://www.instagram.com/p/bad/"))   # naive but parseable -> due when past
    led.save()
    publish_due(cfg, now="2026-06-02T00:00:00Z")            # must NOT raise
    led = Ledger.load(cfg)
    assert led.posts["bad"].state is not PostState.failed
    assert led.posts["bad"].state is PostState.queued   # dryrun: not distributed, stays queued


def test_publish_due_garbage_scheduled_time_does_not_escape(tmp_path, monkeypatch):
    # Same root cause, unparseable (ValueError) variant.
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    f = cfg.clips / "c2.mp4"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"V")
    _mom1(led, "m1")
    led.add_clip(Clip(id="c2", parent_id="m1", path=str(f), state=ClipState.captioned))
    led.add_post(Post(id="garbage", parent_id="c2", account="a", account_id="1",
                      platform=Platform.instagram, caption="x", state=PostState.queued,
                      scheduled_time="not-a-timestamp", public_url="https://www.instagram.com/p/garbage/"))
    led.save()
    publish_due(cfg, now="2026-06-02T00:00:00Z")   # must NOT raise
    assert Ledger.load(cfg).posts["garbage"].state is PostState.failed


def test_publish_uploads_variant_file_media_on_live_backend(tmp_path, monkeypatch, mocker):
    # A variant post is born with media_urls=["file://<variant>"]. Live publish must upload THAT file,
    # not the parent clip. Leftover dryrun:// is not a permalink.
    from fanops.models import Render
    _live(monkeypatch)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    vfile = cfg.clips / "clip_1_vhash.mp4"; vfile.parent.mkdir(parents=True, exist_ok=True); vfile.write_bytes(b"V")
    _mom1(led)
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path=str(cfg.clips / "clip_1.mp4"), state=ClipState.queued))
    led.add_render(Render(id="r_v", clip_id="clip_1", account="a", surface_key="a|instagram", path=str(vfile)))
    led.add_post(Post(id="pv", parent_id="clip_1", account="a", account_id="98432",
                      platform=Platform.instagram, caption="x", post_type="post",
                      scheduled_time="2026-06-02T18:00:00Z", render_id="r_v",
                      state=PostState.queued, media_urls=[f"file://{vfile}"], public_url="dryrun://pv"))
    led.save()
    uploaded = []
    def on_upload(url, **kw):
        files = kw.get("files") or {}
        uploaded.append((files.get("file") or ("", None))[0])
        return _R(201, {"id": "img1", "path": "https://uploads.postiz.com/v.mp4"})
    _wire_vendor(mocker, on_upload=on_upload)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    led = Ledger.load(cfg)
    assert uploaded == ["clip_1_vhash.mp4"]
    assert led.posts["pv"].media_urls == ["img1|https://uploads.postiz.com/v.mp4"]
    _assert_not_published(led.posts["pv"])


def test_archive_published_is_owner_only_with_no_world_readable_window(tmp_path):
    # L2 (audit): the published-post archive (operator handle + live permalink + creative) is written 0600
    # ATOMICALLY (no write-then-chmod world-readable window) into a 0700 day-dir (not world-listable).
    import stat
    from fanops.post.publish_archive import _archive_published
    cfg = Config(root=tmp_path)
    post = Post(id="p_arch", parent_id="clip_1", account="a", account_id="98432",
                platform=Platform.instagram, caption="c", state=PostState.published,
                created_at="2026-06-02T18:00:00Z", public_url="https://example/p")
    _archive_published(cfg, post)
    ap = cfg.published / "2026-06-02" / "p_arch.json"
    assert ap.exists()
    assert stat.S_IMODE(ap.stat().st_mode) == 0o600                  # owner-only file, created 0600 (no chmod window)
    assert stat.S_IMODE(ap.parent.stat().st_mode) == 0o700          # owner-only day dir (not world-listable)


def _arch_post(pid: str, url: str) -> Post:
    return Post(id=pid, parent_id="clip_1", account="a", account_id="98432", platform=Platform.instagram,
                caption="c", state=PostState.published, created_at="2026-06-02T18:00:00Z", public_url=url)


def test_archive_published_rewrite_replaces_inode_and_relocks_a_loose_prior_file(tmp_path):
    # MOL-728: os.replace swaps in a FRESH 0600 inode, so a re-archive over a record left world-readable by an
    # older build lands owner-only WITHOUT any tighten-after-write chmod, and carries the new content.
    # (reconcile.py re-fires _archive_published on an already-archived post, so re-archive is a live path.)
    import json, stat
    from fanops.post.publish_archive import _archive_published
    cfg = Config(root=tmp_path)
    _archive_published(cfg, _arch_post("p_re", "https://example/first"))
    ap = cfg.published / "2026-06-02" / "p_re.json"
    ap.chmod(0o644)                                                  # a record archived by a looser, older build
    _archive_published(cfg, _arch_post("p_re", "https://example/second"))
    assert stat.S_IMODE(ap.stat().st_mode) == 0o600                  # replace brought its own 0600 inode
    assert json.loads(ap.read_text())["public_url"] == "https://example/second"   # new content landed
    assert list(ap.parent.glob("*.tmp")) == []                       # no temp residue on the happy path


# ---- publish_due: no per-account daily outbound quota ----

def _quota_now():
    from datetime import datetime, timezone
    from fanops.timeutil import iso_z
    return iso_z(datetime.now(timezone.utc))


def test_daily_account_cap_constant_is_gone():
    import fanops.studio.views_common as vc
    assert not hasattr(vc, "_DAILY_ACCOUNT_CAP")


def test_publish_due_publishes_fourth_post_same_local_day(tmp_path, monkeypatch, mocker):
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    now = _quota_now()                                          # due now: within grace, so the send path still has no daily cap
    for i in range(4):
        _queued(led, cfg, pid=f"q{i}", cid=f"cq{i}", when=now)
    _http_media(led, *[f"q{i}" for i in range(4)]); _wire_live(mocker)
    summary = publish_due(cfg, now=now)
    assert summary["published"] == 4
    assert "quota_skipped" not in summary
    assert all(Ledger.load(cfg).posts[f"q{i}"].state is PostState.published for i in range(4))


def test_publish_due_second_pass_still_publishes_without_daily_quota(tmp_path, monkeypatch, mocker):
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    now = _quota_now()
    for i in range(8):
        _queued(led, cfg, pid=f"q{i}", cid=f"cq{i}", when=now)
    _http_media(led, *[f"q{i}" for i in range(8)]); _wire_live(mocker)
    first = publish_due(cfg, now=now)
    second = publish_due(cfg, now=now)
    assert first["published"] == 8 and second["published"] == 0
    assert "quota_skipped" not in first and "quota_skipped" not in second
    assert sum(1 for p in Ledger.load(cfg).posts.values() if p.state is PostState.published) == 8

def test_publish_due_refuses_a_post_under_retired_lineage(tmp_path, monkeypatch, mocker):
    # THE publish-side lineage guard, now asking `Ledger.can_promote` (the owner) instead of hand-copying the
    # predicate. review_buckets, approve_account/approve_batch, single approve and crosspost refuse a
    # retired-lineage post too; publish_due is the only one of them that reaches a real platform. An approval
    # granted BEFORE the pipeline dropped the moment is stale, and `queued` means "ships on the next due
    # sweep", so without this the operator's old click still publishes lineage the pipeline abandoned. All
    # THREE refusal shapes run alongside a healthy post in the SAME pass, so a blanket refusal cannot pass this
    # test either. The MISSING-CLIP case is class closure, not a live repro: _delete_moment_cascade refuses to
    # pop a clip while a protected post hangs off it, so no live row reaches that shape — but the old hand-copy
    # (`c is not None and ...`) would have SHIPPED one, and can_promote fails CLOSED on it.
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    now = _quota_now()
    for pid, cid in (("p_ok", "c_ok"), ("p_clip", "c_clip"), ("p_mom", "c_mom"), ("p_gone", "c_gone")):
        _queued(led, cfg, pid=pid, cid=cid, when=now)
    led.add_moment(Moment(id="mom_ret", parent_id="src_1", start=0.0, end=5.0,
                          reason="dropped by a re-decision", state=MomentState.retired))
    led.retire_clip("c_clip")                          # predicate 1: the CLIP is retired
    led.clips["c_mom"].parent_id = "mom_ret"           # predicate 2: the parent MOMENT is retired
    led.clips.pop("c_gone")                            # predicate 3: p_gone's parent_id names NO clip row
    _http_media(led, "p_ok", "p_clip", "p_mom", "p_gone"); _wire_live(mocker)   # _http_media saves
    summary = publish_due(cfg, now=now)
    assert summary["due"] == 1 and summary["published"] == 1 and summary["skipped_retired_lineage"] == 3
    led = Ledger.load(cfg)
    assert led.posts["p_ok"].state is PostState.published           # the control still ships
    for pid in ("p_clip", "p_mom", "p_gone"):                       # refused, and ZERO mutation on the skip
        assert led.posts[pid].state is PostState.queued and led.posts[pid].submission_started_at is None


# ---- F6-I / F6-T (MOL-980 / MOL-982): non-active handles stay queued ----

def _acct_row(handle, status, account_id="98432"):
    """Explicit accounts.json row. F6-T PIN: write status; do not rely on the model default."""
    return {"handle": handle, "account_id": account_id, "platforms": ["instagram"],
            "status": status, "backends": {"instagram": "postiz"},
            "integrations": {"instagram": account_id}}


def _write_accounts(cfg, rows):
    import json
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": rows}))


def test_remove_account_unapproves_queued_so_publish_due_does_not_send(tmp_path, monkeypatch, mocker):
    """Removing an active account must unapprove its queued posts. A missing registry row does not
    block publish_due, so leaving them queued still ships."""
    from fanops.accounts import remove_account
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _write_accounts(cfg, [_acct_row("@a", "active")])
    _queued(led, cfg, pid="p_rm", cid="c_rm", when="2026-06-02T18:00:00Z")
    _queued(led, cfg, pid="p_keep", cid="c_keep", when="2999-01-01T00:00:00Z", account="b")
    _http_media(led, "p_rm", "p_keep")
    assert remove_account(cfg, "@a") == "a"
    again = Ledger.load(cfg)
    assert again.posts["p_rm"].state is PostState.awaiting_approval
    assert again.posts["p_keep"].state is PostState.queued
    log = _wire_live(mocker)
    summary = publish_due(cfg, now="2026-06-02T18:00:00Z")
    assert summary["published"] == 0 and _posted(log) == []
    assert Ledger.load(cfg).posts["p_rm"].state is PostState.awaiting_approval


def test_publish_due_planned_live_creds_stay_queued(tmp_path, monkeypatch, mocker):
    # F6-T: queued + planned + live Postiz creds → skip, left queued. Poster must not run.
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _write_accounts(cfg, [_acct_row("@a", "planned")])
    _queued(led, cfg, pid="p_plan", cid="c_plan", when="2026-06-02T18:00:00Z")
    _http_media(led, "p_plan")
    log = _wire_live(mocker)
    summary = publish_due(cfg, now=_quota_now())
    assert summary["published"] == 0 and summary["skipped_not_active"] >= 1
    assert "quota_skipped" not in summary
    p = Ledger.load(cfg).posts["p_plan"]
    assert p.state is PostState.queued and p.submission_started_at is None
    assert "skip_account_not_active" in cfg.log_path.read_text()
    assert _posted(log) == []                                  # all-dead due list must not POST


def test_publish_due_active_handle_still_ships(tmp_path, monkeypatch, mocker):
    # F6-T sibling: same fixture with status=active still ships (happy path with an explicit row).
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _write_accounts(cfg, [_acct_row("@a", "active")])
    now = _quota_now()
    _queued(led, cfg, pid="p_ok", cid="c_ok", when=now)
    _http_media(led, "p_ok"); _wire_live(mocker)
    summary = publish_due(cfg, now=now)
    assert summary["published"] == 1 and summary["skipped_not_active"] == 0
    assert "quota_skipped" not in summary
    assert Ledger.load(cfg).posts["p_ok"].state is PostState.published


def test_publish_due_mixed_planned_and_active(tmp_path, monkeypatch, mocker):
    # F6-T: one planned + one active in the same pass → only the active handle publishes.
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _write_accounts(cfg, [_acct_row("@dead", "planned"), _acct_row("@live", "active")])
    now = _quota_now()
    _queued(led, cfg, pid="p_dead", cid="c_dead", when="2026-06-02T18:00:00Z", account="dead")
    _queued(led, cfg, pid="p_live", cid="c_live", when=now, account="live")
    _http_media(led, "p_dead", "p_live"); _wire_live(mocker)
    summary = publish_due(cfg, now=now)
    assert summary["published"] == 1 and summary["skipped_not_active"] >= 1
    assert "quota_skipped" not in summary
    led = Ledger.load(cfg)
    assert led.posts["p_live"].state is PostState.published
    assert led.posts["p_dead"].state is PostState.queued and led.posts["p_dead"].submission_started_at is None
    assert "skip_account_not_active" in cfg.log_path.read_text()


def test_publish_due_warming_and_retired_stay_queued(tmp_path, monkeypatch, mocker):
    # F6-I: still skip warming / retired when a row exists (same path as planned).
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _write_accounts(cfg, [_acct_row("@warm", "warming"), _acct_row("@gone", "retired")])
    _queued(led, cfg, pid="p_warm", cid="c_warm", when="2026-06-02T18:00:00Z", account="warm")
    _queued(led, cfg, pid="p_gone", cid="c_gone", when="2026-06-02T18:00:00Z", account="gone")
    _http_media(led, "p_warm", "p_gone")
    log = _wire_live(mocker)
    summary = publish_due(cfg, now=_quota_now())
    assert summary["published"] == 0 and summary["skipped_not_active"] == 2
    led = Ledger.load(cfg)
    assert led.posts["p_warm"].state is PostState.queued and led.posts["p_gone"].state is PostState.queued
    assert _posted(log) == []


def test_publish_due_planned_logs_once_per_account(tmp_path, monkeypatch, mocker):
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _write_accounts(cfg, [_acct_row("@a", "planned")])
    _queued(led, cfg, pid="p1", cid="c1", when="2026-06-02T18:00:00Z")
    _queued(led, cfg, pid="p2", cid="c2", when="2026-06-02T18:00:00Z")
    _http_media(led, "p1", "p2")
    log = _wire_live(mocker)
    summary = publish_due(cfg, now=_quota_now())
    assert summary["published"] == 0 and summary["skipped_not_active"] == 2
    recs = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()
            and "skip_account_not_active" in line]
    assert len(recs) == 1
    assert recs[0]["account"] == "a" and recs[0]["n"] == "2"
    assert _posted(log) == []


def test_publish_post_planned_does_not_claim(tmp_path, monkeypatch, mocker):
    # F6-T: Studio Publish-now inherits the claim guard via _publish_one.
    from fanops.post.run import publish_post
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _write_accounts(cfg, [_acct_row("@a", "planned")])
    _queued(led, cfg, pid="p_now", cid="c_now", when="2026-06-02T18:00:00Z")
    _http_media(led, "p_now")
    log = _wire_live(mocker)
    qualify_all(cfg)
    assert publish_post(cfg, "p_now") is None
    p = Ledger.load(cfg).posts["p_now"]
    assert p.state is PostState.queued and p.submission_started_at is None
    assert "skip_account_not_active" in cfg.log_path.read_text()
    assert _posted(log) == []


def test_publish_now_refuses_post_under_retired_lineage(tmp_path, monkeypatch, mocker):
    """Publish now claims through _publish_one. A retired lineage must not be sent."""
    from fanops.post.run import publish_post
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _write_accounts(cfg, [_acct_row("@a", "active")])
    _queued(led, cfg, pid="p_ok", cid="c_ok", when="2026-06-02T18:00:00Z")
    _queued(led, cfg, pid="p_ret", cid="c_ret", when="2026-06-02T18:00:00Z")
    led.retire_clip("c_ret")
    _http_media(led, "p_ok", "p_ret")
    log = _wire_live(mocker)
    qualify_all(cfg)
    assert publish_post(cfg, "p_ok") == PostState.published.value
    assert publish_post(cfg, "p_ret") is None
    again = Ledger.load(cfg)
    assert again.posts["p_ok"].state is PostState.published
    ret = again.posts["p_ret"]
    assert ret.state is PostState.queued and ret.submission_started_at is None
    assert len(_posted(log)) == 1
    assert "skipped_retired_lineage" in cfg.log_path.read_text()


def test_publish_due_stops_claiming_an_integration_after_429(tmp_path, monkeypatch, mocker):
    """First 429 fails that post; the next due post on the SAME account_id stays queued."""
    _live(monkeypatch)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _queued(led, cfg, pid="a1", cid="c_a1", when="2026-06-02T17:59:58Z")
    _queued(led, cfg, pid="a2", cid="c_a2", when="2026-06-02T17:59:59Z")
    _queued(led, cfg, pid="b1", cid="c_b1", when="2026-06-02T18:00:00Z")
    led.posts["b1"].account_id = "other_ig"
    _http_media(led, "a1", "a2", "b1")
    def on_post(url, **kw):
        body = kw.get("json") or {}
        intg = (body.get("posts") or [{}])[0].get("integration", {}).get("id")
        if intg == "98432":
            return _R(429, {}, text="rate")
        return _R(201, {"id": "s", "releaseURL": _LIVE_PERMALINK})
    _wire_live(mocker, on_post=on_post)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    after = Ledger.load(cfg).posts
    same = ("a1", "a2")
    failed = [pid for pid in same if after[pid].state is PostState.failed]
    queued = [pid for pid in same if after[pid].state is PostState.queued]
    assert len(failed) == 1 and len(queued) == 1
    assert failed[0] == "a1"                                # earlier schedule is claimed first
    assert after[failed[0]].error_kind is ErrorKind.rate_limit
    assert after[queued[0]].error_kind is None
    assert after["b1"].state is PostState.published


_NO_PROVIDER_ROW = {"handle": "@a", "account_id": "98432", "platforms": ["instagram"], "status": "active"}


@pytest.mark.parametrize("live,postiz_key,rows,reason", [
    (False, False, [_acct_row("@a", "active")],
     "publish skipped: dryrun (not live) — preview written, nothing sent"),
    (True, True, [_NO_PROVIDER_ROW], "publish skipped: live, but this channel has no provider"),
    (True, False, [_acct_row("@a", "active")],
     "publish skipped: postiz channel not live-ready (provider credentials missing)"),
])
def test_publish_due_drainable_skip_persists_error_reason(tmp_path, monkeypatch, mocker, live, postiz_key, rows, reason):
    """A drainable row (queued, past due, live lineage, active account) that publish_due leaves queued
    carries the skip cause on the ledger row; state and error_kind are unchanged."""
    for k in ("FANOPS_LIVE", "FANOPS_POSTER", "POSTIZ_API_KEY", "ZERNIO_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    if live:
        monkeypatch.setenv("FANOPS_LIVE", "1")
    if postiz_key:
        monkeypatch.setenv("POSTIZ_URL", "https://p.example.com"); monkeypatch.setenv("POSTIZ_API_KEY", "pk")
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _write_accounts(cfg, rows)
    _queued(led, cfg, pid="d1", cid="c_d1", when="2026-06-02T18:00:00Z")
    log = _wire_live(mocker)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    p = Ledger.load(cfg).posts["d1"]
    assert p.state is PostState.queued and p.error_kind is None
    assert p.error_reason == reason
    assert _posted(log) == []


def test_publish_due_rate_limit_circuit_persists_error_reason(tmp_path, monkeypatch, mocker):
    """The row the 429 circuit holds back says so; the 429'd row keeps its own failure."""
    _live(monkeypatch)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="a1", cid="c_a1", when="2026-06-02T17:59:59Z")
    _queued(led, cfg, pid="a2", cid="c_a2", when="2026-06-02T18:00:00Z")
    _http_media(led, "a1", "a2")
    _wire_live(mocker, on_post=lambda url, **kw: _R(429, {}, text="rate"))
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    after = Ledger.load(cfg).posts
    assert after["a1"].state is PostState.failed and after["a1"].error_kind is ErrorKind.rate_limit
    assert after["a2"].state is PostState.queued and after["a2"].error_kind is None
    assert after["a2"].error_reason == (
        "publish skipped: postiz rate-limited (429) this integration earlier this pass — retried next pass")


def test_publish_due_existing_submission_id_persists_error_reason(tmp_path, monkeypatch, mocker):
    """A queued row already holding a real vendor id is refused at the claim and says why."""
    _live(monkeypatch)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="s1", cid="c_s1", when="2026-06-02T18:00:00Z")
    led.posts["s1"].submission_id = "cmsqdnb8w000dm8830i89gla4"
    led.save()
    log = _wire_live(mocker)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    p = Ledger.load(cfg).posts["s1"]
    assert p.state is PostState.queued and p.submission_id == "cmsqdnb8w000dm8830i89gla4"
    assert p.error_reason == ("publish skipped: already submitted as cmsqdnb8w000dm8830i89gla4 — "
                              "never re-sent; reconcile resolves it")
    assert _posted(log) == []


def test_ensure_media_reuploads_foreign_https(tmp_path, monkeypatch, mocker):
    _live(monkeypatch)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_MEDIA_PUBLIC_BASE", "https://cdn.example/clips")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _queued(led, cfg, pid="m1", cid="c_m1", when="2026-06-02T18:00:00Z")
    led.posts["m1"].media_urls = [
        "f3f8e0b0-cc86-4cb0-b15c-67088db01581|https://molhams-macbook-pro-2.tail72be94.ts.net/uploads/x.mp4"]
    led.save()
    log = _wire_vendor(mocker)
    from fanops.post.run import _ensure_media
    led = Ledger.load(cfg)
    _ensure_media(led, cfg, led.posts["m1"], "postiz")
    assert "tail72be94" not in led.posts["m1"].media_urls[0]
    assert "uploads.postiz.com" in led.posts["m1"].media_urls[0]
    assert log["uploads"] == 1


def test_ensure_media_reuploads_zernio_temp_https(tmp_path, monkeypatch, mocker):
    _live(monkeypatch)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _queued(led, cfg, pid="m1", cid="c_m1", when="2026-06-02T18:00:00Z")
    led.posts["m1"].media_urls = [
        "https://storage.zernio.com/temp/1752_abc_v.mp4?X-Amz-Algorithm=AWS4-HMAC-SHA256"]
    led.save()
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    def _zpost(url, **kw):
        if "/media/presign" in str(url):
            return _R(200, {"uploadUrl": "https://signed.example/u",
                            "publicUrl": "https://media.zernio.com/m/fresh.mp4"})
        raise AssertionError(url)
    mocker.patch("requests.post", side_effect=_zpost)
    mocker.patch("requests.put", return_value=_R(200, {}))
    from fanops.post.run import _ensure_media
    led = Ledger.load(cfg)
    _ensure_media(led, cfg, led.posts["m1"], "zernio")
    assert "/temp/" not in led.posts["m1"].media_urls[0]
    assert "media.zernio.com/m/" in led.posts["m1"].media_urls[0]


def test_finalize_overwrites_legacy_invalid_clip_cache(tmp_path, monkeypatch, mocker):
    """Pre-fix ledgers may carry poison clip.media_url; finalize must replace it with a cacheable upload."""
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _queued(led, cfg, pid="m1", cid="c_m1", when="2026-06-02T18:00:00Z")
    stale = "https://storage.zernio.com/temp/1752_abc_v.mp4"
    led.clips["c_m1"].media_url = stale
    led.posts["m1"].media_urls = []
    led.save()
    _wire_live(mocker)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    led = Ledger.load(cfg)
    assert led.posts["m1"].state is PostState.published
    assert led.clips["c_m1"].media_url == "img1|https://uploads.postiz.com/v.mp4"


def test_publish_one_clears_error_reason_on_success(tmp_path, monkeypatch, mocker):
    """Successful publish must clear failure latches left on a queued row (ledger owner via set_post_state)."""
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _queued(led, cfg, pid="m1", cid="c_m1", when="2026-06-02T18:00:00Z")
    led.posts["m1"] = led.posts["m1"].model_copy(
        update={"error_reason": "publish failed: stale media", "error_kind": ErrorKind.bad_payload})
    _http_media(led, "m1")
    _wire_live(mocker)
    publish_due(cfg, now="2026-06-02T18:00:00Z")
    p = Ledger.load(cfg).posts["m1"]
    assert p.state is PostState.published
    assert p.error_reason is None
    assert p.error_kind is None


def test_publish_due_no_account_row_does_not_apply_guard(tmp_path, monkeypatch, mocker):
    # F6-I PIN: missing / unknown handle → do not apply this guard (empty-registry parity).
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _write_accounts(cfg, [_acct_row("@other", "planned")])   # a row exists, but not for this post's handle
    now = _quota_now()
    _queued(led, cfg, pid="p_unk", cid="c_unk", when=now, account="a")
    _http_media(led, "p_unk"); _wire_live(mocker)
    summary = publish_due(cfg, now=now)
    assert summary["published"] == 1 and summary["skipped_not_active"] == 0
    assert Ledger.load(cfg).posts["p_unk"].state is PostState.published


def test_publish_one_accounts_none_skips_status_guard(tmp_path, monkeypatch, mocker):
    # F6-I PIN: accounts is None (internal test callers) must not apply the status check.
    from fanops.post.run import _publish_one
    _live(monkeypatch); cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _write_accounts(cfg, [_acct_row("@a", "planned")])
    _queued(led, cfg, pid="p_int", cid="c_int", when="2026-06-02T18:00:00Z")
    _http_media(led, "p_int"); _wire_live(mocker)
    assert _publish_one(cfg, "p_int", "postiz", accounts=None) == PostState.published.value
    assert Ledger.load(cfg).posts["p_int"].state is PostState.published


def _stub_network(monkeypatch, publish):
    """Poster + upload double so finalize is the writer under test. No live POST."""
    import fanops.post.run as run

    class _Poster:
        def publish(self, led, post_id):
            return publish(led, post_id)

    monkeypatch.setattr(run, "get_poster", lambda cfg, backend=None: _Poster())
    monkeypatch.setattr(run, "_ensure_media", lambda *a, **k: None)
    return run._publish_one


def test_finalize_copies_net_fields_while_row_is_submitting(tmp_path, monkeypatch):
    # The row is still `submitting` at finalize, so the network snapshot lands.
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="p1", cid="c1", when="2026-06-02T18:00:00Z")

    def publish(led, post_id):
        led.set_post_state(post_id, PostState.submitted)
        p = led.posts[post_id]
        p.submission_id = "vendor_1"
        p.public_url = _LIVE_PERMALINK
        return led

    assert _stub_network(monkeypatch, publish)(cfg, "p1", "postiz") == PostState.published.value
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.published
    assert p.public_url == _LIVE_PERMALINK
    assert p.submission_id == "vendor_1"


def test_finalize_leaves_a_row_already_past_submitting_unchanged(tmp_path, monkeypatch):
    # Reconcile promotes the row to published (url + real sid) during the network phase. The network
    # phase's stale park (needs_reconcile, other sid, no url) must not overwrite it at finalize.
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="p1", cid="c1", when="2026-06-02T18:00:00Z")
    landed = {}

    def publish(led, post_id):
        led.set_post_state(post_id, PostState.needs_reconcile, error_reason="stale park")
        p = led.posts[post_id]
        p.submission_id = "vendor_stale"
        p.public_url = None
        with Ledger.transaction(cfg) as fresh:
            fresh.posts[post_id] = fresh.posts[post_id].model_copy(update={
                "public_url": "https://www.instagram.com/reel/LANDED/", "submission_id": "recon_sid_9",
                "published_at": "2026-06-02T19:11:00Z"})
            fresh.set_post_state(post_id, PostState.published)
        landed.update(Ledger.load(cfg).posts[post_id].model_dump())
        return led

    assert _stub_network(monkeypatch, publish)(cfg, "p1", "postiz") == PostState.needs_reconcile.value
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.published
    assert p.model_dump() == landed


def test_finalize_does_not_downgrade_a_mid_network_park_to_failed(tmp_path, monkeypatch):
    # heal_stranded_submitting parks the row needs_reconcile during the network phase, then the POST
    # fails. Finalize must not land `failed` over the park: failed is re-queueable (C1/#17 double-post).
    cfg = Config(root=tmp_path); led = Ledger.load(cfg)
    _queued(led, cfg, pid="p1", cid="c1", when="2026-06-02T18:00:00Z")
    landed = {}

    def publish(led, post_id):
        with Ledger.transaction(cfg) as fresh:
            fresh.set_post_state(post_id, PostState.needs_reconcile, error_reason="healed mid-network")
        landed.update(Ledger.load(cfg).posts[post_id].model_dump())
        raise ValueError("no media")

    assert _stub_network(monkeypatch, publish)(cfg, "p1", "postiz") == PostState.failed.value
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.needs_reconcile
    assert p.model_dump() == landed


def test_publish_run_drops_private_destination_predicate():
    """Destination liveness lives on Accounts; the publish module must not keep a private copy."""
    import fanops.post.run as publish_run
    assert not hasattr(publish_run, "_non_active" + "_row")
