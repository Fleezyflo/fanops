"""An account at rest holds no approved posts: a pass returns them to Review before it sends anything, whoever changed the
account's status and wherever."""

import json
from datetime import timedelta

import pytest

from fanops import cli_run
from fanops.accounts import settle_accounts
from fanops.ledger import Ledger
from fanops.models import PostState
from fanops.studio import actions_publish, golive
from tests.test_cli_run import _lines, _live, _post

DUE, LATER = timedelta(minutes=-1), timedelta(days=2)


def _type_status(cfg, status) -> None:
    """Somebody opens accounts.json in an editor and gives account "a" another status."""
    file = json.loads(cfg.accounts_path.read_text())
    for row in file["accounts"]:
        if row["handle"] == "a":
            row["status"] = status
    cfg.accounts_path.write_text(json.dumps(file))


def _posts(cfg) -> dict[str, tuple[PostState, bool]]:
    """Each post's state, and whether it has a slot."""
    return {p.id: (p.state, bool(p.scheduled_time)) for p in Ledger.load(cfg).posts.values()}


APPROVED, IN_REVIEW = (PostState.queued, True), (PostState.awaiting_approval, False)


@pytest.mark.parametrize("status", ["planned", "retired"])
def test_a_status_typed_by_hand_returns_its_posts(tmp_path, zernio, status):
    cfg = _live(tmp_path, zernio)
    _post(cfg, "due", due=DUE)
    _post(cfg, "later", due=LATER)
    _post(cfg, "other", "i/instagram", due=DUE)
    _type_status(cfg, status)
    for _ in range(2):  # the second pass finds nothing left to return
        cli_run.cmd_run_pass(cfg)
    out = (PostState.needs_reconcile, True)  # sent: Zernio has it and names no link yet
    assert _posts(cfg) == {"due": IN_REVIEW, "later": IN_REVIEW, "other": out} and len(zernio.created) == 1
    (line,) = _lines(cfg, outcome="posts_returned")
    assert (line["stage"], line["unit_id"], line["status"], line["posts"]) == ("accounts", "a", status, "2")


def test_an_active_account_is_left_alone(tmp_path, zernio):
    cfg = _live(tmp_path, zernio)
    _post(cfg, "later", due=LATER)
    _post(cfg, "stranger", "x/tiktok", due=LATER)  # accounts.json does not say that this account rests
    cli_run.cmd_run_pass(cfg)
    assert _posts(cfg) == {"later": APPROVED, "stranger": APPROVED}
    assert _lines(cfg, outcome="posts_returned") == []


def test_with_nobody_at_rest_a_pass_does_not_wait_for_the_ledger(tmp_path, zernio):
    cfg = _live(tmp_path, zernio)
    _post(cfg, "later", due=LATER)
    with Ledger.transaction(cfg):  # somebody else is writing
        settle_accounts(cfg)


def test_resting_an_account_in_the_studio_leaves_its_posts_to_the_next_pass(tmp_path, zernio):
    cfg = _live(tmp_path, zernio)
    _post(cfg, "due", due=DUE)
    assert golive.demote_account(cfg, "a").ok
    assert _posts(cfg) == {"due": APPROVED}  # the button writes the file and nothing else
    cli_run.cmd_run_pass(cfg)
    assert _posts(cfg) == {"due": IN_REVIEW} and zernio.created == []


def test_publish_now_sends_nothing_for_an_account_at_rest(tmp_path, zernio):
    """Until the next pass the post is still on the page, and so is its button."""
    cfg = _live(tmp_path, zernio)
    _post(cfg, "p", due=LATER)
    _type_status(cfg, "planned")
    assert not actions_publish.publish_now(cfg, "p").ok
    assert _posts(cfg) == {"p": IN_REVIEW} and zernio.created == []


def test_nothing_is_sent_when_the_posts_could_not_be_returned(tmp_path, zernio):
    cfg = _live(tmp_path, zernio)
    _post(cfg, "due", due=DUE)
    _post(cfg, "other", "i/instagram", due=DUE)
    _type_status(cfg, "retired")
    cfg.ledger_path.chmod(0o400)  # it can be read and not written
    cli_run.cmd_run_pass(cfg)
    (line,) = _lines(cfg, stage="step", unit_id="publish")
    assert (line["outcome"], line["needs"]) == ("skipped", "settle_accounts")
    assert zernio.created == []
