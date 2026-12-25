"""Every question to a provider is asked before the ledger's lock is taken, and a transaction that keeps it long says so."""

import json
from datetime import timedelta

import pytest

from fanops.config import Config
from fanops.errors import ZernioAuthError
from fanops.ledger import Ledger
from fanops.models import Platform, Post, PostState
from fanops.reconcile import Reads, reconcile_due, reconcile_posts
from fanops.studio.actions_recover import resolve_post
from fanops.timeutil import iso_z
from tests.conftest import ledger_lock_is_free, on_zernio, run_cli
from tests.fakes import FakeHost

LINK = "https://www.tiktok.com/@a/video/7"


def _cfg(tmp_path, zernio, **host):
    cfg = Config(tmp_path, env=zernio.env, host=FakeHost(**host))
    on_zernio(cfg, "a/tiktok", "b/tiktok", "i/instagram")
    return cfg


def _post(cfg, pid, sid, *, account="a", platform=Platform.tiktok, state=PostState.needs_reconcile, sent_h=1.0, **more):
    """A post that went out `sent_h` hours ago, on the account Zernio knows as "acc-<account>"."""
    fields = {
        "caption": f"text of {pid}",
        "account_id": f"acc-{account}",
        "submission_started_at": iso_z(cfg.host.now() - timedelta(hours=sent_h)),
        **more,
    }
    with Ledger.transaction(cfg) as led:
        led.add_post(
            Post(id=pid, parent_id="c", account=account, platform=platform, state=state, submission_id=sid, **fields)
        )


def _lines(cfg, stage, outcome):
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    return [r for r in rows if (r["stage"], r["outcome"]) == (stage, outcome)]


def _row(sid, text, account="a", link=LINK):
    leg = {"platform": "tiktok", "accountId": f"acc-{account}", "status": "published", "platformPostUrl": link}
    return {"id": sid, "status": "published", "content": text, "platforms": [leg]}


def test_no_request_is_made_under_the_lock(tmp_path, zernio):
    """A known submission, the duplicate Zernio named, and two posts whose id was lost: Zernio is asked about each while
    the ledger is free, and in one list for all that is lost on an account."""
    cfg = _cfg(tmp_path, zernio)
    _post(cfg, "known", "z1")
    _post(cfg, "named", "fanops_n", reconcile_candidate_id="z2")
    _post(cfg, "lost", "fanops_l")
    _post(cfg, "gone", None)
    free = []

    def says(body):
        return lambda: (free.append(ledger_lock_is_free(cfg)), (200, body))[1]

    zernio.answers = {
        "GET /posts/z1": says({"id": "z1", "status": "publishing"}),
        "GET /posts/z2": says(_row("z2", "another text")),
        "GET /posts": says({"data": [_row("z3", "text of lost")], "pagination": {"hasMore": False}}),
        "GET /posts/z3": says({"id": "z3", "status": "publishing"}),
    }
    reconcile_due(cfg)
    assert zernio.asked == ["GET /posts/z1", "GET /posts/z2", "GET /posts", "GET /posts/z3"]
    assert free == [True] * 4


def test_a_pass_reads_one_list_per_account(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio)
    for pid, account in (("p1", "a"), ("p2", "a"), ("p3", "b")):
        _post(cfg, pid, None, account=account)
    reconcile_due(cfg)
    assert zernio.asked == ["GET /posts", "GET /posts"]
    looked = [(r["unit_id"], r["posts"], r["matched"]) for r in _lines(cfg, "reconcile", "lookup")]
    assert looked == [("a/tiktok", "2", "0"), ("b/tiktok", "1", "0")]


@pytest.mark.parametrize(
    ("state", "sent_h", "asked"),
    [
        (PostState.needs_reconcile, 1, True),
        (PostState.submitted, 1, True),
        (PostState.failed, 1, True),
        (PostState.published, 1, True),
        (PostState.published, 25, False),
        (PostState.failed, 25, False),
        (PostState.queued, 1, False),
    ],
)
def test_a_post_that_lost_its_id_is_looked_for_while_that_helps(tmp_path, zernio, state, sent_h, asked):
    """While its outcome is open, and for a day after its send when it is closed. Zernio's list of that day no longer
    changes then."""
    cfg = _cfg(tmp_path, zernio)
    _post(cfg, "p1", None, state=state, sent_h=sent_h, public_url=LINK)
    reconcile_due(cfg)
    assert zernio.asked == (["GET /posts"] if asked else [])


