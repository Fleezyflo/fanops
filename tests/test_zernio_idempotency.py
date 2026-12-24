# tests/test_zernio_idempotency.py — report 11: the idempotency key + the replay + the 24h 409, landed together
# because they are inseparable. All offline: every test stubs requests.post, time.sleep and time.monotonic. No live
# call. Zernio API v2 (docs/design/zernio-switchover.md, "Zernio API v2"): the key is the `Idempotency-Key` header
# (v1's `x-request-id`), a replay answers the first Post again (v1's `existingPost` body is gone), and the 409's
# candidate sits in the error envelope, `error.details.existingPostId`.
#
# The three root causes this pins (report 11 §1):
#   R-1  two re-POST branches (ConnectTimeout, 429) sent a byte-identical body with NO idempotency key
#   R-2  _extract_zernio_id had no `existingPost` branch -> a replay parsed as "no id" -> needs_reconcile
#   R-3  a 409 fell through to `failed` — and `failed` is RE-QUEUEABLE, i.e. a double-post
# and the two operator-caught design defects: D6 (post.id alone is NOT one create operation — crosspost
# pops a failed record and remints it under the same id) and D7 (the shared Poster protocol must not change).
import inspect
import json
import uuid
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
import requests

from fanops.config import Config
from fanops.errors import ZernioAuthError
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, ErrorKind, Platform, Post, PostState, is_real_submission_id
from fanops.post import Poster, publish_requeue, zernio
from fanops.post import run as run_mod
from fanops.post.zernio import (
    _IDEMPOTENCY_WINDOW_S,
    _MAX_RETRIES,
    _REQ_NAME_V,
    _RETRY_DEADLINE_S,
    _ZERNIO_REQ_NS,
    ZernioPoster,
    _extract_409_candidate,
    _parse_create_body,
    _request_id,
    _require_request_identity,
    _retry_after_s,
)
from fanops.post.zernio_outcome import Created, ReconciliationRequired, TerminalFailure
from fanops.studio.views_common import is_transient_failure

_BIRTH = "2026-07-16T13:31:00Z"  # incarnation 1 — the burned-record population
_REBIRTH = "2026-07-17T11:20:00Z"  # incarnation 2 — same post.id, popped + reminted by crosspost


class _R:
    """Stub response. body=<Exception> makes .json() raise (the non-JSON / unreadable-2xx case)."""

    def __init__(s, code, body=None, text="", headers=None):
        s.status_code = code
        s._b = body if body is not None else {}
        s.text = text
        s.headers = headers or {}

    def json(s):
        if isinstance(s._b, Exception):
            raise s._b
        return s._b


class _Rec:
    """Records every POST /posts. len(rec.calls) IS the send count — the only honest way to assert
    'zero network calls'. Responses are consumed in order; the last one repeats. An Exception is raised."""

    def __init__(s, *responses):
        s.responses = list(responses) or [_R(202, {"id": "z1"})]
        s.calls = []

    def __call__(s, url, headers=None, json=None, timeout=None):
        s.calls.append({"url": url, "headers": dict(headers or {}), "payload": json, "timeout": timeout})
        r = s.responses[min(len(s.calls) - 1, len(s.responses) - 1)]
        if isinstance(r, Exception):
            raise r
        return r

    @property
    def rids(s):
        return [c["headers"].get("Idempotency-Key") for c in s.calls]


