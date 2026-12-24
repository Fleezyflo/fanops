# tests/test_caption_scoping.py — P10 (MOL-151): captions are owner × platform. The caption REQUEST is
# scoped to the moment OWNER's surfaces via affinity_admits — the SAME gate crosspost enforces, so caption-
# scope can never drift from post-minting. The scoper returns the full surface set when casting is OFF or the
# moment is uncast (byte-identical), so OFF is a no-op. The (clip × account) AccountSelection scoping (the old
# scoped_caption_surfaces) is DELETED. The composed test proves a casting-ON run loses NO owner-surface post;
# the swap-edge test proves a post-captioning re-cast degrades safely via the crosspost `cap is None` net.
import json

import pytest

from fanops.accounts import Accounts
from fanops.agentstep import latest_request_id, request_path, response_path
from fanops.caption import caption_request_stale, ingest_captions, request_captions
from fanops.config import Config
from fanops.crosspost import affinity_admits, crosspost_clips, owner_caption_surfaces
from fanops.ledger import Ledger
from fanops.models import CaptionItem, CaptionSet, Clip, ClipState, Moment, MomentState, Source


def _seed_accounts(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


def _acct(handle, *, persona="x", aid="1", platforms=("instagram", "youtube")):
    return {"handle": handle, "account_id": aid, "platforms": list(platforms), "status": "active", "persona": persona}


def _moment(parent="src_1", *, affinities=None):
    return Moment(
        id="mom_1",
        parent_id=parent,
        content_token="0-7",
        start=0,
        end=7,
        reason="r",
        transcript_excerpt="they slept on me",
        state=MomentState.decided,
        affinities=list(affinities) if affinities else [],
    )


def _fake_ffmpeg(mocker):
    def fake_run(cmd, **kw):
        from pathlib import Path

        if not str(cmd[-1]).startswith("-"):
            out = Path(cmd[-1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"X")

        class R:
            returncode = 0
            stderr = ""
            stdout = ""

        return R()

    mocker.patch("fanops.clip.subprocess.run", side_effect=fake_run)


def test_caption_request_stale_when_surface_set_drifts(tmp_path):
    from fanops.agentstep import write_request
    from fanops.models import Platform

    cfg = Config(root=tmp_path)
    want_tt = [("b", Platform.tiktok)]
    assert caption_request_stale(cfg, "clip_x", want_tt) is True
    write_request(
        cfg,
        kind="captions",
        key="clip_x",
        payload={"clip_id": "clip_x", "surfaces": [{"surface": "b/tiktok", "platform": "tiktok"}]},
    )
    assert caption_request_stale(cfg, "clip_x", want_tt) is False
    want_both = [("a", Platform.instagram), ("b", Platform.tiktok)]
    assert caption_request_stale(cfg, "clip_x", want_both) is True


def test_caption_request_stale_when_it_has_no_frames_list(tmp_path):
    """A question from before captions saw pictures is asked again, once the video can be read. An empty list is the
    honest answer of a video without pictures."""
    from fanops.agentstep import write_request
    from fanops.models import Platform

    cfg = Config(root=tmp_path)
    want = [("a", Platform.instagram)]
    media = tmp_path / "real.mp4"
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path=str(media), width=1920, height=1080, language="en"))
        led.add_moment(_moment())
        led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    body = {"clip_id": "clip_1", "surfaces": [{"surface": "a/instagram", "platform": "instagram"}]}
    write_request(cfg, kind="captions", key="clip_1", payload=dict(body))
    assert caption_request_stale(cfg, "clip_1", want) is False  # no video on disk, so nothing more to see
    media.write_bytes(b"x")
    assert caption_request_stale(cfg, "clip_1", want) is True
    write_request(cfg, kind="captions", key="clip_1", payload={**body, "frames": []})
    assert caption_request_stale(cfg, "clip_1", want) is False


def test_caption_request_stale_when_it_names_no_platform(tmp_path):
    from fanops.agentstep import write_request
    from fanops.models import Platform

    cfg = Config(root=tmp_path)
    body = {"clip_id": "clip_1", "surfaces": [{"surface": "a/instagram"}], "frames": []}
    write_request(cfg, kind="captions", key="clip_1", payload=body)
    assert caption_request_stale(cfg, "clip_1", [("a", Platform.instagram)]) is True


