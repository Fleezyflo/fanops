# tests/test_youtube_publish.py — YouTube through the YouTube Data API: route, upload, reconcile, metrics, connect.
# Every call runs Google's own client libraries over a scripted transport (youtube_fakes.Google).
import json
from datetime import UTC, datetime, timedelta

import pytest
from keyring_fake import MemKeyring
from tag_line_fakes import TAGS, line, qualify
from youtube_fakes import DEAD_GRANT, SESSION, TOKEN, google, grant, items, ok, refused

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.errors import YouTubeAuthError
from fanops.ledger import Ledger
from fanops.models import (
    PLATFORM_ASPECT,
    PLATFORM_MAX_SECONDS,
    Clip,
    ClipState,
    ErrorKind,
    Fmt,
    Moment,
    MomentState,
    Platform,
    Post,
    PostState,
    Render,
    Source,
)
from fanops.post.run import publish_due
from fanops.reconcile import reconcile_due
from fanops.timeutil import iso_z

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
CHANNEL, OTHER = "UCaaaaaaaaaaaaaaaaaaaaaa", "UCbbbbbbbbbbbbbbbbbbbbbb"
HOSTED = "https://media.zernio.com/m/clip.mp4"  # the Clip's Zernio upload cache
HOOK, SENTENCE = "they slept on me", "He said it in Damascus first."


def _row(handle, platform, backend=None, channel_id=None, **kw):
    return {
        "handle": handle,
        "account_id": "",
        "platforms": [platform],
        "status": "active",
        "integrations": {platform: channel_id} if channel_id else {},
        "backends": {platform: backend} if backend else {},
        **kw,
    }


def _live(tmp_path, monkeypatch, *rows):
    """A live system whose YouTube channels are `rows` (default: one, connected)."""
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    grant(monkeypatch, CHANNEL, OTHER)
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": list(rows) or [_row("yt", "youtube", "youtube", CHANNEL)]}))
    return cfg


def _post(cfg, pid="p1", *, account="yt", channel=CHANNEL, hook: str | None = HOOK, **kw):
    """One post with its lineage and a real clip file, due a minute before NOW unless `kw` says otherwise."""
    clip = cfg.clips / f"{pid}.mp4"
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(f"clip of {pid}".encode())
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id=f"src_{pid}", source_path="/s.mp4", language="en"))
        led.add_moment(
            Moment(
                id=f"mom_{pid}",
                parent_id=f"src_{pid}",
                content_token="0-7",
                start=0,
                end=7,
                reason="r",
                state=MomentState.clipped,
                hook=hook,
            )
        )
        led.add_clip(
            Clip(id=f"clip_{pid}", parent_id=f"mom_{pid}", path=str(clip), state=ClipState.queued, media_url=HOSTED)
        )
        base = {
            "account_id": channel,
            "platform": Platform.youtube,
            "caption": SENTENCE + " #raw",
            "state": PostState.queued,
            "created_at": iso_z(NOW - timedelta(days=1)),
            "scheduled_time": iso_z(NOW - timedelta(seconds=60)),
        }
        led.add_post(Post(id=pid, parent_id=f"clip_{pid}", account=account, **{**base, **kw}))
        qualify(cfg, led, led.posts[pid], now=NOW)


def _publish(cfg):
    publish_due(cfg, now=iso_z(NOW))
    return Ledger.load(cfg)


def test_youtube_renders_vertical_short():
    assert PLATFORM_ASPECT[Platform.youtube] is Fmt.r9x16  # 9:16 -> YouTube files it as a Short
    assert PLATFORM_MAX_SECONDS[Platform.youtube] == 180  # the Shorts ceiling


# ---- routing ----


def test_each_platform_routes_to_the_backend_that_publishes_it(tmp_path, monkeypatch):
    cfg = _live(
        tmp_path,
        monkeypatch,
        _row("ig", "instagram", "zernio", "ig_1"),
        _row("tt", "tiktok", "zernio", "tt_1"),
        _row("yt", "youtube", "youtube", CHANNEL),
    )
    ready = [("ig", "instagram", "zernio"), ("tt", "tiktok", "zernio"), ("yt", "youtube", "youtube")]
    assert Accounts.load(cfg).live_ready_channels() == ready
    MemKeyring.reset()  # the same accounts.json with no refresh token: YouTube alone is not ready
    assert Accounts.load(cfg).live_ready_channels() == ready[:2]


