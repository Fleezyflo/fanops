# tests/test_studio_app.py — CREATE
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from fanops import daemon
from tests.fakes import FakeMac

pytest.importorskip("flask")  # the Studio web UI is an optional extra ([studio]); skip these
# route tests cleanly when Flask is absent (a core .[dev]-only venv/CI)
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source

# NOW must track the REAL wall clock: these tests exercise the HTTP routes, which (unlike the
# actions layer) cannot inject `now=` — so the imminence guard inside compares seeded
# scheduled_times against datetime.now(). An absolute NOW time-bombed this file: every seed went
# "already due" once the calendar passed it (caught 2026-06-12, six days after the bomb date).
# microsecond=0 so _z() round-trips exactly through _normalize_z in the reschedule equality assert.
NOW = datetime.now(UTC).replace(microsecond=0)


def _z(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _seed(cfg, tmp_path):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@a",
                        "account_id": "1",
                        "platforms": ["instagram"],
                        "status": "active",
                        "persona": "hype",
                    }
                ]
            }
        )
    )
    # seeds live under cfg.clips like real renders — the media routes only serve INSIDE cfg.base
    cfg.clips.mkdir(parents=True, exist_ok=True)
    base = cfg.clips / "base.mp4"
    base.write_bytes(b"\x00\x00\x00\x18ftypmp42BASECLIP")
    variant = cfg.clips / "variant.mp4"
    variant.write_bytes(b"\x00\x00\x00\x18ftypmp42VARIANT!")
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path=str(base), state=ClipState.queued))
    led.add_post(
        Post(
            id="p_base",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="BASE",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=3)),
        )
    )
    led.add_post(
        Post(
            id="p_var",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="VAR",
            state=PostState.queued,
            media_urls=[f"file://{variant}"],
            scheduled_time=_z(NOW + timedelta(hours=4)),
        )
    )
    led.save()
    return base, variant


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def test_templates_auto_reload_enabled(tmp_path):
    from fanops.studio.app import create_app

    app = create_app(Config(root=tmp_path))
    assert app.config["TEMPLATES_AUTO_RELOAD"] is True
    assert app.jinja_env.auto_reload is True


def test_tabs_return_200(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, tmp_path)
    c = _client(cfg)
    for path, needle in [("/review", b"Review"), ("/schedule", b"Schedule"), ("/posted", b"Which hooks did best")]:
        r = c.get(path)
        assert r.status_code == 200 and needle in r.data  # U10: Lift folded onto /posted (200, not a redirect)


def test_root_renders_home(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, tmp_path)
    r = _client(cfg).get("/")
    html = r.data.decode()
    assert r.status_code == 200 and b"Home" in r.data
    assert "Accounts" in html and "Week ahead" in html


@pytest.mark.parametrize(
    ("marker", "path"),
    [
        # the primary nav carries a Home anchor
        pytest.param(b">Home<", "/review", id="nav_link"),
        # onboarding CTA into the Go-Live connect flow
        pytest.param(b"/golive", "/", id="links_to_golive"),
        # Home lazy-loads the driver-health partial via htmx (mirrors /golive/health) so a dead/stale launchd
        # driver surfaces where the operator looks — the gap that let it rot exit-127 for ~2 weeks unseen.
        pytest.param(b"/home/daemon-health", "/", id="includes_daemon_health_loader"),
    ],
)
def test_home_is_linked_and_links_on(tmp_path, marker, path):
    cfg = Config(root=tmp_path)
    _seed(cfg, tmp_path)
    assert marker in _client(cfg).get(path).data


def test_home_shows_no_warning_while_the_pump_runs(tmp_path):
    mac = FakeMac(Config(tmp_path, env={"HOME": str(tmp_path)}))
    daemon.install(mac.cfg, interval=600)
    html = _client(mac.cfg).get("/home/daemon-health").data.decode()
    assert "daemon-ok" in html and "data-daemon-warn" not in html