# ---- Task 1: affinity_admits — the shared gate (provably == the negation of the crosspost gate) ----
def test_affinity_admits_off_ignores_affinities(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_ACCOUNT_CASTING": "0"})
    m = _moment(affinities=["a"])
    assert affinity_admits(cfg, m, "a") is True and affinity_admits(cfg, m, "b") is True  # OFF -> admit all


def test_affinity_admits_on_matrix(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_ACCOUNT_CASTING": "1"})
    assert affinity_admits(cfg, _moment(affinities=[]), "b") is True  # uncast -> fan to all
    assert affinity_admits(cfg, None, "a") is False  # P11: no moment -> DENY (scrutiny, never admit-all)
    assert affinity_admits(cfg, _moment(affinities=["a"]), "a") is True  # cast & member
    assert affinity_admits(cfg, _moment(affinities=["a"]), "b") is False  # cast & NOT member -> skip


# ---- P10: owner × platform caption scoping (the filter the pipeline calls) ----
def testowner_caption_surfaces_scopes_to_owner_when_cast(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_ACCOUNT_CASTING", "1")
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [_acct("a"), _acct("b", aid="2")])
    accts = Accounts.load(cfg)
    scoped = owner_caption_surfaces(cfg, _moment(affinities=["a"]), accts)
    assert {acct for acct, _ in scoped} == {"a"}  # owner ONLY (no @b) — clip × account scoping dead
    assert {plat.value for _, plat in scoped} == {
        "instagram",
        "youtube",
    }  # per-platform survives: owner × its platforms


def testowner_caption_surfaces_full_when_off(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_ACCOUNT_CASTING", "0")
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [_acct("a"), _acct("b", aid="2")])
    accts = Accounts.load(cfg)
    scoped = owner_caption_surfaces(cfg, _moment(affinities=["a"]), accts)
    assert list(scoped) == [(s.account, s.platform) for s in accts.surfaces()]  # OFF -> byte-identical (all)


def testowner_caption_surfaces_full_when_uncast(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_ACCOUNT_CASTING", "1")
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [_acct("a"), _acct("b", aid="2")])
    accts = Accounts.load(cfg)
    scoped = owner_caption_surfaces(cfg, _moment(affinities=[]), accts)
    assert {acct for acct, _ in scoped} == {"a", "b"}  # uncast -> all surfaces (fan-to-all)


# ---- Task 5b: composed casting-ON — scoped request THEN zero post loss for cast surfaces ----
def test_casting_on_scopes_request_and_loses_no_post(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("FANOPS_ACCOUNT_CASTING", "1")
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [_acct("a"), _acct("b", aid="2")])
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", width=1920, height=1080, language="en"))
    led.add_moment(_moment(affinities=["a"]))  # cast to @a only
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    accts = Accounts.load(cfg)
    # the owner-scoped request the pipeline would build (P10 wiring uses this exact call)
    led = request_captions(led, cfg, "clip_1", owner_caption_surfaces(cfg, led.moments["mom_1"], accts), accounts=accts)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert {s["surface"].split("/")[0] for s in payload["surfaces"]} == {"a"}  # request SCOPED to @a
    # answer the request for @a's surfaces, ingest, then crosspost — every cast surface must mint a post
    rid = latest_request_id(cfg, "captions", "clip_1")
    items = [CaptionItem(surface=s["surface"], caption="impact.") for s in payload["surfaces"]]
    response_path(cfg, "captions", "clip_1").write_text(CaptionSet(request_id=rid, items=items).model_dump_json())
    led = ingest_captions(led, cfg, "clip_1")
    _fake_ffmpeg(mocker)
    led = crosspost_clips(led, cfg, accts, base_time="2026-06-02T18:00:00Z")
    assert {p.account for p in led.posts.values()} == {"a"}  # cast surfaces all posted (zero loss)
    assert len(led.posts) == 2  # @a/instagram + @a/youtube


# ---- Task 5c: swap edge — re-cast after captioning degrades safely (no crash, no silent drop) ----
def test_recast_after_caption_skips_uncaptioned_surface(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("FANOPS_ACCOUNT_CASTING", "1")
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [_acct("a"), _acct("b", aid="2")])
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", width=1920, height=1080))
    led.add_moment(_moment(affinities=["b"]))  # the SWAPPED-IN cast (was @a)
    clip = Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.captioned)
    clip.meta_captions = {
        "a/instagram": {"caption": "a"},  # captioned for the OLD cast set only
        "a/youtube": {"caption": "a"},
    }
    led.add_clip(clip)
    _fake_ffmpeg(mocker)
    led = crosspost_clips(led, cfg, Accounts.load(cfg), base_time="2026-06-02T18:00:00Z")
    # @a skipped by the selection gate (not in [@b]); @b admitted but uncaptioned -> the cap-is-None net skips it.
    assert led.posts == {}  # safe degradation: no post, no crash
    assert "clip_1" in led.clips  # the clip survives intact
    recs = [json.loads(x) for x in cfg.log_path.read_text().splitlines() if x.strip()]
    skipped = {r.get("surface") for r in recs if r.get("outcome") == "skipped_surface"}
    # S6 (silent-post-drop breadcrumbs): EVERY skip now traces — @a's selection-deny (why=not_cast) AND @b's
    # missing-caption skip. Previously the selection-deny was silent, so only @b appeared; now the swap is
    # FULLY traced, never partially silent.
    assert skipped == {"a/instagram", "a/youtube", "b/instagram", "b/youtube"}


def _refresh_fixture(tmp_path, *, clip_state, meta_captions):
    from fanops.pipeline import _stage_refresh_caption_requests

    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [_acct("a")])
    clip_path = cfg.clips / "c.mp4"
    clip_path.parent.mkdir(parents=True, exist_ok=True)
    clip_path.write_bytes(b"X")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v/show.mp4", language="en"))
        led.add_moment(
            Moment(
                id="mom_1",
                parent_id="src_1",
                content_token="0-7",
                start=0,
                end=7,
                reason="r",
                transcript_excerpt="they slept on me",
                state=MomentState.clipped,
                affinities=["a"],
            )
        )
        led.add_clip(
            Clip(
                id="clip_1",
                parent_id="mom_1",
                path=str(clip_path),
                state=clip_state,
                meta_captions=meta_captions,
            )
        )
    logs = []
    with Ledger.transaction(cfg) as led:
        _stage_refresh_caption_requests(led, cfg, Accounts.load(cfg), lambda *a, **k: logs.append((a, k)))
    return cfg, logs