def test_the_legacy_global_never_bridges_youtube_to_zernio(tmp_path, monkeypatch):
    cfg = _live(tmp_path, monkeypatch, _row("yt", "youtube"), _row("tt", "tiktok"))
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    accts = Accounts.load(cfg)
    assert accts.effective_provider("tt", Platform.tiktok) == "zernio"
    assert accts.effective_provider("yt", Platform.youtube) is None


def test_a_youtube_channel_stored_on_zernio_routes_nowhere_and_says_how_to_connect(tmp_path, monkeypatch):
    from fanops.doctor import doctor_report

    cfg = _live(tmp_path, monkeypatch, _row("yt", "youtube", "zernio", "z_1"), _row("tt", "tiktok", "zernio", "tt_1"))
    accts = Accounts.load(cfg)
    assert accts.effective_provider("yt", Platform.youtube) is None
    assert accts.unserved_routes() == [("yt", "youtube")]
    assert accts.validate() == []  # it must never stop the other channels
    rows = [c for c in doctor_report(cfg)["checks"] if "yt/youtube" in c["label"]]
    assert [c["severity"] for c in rows] == ["warn"]
    assert "not connected" in rows[0]["label"] and "`fanops youtube connect yt`" in rows[0]["label"]


def test_the_doctor_gives_every_active_youtube_channel_one_row(tmp_path, monkeypatch):
    from fanops.doctor import doctor_report

    cfg = _live(
        tmp_path,
        monkeypatch,
        _row("on", "youtube", "youtube", CHANNEL),
        _row("off", "youtube"),
        _row("old", "youtube", "postiz", "cuid"),
        _row("gone", "youtube", "postiz", "cuid", status="retired"),
    )
    rows = [c for c in doctor_report(cfg)["checks"] if "/youtube" in c["label"] and "accounts.json" not in c["label"]]
    assert {c["label"].split("/")[0]: c["severity"] for c in rows} == {"on": "ok", "off": "warn", "old": "warn"}
    assert len(rows) == 3


def test_set_backend_refuses_a_backend_that_does_not_publish_the_platform(tmp_path, monkeypatch):
    from fanops.accounts import set_backend

    cfg = _live(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="zernio does not publish youtube"):
        set_backend(cfg, "yt", "youtube", "zernio")


# ---- upload ----


def test_a_publish_uploads_the_clip_and_waits_for_youtube_to_process_it(tmp_path, monkeypatch):
    cfg = _live(tmp_path, monkeypatch)
    _post(cfg)
    api = google(monkeypatch, TOKEN, SESSION, ok({"id": "video_1"}))
    led = _publish(cfg)
    _token, insert, upload = api.sent
    assert insert[0] == "POST" and "uploadType=resumable" in insert[1] and "part=snippet%2Cstatus" in insert[1]
    assert (
        json.loads(insert[2])
        == {
            "snippet": {
                "title": HOOK,
                "description": f"{line()}\n{SENTENCE}",  # YouTube: the three tags first, the stored #raw gone
                "tags": [t[1:] for t in TAGS],
                "categoryId": "24",
            },
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
        }
    )
    assert upload == ("PUT", SESSION[0]["location"], b"clip of p1")
    post = led.posts["p1"]
    assert (post.state, post.submission_id, post.public_url) == (PostState.needs_reconcile, "video_1", None)
    assert post.sent_content == f"{line()}\n{SENTENCE}"
    assert led.clips["clip_p1"].media_url == HOSTED  # the Zernio upload cache is not YouTube's to touch


def test_a_variant_post_uploads_its_own_render(tmp_path, monkeypatch):
    cfg = _live(tmp_path, monkeypatch)
    render = cfg.clips / "variant.mp4"
    render.parent.mkdir(parents=True, exist_ok=True)
    render.write_bytes(b"the variant")
    _post(cfg, render_id="r1", media_urls=[f"file://{render}"])
    with Ledger.transaction(cfg) as led:
        led.add_render(
            Render(
                id="r1", clip_id="clip_p1", account="yt", surface_key="yt/youtube", path=str(render), media_url=HOSTED
            )
        )
    api = google(monkeypatch, TOKEN, SESSION, ok({"id": "video_1"}))
    led = _publish(cfg)
    assert api.sent[-1][2] == b"the variant"
    assert led.get_render("r1").media_url == HOSTED


