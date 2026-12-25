"""The Results page: the clip that went out more than once and which of its posts stands highest, the numbers with their
bars, the hooks that did best, and what each row lets the operator do."""

import pytest

pytest.importorskip("flask")
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, Platform, Post, PostState, Source
from fanops.studio import views_posted
from tests.conftest import at_72h


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _row(post_id, clip_id, standing, **over):
    """A bare PostedRow with the fields lineage_stats/metric_peaks read (no ledger needed for unit tests)."""
    return views_posted.PostedRow(
        post_id=post_id,
        clip_id=clip_id,
        account=over.get("account", "a"),
        platform="instagram",
        caption="x",
        public_url=None,
        scheduled_time=None,
        standing=standing,
        saves=over.get("saves"),
        shares=over.get("shares"),
        reach=over.get("reach"),
        variant_hook=over.get("variant_hook"),
    )


def _seed_published(
    cfg,
    *,
    pid,
    clip="clip_1",
    account="a",
    hook=None,
    state=PostState.published,
    counts=None,
    when="2026-06-01T00:00:00Z",
):
    with Ledger.transaction(cfg) as led:
        if clip not in led.clips:
            mid = f"m_{clip}"
            if not led.moments.get(mid):
                led.add_source(Source(id="src_p", source_path="/s.mp4"))
                led.add_moment(
                    Moment(id=mid, parent_id="src_p", content_token="0-7", start=0, end=7, reason="r", hook=hook)
                )
            led.add_clip(Clip(id=clip, parent_id=mid, path=f"/c/{clip}.mp4", state=ClipState.queued))
        elif hook is not None:
            c = led.clips[clip]
            mom = led.moments.get(c.parent_id)
            if mom is not None and not (mom.hook or "").strip():
                led.moments[c.parent_id] = mom.model_copy(update={"hook": hook})
        led.add_post(
            Post(
                id=pid,
                parent_id=clip,
                account=account,
                account_id="ig_1",
                platform=Platform.instagram,
                caption="fire",
                state=state,
                scheduled_time=when,
                public_url=f"https://insta/{pid}",
                **at_72h(**(counts or {})),
            )
        )


def test_competition_ranking_ties_both_rank_one():
    rows = views_posted.lineage_stats([_row("a", "c", 80), _row("b", "c", 80), _row("d", "c", 40)])
    assert [r.rank for r in rows] == [1, 1, 3]


def test_lineage_ignores_falsy_clip_id():
    rows = views_posted.lineage_stats([_row("a", "", 90), _row("b", None, 50)])
    assert all(r.sibling_count is None and r.rank is None for r in rows)  # untouched — no join key


# ── metric_peaks + bar_pct: the proportional micro-bar ─────────────────────────────────────────────
def test_metric_peaks_takes_column_max():
    rows = [_row("a", "c", 50, saves=10, shares=2, reach=None), _row("b", "c", 50, saves=40, shares=None, reach=100)]
    peaks = views_posted.metric_peaks(rows)
    assert peaks["saves"] == 40 and peaks["shares"] == 2 and peaks["reach"] == 100
    assert peaks["likes"] is None  # absent on every row -> None (renders no bar)


def test_bar_pct_proportional_and_clamped():
    assert views_posted.bar_pct(20, 40) == 50
    assert views_posted.bar_pct(40, 40) == 100
    assert views_posted.bar_pct(80, 40) == 100  # clamped to 100


def test_bar_pct_fail_safe():
    assert views_posted.bar_pct(None, 40) == 0
    assert views_posted.bar_pct(10, None) == 0
    assert views_posted.bar_pct(10, 0) == 0  # no divide-by-zero
    assert views_posted.bar_pct("x", 40) == 0  # non-numeric -> 0, never raises