@pytest.mark.parametrize("state", [ClipState.captioned, ClipState.queued])
def test_refresh_never_reopens_a_captioned_clip(tmp_path, state):
    """A second question would rewrite the sentence that its approved posts ship (finding A, Dec 21)."""
    done = {"a/instagram": {"caption": "cap"}, "a/youtube": {"caption": "cap"}}
    cfg, logs = _refresh_fixture(tmp_path, clip_state=state, meta_captions=done)
    assert latest_request_id(cfg, "captions", "clip_1") is None
    assert Ledger.load(cfg).clips["clip_1"].state is state
    assert not logs


def test_refresh_asks_only_for_the_surface_with_no_entry_and_keeps_the_others(tmp_path):
    """A surface added after captioning (an account activated) is asked for alone. The existing entry
    is the sentence its posts were approved with, so the answer leaves it as it was; and a current
    partial request is not re-issued on the next tick."""
    from fanops.pipeline import _stage_refresh_caption_requests

    cfg, logs = _refresh_fixture(
        tmp_path,
        clip_state=ClipState.queued,
        meta_captions={"a/instagram": {"caption": "Approved sentence."}},
    )
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert [s["surface"] for s in payload["surfaces"]] == ["a/youtube"] and logs
    rid = latest_request_id(cfg, "captions", "clip_1")
    again = []
    with Ledger.transaction(cfg) as led:
        _stage_refresh_caption_requests(led, cfg, Accounts.load(cfg), lambda *a, **k: again.append(a))
    assert not again and latest_request_id(cfg, "captions", "clip_1") == rid
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid,
            items=[
                CaptionItem(surface="a/youtube", caption="A new surface sentence.", language="en"),
            ],
        ).model_dump_json()
    )
    with Ledger.transaction(cfg) as led:
        ingest_captions(led, cfg, "clip_1")
    mc = Ledger.load(cfg).clips["clip_1"].meta_captions
    assert mc["a/instagram"]["caption"] == "Approved sentence."
    assert mc["a/youtube"]["caption"] == "A new surface sentence."


def test_refresh_opens_caption_gate_for_rendered_clip(tmp_path):
    cfg, _logs = _refresh_fixture(tmp_path, clip_state=ClipState.rendered, meta_captions={})
    assert latest_request_id(cfg, "captions", "clip_1")
    assert Ledger.load(cfg).clips["clip_1"].state is ClipState.captions_requested