def test_only_a_direct_provider_reads_a_local_file_as_its_media(tmp_path):
    from fanops.post.media import _media_cache_hit

    (tmp_path / "clip.mp4").write_bytes(b"V")
    here, gone = f"file://{tmp_path / 'clip.mp4'}", f"file://{tmp_path / 'gone.mp4'}"
    assert [_media_cache_hit(u, "youtube") for u in (here, gone, HOSTED)] == [True, False, False]
    assert [_media_cache_hit(u, "zernio") for u in (here, gone, HOSTED)] == [False, False, True]


def test_the_title_falls_back_to_the_artist(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_ARTIST_NAME", "Moh Flow")
    cfg = _live(tmp_path, monkeypatch)
    _post(cfg, hook=None)
    api = google(monkeypatch, TOKEN, SESSION, ok({"id": "video_1"}))
    _publish(cfg)
    assert json.loads(api.sent[1][2])["snippet"]["title"] == "Moh Flow"


def test_a_missing_file_fails_the_post_before_any_request(tmp_path, monkeypatch):
    cfg = _live(tmp_path, monkeypatch)
    _post(cfg)
    (cfg.clips / "p1.mp4").unlink()
    api = google(monkeypatch)
    post = _publish(cfg).posts["p1"]
    assert (post.state, post.error_kind, api.sent) == (PostState.failed, ErrorKind.bad_payload, [])


@pytest.mark.parametrize(
    ("answers", "kind", "reason"),
    [
        pytest.param((TOKEN, refused(403, "quotaExceeded")), ErrorKind.rate_limit, "quotaExceeded", id="project-quota"),
        pytest.param(
            (TOKEN, refused(400, "uploadLimitExceeded")),
            ErrorKind.rate_limit,
            "uploadLimitExceeded",
            id="channel-limit",
        ),
        pytest.param((TOKEN, refused(403, "rateLimitExceeded")), ErrorKind.rate_limit, "rateLimit", id="request-rate"),
        pytest.param((TOKEN, refused(503, "backendError")), ErrorKind.transient, "503", id="server-error"),
        pytest.param((TOKEN, ConnectionResetError(54, "reset")), ErrorKind.transient, "no answer", id="never-started"),
        pytest.param(
            (TOKEN, SESSION, ConnectionResetError(54, "reset")), ErrorKind.transient, "no answer", id="mid-upload"
        ),
        pytest.param((ConnectionResetError(54, "reset"),), ErrorKind.transient, "no answer", id="token-server-down"),
        pytest.param((TOKEN, refused(400, "invalidTitle")), ErrorKind.bad_payload, "invalidTitle", id="refused-title"),
    ],
)
def test_a_failed_upload_is_filed_by_what_went_wrong(tmp_path, monkeypatch, answers, kind, reason):
    cfg = _live(tmp_path, monkeypatch)
    _post(cfg)
    google(monkeypatch, *answers)
    post = _publish(cfg).posts["p1"]
    assert (post.state, post.error_kind, post.submission_id) == (PostState.failed, kind, None)
    assert reason in post.error_reason and "BODY TEXT" not in post.error_reason


@pytest.mark.parametrize(
    "answers",
    [
        pytest.param((DEAD_GRANT,), id="invalid_grant"),
        pytest.param((TOKEN, refused(401, "authError")) * 3, id="http-401"),
    ],
)
def test_a_refused_grant_halts_the_run_and_names_the_command(tmp_path, monkeypatch, answers):
    cfg = _live(tmp_path, monkeypatch)
    _post(cfg, "p1")
    _post(cfg, "p2")
    api = google(monkeypatch, *answers)
    with pytest.raises(YouTubeAuthError, match="`fanops youtube connect yt`"):
        _publish(cfg)
    assert len(api.sent) == len(answers)  # nothing was tried for the second post
    states = sorted(p.state.value for p in Ledger.load(cfg).posts.values())
    assert states == ["queued", "submitting"]


@pytest.mark.parametrize("connected", [True, False])
def test_publish_now_names_the_command_that_reconnects_the_channel(tmp_path, monkeypatch, connected):
    from fanops.studio.actions_publish import publish_now

    cfg = _live(tmp_path, monkeypatch)
    _post(cfg)
    led = Ledger.load(cfg)
    qualify(cfg, led, led.posts["p1"])  # publish_now reads the tags on the real clock
    if not connected:
        MemKeyring.reset()
    api = google(monkeypatch, DEAD_GRANT)
    result = publish_now(cfg, "p1")
    assert not result.ok and "`fanops youtube connect yt`" in result.error
    assert len(api.sent) == int(connected)


# ---- reconcile ----


@pytest.mark.parametrize(
    ("found", "state", "says"),
    [
        pytest.param(
            [{"status": {"uploadStatus": "processed", "privacyStatus": "public"}}], "published", None, id="up"
        ),
        pytest.param([{"status": {"uploadStatus": "uploaded"}}], "needs_reconcile", None, id="still-processing"),
        pytest.param(
            [{"status": {"uploadStatus": "rejected", "rejectionReason": "duplicate"}}],
            "failed",
            "duplicate",
            id="rejected",
        ),
        pytest.param(
            [{"status": {"uploadStatus": "failed", "failureReason": "codec"}}], "failed", "codec", id="failed"
        ),
        pytest.param(
            [{"status": {"uploadStatus": "processed", "privacyStatus": "private"}}],
            "failed",
            "private",
            id="kept-private",
        ),
        pytest.param([], "failed", "video not found", id="gone"),
    ],
)
def test_reconcile_files_a_video_by_what_youtube_reports(tmp_path, monkeypatch, found, state, says):
    cfg = _live(tmp_path, monkeypatch)
    _post(cfg, state=PostState.needs_reconcile, submission_id="video_1")
    api = google(monkeypatch, TOKEN, items(*found))
    reconcile_due(cfg)
    assert "id=video_1" in api.sent[1][1] and "part=status%2CprocessingDetails" in api.sent[1][1]
    post = Ledger.load(cfg).posts["p1"]
    assert post.state.value == state
    if state == "published":
        assert post.public_url == "https://www.youtube.com/shorts/video_1" and post.media_id == "video_1"
    if says:
        assert says in post.error_reason


def test_one_channels_dead_grant_leaves_the_others_reconciling(tmp_path, monkeypatch):
    cfg = _live(
        tmp_path, monkeypatch, _row("yt", "youtube", "youtube", CHANNEL), _row("yt2", "youtube", "youtube", OTHER)
    )
    _post(cfg, "p1", state=PostState.needs_reconcile, submission_id="video_1")
    _post(cfg, "p2", account="yt2", channel=OTHER, state=PostState.needs_reconcile, submission_id="video_2")
    google(monkeypatch, DEAD_GRANT, TOKEN, items({"status": {"uploadStatus": "processed", "privacyStatus": "public"}}))
    reconcile_due(cfg)
    led = Ledger.load(cfg)
    assert [led.posts[p].state.value for p in ("p1", "p2")] == ["needs_reconcile", "published"]


# ---- metrics ----


def _shipped(cfg, pid, video_id, **kw):
    _post(
        cfg,
        pid,
        state=PostState.published,
        submission_id=video_id,
        public_url=f"https://www.youtube.com/shorts/{video_id}",
        published_at=iso_z(NOW - timedelta(days=2)),
        **kw,
    )


def test_statistics_land_on_the_post_and_never_prove_learning(tmp_path, monkeypatch):
    from fanops.track import pull_metrics
    from fanops.validation_gate import learning_validated

    cfg = _live(tmp_path, monkeypatch)
    _shipped(cfg, "p1", "video_1")
    stats = {"viewCount": "1200", "likeCount": "40", "commentCount": "3", "favoriteCount": "0"}
    api = google(monkeypatch, TOKEN, items({"id": "video_1", "statistics": stats}))
    led = pull_metrics(Ledger.load(cfg), cfg, now=NOW)
    assert "part=statistics" in api.sent[1][1]
    post = led.posts["p1"]
    assert post.state is PostState.analyzed
    assert {k: post.metrics[k] for k in ("views", "likes", "comments")} == {"views": 1200, "likes": 40, "comments": 3}
    assert "lift_degraded" not in post.metrics  # saves and shares are not YouTube's to send
    assert learning_validated(cfg) is False  # nor does their absence prove the metric shape


def test_statistics_are_read_fifty_videos_at_a_time(tmp_path, monkeypatch):
    from fanops.post.metrics.youtube_read import YouTubeMetricsClient

    cfg = _live(tmp_path, monkeypatch)
    posts = [
        Post(
            id=f"p{i}",
            parent_id="c",
            account="yt",
            account_id=CHANNEL,
            platform=Platform.youtube,
            caption="c",
            submission_id=f"v{i}",
        )
        for i in range(51)
    ]
    first, second = ([{"id": f"v{i}", "statistics": {"viewCount": str(i)}} for i in ids] for ids in (range(50), [50]))
    api = google(monkeypatch, TOKEN, items(*first), TOKEN, items(*second))
    rows = YouTubeMetricsClient(cfg, posts).list_posts()
    assert [r["metrics"]["views"] for r in rows] == list(range(51))
    assert [uri.count("%2C") for method, uri, _ in api.sent if method == "GET"] == [49, 0]


# ---- connect ----


def _consent(monkeypatch, outcome):
    """Google's consent page: `outcome` is the credentials it hands back, or the exception it ends in."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    def run_local_server(self, **kw):
        assert kw == {"port": 0, "prompt": "select_account consent"}
        assert self.client_config["client_id"] == "client-id"
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(InstalledAppFlow, "run_local_server", run_local_server)


def _credentials():
    from google.oauth2.credentials import Credentials

    return Credentials("access-token", refresh_token="new-refresh-token")


def _connect(cfg, monkeypatch, handle="yt"):
    from fanops.cli import main

    monkeypatch.setenv("FANOPS_ROOT", str(cfg.root))
    return main(["youtube", "connect", handle])


def test_connect_stores_the_grant_and_routes_the_channel(tmp_path, monkeypatch, capsys):
    cfg = _live(tmp_path, monkeypatch, _row("yt", "youtube", "postiz", "old-id"))
    MemKeyring.reset()
    _consent(monkeypatch, _credentials())
    api = google(monkeypatch, items({"id": CHANNEL, "snippet": {"title": "Moh Flow"}}))
    assert _connect(cfg, monkeypatch) == 0
    assert "mine=true" in api.sent[0][1]
    assert f"Moh Flow ({CHANNEL})" in capsys.readouterr().out
    assert MemKeyring.get_password("fanops", f"YOUTUBE_REFRESH_TOKEN:{CHANNEL}") == "new-refresh-token"
    (row,) = json.loads(cfg.accounts_path.read_text())["accounts"]
    assert row["integrations"] == {"youtube": CHANNEL} and row["backends"] == {"youtube": "youtube"}
    assert Accounts.load(cfg).channel_provider_if_ready("yt", Platform.youtube) == "youtube"
    logged = [json.loads(entry) for entry in cfg.log_path.read_text().splitlines()]
    assert ("youtube", "yt", "connected", CHANNEL) in [
        (r["stage"], r["unit_id"], r["outcome"], r.get("channel_id")) for r in logged
    ]
    assert "new-refresh-token" not in cfg.log_path.read_text()


@pytest.mark.parametrize(
    ("handle", "outcome", "answers", "says"),
    [
        pytest.param("nobody", None, (), "no account nobody", id="unknown-handle"),
        pytest.param("tt", None, (), "does not carry youtube", id="platform-not-on-the-account"),
        pytest.param("yt", Warning("Scope has changed"), (), "both YouTube permissions", id="one-permission-unticked"),
        pytest.param("yt", _credentials, (items(),), "has no YouTube channel", id="no-channel"),
        pytest.param("yt", _credentials, (refused(403, "accessNotConfigured"),), "accessNotConfigured", id="api-off"),
    ],
)
def test_a_connect_that_cannot_finish_says_why_and_changes_nothing(
    tmp_path, monkeypatch, capsys, handle, outcome, answers, says
):
    cfg = _live(tmp_path, monkeypatch, _row("yt", "youtube"), _row("tt", "tiktok", "zernio", "tt_1"))
    MemKeyring.reset()
    before = cfg.accounts_path.read_text()
    _consent(monkeypatch, outcome() if callable(outcome) else outcome)
    google(monkeypatch, *answers)
    assert _connect(cfg, monkeypatch, handle) == 2
    assert says in capsys.readouterr().err
    assert cfg.accounts_path.read_text() == before and MemKeyring._store == {}


def test_connect_asks_for_the_oauth_client_first(tmp_path, monkeypatch, capsys):
    cfg = _live(tmp_path, monkeypatch, _row("yt", "youtube"))
    monkeypatch.delenv("YOUTUBE_CLIENT_SECRET")
    assert _connect(cfg, monkeypatch) == 2
    assert "YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET" in capsys.readouterr().err
