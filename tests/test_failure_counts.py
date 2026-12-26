# The failure counts on the Posted page are scoped to the same posts as the list beside them.
import json
import re
from datetime import UTC, datetime, timedelta

import pytest

from tests.conftest import on_zernio, post_waits

pytest.importorskip("flask")
from fanops.config import Config
from fanops.errors import ErrorKind
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.studio.views_posted import failure_rollup

NOW = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)


def _z(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _seed_accounts(cfg, handles=("a", "b")):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": h, "account_id": "1", "platforms": ["instagram"], "status": "active"} for h in handles
                ]
            }
        )
    )


def _source(led, sid):
    led.add_source(Source(id=sid, source_path=f"/v/{sid}.mp4", language="en"))


def _clip(led, cid, *, sid="src_1", held=False):
    """One clip on its own moment under `sid` — the lineage `failure_rollup` walks."""
    mid = f"mom_{cid}"
    led.add_moment(
        Moment(id=mid, parent_id=sid, content_token=f"{cid}-7", start=0, end=7, reason="r", state=MomentState.clipped)
    )
    led.add_clip(Clip(id=cid, parent_id=mid, path=f"/c/{cid}.mp4", state=ClipState.queued, held=held))


def _failed(led, pid, cid, account, reason, *, batch_id=None, error_kind=None):
    led.add_post(
        Post(
            id=pid,
            parent_id=cid,
            account=account,
            account_id="1",
            platform=Platform.instagram,
            caption="c",
            state=PostState.failed,
            error_reason=reason,
            error_kind=error_kind,
            batch_id=batch_id,
            scheduled_time=_z(NOW - timedelta(hours=3)),
        )
    )


# ============ (b) the live strip reports the same scope as the body it sits above ============


def _seed_failures(cfg):
    _seed_accounts(cfg)
    with Ledger.transaction(cfg) as led:
        _source(led, "src_1")
        _source(led, "src_2")
        _clip(led, "clip_1", sid="src_1")
        _clip(led, "clip_2", sid="src_2")
        _failed(led, "f_a1", "clip_1", "a", "429 (body withheld)", batch_id="bx", error_kind=ErrorKind.rate_limit)
        _failed(led, "f_a2", "clip_1", "a", "zernio 413", batch_id="by", error_kind=ErrorKind.oversize)
        _failed(led, "f_a3", "clip_2", "a", "zernio 400", batch_id="bx", error_kind=ErrorKind.bad_payload)
        _failed(led, "f_b1", "clip_1", "b", "429 (body withheld)", batch_id="bx", error_kind=ErrorKind.rate_limit)


def test_failure_rollup_scopes_never_exceed_the_unscoped_total(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_failures(cfg)
    led = Ledger.load(cfg)
    whole = failure_rollup(led)
    assert whole["total"] == 4
    for scoped in (
        failure_rollup(led, account="a"),
        failure_rollup(led, batch="bx"),
        failure_rollup(led, source="src_1"),
    ):
        assert scoped["total"] <= whole["total"]


def test_failure_rollup_scoped_tallies_match_a_hand_count(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_failures(cfg)
    led = Ledger.load(cfg)
    by_account = failure_rollup(led, account="a")
    assert by_account["total"] == 3
    assert by_account["buckets"] == {
        "rate_limit": 1,
        "oversize": 1,
        "bad_payload": 1,
        "transient": 0,
        "auth": 0,
        "unknown": 0,
    }
    assert failure_rollup(led, batch="bx")["total"] == 3  # f_a1, f_a3, f_b1
    assert failure_rollup(led, source="src_2")["total"] == 1  # f_a3 only (clip_2 -> src_2)
    combined = failure_rollup(led, account="a", batch="bx", source="src_1")
    assert combined["total"] == 1 and combined["buckets"]["rate_limit"] == 1  # f_a1 alone


def test_failure_rollup_kwargless_call_is_unchanged(tmp_path):
    # The three existing callers pass no kwargs; all-None defaults must keep them whole-ledger.
    cfg = Config(root=tmp_path)
    _seed_failures(cfg)
    led = Ledger.load(cfg)
    assert failure_rollup(led) == failure_rollup(led, account=None, batch=None, source=None)
    assert failure_rollup(led)["total"] == len([p for p in led.posts.values() if p.state is PostState.failed])


def test_failure_rollup_scope_matches_the_posted_library_it_sits_beside(tmp_path):
    # The whole point: the chip total and the row count under it answer the same question.
    from fanops.studio.views_posted import posted_library

    cfg = Config(root=tmp_path)
    _seed_failures(cfg)
    led = Ledger.load(cfg)
    rows = posted_library(led, cfg, account="a", batch="bx", delivery="failed")
    assert failure_rollup(led, account="a", batch="bx")["total"] == len(rows)


def test_posted_failure_chips_carry_the_source_filter(tmp_path):
    # A scoped count must link to the scoped page — otherwise clicking "All failed (1)" lands on a page
    # whose own total reads 4.
    cfg = Config(root=tmp_path)
    _seed_failures(cfg)
    html = _client(cfg).get("/posted?delivery=failed&source=src_2").data.decode()
    nav = re.search(r'<nav class="failure-chips".*?</nav>', html, re.S)
    assert nav is not None, "no failure chips rendered"
    chips = re.findall(r'href="([^"]+)"', nav.group(0))
    assert chips and all("source=src_2" in h for h in chips), chips
    assert "All failed (1)" in html  # scoped to src_2, not the whole ledger's 4


def test_posted_delivery_tabs_carry_the_source_filter(tmp_path):
    # Sibling of the failure-chip leak: switching All/Live/In flight/Failed used to drop source=.
    cfg = Config(root=tmp_path)
    _seed_failures(cfg)
    html = _client(cfg).get("/posted?source=src_2").data.decode()
    nav = re.search(r'<nav class="delivery-tabs".*?</nav>', html, re.S)
    assert nav is not None, "no delivery tabs rendered"
    hrefs = re.findall(r'href="([^"]+)"', nav.group(0))
    assert hrefs and all("source=src_2" in h for h in hrefs), hrefs


def test_a_batch_on_the_posted_page_leads_to_its_posts(tmp_path):
    cfg = Config(tmp_path, env={})
    on_zernio(cfg, "a/instagram", account_id="id_1")
    for i, batch in enumerate(("batch_a", "batch_b")):
        link = f"https://www.instagram.com/p/{batch}/"
        post_waits(cfg, batch, start=20.0 * i, state=PostState.published, public_url=link, batch_id=batch)
    page = _client(cfg).get("/posted").get_data(as_text=True)
    [address] = set(re.findall(r'href="([^"]*batch=batch_a[^"]*)"', page))
    page = _client(cfg).get(address.replace("&amp;", "&")).get_data(as_text=True)
    assert "/p/batch_a/" in page and "/p/batch_b/" not in page
