import json
from datetime import UTC, datetime, timedelta

from youtube_fakes import TOKEN, google, grant, items

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Platform, Post, PostState
from fanops.timeutil import iso_z
from fanops.track import pull_metrics, read_numbers, record_metrics
from tests.conftest import on_zernio
from tests.fakes import FakeHost, Spy

LIVE = {"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "zk"}

_PUB = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)


def test_record_advances_published_to_analyzed(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p1",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    led = record_metrics(led, "p1", {"saves": 20, "shares": 12})
    assert led.posts["p1"].metrics["saves"] == 20
    assert led.posts["p1"].state is PostState.analyzed


def _pub(led, pid="p1"):
    led.add_post(
        Post(
            id=pid,
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            public_url="https://www.instagram.com/p/c/",
        )
    )


def test_a_count_that_does_not_come_keeps_its_last_value(tmp_path):
    led = Ledger.load(Config(root=tmp_path))
    _pub(led)
    record_metrics(led, "p1", {"reach": 50000, "saves": 20, "shares": 12})
    record_metrics(led, "p1", {"saves": 25, "shares": None}, offset="24h", captured_at="t1")
    assert led.posts["p1"].metrics == {"reach": 50000, "saves": 25, "shares": 12}
    assert led.posts["p1"].metrics_series[0]["reach"] == 50000


def test_pull_matches_by_submission_id_and_skips_failed(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p1",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            submission_id="s_A",
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    led.add_post(
        Post(
            id="p2",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.tiktok,
            caption="y",
            state=PostState.failed,
            submission_id=None,
            public_url="https://www.instagram.com/p/p2/",
        )
    )
    rows = [{"postSubmissionId": "s_A", "metrics": {"saves": 30, "shares": 25}}]
    led = pull_metrics(led, cfg, rows)
    assert led.posts["p1"].metrics["saves"] == 30 and led.posts["p1"].state is PostState.analyzed
    assert led.posts["p2"].metrics == {}  # failed post untouched


def test_record_metrics_guards_non_published(tmp_path):
    # A failed post must NOT be advanced to analyzed by a direct record_metrics call.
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
            state=PostState.failed,
            public_url="https://www.instagram.com/p/pf/",
        )
    )
    led = record_metrics(led, "pf", {"saves": 99})
    assert led.posts["pf"].state is PostState.failed  # unchanged
    assert led.posts["pf"].metrics == {}  # not recorded


def test_record_metrics_analyzed_is_repollable_latest_updates_state_stays(tmp_path):
    # P3 REPLACES the old "analyzed is a no-op": an analyzed post is now RE-POLLABLE so its series can
    # accumulate later offsets through the year. A later call updates Post.metrics (LATEST) and appends a
    # later series row, but NEVER reverts state and NEVER rewrites an earlier row. (A non-(published|
    # analyzed) post — failed/error/rejected/needs_reconcile — is still an absolute no-op; see below.)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pa",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            public_url="https://www.instagram.com/p/pa/",
        )
    )
    led = record_metrics(led, "pa", {"saves": 10}, offset="4h", captured_at="t0")  # published -> analyzed
    assert led.posts["pa"].state is PostState.analyzed
    led = record_metrics(led, "pa", {"saves": 999}, offset="24h", captured_at="t1")  # analyzed re-poll
    p = led.posts["pa"]
    assert p.state is PostState.analyzed  # stays analyzed (no revert)
    assert p.metrics["saves"] == 999  # LATEST updated (NOT a no-op anymore)
    assert [r["offset"] for r in p.metrics_series] == ["4h", "24h"]
    assert p.metrics_series[0]["saves"] == 10  # earlier row preserved verbatim


def test_pull_leaves_unmatched_published_post(tmp_path):
    # A published post with NO matching metrics row stays published (documented stuck-state;
    # Task 23 digest will surface it). It is NOT analyzed.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pmatch",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            submission_id="s_HIT",
            public_url="https://www.instagram.com/p/pmatch/",
        )
    )
    led.add_post(
        Post(
            id="pmiss",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="y",
            state=PostState.published,
            submission_id="s_NOROW",
            public_url="https://www.instagram.com/p/pmiss/",
        )
    )
    rows = [{"postSubmissionId": "s_HIT", "metrics": {"saves": 5}}]
    led = pull_metrics(led, cfg, rows)
    assert led.posts["pmatch"].state is PostState.analyzed
    assert led.posts["pmiss"].state is PostState.published  # no row -> stays published
    assert led.posts["pmiss"].metrics == {}