def test_home_shows_a_tile_per_account(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, tmp_path)
    html = _client(cfg).get("/").data.decode()
    assert "home-acct-tile" in html and "home-accounts-panel" in html


def test_home_no_zero_result_for_matched_batch(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, tmp_path)
    from fanops.batches import create_batch

    led = Ledger.load(cfg)
    b = create_batch(led, name="Real", target_accounts=["a"], now_iso="2026-06-22T00:00:00.000003Z")
    led.add_post(
        Post(
            id="p_rb",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.queued,
            batch_id=b.id,
            public_url="https://www.instagram.com/p/p_rb/",
        )
    )
    led.save()
    assert b'data-warn="zero-result"' not in _client(cfg).get("/").data  # matched target -> no false alarm


def test_media_serves_the_clips_file_whatever_address_the_post_carries(tmp_path):
    cfg = Config(root=tmp_path)
    base, _variant = _seed(cfg, tmp_path)
    for post in ("p_base", "p_var"):
        r = _client(cfg).get(f"/media/{post}")
        assert r.status_code == 200 and r.data == base.read_bytes()


def test_media_404_unknown_post(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, tmp_path)
    assert _client(cfg).get("/media/nope").status_code == 404


def test_media_refuses_paths_outside_data_tree(tmp_path):
    # Stage-5/6 audit MEDIUM: ledger paths are trusted in normal operation, but a hand-edited or
    # corrupt ledger must not turn the localhost cockpit into an arbitrary-file server. Any path
    # resolving OUTSIDE cfg.base (here: under root but outside the data tree) must 404 on both
    # send_file routes, even though the file exists.
    cfg = Config(root=tmp_path)
    _seed(cfg, tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    led = Ledger.load(cfg)
    led.posts["p_var"].media_urls = [f"file://{outside}"]
    led.clips["clip_1"].path = str(outside)
    led.save()
    c = _client(cfg)
    assert c.get("/media/p_var").status_code == 404
    assert c.get("/clips/clip_1").status_code == 404


def test_media_404_missing_file(tmp_path):
    cfg = Config(root=tmp_path)
    base, _variant = _seed(cfg, tmp_path)
    base.unlink()  # stale path
    assert _client(cfg).get("/media/p_var").status_code == 404


def test_clips_serves_base_and_404(tmp_path):
    cfg = Config(root=tmp_path)
    _base, _ = _seed(cfg, tmp_path)
    c = _client(cfg)
    assert c.get("/clips/clip_1").status_code == 200
    assert c.get("/clips/nope").status_code == 404


def test_without_flask_every_command_but_the_studio_runs(tmp_path):
    code = """
import sys
sys.modules["flask"] = None  # not installed
from fanops.cli import main
root = {"FANOPS_ROOT": sys.argv[1]}
assert main(["status"], root) == 0
assert main(["studio"], root) == 2  # refused before Flask is asked for
try:
    main(["studio", "--managed", "--port", "1"], root)
except ImportError as e:
    assert "flask" in str(e)
else:
    raise AssertionError("the Studio started without Flask")
"""
    ran = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)], env={}, capture_output=True, text=True, timeout=60
    )
    assert ran.returncode == 0, ran.stderr


# ---- M5.1: held-clip RELEASE route (UI twin of `fanops unhold`) ----
def _seed_held(cfg, tmp_path):
    base, _variant = _seed(cfg, tmp_path)
    led = Ledger.load(cfg)
    led.add_clip(
        Clip(
            id="clip_held",
            parent_id="mom_1",
            path=str(base),
            state=ClipState.held,
            held=True,
            held_reason="brand risk: slur",
        )
    )
    led.save()
    return base


