"""M4b — the Go-Live discover/adopt UI routes. `/golive/discover` lists every channel the connected
scheduler (Zernio) already holds; `/golive/adopt` creates + maps the operator-ticked rows (and
routes them to their scheduler when confirmed). The backend (golive.discover_channels/adopt_channels) is
unit-tested in test_golive_discover.py; THESE prove the Flask wiring + the indexed form parsing.

os.environ-leak guard: the routes read the ZERNIO key via the env; restore the baseline after each
test so a setenv never leaks into a later test (pytest-os-environ-leak-guard)."""

import json
import os
import re
from datetime import UTC

import pytest

from fanops.config import Config
from fanops.studio import golive

_ENV_KEYS = ("FANOPS_LIVE", "FANOPS_POSTER", "ZERNIO_API_KEY")
_ENV_BASELINE = {k: os.environ.get(k) for k in _ENV_KEYS}


@pytest.fixture(autouse=True)
def _restore_env():
    yield
    for k, v in _ENV_BASELINE.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def _clean(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    return Config(root=tmp_path)


def _seed(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


class _R:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


def _seed_deps(cfg, rows):
    from datetime import datetime

    from fanops.timeutil import iso_z

    cfg.control.mkdir(parents=True, exist_ok=True)
    cfg.deps_health_path.write_text(
        json.dumps(
            {
                "checked_at": iso_z(datetime.now(UTC)),
                "deps": [
                    {"name": d[0], "ok": d[1], "detail": d[2], "status_code": d[3] if len(d) > 3 else None}
                    for d in rows
                ],
            }
        )
    )


def test_discover_route_lists_connected_channels(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [])
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")

    def _get(url, **_k):
        u = str(url)
        if "accounts" in u:
            return _R(
                {
                    "data": [
                        {"id": "z_1", "username": "llllllll", "platform": "tiktok"},
                        {"id": "ig_1", "username": "Mark", "platform": "instagram"},
                    ],
                    "pagination": {"nextCursor": None, "hasMore": False},
                }
            )
        raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(golive.zernio.requests, "get", _get)
    r = _client(cfg).post("/golive/discover")
    assert r.status_code == 200
    body = r.data.decode()
    assert "llllllll" in body and "z_1" in body  # the TikTok channel is surfaced for adoption
    assert "ig_1" in body  # the Instagram channel too
    assert "Adopt" in body  # the adopt form rendered


def test_discover_route_refused_without_a_connected_provider(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [])  # no ZERNIO key
    r = _client(cfg).post("/golive/discover")
    assert r.status_code == 200  # htmx-swap-safe even on refusal
    assert b"connect Zernio first" in r.data


def test_adopt_route_creates_and_maps_ticked_row(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [])
    r = _client(cfg).post(
        "/golive/adopt",
        data={
            "adopt": "0",
            "provider__0": "zernio",
            "id__0": "z_1",
            "platform__0": "tiktok",
            "handle__0": "newtt",
            "persona__0": "bold burner",
        },
    )
    assert r.status_code == 200
    a = next(x for x in json.loads(cfg.accounts_path.read_text())["accounts"] if x["handle"] == "newtt")
    assert a["integrations"]["tiktok"] == "z_1"  # mapped
    assert a["persona"] == "bold burner"  # persona seeded on creation
    assert "tiktok" not in a.get("backends", {})  # no confirm -> mapped but NOT routed (can't publish)


def test_adopt_route_routes_when_confirmed_with_creds(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [])
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")  # creds present -> confirm can route
    r = _client(cfg).post(
        "/golive/adopt",
        data={
            "adopt": "0",
            "provider__0": "zernio",
            "id__0": "z_1",
            "platform__0": "tiktok",
            "handle__0": "newtt",
            "confirm": "1",
        },
    )
    assert r.status_code == 200
    a = next(x for x in json.loads(cfg.accounts_path.read_text())["accounts"] if x["handle"] == "newtt")
    assert a["integrations"]["tiktok"] == "z_1"
    assert a["backends"]["tiktok"] == "zernio"  # confirmed + creds -> routed


def test_adopt_route_ignores_unticked_rows(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [])
    # the row's hidden fields are present but the checkbox value 'adopt' is NOT submitted -> nothing adopted
    r = _client(cfg).post(
        "/golive/adopt", data={"provider__0": "zernio", "id__0": "z_1", "platform__0": "tiktok", "handle__0": "skip"}
    )
    assert r.status_code == 200
    assert json.loads(cfg.accounts_path.read_text())["accounts"] == []


def test_golive_health_route_renders_dependency_strip(tmp_path, monkeypatch):
    # Issue 1: /golive/health renders the dependency strip from deps_health.json. A DOWN row must show.
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [])
    _seed_deps(
        cfg,
        [
            ("zernio", False, "unreachable", 502),
            ("claude", True, "on PATH"),
        ],
    )
    r = _client(cfg).get("/golive/health")
    assert r.status_code == 200
    body = r.data.decode()
    assert "zernio" in body and "claude" in body
    assert "unreachable" in body  # the down dependency is surfaced, not buried


def test_golive_health_failing_dep_row_carries_loud_class(tmp_path, monkeypatch):
    # MOL-48: a failing system dependency must be visually LOUD, not styled identically to a passing
    # row. The failing <li> keeps class "err" (the CSS Tier-1 hook); prove the render still emits it
    # for a down dep so the studio.css .checks li.err solid-fill treatment lands on it.
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [])
    _seed_deps(
        cfg,
        [
            ("zernio", False, "unreachable", 502),
            ("claude", True, "on PATH"),
        ],
    )
    body = _client(cfg).get("/golive/health").data.decode()
    # the zernio row is the failing one — it must carry the loud err class.
    assert re.search(r'class="[^"]*\berr\b[^"]*"[^>]*>[^<]*zernio', body), (
        "failing zernio dependency row must carry the loud 'err' class"
    )