def test_a_missing_key_is_named_and_costs_only_its_own_posts(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1"}, host=FakeHost())
    on_zernio(cfg, "a/instagram", "a/tiktok", "b/youtube")
    direct = cfg.accounts_path.read_text().replace('"youtube": "zernio"', '"youtube": "youtube"')
    cfg.accounts_path.write_text(direct)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p1",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.published,
            submission_id="s1",
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    youtube = {"account": "b", "account_id": "UC1", "platform": Platform.youtube, "submission_id": "v1"}
    led.add_post(led.posts["p1"].model_copy(update={"id": "p2", **youtube}))
    grant(cfg, "UC1")
    google(cfg, TOKEN, items({"id": "v1", "statistics": {"viewCount": "7"}}))
    rows, refused = read_numbers(cfg, led.posts.values())
    assert rows == [{"postSubmissionId": "v1", "metrics": {"views": 7}}]
    assert "ZERNIO_API_KEY" in str(refused["zernio"]) and len(refused) == 1


# ---- M2 Task 3: backend-polymorphic read_numbers + BOTH id-threading sites (the Zernio sweep) ----
class _R:  # FileStorage-free fake response (mirrors test_metrics._R)
    def __init__(s, c, b):
        s.status_code = c
        s._b = b
        s.text = str(b)

    def json(s):
        return s._b


def _sweep(sid, analytics, platform="tiktok"):
    # One page of Zernio's GET /metrics/posts (v2 getPostMetrics): one row per publication, matched by postId.
    return {
        "data": [{"postId": sid, "platform": platform, "syncStatus": "synced", "metrics": analytics}],
        "pagination": {"nextCursor": None, "hasMore": False},
        "meta": {},
    }


def _published(pid, sid):
    # What these verify (id threading) is reader-generic; TikTok is one Zernio-read platform.
    return Post(
        id=pid,
        parent_id="c",
        account="a",
        account_id="1",
        platform=Platform.tiktok,
        caption="x",
        state=PostState.published,
        submission_id=sid,
        public_url="https://www.instagram.com/p/c/",
    )


def test_default_list_posts_zernio_no_ids_yields_empty(tmp_path):
    cfg = Config(tmp_path, env=LIVE)
    cfg.host.http.get = spy = Spy()
    assert read_numbers(cfg, [])[0] == []
    assert not spy.calls


def test_default_list_posts_routes_ig_to_zernio(tmp_path):
    # IG metrics route through the Zernio sweep like every other platform (retention unavailable there).
    cfg = Config(tmp_path, env=LIVE)
    on_zernio(cfg, "a/instagram", "a/tiktok")
    igp = Post(
        id="ig1",
        parent_id="c",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="x",
        state=PostState.published,
        submission_id="s_ig",
        public_url="https://www.instagram.com/reel/AAA/",
    )
    cfg.host.http.get = spy = Spy(_R(200, _sweep("s_ig", {"reach": 1000}, "instagram")))
    rows = read_numbers(cfg, [igp])[0]
    assert len(rows) == 1 and rows[0]["postSubmissionId"] == "s_ig"
    assert rows[0]["metrics"]["reach"] == 1000.0
    url = spy.calls[-1].args[0]
    assert url.rstrip("/").endswith("/metrics/posts")
    assert "graph.facebook" not in url


def test_a_channel_that_is_not_connected_is_not_asked_about(tmp_path):
    cfg = Config(tmp_path, env=LIVE)
    cfg.control.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "a",
                        "account_id": "",
                        "platforms": ["instagram"],
                        "status": "active",
                    }
                ]
            }
        )
    )
    igp = Post(
        id="ig1",
        parent_id="c",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="x",
        state=PostState.published,
        submission_id="s_ig",
        public_url="https://www.instagram.com/reel/AAA/",
    )
    cfg.host.http.get = spy = Spy()
    assert read_numbers(cfg, [igp])[0] == []
    assert not spy.calls