def test_a_post_sent_by_hand_is_never_looked_for(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio)
    slot = iso_z(cfg.host.now() - timedelta(hours=1))
    _post(
        cfg,
        "p1",
        None,
        state=PostState.published,
        submission_started_at=None,
        scheduled_time=slot,
        public_url=LINK,
    )
    reconcile_due(cfg)
    assert zernio.asked == []


def test_a_channel_that_zernio_does_not_publish_is_not_looked_up_there(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio)
    _post(cfg, "p1", None, account="elsewhere", state=PostState.failed)
    _post(cfg, "p2", None, account="i", platform=Platform.instagram)
    reconcile_due(cfg)
    assert zernio.asked == []


@pytest.mark.parametrize("anothers", [True, False])
def test_of_two_rows_with_the_same_text_neither_is_taken_unless_one_is_anothers(tmp_path, zernio, anothers):
    cfg = _cfg(tmp_path, zernio)
    _post(cfg, "lost", None, caption="same")
    if anothers:
        _post(cfg, "sent", "z1", caption="same", state=PostState.published, public_url=LINK)
    rows = [_row("z1", "same"), _row("z2", "same")]
    zernio.answers["GET /posts"] = 200, {"data": rows, "pagination": {"hasMore": False}}
    reconcile_due(cfg)
    assert zernio.asked == (["GET /posts", "GET /posts/z2"] if anothers else ["GET /posts"])
    assert len(_lines(cfg, "reconcile", "vendor_lookup_ambiguous")) == (not anothers)


@pytest.mark.parametrize(
    ("answer", "refused"), [((500, {}), []), ((401, {"error": {"code": "invalid_credentials"}}), ["zernio"])]
)
def test_a_found_row_that_cannot_be_read_does_not_count_as_a_miss(tmp_path, zernio, answer, refused):
    """The post's day is over, and still it is not sent again."""
    cfg = _cfg(tmp_path, zernio)
    _post(cfg, "lost", None, sent_h=30)
    zernio.answers["GET /posts"] = 200, {"data": [_row("z1", "text of lost")], "pagination": {"hasMore": False}}
    zernio.answers["GET /posts/z1"] = answer
    assert list(reconcile_due(cfg)["auth_refused"]) == refused
    assert Ledger.load(cfg).posts["lost"].state is PostState.needs_reconcile


def test_a_refused_login_ends_the_search_and_loses_no_post(tmp_path, zernio):
    """Nobody could be asked, so a post whose day is over is not sent again. One line names the login and all who wait."""
    cfg = _cfg(tmp_path, zernio)
    for pid, account in (("p1", "a"), ("p2", "b")):
        _post(cfg, pid, None, account=account, sent_h=30)
    zernio.answers["GET /posts"] = 401, {"error": {"code": "invalid_credentials"}}
    summary = reconcile_due(cfg)
    assert zernio.asked == ["GET /posts"]
    assert list(summary["auth_refused"]) == ["zernio"]
    assert {p.state for p in Ledger.load(cfg).posts.values()} == {PostState.needs_reconcile}
    (line,) = _lines(cfg, "reconcile", "auth_refused")
    assert (line["unit_id"], line["waiting"]) == ("zernio", "2")
    assert _lines(cfg, "reconcile", "lookup") == []


def test_a_login_refused_for_a_known_post_is_not_asked_for_a_lost_one(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio)
    _post(cfg, "known", "z1")
    _post(cfg, "lost", None, reconcile_candidate_id="z2")
    zernio.answers["GET /posts/z1"] = 401, {"error": {"code": "invalid_credentials"}}
    reconcile_due(cfg)
    assert zernio.asked == ["GET /posts/z1"]
    (line,) = _lines(cfg, "reconcile", "auth_refused")
    assert line["waiting"] == "2"


def test_a_list_that_cannot_be_read_says_so_for_its_account_alone(tmp_path, zernio):
    """Zernio hangs up on the first account's list. Its posts wait for the next pass, and the other account's go on."""
    cfg = _cfg(tmp_path, zernio)
    _post(cfg, "p1", None, account="a", sent_h=30)
    _post(cfg, "p2", None, account="b", sent_h=1)
    answers = iter([None, (200, {"data": [], "pagination": {"hasMore": False}})])
    zernio.answers["GET /posts"] = lambda: next(answers)
    reconcile_due(cfg)
    assert [r["unit_id"] for r in _lines(cfg, "reconcile", "poll-error")] == ["a/tiktok"]
    assert [r["unit_id"] for r in _lines(cfg, "reconcile", "lookup")] == ["b/tiktok"]
    assert Ledger.load(cfg).posts["p1"].state is PostState.needs_reconcile