# ── routes render the winner star, lineage chip, delta and micro-bars ──────────────────────────────
def test_posted_failed_span_shows_error_reason_not_kind_label():
    from pathlib import Path

    body = (Path(__file__).resolve().parents[1] / "src/fanops/studio/templates/_posted_panel.html").read_text()
    assert "operator_error(kind=r.failure_kind)" not in body
    assert "r.error_reason or 'failed'" in body and "operator_error" in body
    assert "r.failure_kind | failure_label" in body


def test_posted_panel_renders_lineage_and_bars(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_published(cfg, pid="win", clip="clip_1", hook="SHARED", counts={"saves": 50})
    _seed_published(cfg, pid="lose", clip="clip_1", hook="SHARED", counts={"saves": 10})
    html = _client(cfg).get("/posted").data.decode()
    assert "★" in html  # winner star (sibling_count>1 & rank 1)
    assert "lineage" in html.lower()  # the "N in lineage" chip
    assert "better than 100% of this account's posts" in html
    assert 'class="bar metric-bar"' in html  # proportional saves/… micro-bar reusing .bar


def test_the_hooks_that_did_best_come_first(tmp_path):
    cfg = Config(root=tmp_path)
    for pid, counts in {"some": {"views": 900}, "kept": {"saves": 1, "views": 30}, "none": {"views": 4}}.items():
        _seed_published(cfg, pid=pid, clip=f"clip_{pid}", hook=f"HOOK {pid}", state=PostState.analyzed, counts=counts)
    _seed_published(cfg, pid="bare", clip="clip_bare", state=PostState.analyzed, counts={"saves": 9})  # no hook to name
    rows = views_posted.lift_rows(Ledger.load(cfg))
    assert [(r.variant_hook, r.standing, r.saves, r.views) for r in rows] == [
        ("HOOK kept", 67, 1, 30),
        ("HOOK some", 33, None, 900),
        ("HOOK none", 0, None, 4),
    ]
    table = _client(cfg).get("/posted").data.decode().split("Which hooks did best", 1)[1]
    assert '<span class="lift-num">67%</span>' in table and table.index("HOOK kept") < table.index("HOOK some")


def test_singleton_posted_panel_has_no_star(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_published(cfg, pid="only", clip="clip_solo", hook="alone", counts={"saves": 3})
    _seed_published(cfg, pid="else", clip="clip_else", hook="another", counts={"saves": 1})
    html = _client(cfg).get("/posted").data.decode()
    assert "★" not in html  # one post on the clip -> no winner badge


def test_posted_micro_bars_normalise_over_full_filtered_set_not_the_page(tmp_path):
    # S6 audit LOW: the micro-bar must be a STABLE reference across pages. metric_peaks reads the full
    # filtered set (like lineage_stats), NOT the visible slice — else the same saves=10 row reads 1% on
    # page 1 and 100% on page 2. Seed 25 distinct clips: the 24 newest carry saves=10, the oldest (off the
    # first page) carries saves=1000 -> the first page's bars scale to 1000, i.e. ~1%, never 100%.
    cfg = Config(root=tmp_path)
    for i in range(24):
        _seed_published(
            cfg,
            pid=f"p{i:02d}",
            clip=f"clip_{i:02d}",
            counts={"saves": 10},
            when=f"2026-06-{i + 2:02d}T00:00:00Z",
        )
    _seed_published(cfg, pid="whale", clip="clip_whale", counts={"saves": 1000}, when="2026-06-01T00:00:00Z")  # page 2
    html = _client(cfg).get("/posted").data.decode()
    assert 'class="bar metric-bar" style="width: 1%"' in html  # 10/1000 -> normalised to the global peak
    assert 'class="bar metric-bar" style="width: 100%"' not in html  # would appear if peaks came from the page


# ── the live link is a clean, labeled affordance (click the post -> the real social post), not a raw URL
#    dump; and an HONEST 'pending' state (not a dead dash) when the loop hasn't captured public_url yet ──
def test_posted_link_is_a_labeled_affordance_not_a_raw_url(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_published(cfg, pid="p_live")  # _seed_published sets public_url=https://insta/p_live
    html = _client(cfg).get("/posted").data.decode()
    assert 'href="https://insta/p_live"' in html  # still links to the real social post
    assert 'target="_blank"' in html and 'rel="noopener"' in html
    assert "View on instagram" in html  # platform-labeled, clickable affordance
    assert ">https://insta/p_live<" not in html  # the raw URL is NO LONGER the visible link text


def test_posted_lists_no_post_with_a_file_url(tmp_path):
    """published + file:// cannot rest, so /posted has only the live permalink."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Post(
            id="p_nourl",
            parent_id="clip_np",
            account="a",
            account_id="ig_1",
            platform=Platform.instagram,
            caption="fire",
            state=PostState.published,
            scheduled_time="2026-06-01T00:00:00Z",
            public_url="file://p_nourl",
        )
    cfg = Config(root=tmp_path)
    _seed_published(cfg, pid="p_live")
    html = _client(cfg).get("/posted").data.decode()
    assert "https://insta/p_live" in html
    assert "/posts/repost/p_nourl" not in html


# ── MOL-51: per-row action weights ranked deliberately (U8: repost actions folded into one menu) ──────
@pytest.mark.parametrize(
    ("pattern", "missing", "message"),
    [
        # Before MOL-51 the Posted list row had ~3 default-weight controls (Metrics disclosure, Post again,
        # Crosspost) at IDENTICAL weight, the payoff "View on {platform}" quieter than them, and the Lift value
        # as plain text regardless of magnitude. MOL-51 assigned MOL-44's 3 tiers: the infrequent utility controls
        # + the Metrics disclosure → tertiary .ghost; the live permalink stays the accent-bright leading
        # affordance;
        # the Lift value reuses MOL-50's dominant .lift-num. U8 replaced the two per-row repost/crosspost forms
        # with
        # ONE <details> menu ("Post again ▾"), so the demoted tier is now the menu summary + the Metrics
        # disclosure.
        # the row action menu ("Post again ▾") is the infrequent-utility affordance -> tertiary .ghost tier.
        # published + https:// url -> live delivery row
        pytest.param(
            r"<summary[^>]*>Post again[^<]*</summary>",
            "row action menu summary (Post again) not rendered on the live row",
            "menu summary must be tertiary .ghost, got: ",
            id="utility_menu_summary_is_ghost",
        ),
        # the Metrics <summary> disclosure toggle is the same low-weight family as MOL-44's demoted toggles.
        pytest.param(
            r"<summary[^>]*>Metrics</summary>",
            "Metrics disclosure summary not rendered",
            "Metrics summary must carry the ghost class, got: ",
            id="metrics_disclosure_is_ghost",
        ),
    ],
)
def test_a_posted_disclosure_is_ghost(tmp_path, pattern, missing, message):
    cfg = Config(root=tmp_path)
    _seed_published(cfg, pid="p_live")
    html = _client(cfg).get("/posted").data.decode()
    import re as _re

    m = _re.search(pattern, html)
    assert m, missing
    assert "ghost" in m.group(0), f"{message}{m.group(0)}"


def test_the_saves_of_a_post_lead_its_row(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_published(cfg, pid="p_live", counts={"saves": 2})
    html = _client(cfg).get("/posted").data.decode()
    assert '<span class="lift-num">2 saves</span>' in html


def test_posted_live_link_keeps_promoted_class(tmp_path):
    # MOL-51 item 2: the live permalink is the payoff link -> stays the leading .live-link accent affordance.
    cfg = Config(root=tmp_path)
    _seed_published(cfg, pid="p_live")
    html = _client(cfg).get("/posted").data.decode()
    import re as _re

    m = _re.search(r'<a class="live-link"[^>]*>View on instagram', html)
    assert m, f"live permalink must keep the promoted .live-link class as the leading affordance, html: {html[:200]}"