def test_default_list_posts_tiktok_still_routes_to_zernio(tmp_path, zernio):
    # Non-IG is UNCHANGED: a TikTok post still routes to its zernio metrics reader, never to Graph.
    cfg = Config(tmp_path, env=zernio.env)
    on_zernio(cfg, "a/instagram", "a/tiktok")
    tk = Post(
        id="tk1",
        parent_id="c",
        account="a",
        account_id="1",
        platform=Platform.tiktok,
        caption="x",
        state=PostState.published,
        submission_id="s_tk",
        public_url="https://www.instagram.com/p/c/",
    )
    zernio.answers["GET /metrics/posts"] = 200, _sweep("s_tk", {"reach": 5}, "tiktok")
    rows = read_numbers(cfg, [tk])[0]
    assert [(r["postSubmissionId"], r["metrics"]["reach"]) for r in rows] == [("s_tk", 5)]
    assert zernio.asked == ["GET /metrics/posts"]  # one list sweep, never a read per post


def test_pull_metrics_no_list_posts_zernio_fetches_published_ids(tmp_path):
    # 3b: the no-list_posts learn-pass caller must also thread ids, else the zernio client fetches [].
    cfg = Config(tmp_path, env=LIVE)
    on_zernio(cfg, "a/instagram", "a/tiktok")
    led = Ledger.load(cfg)
    led.add_post(_published("p1", "sid1"))
    cfg.host.http.get = spy = Spy(_R(200, _sweep("sid1", {"shares": 9})))
    led = pull_metrics(led, cfg, read_numbers(cfg, led.posts.values())[0])
    assert spy.calls
    assert led.posts["p1"].state is PostState.analyzed and led.posts["p1"].metrics["shares"] == 9.0


# ============================ P3: multi-interval metrics time-series ============================
def _pub_at(led, pid="p1", sub="s_A", pub=_PUB, state=PostState.published, platform=Platform.instagram, **kw):
    # R1: synthetic https permalink satisfies the terminal-with-URL invariant. kw can override
    # if a specific test wants a different URL. `platform` defaults to IG (most callers inject list_posts
    # so routing is moot); a caller exercising the DEFAULT reader binding passes tiktok.
    kw.setdefault("public_url", f"https://www.instagram.com/p/{pid}/")
    led.add_post(
        Post(
            id=pid,
            parent_id="c",
            account="a",
            account_id="1",
            platform=platform,
            caption="x",
            state=state,
            submission_id=sub,
            published_at=(iso_z(pub) if pub else None),
            **kw,
        )
    )


