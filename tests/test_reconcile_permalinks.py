"""Permalink persistence: same-tick publish→reconcile, keep captured https URLs when liveness fails, no invented URLs."""

import json
from datetime import UTC, datetime

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState
from fanops.pipeline import advance
from fanops.reconcile import reconcile_posts
from fanops.timeutil import iso_z


def _live_zernio(monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    monkeypatch.setenv("FANOPS_LIVE", "1")


def _accounts(cfg):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@a",
                        "account_id": "98432",
                        "platforms": ["instagram"],
                        "status": "active",
                        "backends": {"instagram": "zernio"},
                    }
                ]
            }
        )
    )


def _seed_queued(cfg, pid="p1", cid="c1"):
    f = cfg.clips / f"{cid}.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_moment(
            Moment(id="mom_1", parent_id="src_1", start=0.0, end=7.0, reason="worth posting", state=MomentState.clipped)
        )
        led.add_clip(
            Clip(
                id=cid,
                parent_id="mom_1",
                path=str(f),
                state=ClipState.queued,
                media_url="https://media.zernio.com/m/v.mp4",
            )
        )
        led.add_post(
            Post(
                id=pid,
                parent_id=cid,
                account="a",
                account_id="98432",
                platform=Platform.instagram,
                caption="c",
                scheduled_time=iso_z(datetime.now(UTC)),
                state=PostState.queued,
                post_type="post",
                created_at="2026-07-16T13:31:00Z",
            )
        )


class _R:
    def __init__(self, code, body=None, text=""):
        self.status_code = code
        self._b = {} if body is None else body
        self.text = text
        self.headers = {}

    def json(self):
        return self._b


def test_advance_same_tick_publish_then_reconcile_url(tmp_path, monkeypatch, mocker):
    """A post parked needs_reconcile/submitted by publish_due in this pass is reconciled in the SAME advance()."""
    _live_zernio(monkeypatch)
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_queued(cfg)
    url = "https://www.instagram.com/reel/ABC123/"
    sid = "zernio_sid_1"

    def _post(u, **kw):
        return _R(202, {"id": sid, "status": "publishing"})

    def _get(u, **kw):
        s = str(u)
        if f"posts/{sid}" in s or s.rstrip("/").endswith(sid):
            return _R(
                200,
                {
                    "id": sid,
                    "status": "published",  # v2 GET /posts/{id}: the Post at the root
                    "platforms": [
                        {
                            "platform": "instagram",
                            "status": "published",
                            "platformPostUrl": url,
                            "platformPostId": "17841456789012345",
                        }
                    ],
                },
            )
        return _R(200, {"data": [], "pagination": {"nextCursor": None, "hasMore": False}})

    mocker.patch("fanops.post.zernio.requests.post", side_effect=_post)
    mocker.patch("requests.get", side_effect=_get)
    from tag_line_fakes import qualify_all

    qualify_all(cfg)  # U3: the post carries a complete tag line, so it ships
    advance(cfg, base_time="2026-06-02T18:00:00Z")
    led = Ledger.load(cfg)
    p = led.posts["p1"]
    assert p.state is PostState.published
    assert p.public_url == url
    assert not (p.public_url or "").startswith("dryrun://")


def test_reconcile_promotes_credentialed_ig_on_backend_confirmation(tmp_path, monkeypatch):
    """IG with per-account ig_user_id rests on the backend's confirmation — Graph gate removed."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@markmakmouly",
                        "account_id": "1",
                        "platforms": ["instagram"],
                        "status": "active",
                        "ig_user_id": "ig-mark-99",
                    }
                ]
            }
        )
    )
    url = "https://www.instagram.com/reel/DaY8y2DCiuf/"
    led.add_post(
        Post(
            id="p1",
            parent_id="c",
            account="@markmakmouly",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="z_1",
        )
    )
    led = reconcile_posts(
        led,
        cfg,
        get_status=lambda sid: {
            "status": "published",
            "publicUrl": url,
            "releaseId": "17841456789012345",
        },
    )
    p = led.posts["p1"]
    assert p.state is PostState.published
    assert p.public_url == url