def test_golive_health_emits_banner_alert_when_a_dependency_is_down(tmp_path, monkeypatch):
    # MOL-48 fix 2: a down Zernio with a DUE zernio-routed post is a real stall — promote to the
    # dep-alert banner; here we seed the stall path so the banner contract stays covered.
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    _seed(
        cfg,
        [
            {
                "handle": "ig",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
                "backends": {"instagram": "zernio"},
            }
        ],
    )
    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState, Fmt, Moment, MomentState, Platform, Post, PostState, Source

    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v/s.mp4", language="en"))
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
        led.add_clip(
            Clip(id="clip_1", parent_id="mom_1", path="/c/clip_1.mp4", aspect=Fmt.r9x16, state=ClipState.queued)
        )
        led.add_post(
            Post(
                id="due_p1",
                parent_id="clip_1",
                account="ig",
                account_id="1",
                platform=Platform.instagram,
                caption="fire",
                state=PostState.queued,
                scheduled_time="2020-01-01T12:00:00Z",
                public_url="https://www.instagram.com/p/clip_1/",
            )
        )
    from tag_line_fakes import qualify

    led = Ledger.load(cfg)
    qualify(cfg, led, led.posts["due_p1"])  # U3: a post held for tags is not a stall; this one sends
    _seed_deps(
        cfg,
        [
            ("zernio", False, "unreachable", 502),
            ("claude", True, "on PATH"),
        ],
    )
    body = _client(cfg).get("/golive/health").data.decode()
    assert "dep-alert" in body, "a real Zernio stall must raise a banner-level alert above the strip"
    assert "zernio" in body.split("dep-alert", 1)[1][:200], "the alert must name the down dependency (zernio)"
    assert "cannot ship" in body.lower()


def test_golive_health_no_banner_when_all_deps_up(tmp_path, monkeypatch):
    # the banner is failure-only: all-green must NOT raise it (no false alarm).
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [])
    _seed_deps(
        cfg,
        [
            ("zernio", True, "reachable", 200),
            ("claude", True, "on PATH"),
        ],
    )
    body = _client(cfg).get("/golive/health").data.decode()
    assert "dep-alert" not in body, "all-green health must not raise a dependency alert banner"


def test_golive_health_refresh_is_live_read_not_write(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [])
    _seed_deps(
        cfg,
        [
            ("zernio", True, "reachable", 200),
            ("claude", True, "on PATH"),
        ],
    )
    before = cfg.deps_health_path.read_text()
    mtime = cfg.deps_health_path.stat().st_mtime
    body = _client(cfg).get("/golive/health?refresh=1").data.decode()
    assert cfg.deps_health_path.read_text() == before
    assert cfg.deps_health_path.stat().st_mtime == mtime
    assert "zernio" in body
    assert "deps unknown" not in body.lower()


# ---- MOL-963 R2e: non-FRESH dep snapshot must not read as all-deps-fine ----
def test_golive_health_non_fresh_shows_deps_unknown(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [])
    # Missing snapshot → non-FRESH → one unknown presentation, not empty pills.
    r = _client(cfg).get("/golive/health")
    assert r.status_code == 200
    body = r.data.decode()
    assert "deps unknown" in body.lower()
    assert "Dependencies unknown" in body
    assert "Dependency down" not in body  # unknown ≠ confirmed down


def test_golive_health_compact_non_fresh_shows_unknown_pill(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [])
    body = _client(cfg).get("/golive/health?compact=1").data.decode()
    assert "deps?" in body
    assert "health-pill warn" in body