# ---- T2: Post.metrics_series field + the LATEST-snapshot byte-identical contract ----
def test_metrics_series_defaults_empty(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _pub(led)
    assert led.posts["p1"].metrics_series == []


def test_record_keeps_post_metrics_latest_and_appends_one_provenance_row(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _pub(led)
    led = record_metrics(led, "p1", {"saves": 20, "shares": 12}, offset="4h", captured_at="2026-01-01T04:00:00Z")
    p = led.posts["p1"]
    # Post.metrics is the LATEST snapshot EXACTLY as today — no offset/captured_at keys leak into it.
    assert p.metrics == {"saves": 20, "shares": 12}
    assert len(p.metrics_series) == 1
    row = p.metrics_series[0]
    assert row["offset"] == "4h" and row["captured_at"] == "2026-01-01T04:00:00Z"
    assert row["saves"] == 20  # row = snapshot + provenance


# ---- T3: record_metrics appends at the due offset, widens re-entry, terminal UNCHANGED ----
def test_record_published_flips_analyzed_and_appends_4h_row(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _pub(led)
    led = record_metrics(led, "p1", {"saves": 5}, offset="4h", captured_at="t0")
    assert led.posts["p1"].state is PostState.analyzed
    assert [r["offset"] for r in led.posts["p1"].metrics_series] == ["4h"]


def test_record_duplicate_offset_does_not_duplicate_row_but_updates_latest(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _pub(led)
    led = record_metrics(led, "p1", {"saves": 5}, offset="4h", captured_at="t0")
    led = record_metrics(led, "p1", {"saves": 8}, offset="4h", captured_at="t0b")  # same offset again
    p = led.posts["p1"]
    assert [r["offset"] for r in p.metrics_series] == ["4h"]  # not duplicated
    assert p.metrics_series[0]["saves"] == 5  # the captured row is unchanged
    assert p.metrics["saves"] == 8  # but LATEST snapshot DOES update


def test_record_failed_post_is_absolute_noop_no_row(tmp_path):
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
            state=PostState.failed,
            public_url="https://www.instagram.com/p/pf/",
        )
    )
    led = record_metrics(led, "pf", {"saves": 99}, offset="4h", captured_at="t0")
    assert led.posts["pf"].state is PostState.failed
    assert led.posts["pf"].metrics_series == [] and led.posts["pf"].metrics == {}


def test_record_no_offset_updates_latest_appends_no_row(tmp_path):
    # back-compat: a legacy no-offset call updates Post.metrics + flips published->analyzed, NO series row.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _pub(led)
    led = record_metrics(led, "p1", {"saves": 7})
    assert led.posts["p1"].state is PostState.analyzed
    assert led.posts["p1"].metrics["saves"] == 7 and led.posts["p1"].metrics_series == []


def test_series_is_bounded_at_twenty_by_the_finite_cadence(tmp_path):
    from fanops.metrics_schedule import CADENCE_OFFSETS

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _pub(led)
    for off in CADENCE_OFFSETS:
        led = record_metrics(led, "p1", {"saves": 1}, offset=off, captured_at="t")
    led = record_metrics(led, "p1", {"saves": 1}, offset="52w", captured_at="t")  # re-poll terminal -> no dup
    assert len(led.posts["p1"].metrics_series) == 20  # one row per offset, bounded, no pruning


# ---- T4: pull_metrics computes the due offset per post (clock-injected) ----
def test_pull_5h_old_gets_one_4h_row(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _pub_at(led)
    rows = [{"postSubmissionId": "s_A", "metrics": {"saves": 30, "shares": 25}}]
    led = pull_metrics(led, cfg, rows, now=_PUB + timedelta(hours=5))
    p = led.posts["p1"]
    assert p.state is PostState.analyzed
    assert [r["offset"] for r in p.metrics_series] == ["4h"]


def test_pull_too_soon_flips_analyzed_but_no_row(tmp_path):
    # R1: a matched post flips to analyzed on the FIRST poll regardless of timing; the SERIES row only
    # lands once an offset is due (1h-old -> due_offset None -> no row, but still analyzed + LATEST set).
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _pub_at(led)
    rows = [{"postSubmissionId": "s_A", "metrics": {"saves": 3}}]
    led = pull_metrics(led, cfg, rows, now=_PUB + timedelta(hours=1))
    p = led.posts["p1"]
    assert p.state is PostState.analyzed and p.metrics["saves"] == 3 and p.metrics_series == []


def test_pull_30h_old_gets_24h_row(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _pub_at(led)
    rows = [{"postSubmissionId": "s_A", "metrics": {"saves": 9}}]
    led = pull_metrics(led, cfg, rows, now=_PUB + timedelta(hours=30))
    assert [r["offset"] for r in led.posts["p1"].metrics_series] == ["24h"]


def test_pull_repolls_an_analyzed_post_accumulating_a_later_offset(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _pub_at(
        led,
        state=PostState.analyzed,
        metrics={"saves": 1},
        metrics_series=[{"saves": 1, "offset": "4h", "captured_at": "t0"}],
    )
    rows = [{"postSubmissionId": "s_A", "metrics": {"saves": 12}}]
    led = pull_metrics(led, cfg, rows, now=_PUB + timedelta(hours=30))
    p = led.posts["p1"]
    assert p.state is PostState.analyzed
    assert [r["offset"] for r in p.metrics_series] == ["4h", "24h"]  # widened match-set re-polls it


def test_pull_no_published_at_flips_analyzed_no_row(tmp_path):
    # back-compat (why the existing skip-failed/match tests still pass): a published post WITHOUT a
    # published_at is matched -> analyzed + LATEST set, but due_offset is None -> no series row.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _pub_at(led, pub=None)
    rows = [{"postSubmissionId": "s_A", "metrics": {"saves": 7}}]
    led = pull_metrics(led, cfg, rows, now=datetime(2027, 1, 1, tzinfo=UTC))
    p = led.posts["p1"]
    assert p.state is PostState.analyzed and p.metrics["saves"] == 7 and p.metrics_series == []


def test_pull_skips_post_with_fanops_token_submission_id(tmp_path):
    # CULM-3: a published post still carrying the fanops_ birth token must NOT be attributed (the analytics
    # endpoint 404s a fanops_ id) — it's a logged un-attributable outcome, never a silent freeze.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p1",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            submission_id="fanops_abc",
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    rows = [{"postSubmissionId": "fanops_abc", "metrics": {"saves": 9}}]
    led = pull_metrics(led, cfg, rows)
    assert led.posts["p1"].metrics == {}  # never attributed to a fake id
    assert led.posts["p1"].state is PostState.published  # not flipped to analyzed
