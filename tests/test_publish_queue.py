# tests/test_publish_queue.py — Track B: the manual publish-queue. The zero-dependency free path:
# list ready clips + captions, the operator posts by hand and marks them posted. No external service.
import json
import re
from datetime import UTC, datetime

import pytest
from fakes import FakeHost

from fanops import cli_run
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Platform, Post, PostState
from fanops.studio import actions_publish, views_run
from fanops.studio.views_posted import posted_library
from tests.conftest import on_zernio, run_cli

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _seed(cfg, when="2020-01-01T00:00:00Z", state=PostState.queued, *, submission_id="zernio-real-99"):
    led = Ledger.load(cfg)
    led.add_clip(Clip(id="c1", parent_id="m1", path=str(cfg.clips / "c1.mp4"), state=ClipState.queued))
    led.add_post(
        Post(
            id="p1",
            parent_id="c1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="fire caption",
            state=state,
            scheduled_time=when,
            submission_id=submission_id,
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    led.save()


# ---- views.publish_queue ----
def test_lists_due_queued_post(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    r = views_run.publish_queue(cfg, now=_NOW)[0]
    assert r["post_id"] == "p1" and r["caption"] == "fire caption" and r["platform"] == "instagram" and r["due"] is True


def test_flags_not_due(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, when="2099-01-01T00:00:00Z")
    assert views_run.publish_queue(cfg, now=_NOW)[0]["due"] is False


def test_excludes_terminal_published(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, state=PostState.published)
    assert views_run.publish_queue(cfg, now=_NOW) == []


def test_lists_manually_resolvable_states(tmp_path):
    # ecc holistic audit GAP 1: the Publish tab must surface every state mark_published accepts
    # (failed/error/needs_reconcile), not only queued — else those posts are a UI dead end.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    for st in (PostState.queued, PostState.failed, PostState.error, PostState.needs_reconcile):
        led.add_post(
            Post(
                id=f"p_{st.value}",
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=st,
                scheduled_time="2020-01-01T00:00:00Z",
                public_url="https://www.instagram.com/p/c1/",
            )
        )
    led.save()
    assert {r["post_id"] for r in views_run.publish_queue(cfg, now=_NOW)} == {
        "p_queued",
        "p_failed",
        "p_error",
        "p_needs_reconcile",
    }


def test_queue_row_carries_state(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, state=PostState.failed)
    assert views_run.publish_queue(cfg, now=_NOW)[0]["state"] == "failed"


# ---- actions.mark_published ----
def test_mark_published_sets_state_and_url(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    res = actions_publish.mark_published(cfg, "p1", url="https://www.instagram.com/p/abc")
    assert res.ok
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.published and p.public_url == "https://www.instagram.com/p/abc"


def test_mark_published_unknown_errors(tmp_path):
    assert not actions_publish.mark_published(Config(root=tmp_path), "nope").ok


def test_mark_published_rejects_already_published(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, state=PostState.published)
    res = actions_publish.mark_published(cfg, "p1", url="https://www.instagram.com/p/abc/")
    assert not res.ok and "is published" in (res.error or "")


def test_mark_published_accepts_error_state(tmp_path):
    # ecc:python-review: an `error`-state post (recoverable, like `failed`) must be markable, not stranded.
    # R1/D9: mark_published now REQUIRES a non-empty url (operator says "I posted by hand" -> they MUST
    # paste the permalink); passing a real https url here is the canonical happy path.
    cfg = Config(root=tmp_path)
    _seed(cfg, state=PostState.error)
    assert actions_publish.mark_published(cfg, "p1", url="https://www.instagram.com/p/abc/").ok
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.published
    assert p.public_url == "https://www.instagram.com/p/abc"


def test_mark_published_clears_error_reason(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, state=PostState.failed)
    led = Ledger.load(cfg)
    led.posts["p1"] = led.posts["p1"].model_copy(update={"error_reason": "publish_missing_url: no media_urls"})
    led.save()
    assert actions_publish.mark_published(cfg, "p1", url="https://www.instagram.com/p/abc/").ok
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.published and p.error_reason is None


_REEL = "https://www.instagram.com/reel/DAbC_d-1234"
_VIDEO = "https://www.tiktok.com/@a.name/video/7345678901234567890"
_SHORT = "https://www.youtube.com/shorts/abc-DEF_123"


def _add(cfg, pid, platform, *, account="a", **fields):
    """A post as it waits on the hand-over list: queued, with the token it was born with."""
    row = {"state": PostState.queued, "submission_id": f"fanops_{pid}", **fields}
    with Ledger.transaction(cfg) as led:
        led.add_clip(Clip(id=f"c_{pid}", parent_id="m1", path=str(cfg.clips / "c.mp4"), state=ClipState.queued))
        led.add_post(
            Post(id=pid, parent_id=f"c_{pid}", account=account, account_id="1", platform=platform, caption="x", **row)
        )


def _paste(cfg, pid, url):
    """Presses "Mark posted" on /publish, through the form the page has for the post, and returns what it then shows."""
    from fanops.studio.app import create_app

    studio = create_app(cfg).test_client()
    form = studio.get("/publish").data.decode().split(f'hx-target="#res-{pid}"')
    (address,), (field,) = re.findall(r'hx-post="([^"]+)"\s*$', form[0]), re.findall(r'<input name="(\w+)"', form[1])
    page = studio.post(address, data={field: url})
    assert page.status_code == 200
    return page.data.decode()


def test_a_hand_posted_reel_is_recorded(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    _add(cfg, "p1", Platform.instagram, error_reason="publish skipped: no integration id")
    assert "\N{CHECK MARK}" in _paste(cfg, "p1", f"  {_REEL}/?igsh=MWx0 ")
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.published and p.public_url == _REEL and p.error_reason is None
    assert p.published_at == "2026-01-05T12:00:00Z"
    assert p.submission_id is None  # nobody but us knows the token it was born with
    assert p.media_id is None  # the link holds another number than Instagram's API uses
    (line,) = [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["outcome"] == "by_hand"]
    assert (line["stage"], line["unit_id"], line["platform"], line["url"]) == ("publish", "p1", "instagram", _REEL)
    assert list(cfg.published.rglob("p1.json"))  # it is in the archive of what went out

    from fanops.studio.app import create_app

    studio = create_app(cfg).test_client()
    assert "p1" not in studio.get("/publish").data.decode()
    assert f'href="{_REEL}"' in studio.get("/posted").data.decode()


@pytest.mark.parametrize(
    "url",
    [
        pytest.param(_VIDEO, id="another_platform"),
        pytest.param("https://www.instagram.com/a.name/", id="a_profile"),
        pytest.param("https://www.instagram.com/share/reel/BAbCdEf/", id="a_short_link"),
        pytest.param("https://evil.example/?u=https://www.instagram.com/reel/DAbC_d-1234/", id="elsewhere"),
        pytest.param("javascript:alert(1)", id="no_link"),
        pytest.param("", id="nothing"),
    ],
)
def test_a_link_of_another_platform_is_refused(tmp_path, url):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    _add(cfg, "p1", Platform.instagram)
    before = Ledger.load(cfg).posts["p1"]
    said = _paste(cfg, "p1", url)
    assert "\N{BALLOT X}" in said and "link to" in said
    assert Ledger.load(cfg).posts["p1"] == before


@pytest.mark.parametrize(
    ("platform", "url", "media_id"),
    [
        (Platform.instagram, "https://www.instagram.com/a.name/reel/DAbC_d-1234/", None),
        (Platform.instagram, "https://instagram.com/p/DAbC_d-1234/?img_index=1", None),
        (Platform.tiktok, f"{_VIDEO}?is_from_webapp=1&sender_device=pc", None),
        (Platform.youtube, f"{_SHORT}?si=x", "abc-DEF_123"),
        (Platform.youtube, "https://youtu.be/abc-DEF_123?si=x", "abc-DEF_123"),
        (Platform.youtube, "https://m.youtube.com/watch?v=abc-DEF_123&t=3s", "abc-DEF_123"),
    ],
)
def test_a_link_is_kept_up_to_the_id_of_the_post(tmp_path, platform, url, media_id):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    _add(cfg, "p1", platform)
    assert actions_publish.mark_published(cfg, "p1", url=url).ok
    p = Ledger.load(cfg).posts["p1"]
    assert url.startswith(p.public_url) and p.public_url.endswith(("DAbC_d-1234", "7345678901234567890", "abc-DEF_123"))
    assert p.media_id == media_id


def test_a_link_is_recorded_with_one_post_only(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    _add(cfg, "p1", Platform.instagram, state=PostState.needs_reconcile, public_url=_REEL)  # its own, not confirmed
    _add(cfg, "p2", Platform.instagram, account="b")
    assert actions_publish.mark_published(cfg, "p1", url=f"{_REEL}/").ok
    res = actions_publish.mark_published(cfg, "p2", url=_REEL.replace("/reel/", "/p/"))
    assert not res.ok and "another post" in res.error
    assert Ledger.load(cfg).posts["p2"].state is PostState.queued


def test_a_link_to_another_account_is_refused(tmp_path):
    """TikTok knows an account by a name of its own, which its earlier links say."""
    cfg = Config(tmp_path, env={}, host=FakeHost())
    earlier = f"{_VIDEO[:-1]}1".replace("@a.name", "@A.name")
    _add(cfg, "old", Platform.tiktok, state=PostState.analyzed, public_url=earlier, submission_id="z1")
    _add(cfg, "p1", Platform.tiktok)
    _add(cfg, "p2", Platform.tiktok, account="b")
    _add(cfg, "p3", Platform.instagram)
    other = _VIDEO.replace("@a.name", "@b_name")
    res = actions_publish.mark_published(cfg, "p1", url=other)
    assert not res.ok and "@b_name" in res.error
    assert actions_publish.mark_published(cfg, "p1", url=_VIDEO.replace("@a.name", "@a.Name")).ok
    # No earlier link of the account on that platform says otherwise:
    assert actions_publish.mark_published(cfg, "p2", url=f"{other[:-1]}2").ok
    assert actions_publish.mark_published(cfg, "p3", url=_REEL.replace("/reel/", "/b_name/reel/")).ok


def test_a_corrected_link_keeps_the_time_the_post_went_out(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    sent = {"published_at": "2026-01-01T09:00:00Z", "submission_id": "z1", "ig_confirm_failopen_count": 2}
    _add(cfg, "p1", Platform.instagram, state=PostState.published, public_url=f"{_REEL}5", **sent)
    assert run_cli(cfg, "resolve", "p1", "published", "--url", _REEL) == 0
    p = Ledger.load(cfg).posts["p1"]
    assert (p.public_url, p.published_at, p.submission_id) == (_REEL, "2026-01-01T09:00:00Z", "z1")
    assert p.ig_confirm_failopen_count == 0


def test_results_puts_what_went_out_last_on_top(tmp_path):
    """The slot of a post on a channel that is not connected is long past when somebody posts it."""
    cfg = Config(tmp_path, env={}, host=FakeHost())
    sent = {"scheduled_time": "2026-01-04T10:00:00Z", "published_at": "2026-01-04T10:01:00Z", "submission_id": "z1"}
    _add(cfg, "sent", Platform.instagram, state=PostState.analyzed, public_url=f"{_REEL}5", **sent)
    _add(cfg, "p1", Platform.instagram, scheduled_time="2025-12-01T10:00:00Z")
    assert actions_publish.mark_published(cfg, "p1", url=_REEL).ok
    assert [r.post_id for r in posted_library(Ledger.load(cfg), cfg)] == ["p1", "sent"]


def test_nobody_is_asked_for_the_numbers_of_a_post_sent_by_hand(tmp_path, zernio):
    cfg = Config(tmp_path, env=zernio.env, host=FakeHost(now=datetime.now(UTC)))
    on_zernio(cfg, "a/instagram", account_id="1")
    _add(cfg, "sent", Platform.instagram, state=PostState.published, public_url=f"{_REEL}5", submission_id="z1")
    _add(cfg, "p1", Platform.instagram)
    _add(cfg, "waiting", Platform.instagram, scheduled_time="2099-01-01T09:00:00Z")
    assert actions_publish.mark_published(cfg, "p1", url=_REEL).ok
    row = {"postId": "z1", "metrics": {"likes": 3, "views": 10}}
    zernio.answers["GET /metrics/posts"] = 200, {"data": [row], "pagination": {"hasMore": False}}
    cli_run.cmd_run_pass(cfg)
    posts = Ledger.load(cfg).posts
    assert posts["sent"].state is PostState.analyzed  # the pass did ask for numbers
    assert posts["p1"].state is PostState.published and posts["p1"].metrics == {}
    (line,) = [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["outcome"] == "no_provider_id"]
    assert (line["stage"], line["posts"]) == ("track", "1")


def test_mark_published_keeps_the_id_of_a_provider(tmp_path):
    from fanops.studio.actions_publish import mark_published

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tt",
            parent_id="c1",
            account="a",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.queued,
            submission_id="zernio-real-99",
            scheduled_time="2020-01-01T00:00:00Z",
        )
    )
    led.save()
    res = mark_published(cfg, "tt", url="https://www.tiktok.com/@a/video/1")
    assert res.ok
    p = Ledger.load(cfg).posts["tt"]
    assert p.state is PostState.published and p.public_url == "https://www.tiktok.com/@a/video/1"
    assert p.submission_id == "zernio-real-99"


def test_unscheduled_post_sorts_last(tmp_path):
    # ecc:python-review: a None scheduled_time must sort AFTER a future-dated post, not as most urgent.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="future",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="f",
            state=PostState.queued,
            scheduled_time="2099-01-01T00:00:00Z",
            public_url="https://www.instagram.com/p/future/",
        )
    )
    led.add_post(
        Post(
            id="none",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="n",
            state=PostState.queued,
            scheduled_time=None,
            public_url="https://www.instagram.com/p/none/",
        )
    )
    led.save()
    ids = [r["post_id"] for r in views_run.publish_queue(cfg, now=_NOW)]
    assert ids.index("future") < ids.index("none")


# ---- CLI ----
def test_cli_publish_queue_prints(tmp_path, capsys):
    cfg = Config(tmp_path, env={})
    _seed(cfg)
    assert run_cli(cfg, "publish-queue") == 0
    out = capsys.readouterr().out
    assert "p1" in out and "fire caption" in out


# ---- Studio ----
def test_publish_route_renders(tmp_path):
    from fanops.studio.app import create_app

    cfg = Config(root=tmp_path)
    _seed(cfg)
    app = create_app(cfg)
    app.config.update(TESTING=True)
    r = app.test_client().get("/publish")
    assert r.status_code == 200 and b"p1" in r.data


def test_publish_posted_route_marks(tmp_path):
    from fanops.studio.app import create_app

    cfg = Config(root=tmp_path)
    _seed(cfg)
    app = create_app(cfg)
    app.config.update(TESTING=True)
    r = app.test_client().post("/publish/posted/p1", data={"url": "https://www.instagram.com/p/1/"})
    assert r.status_code == 200
    assert Ledger.load(cfg).posts["p1"].state is PostState.published