@pytest.mark.parametrize(
    ("answer", "outcome", "level"),
    [(None, "poll-error", "info"), ((200, b"[" * 100_000), "poll_crashed", "error")],
    ids=["hangs up", "breaks the reader"],
)
def test_a_question_that_failed_is_logged_once_and_changes_nothing(tmp_path, zernio, answer, outcome, level):
    cfg = _cfg(tmp_path, zernio)
    _post(cfg, "p1", "z1")
    before = Ledger.load(cfg).posts["p1"].model_dump()
    zernio.answers["GET /posts/z1"] = lambda: answer
    reconcile_due(cfg)
    assert Ledger.load(cfg).posts["p1"].model_dump() == before
    lines = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    assert [(r["outcome"], r["level"]) for r in lines if r["unit_id"] == "p1"] == [(outcome, level)]


def test_a_post_that_cannot_be_settled_does_not_stop_the_others(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio)
    _post(cfg, "p1", "z1")
    _post(cfg, "p2", "z2")
    led = Ledger.load(cfg)
    failed = {"status": "failed", "errorMessage": "too long"}
    reads = Reads(under={"p1": "z1", "p2": "z2"}, said={"z1": {"status": "published"}, "z2": failed})
    reconcile_posts(led, cfg, reads)
    assert [led.posts[p].state for p in ("p1", "p2")] == [PostState.needs_reconcile, PostState.failed]
    assert [(r["unit_id"], r["level"]) for r in _lines(cfg, "reconcile", "apply_crashed")] == [("p1", "error")]


def test_a_post_that_changed_while_zernio_was_read_is_left_for_the_next_pass(tmp_path, zernio):
    """One was resolved by hand, and one went out again a day ago: what was read is about neither."""
    cfg = _cfg(tmp_path, zernio)
    _post(cfg, "resolved", "z9", state=PostState.published, public_url=LINK)
    _post(cfg, "again", "fanops_new", sent_h=30)
    led = Ledger.load(cfg)
    before = {pid: post.model_dump() for pid, post in led.posts.items()}
    reads = Reads(under={"resolved": None, "again": "z1"}, said={"z1": {"status": "failed"}})
    reads.found["resolved"] = "z2", "https://www.tiktok.com/@a/video/8", None
    reconcile_posts(led, cfg, reads)
    assert {pid: post.model_dump() for pid, post in led.posts.items()} == before


@pytest.mark.parametrize("door", ["the command", "the Studio"])
def test_resolve_asks_zernio_before_it_takes_the_lock(tmp_path, zernio, door):
    cfg, free = _cfg(tmp_path, zernio), []
    _post(cfg, "p1", "fanops_x", reconcile_candidate_id="z2")
    zernio.answers["GET /posts/z2"] = lambda: (
        free.append(ledger_lock_is_free(cfg)),
        (200, _row("z2", "another text")),
    )[1]
    if door == "the command":
        assert run_cli(cfg, "resolve", "p1", "published", "--url", LINK) == 2
    else:
        assert "without a trackable backend id" in resolve_post(cfg, "p1", "published", url=LINK).error
    assert zernio.asked == ["GET /posts/z2"] and free == [True]


@pytest.mark.parametrize(("seconds", "said"), [(2.0, []), (2.5, ["warning"])])
def test_a_transaction_that_holds_the_lock_long_says_so(tmp_path, seconds, said):
    cfg = Config(tmp_path, env={}, host=FakeHost())

    def slow():
        with Ledger.transaction(cfg):
            cfg.host.sleep(seconds)

    slow()
    lines = _lines(cfg, "ledger", "held") if cfg.log_path.exists() else []
    assert [r["level"] for r in lines] == said
    assert all(r["unit_id"].endswith("slow") and r["seconds"] == "2.5" for r in lines)


def test_a_transaction_that_fails_after_a_long_time_says_so_too(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    with pytest.raises(ZernioAuthError), Ledger.transaction(cfg):
        cfg.host.sleep(3)
        raise ZernioAuthError("refused")
    (line,) = _lines(cfg, "ledger", "held")
    assert line["unit_id"] == "test_a_transaction_that_fails_after_a_long_time_says_so_too"