def test_unhold_non_held_clip_returns_inline_error(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_held(cfg, tmp_path)  # clip_1 is queued, not held
    r = _client(cfg).post("/unhold/clip_1")
    assert r.status_code == 200 and b"not held" in r.data
    assert Ledger.load(cfg).clips["clip_1"].state is ClipState.queued


def test_mark_posted_success_does_not_leak_raw_dict_repr(tmp_path):
    # DEFECT: _result.html dumped result.detail's Python repr when it had no scheduled_time/caption
    # key — so "Mark posted" showed the operator the raw `✓ {'post_id': 'p_base', 'url': '...'}` dict.
    # A success message must be human-readable, never a dict repr.
    # R1/D9: mark_posted requires a non-empty url now — pass a real https permalink.
    cfg = Config(root=tmp_path)
    _seed(cfg, tmp_path)
    led = Ledger.load(cfg)
    led.posts["p_base"] = led.posts["p_base"].model_copy(update={"submission_id": "zernio-real-99"})
    led.save()
    r = _client(cfg).post("/publish/posted/p_base", data={"url": "https://www.instagram.com/p/abc/"})
    assert r.status_code == 200
    assert b"post_id" not in r.data  # no raw Python dict key leaked (Jinja escapes ' -> &#39;)
    assert b"\xe2\x9c\x93" in r.data  # still shows the ✓ success mark


# ---- content-lifecycle Phase 4: cross-account reuse routes ----
def _seed_xacct_route(cfg):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "@a", "account_id": "ig_a", "platforms": ["instagram"], "status": "active"},
                    {"handle": "@b", "account_id": "ig_b", "platforms": ["instagram"], "status": "active"},
                ]
            }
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
        c = Clip(id="clip_1", parent_id="mom_1", path=str(cpath), state=ClipState.queued)
        c.meta_captions = {"b/instagram": {"caption": "reuse"}}
        led.add_clip(c)
        led.add_post(
            Post(
                id="p_a",
                parent_id="clip_1",
                account="a",
                account_id="ig_a",
                platform=Platform.instagram,
                caption="on A",
                state=PostState.published,
                scheduled_time="2026-06-01T00:00:00Z",
                public_url="https://www.instagram.com/p/p_a/",
            )
        )


def test_crosspost_all_route_bulk(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_xacct_route(cfg)
    r = _client(cfg).post(
        "/posts/crosspost-all", data={"source_account": "a", "target_account": "b", "platform": "instagram"}
    )
    assert r.status_code == 200
    awaiting = [
        p for p in Ledger.load(cfg).posts.values() if p.state is PostState.awaiting_approval and p.account == "b"
    ]
    assert len(awaiting) == 1


def test_schedule_offers_a_time_and_the_way_back_to_review(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, tmp_path)  # p_base/p_var are queued + editable
    html = _client(cfg).get("/schedule?account=a").data.decode()
    assert "schedule-dialog-open" in html  # U7: per-account bucket schedules via dialog
    assert "/schedule/unapprove/p_base" in html  # ← Review keeps batch scope on the row


def test_an_unexpected_error_in_a_request_is_logged_and_shown(tmp_path):
    """A page load answers 500. An htmx swap answers 200, because htmx drops anything else and the operator would see
    nothing. Neither the page nor the log carries the key."""
    from fanops.studio.app import create_app

    cfg = Config(root=tmp_path, env={"ZERNIO_API_KEY": "zk-secret"})
    app = create_app(cfg)

    def boom():
        raise KeyError("lineage zk-secret")

    app.add_url_rule("/boom", view_func=boom)
    page, swap = app.test_client().get("/boom"), app.test_client().get("/boom", headers={"HX-Request": "true"})
    assert (page.status_code, swap.status_code) == (500, 200)
    for body in (page.get_data(as_text=True), swap.get_data(as_text=True)):
        assert "This request failed" in body and "KeyError" in body and "zk-secret" not in body
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    failed = [r for r in rows if r["outcome"] == "request_failed"]
    assert [(r["stage"], r["unit_id"], r["level"]) for r in failed] == [("studio", "/boom", "error")] * 2
    assert all("zk-secret" not in r["err"] for r in failed)