class _Clock:
    """Deterministic monotonic clock. sleep() advances it, so the deadline is exercised without wall-clock."""

    def __init__(s, start=1000.0):
        s.t = start

    def __call__(s):
        return s.t

    def advance(s, d):
        s.t += d


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    # No real sleeping, no jitter: a deadline test must be deterministic, and the suite must not burn seconds.
    monkeypatch.setattr(zernio.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(zernio.random, "uniform", lambda *_a, **_k: 0.0)


def _cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    monkeypatch.delenv("ZERNIO_API_URL", raising=False)
    return Config(root=tmp_path)


def _post(pid="post_x", acct_id="acc_abc", platform=Platform.tiktok, created_at=_BIRTH):
    return Post(
        id=pid,
        parent_id="c1",
        account="tk",
        account_id=acct_id,
        platform=platform,
        caption="fire",
        state=PostState.submitting,
        created_at=created_at,
        media_urls=["https://media.zernio.com/x.mp4"],
        scheduled_time="2099-01-01T00:00:00Z",
        public_url="https://www.instagram.com/p/c1/",
    )


def _led(cfg, post):
    """A ledger with `post` and its clip, which is uploaded already."""
    video = cfg.clips / "c1.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"V")
    hosted = "https://media.zernio.com/m/v.mp4"
    led = Ledger.load(cfg)
    led.add_clip(Clip(id="c1", parent_id="mom_1", path=str(video), state=ClipState.queued, media_url=hosted))
    led.add_post(post)
    return led


def _publish(cfg, post, rec, monkeypatch):
    monkeypatch.setattr(zernio.requests, "post", rec)
    led = _led(cfg, post)
    return ZernioPoster(cfg).publish(led, post.id).posts[post.id]


# ============================ REQUEST IDENTITY (§8) — tests 1-16 ============================


def test_01_request_id_header_is_present_on_every_send(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(_R(202, {"id": "z1"}))
    _publish(cfg, _post(), rec, monkeypatch)
    assert rec.calls, "no request was issued"
    assert "Idempotency-Key" in rec.calls[0]["headers"]
    assert "x-request-id" not in rec.calls[0]["headers"]  # v1's header: v2 does not honour it


def test_create_uses_media_read_timeout(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(_R(202, {"id": "z1"}))
    _publish(cfg, _post(), rec, monkeypatch)
    assert rec.calls, "create POST must fire"
    assert rec.calls[0]["timeout"] == (30, 300)


def test_02_request_id_is_a_valid_uuid(tmp_path, monkeypatch):
    # The spec types the header {type: string, format: uuid} — a non-UUID may be rejected or ignored,
    # and an IGNORED idempotency key fails OPEN into the double-post it exists to prevent.
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(_R(202, {"id": "z1"}))
    _publish(cfg, _post(), rec, monkeypatch)
    rid = rec.rids[0]
    assert str(uuid.UUID(rid)) == rid


def test_03_request_id_identical_across_the_connecttimeout_retry(tmp_path, monkeypatch):
    # R-1 NEGATIVE CONTROL: this branch used to re-POST a byte-identical body with no key.
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(requests.exceptions.ConnectTimeout("blip"), _R(202, {"id": "z1"}))
    p = _publish(cfg, _post(), rec, monkeypatch)
    assert len(rec.calls) == 2
    assert rec.rids[0] == rec.rids[1], "a retry with a DIFFERENT key is a second create"
    assert p.state is PostState.submitted


def test_04_request_id_identical_across_the_429_retry(tmp_path, monkeypatch):
    # R-1 NEGATIVE CONTROL: a 429 fires AFTER the request reached Zernio — the create may already be live.
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(_R(429, headers={"Retry-After": "1"}), _R(202, {"id": "z1"}))
    _publish(cfg, _post(), rec, monkeypatch)
    assert len(rec.calls) == 2
    assert rec.rids[0] == rec.rids[1]


def test_05_request_id_is_recomputed_identically_after_a_process_restart(tmp_path, monkeypatch):
    # The id is DERIVED, never stored: a crash mid-network must recompute the same value next pass, or the
    # retry would create a second post. Nothing but the record's own fields may feed it.
    cfg = _cfg(tmp_path, monkeypatch)
    rec1, rec2 = _Rec(_R(202, {"id": "z1"})), _Rec(_R(202, {"id": "z1"}))
    _publish(cfg, _post(), rec1, monkeypatch)
    _publish(cfg, _post(), rec2, monkeypatch)  # a fresh Post object == a fresh process reload
    assert rec1.rids[0] == rec2.rids[0]


def test_06_same_incarnation_every_retry_same_uuid():
    # Operator requirement 1.
    p = _post()
    assert _request_id(p) == _request_id(p) == _request_id(_post())


def test_07_remint_under_the_same_post_id_yields_a_different_uuid():
    # Operator requirement 2 — the D6 REGRESSION. crosspost.py pops a failed/rejected record
    # (`led.posts.pop(pid)`) and re-adds `Post(id=pid, ..., created_at=<fresh wall-clock>)`: the SAME post.id
    # now denotes a DIFFERENT create operation. uuid5(ns, post.id) alone would hand the NEW incarnation the
    # OLD one's identity, and Zernio would replay the dead post instead of creating the new one. The four
    # burned records are `failed` — exactly this population.
    old, new = _post(created_at=_BIRTH), _post(created_at=_REBIRTH)
    assert old.id == new.id
    assert _request_id(old) != _request_id(new)


def test_08_two_resolved_account_ids_yield_different_uuids():
    # Operator requirement 3 — run.py refreshes post.account_id at publish (a Go-Live integration remap),
    # and account_id is NOT hashed into post.id (the handle is; the Zernio integration id is not).
    assert _request_id(_post(acct_id="acc_A")) != _request_id(_post(acct_id="acc_B"))


def test_09_two_platforms_yield_different_uuids():
    # Operator requirement 4.
    assert _request_id(_post(platform=Platform.tiktok)) != _request_id(_post(platform=Platform.instagram))


def test_10_daemon_transient_requeue_keeps_the_same_uuid(tmp_path, monkeypatch):
    # A requeue is a retry of the SAME incarnation, so it MUST reuse the id (else the retry double-posts).
    # _requeue_transient_failed_for_daemon must therefore never touch created_at.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _post()
    before = _request_id(p)
    p = p.model_copy(
        update={
            "state": PostState.failed,
            "error_reason": "publish transient error (retries exhausted): read timed out",
        }
    )
    led = _led(cfg, p)
    led.save()
    publish_requeue._requeue_transient_failed_for_daemon(cfg)
    after = Ledger.load(cfg).posts[p.id]
    assert after.created_at == _BIRTH
    assert _request_id(after) == before


def test_11_request_id_unaffected_by_submission_id(tmp_path, monkeypatch):
    # The id must depend on the record's IDENTITY only. If a network-written field fed it, the retry after a
    # partial write would derive a different key.
    a = _post()
    b = _post()
    b.submission_id = "fanops_deadbeef"
    assert _request_id(a) == _request_id(b)


def test_11b_canonical_name_is_json_not_a_delimiter_join():
    # The merged formula used "|".join(...) — WRONG, and corrected before any deployment or live create.
    # A raw delimiter join is not injective: the delimiter can occur INSIDE a component.
    p = _post()
    name = zernio._request_name(p)
    assert name == json.dumps(
        ["1", p.id, p.created_at, p.platform.value, p.account_id], ensure_ascii=False, separators=(",", ":")
    )
    assert name.startswith('["1"') and '","' in name  # JSON array, fixed separators, no whitespace
    assert json.loads(name) == ["1", p.id, p.created_at, p.platform.value, p.account_id]  # round-trips


def test_11c_delimiter_bearing_values_cannot_alias():
    # The defect the merged formula carried. A pipe join is injective only while NO component contains the
    # delimiter; when the pipe SHIFTS across a boundary between two free fields, two DIFFERENT identities
    # flatten to ONE string — one Idempotency-Key for two posts, so Zernio replays the WRONG one.
    #
    # Honest severity: with TODAY's values the merged join happened to be safe — ver is fixed, post.id is
    # `post_<hex>`, created_at is ISO-8601 and platform is an enum, so the only unconstrained component
    # (account_id, operator-supplied) is LAST and cannot shift anything. It was injective BY ACCIDENT, not by
    # construction: any change to the field order, to child_id's format, or to what created_at holds would
    # have re-opened it silently. This pair demonstrates the property on the real encoder.
    a, b = _post(pid="a", created_at="b|2026"), _post(pid="a|b", created_at="2026")
    assert "|".join(("1", a.id, a.created_at, a.platform.value, a.account_id)) == "|".join(
        ("1", b.id, b.created_at, b.platform.value, b.account_id)
    ), "this pair must alias under a pipe join"
    assert _request_id(a) != _request_id(b), "canonical encoding must be injective BY CONSTRUCTION"


def test_11d_json_significant_characters_cannot_alias():
    # A quote/backslash/bracket inside a value must be ESCAPED, not read as structure.
    pairs = [
        (_post(acct_id='a","b'), _post(acct_id="a", pid='post_x","b')),
        (_post(acct_id='a\\"b'), _post(acct_id="a\\", pid='post_x"b')),
        (_post(acct_id='["x"]'), _post(acct_id='[\\"x\\"]')),
        (_post(acct_id="a,b"), _post(acct_id="a", pid="post_x,b")),
    ]
    for x, y in pairs:
        assert _request_id(x) != _request_id(y), f"aliased: {x.account_id!r} vs {y.account_id!r}"
        assert json.loads(zernio._request_name(x))[4] == x.account_id  # value survives verbatim


def test_11e_unicode_values_are_stable_and_distinct():
    a, b = _post(acct_id="acct_café"), _post(acct_id="acct_cafe")
    assert _request_id(a) != _request_id(b)
    assert _request_id(a) == _request_id(_post(acct_id="acct_café"))  # deterministic across calls
    assert str(uuid.UUID(_request_id(a))) == _request_id(a)
    # ensure_ascii=False keeps it literal; uuid5 encodes UTF-8 — pin the bytes so the encoding cannot drift.
    assert "café" in zernio._request_name(a)
    assert zernio._request_name(a).encode("utf-8") == zernio._request_name(_post(acct_id="acct_café")).encode("utf-8")


def test_11f_canonical_name_is_byte_identical_on_repeat():
    p = _post()
    names = {zernio._request_name(p).encode("utf-8") for _ in range(5)}
    assert len(names) == 1, "canonical encoding must be byte-stable"


def test_12_namespace_and_formula_version_are_pinned():
    # DELIBERATE change-detector (report 11 §13.3): these are PERMANENT. Changing either makes a retry derive
    # a different key than the send it is retrying — silently re-opening R-1 for every in-flight post.
    assert uuid.UUID("09105245-a8e0-4d28-ba02-c85ebab84cb3") == _ZERNIO_REQ_NS
    assert _REQ_NAME_V == "1"


def test_13_created_at_is_not_mutated_by_a_publish_and_never_travels_at_finalize(tmp_path, monkeypatch):
    # created_at is the per-incarnation discriminator: if publish or finalize could rewrite it, one
    # incarnation's retries would derive different ids.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(202, {"id": "z1"})), monkeypatch)
    assert p.created_at == _BIRTH
    assert "created_at" not in run_mod._NET_POST_FIELDS


def test_14_missing_created_at_refuses_before_any_network(tmp_path, monkeypatch):
    # Operator requirement 5. Post.created_at is Optional[str]: every row carries one in practice, but the
    # TYPE permits None and this design does not rest on an unenforced observation. ZERO sends (I-10).
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(_R(202, {"id": "z1"}))
    p = _publish(cfg, _post(created_at=None), rec, monkeypatch)
    assert rec.calls == [], "a post with no derivable request identity reached the network"
    assert p.state is PostState.failed
    assert "missing_request_identity" in p.error_reason and "created_at" in p.error_reason
    assert p.submission_id is None


def test_15_missing_account_id_refuses_before_any_network(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(_R(202, {"id": "z1"}))
    p = _publish(cfg, _post(acct_id=""), rec, monkeypatch)
    assert rec.calls == []
    assert p.state is PostState.failed and "account_id" in p.error_reason


def test_15b_missing_request_identity_is_not_classified_transient():
    # MOL-781: missing identity stamps ErrorKind.bad_payload at the write site — never transient.
    from fanops.post.zernio import _error_kind_for_terminal

    r = _require_request_identity(_post(created_at=None))
    assert r is not None
    assert _error_kind_for_terminal(r) is ErrorKind.bad_payload
    assert is_transient_failure(type("P", (), {"error_kind": ErrorKind.bad_payload})()) is False


def test_16_request_id_and_payload_account_id_always_agree(tmp_path, monkeypatch):
    # The id names the account it was derived for; the payload names the account Zernio will post to. If they
    # could diverge, the key would be idempotent for the wrong channel.
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(_R(202, {"id": "z1"}))
    p = _post(acct_id="acc_live")
    _publish(cfg, p, rec, monkeypatch)
    assert rec.calls[0]["payload"]["platforms"][0]["accountId"] == "acc_live"
    assert rec.rids[0] == _request_id(p)


# ============================ PARSING — tests 17-25 ============================


def test_17_202_with_id_is_created():
    # v2 answers the Post itself: 202 when it is due now (publishing is a job), 201 when it is not yet due.
    assert _parse_create_body({"id": "z1", "status": "publishing", "platforms": []}) == Created("z1")


def test_18_a_replay_is_the_first_answer_again():
    # R-2, as v2 has it: a replay of the same key and body answers the FIRST response again — the same Post, the
    # same id — so it reads as the same Created. v1 marked it with `existingPost`; that marker no longer names a
    # post, and reading it as one would adopt an id v2 never answered.
    assert _parse_create_body({"id": "z1"}) == _parse_create_body({"id": "z1"}) == Created("z1")
    r = _parse_create_body({"existingPost": {"_id": "z9"}})
    assert isinstance(r, ReconciliationRequired) and r.reason == "success_no_id"


def test_21_a_body_that_is_not_an_object_is_ambiguous_not_terminal():
    # An unreadable shape must never raise, and never be terminal: Zernio answered 2xx, so it accepted SOMETHING.
    for body in (42, "z9", ["z1"], None):
        assert isinstance(_parse_create_body(body), ReconciliationRequired)


def test_22_only_the_root_id_names_the_post():
    # v1's `_id` is not the v2 Post's id: read beside a root id it is ignored, read alone it names nothing.
    assert _parse_create_body({"_id": "zA", "id": "zB"}) == Created("zB")
    assert isinstance(_parse_create_body({"_id": "z1"}), ReconciliationRequired)
    assert isinstance(_parse_create_body({"id": ""}), ReconciliationRequired)
    assert isinstance(_parse_create_body({"id": 7}), ReconciliationRequired)


def test_23_empty_body_is_success_no_id():
    r = _parse_create_body({})
    assert isinstance(r, ReconciliationRequired) and r.reason == "success_no_id"


def test_24_unreadable_2xx_body_never_raises(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(200, ValueError("not json"))), monkeypatch)
    assert p.state is PostState.needs_reconcile  # never `failed`: Zernio accepted SOMETHING
    assert "success_unreadable_body" in p.error_reason


# ============================ THE 409 — tests 26-32 ============================


def _dup(details):
    """A v2 409 duplicate_content error envelope carrying `details`."""
    return {"error": {"code": "duplicate_content", "type": "conflict", "message": "duplicate", "details": details}}


def test_26_409_carries_the_candidate_and_never_a_submission_id(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(409, _dup({"existingPostId": "z_other"}))), monkeypatch)
    assert p.state is PostState.needs_reconcile
    assert p.reconcile_candidate_id == "z_other"
    assert p.submission_id is None  # §5: the candidate is NEVER an identity
    assert not is_real_submission_id(p.submission_id)  # nothing downstream can mistake it for a poll key


def test_27_409_with_empty_details_has_no_candidate(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(409, _dup({}))), monkeypatch)
    assert p.state is PostState.needs_reconcile and p.reconcile_candidate_id is None


def test_28_409_without_details_does_not_crash(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    for body in ({}, {"error": None}, _dup("nope"), _dup(None), ValueError("not json")):
        p = _publish(cfg, _post(), _Rec(_R(409, body)), monkeypatch)
        assert p.state is PostState.needs_reconcile and p.reconcile_candidate_id is None


def test_28b_409_with_an_unreadable_body_says_so_rather_than_swallowing_it(tmp_path, monkeypatch):
    # "Zernio named no post" and "Zernio may have named one we could not read" are DIFFERENT facts — only the
    # second means the operator is missing a pointer that exists. Routed through errors.fail_open, with the
    # breadcrumb landing on the HOUSE run.log channel (where the operator looks), not only stderr.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(409, ValueError("not json"))), monkeypatch)
    assert p.state is PostState.needs_reconcile and p.reconcile_candidate_id is None
    assert "unreadable" in p.error_reason and "a candidate may exist" in p.error_reason
    body = cfg.log_path.read_text()
    assert "zernio_409_body_unparsed" in body and "zernio.409.parse" in body
    # needs_reconcile carries no error_kind — not a failed-row requeue candidate
    assert is_transient_failure(p) is False


def test_28c_a_readable_409_with_no_candidate_is_distinct_from_an_unreadable_one(tmp_path, monkeypatch):
    # The distinction the sentinel preserves: both yield candidate=None, but only ONE means "a pointer may
    # exist that we failed to read". fail_open swallows, so cand=None alone cannot tell them apart.
    cfg = _cfg(tmp_path, monkeypatch)
    readable = _publish(cfg, _post(pid="p_r"), _Rec(_R(409, _dup({}))), monkeypatch)
    unread = _publish(cfg, _post(pid="p_u"), _Rec(_R(409, ValueError("not json"))), monkeypatch)
    assert readable.reconcile_candidate_id is unread.reconcile_candidate_id is None
    assert "unreadable" not in readable.error_reason
    assert "unreadable" in unread.error_reason


def test_28d_unreadable_2xx_breadcrumbs_through_fail_open(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(200, ValueError("not json"))), monkeypatch)
    assert p.state is PostState.needs_reconcile  # never `failed`: Zernio accepted SOMETHING
    body = cfg.log_path.read_text()
    assert "zernio_2xx_body_unparsed" in body and "zernio.create.parse" in body
    assert "sk_test" not in body and "sk_test" not in (p.error_reason or "")


def test_29_409_never_yields_failed(tmp_path, monkeypatch):
    # R-3 NEGATIVE CONTROL — the live defect. `failed` is RE-QUEUEABLE, so filing a duplicate-content 409 as
    # failed is a licence to post it again. A 409 proves only that Zernio (a SCHEDULER) holds a matching
    # record: not platform publication, not ownership by this post, not completion.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(409, _dup({"existingPostId": "z_other"}))), monkeypatch)
    assert p.state is not PostState.failed
    assert p.state is PostState.needs_reconcile


def test_30_409_never_raises(tmp_path, monkeypatch):
    # It must never reach _is_transient_publish_error, which classifies a RuntimeError by MESSAGE SUBSTRING:
    # a RuntimeError("...(409)...") parses 400<=409<500 -> not transient -> `failed` -> re-queueable.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(409, _dup({"existingPostId": "z_other"}))), monkeypatch)
    assert p.state is PostState.needs_reconcile  # returned a value, did not raise


def test_31_409_never_writes_submission_id_even_when_one_preexists(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    p = _post()
    p.submission_id = "fanops_token"
    out = _publish(cfg, p, _Rec(_R(409, _dup({"existingPostId": "z_other"}))), monkeypatch)
    assert out.submission_id == "fanops_token"  # untouched
    assert out.reconcile_candidate_id == "z_other"


def test_32_409_survives_publish_one_end_to_end(tmp_path, monkeypatch):
    # The candidate is written on the THROWAWAY network ledger — without _NET_POST_FIELDS it is silently
    # discarded at finalize and the operator loses the only pointer the 409 handed back.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _post().model_copy(update={"state": PostState.queued})
    led = _led(cfg, p)
    led.save()
    monkeypatch.setattr(zernio.requests, "post", _Rec(_R(409, _dup({"existingPostId": "z_other"}))))
    state = run_mod._publish_one(cfg, p.id, "zernio", account_id="acc_abc")
    assert state == PostState.needs_reconcile.value
    after = Ledger.load(cfg).posts[p.id]
    assert after.state is PostState.needs_reconcile
    assert after.reconcile_candidate_id == "z_other"
    assert "candidate=z_other" in after.error_reason  # the downgrade mirror


# ============================ DEADLINE (§7) — tests 33-38 ============================


def _clocked(monkeypatch, start=1000.0):
    clock = _Clock(start)
    monkeypatch.setattr(zernio.time, "monotonic", clock)
    monkeypatch.setattr(zernio.time, "sleep", lambda d: clock.advance(d))
    return clock


def test_33_429_retry_after_inside_the_deadline_is_retried_with_the_same_id(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    _clocked(monkeypatch)
    rec = _Rec(_R(429, headers={"Retry-After": "5"}), _R(202, {"id": "z1"}))
    p = _publish(cfg, _post(), rec, monkeypatch)
    assert len(rec.calls) == 2 and rec.rids[0] == rec.rids[1]
    assert p.state is PostState.submitted


def test_34_429_retry_after_beyond_the_deadline_never_sends_again(tmp_path, monkeypatch):
    # Past the retry budget a "retry" is no longer proven to be the same in-window replay. Refuse to send, and
    # park — the first request reached Zernio, so the create may already be live.
    cfg = _cfg(tmp_path, monkeypatch)
    _clocked(monkeypatch)
    rec = _Rec(_R(429, headers={"Retry-After": "600"}), _R(202, {"id": "z1"}))
    p = _publish(cfg, _post(), rec, monkeypatch)
    assert len(rec.calls) == 1, "sent again outside the idempotency window"
    assert p.state is PostState.needs_reconcile
    assert "rate_limited_may_be_live" in p.error_reason


def test_35_connecttimeout_past_the_deadline_with_nothing_sent_stays_queued(tmp_path, monkeypatch):
    # Defect D1: never-established POST raises into `_publish_one`, which re-queues (error_kind=None).
    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = _cfg(tmp_path, monkeypatch)
    f = cfg.clips / "c1.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_clip(
            Clip(
                id="c1",
                parent_id="mom_1",
                path=str(f),
                state=ClipState.queued,
                media_url="https://media.zernio.com/m/v.mp4",
            )
        )
        led.add_post(
            Post(
                id="post_x",
                parent_id="c1",
                account="tk",
                account_id="acc_abc",
                platform=Platform.tiktok,
                caption="fire",
                state=PostState.queued,
                created_at=_BIRTH,
                scheduled_time="2020-01-01T00:00:00Z",
                public_url="dryrun://p1",
            )
        )
    rec = _Rec(requests.exceptions.ConnectTimeout("blip"))
    monkeypatch.setattr(zernio.requests, "post", rec)
    run_mod._publish_one(cfg, "post_x", "zernio")
    p = Ledger.load(cfg).posts["post_x"]
    assert p.state is PostState.queued
    assert p.error_kind is None
    assert (p.error_reason or "").startswith("publish deferred:")
    assert not is_real_submission_id(p.submission_id)


def test_36_the_budget_is_driven_by_monotonic_not_the_wall_clock(monkeypatch):
    # An NTP correction / DST step must neither extend nor collapse the budget. Pin the formula exactly to
    # time.monotonic(): every boundary below is predicted by monotonic ALONE, so no wall-clock reading can
    # be participating. (Patching time.time globally to prove the negative would also patch it for pytest's
    # own internals — a spurious-failure trap, and the negative is already implied by these exact boundaries.)
    clock = _Clock(0.0)
    monkeypatch.setattr(zernio.time, "monotonic", clock)
    assert zernio._fits_deadline(0.0, _RETRY_DEADLINE_S - 0.1) is True
    assert zernio._fits_deadline(0.0, _RETRY_DEADLINE_S) is False  # boundary is exclusive
    clock.advance(100.0)
    assert zernio._fits_deadline(0.0, _RETRY_DEADLINE_S - 100.1) is True
    assert zernio._fits_deadline(0.0, _RETRY_DEADLINE_S - 100.0) is False
    clock.advance(_RETRY_DEADLINE_S)
    assert zernio._fits_deadline(0.0, 0.0) is False  # spent: no wait is small enough


def test_37_total_elapsed_never_exceeds_the_retry_deadline(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    clock = _clocked(monkeypatch, start=0.0)
    rec = _Rec(_R(429, headers={"Retry-After": "100"}))  # every attempt 429s
    _publish(cfg, _post(), rec, monkeypatch)
    assert clock.t < _RETRY_DEADLINE_S


def test_38_the_deadline_is_strictly_inside_the_idempotency_window():
    # If the budget reached the window, the last retry would land exactly where the key stops being honoured.
    assert _RETRY_DEADLINE_S < _IDEMPOTENCY_WINDOW_S


def test_38b_retry_after_header_parsing(tmp_path, monkeypatch):
    assert _retry_after_s(_R(429, headers={"Retry-After": "12"})) == 12.0
    assert _retry_after_s(_R(429, headers={"Retry-After": "-5"})) == 0.0
    assert _retry_after_s(_R(429)) is None
    assert (
        _retry_after_s(_R(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})) is None
    )  # HTTP-date -> backoff


# ============================ CANDIDATE FIELD (§5) — tests 39-48 ============================


def test_39_candidate_round_trips_through_the_ledger(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    p = _post()
    p.reconcile_candidate_id = "z_other"
    led = _led(cfg, p)
    led.save()
    assert Ledger.load(cfg).posts[p.id].reconcile_candidate_id == "z_other"


def test_40_candidate_is_in_the_network_finalize_field_set():
    # Without this the poster's write on the throwaway network ledger is DISCARDED at finalize.
    assert "reconcile_candidate_id" in run_mod._NET_POST_FIELDS


def test_41_an_old_row_without_the_key_loads_as_none(tmp_path, monkeypatch):
    _cfg(tmp_path, monkeypatch)
    p = Post(
        id="p_old",
        parent_id="c1",
        account="tk",
        account_id="a1",
        platform=Platform.tiktok,
        caption="x",
        state=PostState.needs_reconcile,
    )
    assert p.reconcile_candidate_id is None


def test_42_schema_version_is_unchanged():
    # Additive Optional[str]=None: no migration, no bump (precedent: media_id / product_type).
    from fanops.ledger import SCHEMA_VERSION

    assert SCHEMA_VERSION == 12


def test_43_extra_ignore_forward_compat_is_unbroken():
    # extra="ignore" is deliberate, pinned forward-compat: an OLDER binary drops this new key rather than
    # crashing. That is the documented downgrade cost — and why the candidate is mirrored into error_reason.
    p = Post(
        id="p1",
        parent_id="c1",
        account="tk",
        account_id="a1",
        platform=Platform.tiktok,
        caption="x",
        state=PostState.needs_reconcile,
        some_future_key="v",
    )
    assert not hasattr(p, "some_future_key")


def test_44_reconcile_never_polls_the_candidate(tmp_path, monkeypatch):
    # NEGATIVE CONTROL for the §5 verdict. _RECONCILABLE deliberately INCLUDES needs_reconcile, so a
    # candidate used as a poll key would be polled every pass.
    cfg = _cfg(tmp_path, monkeypatch)
    from fanops import reconcile as rec_mod

    p = _post().model_copy(update={"state": PostState.needs_reconcile})
    p.submission_id = "fanops_token"
    p.reconcile_candidate_id = "z_other"
    led = _led(cfg, p)
    asked = []

    def _poll(sid):
        asked.append(sid)
        return {"status": "pending"}

    rec_mod.reconcile_posts(led, cfg, get_status=_poll)
    assert "z_other" not in asked, "reconcile polled the unproven candidate"


def test_45_reconcile_never_promotes_from_the_candidate(tmp_path, monkeypatch):
    # The misattribution this design exists to prevent: poll the candidate, find it live (of course it is —
    # that is WHY Zernio rejected us as a duplicate) and stamp OUR row `published` with ANOTHER post's
    # permalink. Here the candidate polls `published`; the post's own id does not.
    cfg = _cfg(tmp_path, monkeypatch)
    from fanops import reconcile as rec_mod

    p = _post().model_copy(update={"state": PostState.needs_reconcile})
    p.submission_id = "fanops_token"
    p.reconcile_candidate_id = "z_other"
    led = _led(cfg, p)

    def _poll(sid):
        if sid == "z_other":
            return {"status": "published", "publicUrl": "https://tiktok.com/@x/video/999"}
        return {"status": "pending"}

    out = rec_mod.reconcile_posts(led, cfg, get_status=_poll)
    after = out.posts[p.id]
    assert after.state is not PostState.published
    assert after.public_url != "https://tiktok.com/@x/video/999"


def test_45b_a_failed_poll_never_downgrades_a_candidate_bearing_row(tmp_path, monkeypatch):
    # CodeRabbit MAJOR (PR #696), valid: a `failed` poll of THIS row's OWN submission_id does not disprove
    # the 409 candidate — they name DIFFERENT objects, and we never polled the candidate. Downgrading to
    # `failed` makes the row RE-QUEUEABLE and licences a re-POST while a possibly-live duplicate stands.
    cfg = _cfg(tmp_path, monkeypatch)
    from fanops import reconcile as rec_mod

    p = _post().model_copy(update={"state": PostState.needs_reconcile})
    p.submission_id = "z_mine"
    p.reconcile_candidate_id = "z_other"
    out = rec_mod.reconcile_posts(
        _led(cfg, p), cfg, get_status=lambda sid: {"status": "failed", "errorMessage": "rejected upstream"}
    )
    after = out.posts[p.id]
    assert after.state is PostState.needs_reconcile, "a candidate-bearing row must never become re-queueable"
    assert after.reconcile_candidate_id == "z_other"  # preserved
    assert after.submission_id == "z_mine"  # never overwritten by the candidate
    assert "candidate=z_other" in after.error_reason and "UNVERIFIED" in after.error_reason


def test_45c_a_held_candidate_row_is_not_selected_by_the_transient_requeue(tmp_path, monkeypatch):
    # The whole point of holding needs_reconcile: _requeue_transient_failed_for_daemon reads
    # posts_in_state(failed) ONLY, so a held row can never be auto-re-POSTed.
    cfg = _cfg(tmp_path, monkeypatch)
    from fanops import reconcile as rec_mod

    p = _post().model_copy(update={"state": PostState.needs_reconcile})
    p.submission_id = "z_mine"
    p.reconcile_candidate_id = "z_other"
    out = rec_mod.reconcile_posts(
        _led(cfg, p), cfg, get_status=lambda sid: {"status": "failed", "errorMessage": "read timed out"}
    )
    out.save()
    assert publish_requeue._requeue_transient_failed_for_daemon(cfg) == 0
    after = Ledger.load(cfg).posts[p.id]
    assert after.state is PostState.needs_reconcile
    # Holding the row out of `failed` (no error_kind) is what makes prose harmless under MOL-781.
    assert after.error_kind is None
    assert is_transient_failure(after) is False


def test_45d_a_failed_poll_without_a_candidate_still_fails_ordinarily(tmp_path, monkeypatch):
    # TikTok vendor-failed poll, no candidate: remint door. The v2 GET /posts/{id} answers the Post at the root,
    # each leg's failure in platforms[].error.message.
    cfg = _cfg(tmp_path, monkeypatch)
    from types import SimpleNamespace

    from fanops import reconcile as rec_mod

    p = _post().model_copy(update={"state": PostState.needs_reconcile})
    p.submission_id = "z_mine"  # no reconcile_candidate_id
    capacity = "TikTok direct posting is at capacity right now."
    body = {
        "id": "z_mine",
        "status": "failed",
        "platforms": [{"platform": "tiktok", "status": "failed", "error": {"message": capacity}}],
    }
    monkeypatch.setattr(
        "fanops.post.metrics.zernio_read.requests.get",
        lambda *a, **k: SimpleNamespace(status_code=200, text="{}", json=lambda: body),
    )
    out = rec_mod.reconcile_posts(_led(cfg, p), cfg)
    after = out.posts[p.id]
    assert after.state is PostState.failed
    assert after.error_kind is ErrorKind.transient
    assert after.submission_id is None
    assert capacity in after.error_reason
    assert after.reconcile_candidate_id is None


def test_46_candidate_is_mirrored_into_error_reason(tmp_path, monkeypatch):
    # extra="ignore" means an older binary drops the field; the mirror is then the only surviving copy.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(409, _dup({"existingPostId": "z_other"}))), monkeypatch)
    assert "candidate=z_other" in p.error_reason


def test_47_reconcile_clears_the_candidate_on_an_explicit_identity_decision(tmp_path, monkeypatch):
    # Resolved on THIS row's own submission_id + the platform liveness gate — evidence that never touched the
    # candidate. Spent evidence must not outlive the ambiguity it described.
    cfg = _cfg(tmp_path, monkeypatch)
    from types import SimpleNamespace

    from fanops import reconcile as rec_mod

    monkeypatch.setattr(
        "fanops.post.metrics.zernio_read.requests.get",
        lambda *a, **k: SimpleNamespace(status_code=200, text="{}", json=lambda: {"author_unique_id": "x"}),
    )
    p = _post().model_copy(update={"state": PostState.needs_reconcile})
    p.submission_id = "z_real"
    p.reconcile_candidate_id = "z_other"
    led = _led(cfg, p)
    out = rec_mod.reconcile_posts(
        led,
        cfg,
        get_status=lambda sid: {
            "status": "published",
            "publicUrl": "https://www.tiktok.com/@x/video/1",
            "postSubmissionId": "z_real",
            "tiktokUsername": "x",
        },
    )
    after = out.posts[p.id]
    assert after.state is PostState.published
    assert after.reconcile_candidate_id is None


def test_48_ui_renders_the_candidate_distinctly_from_the_submission_id(tmp_path, monkeypatch):
    # "submission_id" means "the backend id OF this post"; a candidate means "a record the backend holds that
    # MIGHT be this post". The UI must not let the two read alike.
    cfg = _cfg(tmp_path, monkeypatch)
    from fanops.studio.views_schedule import inflight_watch

    p = _post().model_copy(update={"state": PostState.needs_reconcile})
    p.submission_id = "fanops_token"
    p.reconcile_candidate_id = "z_other"
    row = inflight_watch(_led(cfg, p), cfg)[0]
    assert row.reconcile_candidate_id == "z_other"
    assert row.submission_id == "fanops_token"
    tpl = Path(__file__).resolve().parents[1] / "src/fanops/studio/templates/_reconcile_strip.html"
    body = tpl.read_text()
    assert "reconcile_candidate_id" in body and "unverified" in body.lower()
    css = Path(__file__).resolve().parents[1] / "src/fanops/studio/static/studio.css"
    assert ".reconcile-candidate" in css.read_text()


# ============================ PRESERVED — tests 49-61 ============================


def test_49_401_raises_zernio_auth_error_and_halts(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    monkeypatch.setattr(zernio.requests, "post", _Rec(_R(401, {})))
    p = _post()
    led = _led(cfg, p)
    with pytest.raises(ZernioAuthError):
        ZernioPoster(cfg).publish(led, p.id)


def test_50_5xx_parks_needs_reconcile(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(503, {})), monkeypatch)
    assert p.state is PostState.needs_reconcile and "http_5xx" in p.error_reason


def test_51_other_4xx_fails_with_the_body_withheld(tmp_path, monkeypatch):
    # Body withheld; typed kind is bad_payload so prose cannot flip the row into a transient re-queue.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(400, {"error": "read timed out upstream (503)"})), monkeypatch)
    assert p.state is PostState.failed
    assert "read timed out" not in p.error_reason
    assert p.error_kind is ErrorKind.bad_payload
    assert is_transient_failure(p) is False


def test_207_parks_needs_reconcile_not_failed(tmp_path, monkeypatch):
    # v2 has no 207 (v1's Multi-Status): a 2xx without the Post's id may still have landed — park, never `failed`
    # (re-queueable).
    cfg = _cfg(tmp_path, monkeypatch)
    p = _publish(cfg, _post(), _Rec(_R(207, {"partial": "SENTINEL-BODY"})), monkeypatch)
    assert p.state is PostState.needs_reconcile
    assert p.state is not PostState.failed
    assert "success_no_id" in p.error_reason
    assert "SENTINEL-BODY" not in (p.error_reason or "")
    assert p.error_kind is None
    assert is_transient_failure(p) is False


def test_52_connecttimeout_is_retried(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(requests.exceptions.ConnectTimeout("blip"), _R(202, {"id": "z1"}))
    p = _publish(cfg, _post(), rec, monkeypatch)
    assert len(rec.calls) == 2 and p.state is PostState.submitted
    assert rec.rids[0] == rec.rids[1]


def test_52b_readtimeout_is_retried_as_idempotent_replay(tmp_path, monkeypatch):
    # Same Idempotency-Key: a ReadTimeout retry is a replay, not a second create. Parking on the first
    # timeout left TikTok posts in needs_reconcile with a fanops_ token Zernio GET 400s on.
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(requests.exceptions.ReadTimeout("blip"), _R(202, {"id": "z1"}))
    p = _publish(cfg, _post(), rec, monkeypatch)
    assert len(rec.calls) == 2 and p.state is PostState.submitted
    assert rec.rids[0] == rec.rids[1]


def test_53_other_request_exception_parks_needs_reconcile(tmp_path, monkeypatch):
    # The body may have landed (the response, not the request, was lost) — never `failed`.
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(requests.exceptions.ConnectionError("reset"))
    p = _publish(cfg, _post(), rec, monkeypatch)
    assert p.state is PostState.needs_reconcile
    assert len(rec.calls) == 1, "re-POSTed after a possible landing"


def test_53b_transport_error_text_is_redacted(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(requests.exceptions.ConnectionError("boom with key sk_test in it"))
    p = _publish(cfg, _post(), rec, monkeypatch)
    assert "sk_test" not in (p.error_reason or "")


def test_54_claim_still_refuses_a_post_carrying_a_real_submission_id(tmp_path, monkeypatch):
    # The never-re-POST invariant is NOT replaced by idempotency: the key is honoured for 24 h only, and a key
    # reused with a changed body (a recaption) answers 422 — so the queued-only claim still carries CROSS-PASS safety.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _post().model_copy(update={"state": PostState.queued})
    p.submission_id = "z_real"
    led = _led(cfg, p)
    led.save()
    rec = _Rec(_R(202, {"id": "z2"}))
    monkeypatch.setattr(zernio.requests, "post", rec)
    assert run_mod._publish_one(cfg, p.id, "zernio", account_id="acc_abc") is None
    assert rec.calls == []
    assert Ledger.load(cfg).posts[p.id].state is PostState.queued


def test_55_needs_reconcile_is_never_downgraded_to_failed(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    for body, code in ((_dup({"existingPostId": "z"}), 409), ({}, 503)):
        p = _publish(cfg, _post(), _Rec(_R(code, body)), monkeypatch)
        assert p.state is PostState.needs_reconcile


def test_56_daemon_requeue_ignores_needs_reconcile(tmp_path, monkeypatch):
    # `failed` is re-queueable; needs_reconcile must never be. A 409 landing in failed would be a licence to
    # re-post a duplicate — R-3's actual consequence.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _post().model_copy(update={"state": PostState.needs_reconcile})
    p.error_reason = "zernio duplicate_content_409: candidate=z_other ..."
    led = _led(cfg, p)
    led.save()
    publish_requeue._requeue_transient_failed_for_daemon(cfg)
    assert Ledger.load(cfg).posts[p.id].state is PostState.needs_reconcile


def test_57_the_four_burned_failed_records_need_no_migration(tmp_path, monkeypatch):
    # A `failed` row written before this change loads with reconcile_candidate_id=None and is untouched by it.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _post().model_copy(update={"state": PostState.failed})
    p.error_reason = "zernio upload failed (405)"
    led = _led(cfg, p)
    led.save()
    after = Ledger.load(cfg).posts[p.id]
    assert after.state is PostState.failed and after.reconcile_candidate_id is None
    assert after.error_reason == "zernio upload failed (405)"


def test_58_no_api_key_reaches_the_error_reason(tmp_path, monkeypatch):
    # A 4xx/5xx debug or WAF page can reflect the presented key. Withholding the body is what stops it here.
    cfg = _cfg(tmp_path, monkeypatch)
    for r in (
        _R(400, {"debug": "presented key sk_test"}),
        _R(503, {"debug": "sk_test"}),
        _R(409, {"message": "dup; key sk_test"}),
    ):
        p = _publish(cfg, _post(), _Rec(r), monkeypatch)
        assert "sk_test" not in (p.error_reason or "")


def test_59_the_poster_protocol_signature_is_unchanged():
    # D7 NEGATIVE CONTROL. The typed result is PRIVATE to the Zernio backend and must never cross the shared
    # protocol — an unrelated backend does not pay for a Zernio contract quirk.
    sig = inspect.signature(Poster.publish)
    assert list(sig.parameters) == ["self", "led", "post_id"]
    assert inspect.signature(ZernioPoster.publish).return_annotation == sig.return_annotation


def test_61_dryrun_does_not_know_about_the_zernio_outcome_types():
    src = Path(inspect.getfile(__import__("fanops.post.dryrun", fromlist=["x"]))).read_text()
    assert "zernio_outcome" not in src and "ReconciliationRequired" not in src
    from fanops.post.dryrun import DryRunPoster

    assert list(inspect.signature(DryRunPoster.publish).parameters) == ["self", "led", "post_id"]


# ============================ OUTCOME MAPPING (§4/§9) ============================


def test_created_and_replay_take_the_identical_ledger_state(tmp_path, monkeypatch):
    # A lost response retried with the same key is answered with the first Post again: the same id, the same
    # `submitted` — a recovered publish is never a lesser outcome than the create it recovered, nor a second post.
    cfg = _cfg(tmp_path, monkeypatch)
    rec = _Rec(requests.exceptions.ReadTimeout("response lost"), _R(202, {"id": "z1"}))
    a = _publish(cfg, _post(pid="pa"), _Rec(_R(202, {"id": "z1"})), monkeypatch)
    b = _publish(cfg, _post(pid="pb"), rec, monkeypatch)
    assert rec.rids[0] == rec.rids[1]
    assert (a.state, a.submission_id) == (b.state, b.submission_id) == (PostState.submitted, "z1")
    assert a.reconcile_candidate_id is b.reconcile_candidate_id is None


def test_outcome_types_are_immutable_values():
    for t, field in (
        (Created("a"), "post_id"),
        (ReconciliationRequired("r", "e"), "reason"),
        (TerminalFailure("r", "e"), "reason"),
    ):
        with pytest.raises(FrozenInstanceError):
            setattr(t, field, "mutated")  # frozen: a result is evidence, not a scratchpad


def test_reconciliation_required_defaults_to_no_candidate():
    assert ReconciliationRequired("r", "e").candidate_post_id is None


def test_extract_409_candidate_shapes():
    assert _extract_409_candidate(_dup({"existingPostId": "z"})) == "z"
    for bad in (
        {},
        _dup(None),
        _dup({"existingPostId": ""}),
        _dup({"existingPostId": 7}),
        "nope",
        None,
        {"details": {"existingPostId": "z"}},
    ):  # v1's top-level details: not the v2 envelope
        assert _extract_409_candidate(bad) is None


def test_max_retries_is_bounded():
    assert 1 < _MAX_RETRIES <= 6


# ============================ A VENDOR-FAILED CREATE BURNS ITS KEY ============================
# post_14b4798f1a83, 2026-12-21: sent 14:25Z, TikTok failed it 14:37Z ("potential spam content"), reconcile marked it
# failed/transient and the daemon re-queued it. The re-send (~15:29Z) derived the SAME key while the claim had
# recomposed its content, so Zernio answered 422 idempotency_key_reused and it parked needs_reconcile for good.


def _vendor_failed(sid):
    return {"status": "failed", "errorMessage": "potential spam content"}


def test_vf_a_generation_zero_key_is_the_key_every_in_flight_post_already_derives():
    # PERMANENT: a key that changes under an in-flight post re-opens the double-post hole, so a post no vendor has
    # failed keeps the five-element name byte for byte.
    p = _post()
    assert p.send_generation == 0
    assert _request_id(p) == str(
        uuid.uuid5(
            _ZERNIO_REQ_NS,
            json.dumps(
                ["1", p.id, p.created_at, p.platform.value, p.account_id], ensure_ascii=False, separators=(",", ":")
            ),
        )
    )


@pytest.mark.parametrize("platform", [Platform.tiktok, Platform.instagram])
def test_vf_a_vendor_failed_create_burns_its_key(tmp_path, monkeypatch, platform):
    cfg = _cfg(tmp_path, monkeypatch)
    from fanops import reconcile as rec_mod

    p = _post(platform=platform).model_copy(update={"state": PostState.needs_reconcile})
    p.submission_id = "z_mine"
    before = _request_id(p)
    after = rec_mod.reconcile_posts(_led(cfg, p), cfg, get_status=_vendor_failed).posts[p.id]
    assert after.state is PostState.failed
    assert after.send_generation == 1
    assert after.created_at == p.created_at  # the same incarnation: a new create, not a remint
    assert _request_id(after) != before


def test_vf_a_held_candidate_row_keeps_its_generation(tmp_path, monkeypatch):
    # The candidate hold parks needs_reconcile, which is never re-sent: only the `failed` write moves the generation.
    cfg = _cfg(tmp_path, monkeypatch)
    from fanops import reconcile as rec_mod

    p = _post().model_copy(update={"state": PostState.needs_reconcile, "send_generation": 1})
    p.submission_id = "z_mine"
    p.reconcile_candidate_id = "z_other"
    after = rec_mod.reconcile_posts(_led(cfg, p), cfg, get_status=_vendor_failed).posts[p.id]
    assert after.state is PostState.needs_reconcile
    assert after.send_generation == 1


def test_vf_the_daemon_requeue_stops_after_three_vendor_failed_creates(tmp_path, monkeypatch):
    # A re-send now reaches the platform again, so the automatic retries are bounded; the operator owns the rest.
    cfg = _cfg(tmp_path, monkeypatch)
    failed = _post().model_copy(
        update={
            "state": PostState.failed,
            "error_kind": ErrorKind.transient,
            "error_reason": "reconciled: poster reports failed (potential spam content)",
        }
    )
    led = Ledger.load(cfg)
    led.add_post(failed.model_copy(update={"id": "p_again", "send_generation": 1}))
    led.add_post(failed.model_copy(update={"id": "p_spent", "send_generation": 3}))
    led.save()
    assert publish_requeue._requeue_transient_failed_for_daemon(cfg) == 1
    after = Ledger.load(cfg).posts
    assert after["p_again"].state is PostState.queued
    assert after["p_spent"].state is PostState.failed and is_transient_failure(after["p_spent"])


def test_vf_the_resend_after_a_vendor_failure_is_a_new_create(tmp_path, monkeypatch):
    # The incident end to end: create, vendor `failed`, daemon re-queue, re-send. The claim, the requeue and the
    # finalize must all carry the generation, or the re-send replays the dead create's key.
    cfg = _cfg(tmp_path, monkeypatch)
    from fanops import reconcile as rec_mod

    p = _post().model_copy(update={"state": PostState.queued, "public_url": None})  # no permalink at create: parks
    _led(cfg, p).save()
    rec = _Rec(_R(202, {"id": "z_first"}), _R(202, {"id": "z_second"}))
    monkeypatch.setattr(zernio.requests, "post", rec)
    run_mod._publish_one(cfg, p.id, "zernio", account_id="acc_abc")
    rec_mod.reconcile_posts(Ledger.load(cfg), cfg, get_status=_vendor_failed).save()
    assert publish_requeue._requeue_transient_failed_for_daemon(cfg) == 1
    run_mod._publish_one(cfg, p.id, "zernio", account_id="acc_abc")
    after = Ledger.load(cfg).posts[p.id]
    assert after.send_generation == 1 and after.submission_id == "z_second"
    assert rec.rids == [_request_id(p), _request_id(after)] and rec.rids[0] != rec.rids[1]


# ============================ A 422 idempotency_key_reused BURNS ITS KEY ============================
# The same day: rows the vendor failed were re-queued at generation 0, so their re-send answered 422
# idempotency_key_reused and parked needs_reconcile with no submission id, which reconcile skips: nothing ever sent
# them again. The 422 created nothing and burnt the key, so the next send is a new create under a new key, and the
# rows already parked on it are re-armed.

_OLD_PARK = (
    "zernio idempotency_key_reused: 422: this post's Idempotency-Key was used with a different body "
    "within 24 h — a post may exist; reconcile by hand"
)


def _key_reused():
    return _R(422, {"error": {"code": "idempotency_key_reused"}})


def _logged(cfg, outcome):
    recs = [json.loads(ln) for ln in cfg.log_path.read_text().splitlines() if ln.strip()]
    return [r for r in recs if r["outcome"] == outcome]


def test_kb_a_422_key_reused_fails_transient_at_the_next_generation(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    p = _post()
    after = _publish(cfg, p, _Rec(_key_reused()), monkeypatch)
    assert after.state is PostState.failed and after.error_kind is ErrorKind.transient
    assert after.send_generation == 1 and is_transient_failure(after)
    assert _request_id(after) != _request_id(p)
    assert [
        (r["stage"], r["unit_id"], r["account"], r["platform"], r["send_generation"]) for r in _logged(cfg, "key_burnt")
    ] == [("publish", p.id, "tk", "tiktok", "1")]


def test_kb_the_burnt_generation_reaches_the_ledger_and_the_resend_is_a_new_create(tmp_path, monkeypatch):
    # The publish runs on an unlocked copy and the finalize merges only _NET_POST_FIELDS: the bump rides them, or
    # the row is re-queued at the dead generation and answers 422 again.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _post().model_copy(update={"state": PostState.queued})  # a vendor-failed row re-queued at generation 0
    _led(cfg, p).save()
    rec = _Rec(_key_reused(), _R(202, {"id": "z_new"}))
    monkeypatch.setattr(zernio.requests, "post", rec)
    assert run_mod._publish_one(cfg, p.id, "zernio", account_id="acc_abc") == PostState.failed.value
    burnt = Ledger.load(cfg).posts[p.id]
    assert burnt.state is PostState.failed and burnt.error_kind is ErrorKind.transient and burnt.send_generation == 1
    assert publish_requeue._requeue_transient_failed_for_daemon(cfg) == 1
    run_mod._publish_one(cfg, p.id, "zernio", account_id="acc_abc")
    after = Ledger.load(cfg).posts[p.id]
    assert after.submission_id == "z_new" and after.send_generation == 1
    assert rec.rids == [_request_id(p), _request_id(burnt)] and rec.rids[0] != rec.rids[1]


def test_kb_a_row_parked_on_the_422_is_rearmed_as_a_new_create(tmp_path, monkeypatch):
    # post_018cfa09e67d and its siblings, parked on the 422 with no submission id. NEGATIVE CONTROL: a 429 park may
    # be live and stays parked.
    cfg = _cfg(tmp_path, monkeypatch)
    from fanops import reconcile as rec_mod

    led = Ledger.load(cfg)
    led.add_post(_post().model_copy(update={"state": PostState.needs_reconcile, "error_reason": _OLD_PARK}))
    led.add_post(
        _post(pid="post_429").model_copy(
            update={
                "state": PostState.needs_reconcile,
                "error_reason": "zernio rate_limited_may_be_live: 429 and the retry budget (40s) is spent — the create "
                "may already have landed; body withheld",
            }
        )
    )
    rec_mod.reconcile_posts(led, cfg, get_status=lambda sid: {}).save()
    after = Ledger.load(cfg).posts
    burnt = after["post_x"]
    assert burnt.state is PostState.failed and burnt.error_kind is ErrorKind.transient and burnt.send_generation == 1
    assert burnt.error_reason == "reconciled: idempotency key burnt (422 idempotency_key_reused)"
    assert after["post_429"].state is PostState.needs_reconcile and after["post_429"].send_generation == 0
    assert [(r["stage"], r["unit_id"], r["send_generation"]) for r in _logged(cfg, "rearmed_burnt_key")] == [
        ("reconcile", "post_x", "1")
    ]
    assert publish_requeue._requeue_transient_failed_for_daemon(cfg) == 1
    assert Ledger.load(cfg).posts["post_x"].state is PostState.queued


def test_kb_the_daemon_reconcile_pass_rearms_with_nothing_else_to_read(tmp_path, monkeypatch):
    # reconcile_due never calls reconcile_posts when no row has a submission id: the re-arm runs on that branch too.
    cfg = _cfg(tmp_path, monkeypatch)
    from fanops import reconcile as rec_mod

    _led(cfg, _post().model_copy(update={"state": PostState.needs_reconcile, "error_reason": _OLD_PARK})).save()
    assert rec_mod.reconcile_due(cfg)["needs_reconcile"] == 0
    after = Ledger.load(cfg).posts["post_x"]
    assert after.state is PostState.failed and after.send_generation == 1


# ============================ EVERY PARK IS LOGGED ============================


def test_a_park_writes_one_run_log_line_naming_its_kind(tmp_path, monkeypatch):
    # The 7 needs_reconcile parks of 2026-12-21 left no run.log line: their kind lived only in error_reason.
    cfg = _cfg(tmp_path, monkeypatch)
    p = _post().model_copy(update={"state": PostState.queued})
    _led(cfg, p).save()
    monkeypatch.setattr(zernio.requests, "post", _Rec(_R(503, {})))
    assert run_mod._publish_one(cfg, p.id, "zernio", account_id="acc_abc") == PostState.needs_reconcile.value
    assert [
        (r["stage"], r["unit_id"], r["reason"], r["account"], r["platform"])
        for r in _logged(cfg, "parked_needs_reconcile")
    ] == [("publish", p.id, "http_5xx", "tk", "tiktok")]
