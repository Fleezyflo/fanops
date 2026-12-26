"""Zernio poster backend — a HOSTED scheduler. Zernio holds each platform's app review and OAuth (Instagram,
TikTok), so the operator connects accounts in Zernio's dashboard and FanOps needs only an API key plus
the resulting account ids. Asymmetric-retry safety: a refused login took nothing, so its post goes back to the queue
(ZernioAuthError); a 5xx / network drop after the body was sent parks needs_reconcile rather than re-POST a possible live
post.

REST contract: Zernio API v2 (OpenAPI `Zernio API v2` 2.20261219.172856, base https://api.zernio.com/v2,
docs/design/zernio-switchover.md). Authorization: Bearer <sk_…>.
  · Media (zernio_upload_media): POST /media/uploads {filename, contentType, size} -> {id, uploadUrl, url}; PUT the
    bytes to uploadUrl (no Authorization); POST /media/uploads/{id}/complete; `url` goes in mediaItems[].
  · Create: POST /posts {content, publishNow:true, platforms:[{platform, accountId, platformOptions}],
    mediaItems:[{type, url}]}. A post due now answers 202 with the Post: publishing is a job, and the post's legs
    carry the outcome later (GET /posts/{id}), so a fresh publish stays submitted until reconcile reads it.
  · GET /accounts -> {data:[{id, platform, username, followersCount}], pagination:{nextCursor, hasMore}}.
publishNow:true because FanOps already gated the schedule (a post sits `queued` until due, then publish_due fires).
accounts.json integrations[platform] carries the Zernio account id.

IDEMPOTENCY (report 11; v2 since 2026-12-20):
  · Every POST /posts carries `Idempotency-Key` = _request_id(post): uuid5(_ZERNIO_REQ_NS, _request_name(post)) where
    the name is the CANONICAL JSON array `json.dumps([ver, post.id, created_at, platform, account_id],
    ensure_ascii=False, separators=(",", ":"))`, plus `send_generation` once it is > 0 — NOT a delimiter join, which
    would ALIAS (["a|b","c"] and ["a","b|c"] flatten identically). STABLE per record INCARNATION x platform x RESOLVED
    Zernio account x send generation, so every retry of one create reuses it. NOT post.id alone: crosspost POPS a
    failed/rejected record and REMINTS it under the IDENTICAL post.id with a fresh created_at, and run.py refreshes
    account_id at publish (report 11 §8).
  · Zernio keeps a key 24 h. The same key and body answers the first answer again -> the same post id -> the same
    `submitted` as a first create. A key still in flight answers 409 `idempotency_conflict`: retried inside the
    deadline, like a 429.
  · A BURNT key moves the post to its next Post.send_generation, so the next send is a NEW create under a NEW key.
    Two facts burn a key: the vendor CONFIRMS its create failed (reconcile's `failed` write bumps it), or Zernio
    answers 422 `idempotency_key_reused` (the key was sent before with a DIFFERENT body, such as the claim's
    recomposed content, and this request created nothing): a transient TerminalFailure, and publish bumps it in
    the same write. Fan accounts repost freely, so a post that may exist under the old key holds nothing back.
    A row parked on that 422 before it was a verdict is re-armed by reconcile (`_rearm_burnt_keys`). Generation 0
    appends nothing: no in-flight post's key changes.
  · Retries are bounded by _RETRY_DEADLINE_S on cfg.host.monotonic(): past it we never send again — we classify by
    whether anything may have landed.
  · A 409 `duplicate_content` (Zernio's 24 h content check) -> ReconciliationRequired + reconcile_candidate_id
    (EVIDENCE ONLY, never a submission_id). Every 409 parks; NEVER `failed`: Zernio is a SCHEDULER, so a 409 proves
    only that Zernio holds a MATCHING record — not platform publication, not ownership, not completion (report 11 §3).
  · No request identity => NO network call. A fabricated discriminator would make two incarnations share one key —
    the exact collision the formula exists to prevent (report 11 §8.4).
  · The **queued-only claim check** + never downgrading **needs_reconcile** still carry CROSS-PASS safety and are
    not replaced: the key closes the WITHIN-attempt hole; the claim invariant closes the CROSS-pass hole. Both are
    required."""

from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import requests

from fanops.config import Config
from fanops.errors import ErrorKind, ZernioApiError, ZernioAuthError, error_kind_for_http_status, redact, scrub_signed
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import PostState
from fanops.post.compress import maybe_shrink_for_cap
from fanops.post.publish_errors import _is_never_sent_transport, channel_of
from fanops.post.zernio_outcome import Created, ReconciliationRequired, TerminalFailure, ZernioCreateResult
from fanops.text import safe_public_url

# What a Zernio read raises: a refused login, any other refusal, or no answer at all.
ZERNIO_ERRORS = (ZernioAuthError, ZernioApiError, requests.exceptions.RequestException)
# Zernio's codes for a refused login, whatever their status (docs.zernio.com/v2/errors, Dec 2026). The first stop everything
# behind the key, and each has its repair; the others stop the one account a request names. None of them creates anything.
_KEY_REPAIR = {
    "invalid_credentials": "check ZERNIO_API_KEY",
    "insufficient_permissions": "check the permissions of ZERNIO_API_KEY",
    "payment_required": "settle the payment in Zernio",
    "insufficient_balance": "settle the payment in Zernio",
    "usage_limit_reached": "settle the payment in Zernio",
    "account_deletion_scheduled": "cancel the deletion in Zernio",
    "workspace_deletion_scheduled": "cancel the deletion in Zernio",
}
_ACCOUNT_CODES = {
    "reconnect_required",
    "account_restricted",
    "account_parked",
    "account_disconnected",
    "account_not_found",
    "account_read_only",
    "account_notification_only",
    "account_not_enabled_for_posting",
}


def _error_kind_for_terminal(result: TerminalFailure) -> ErrorKind:
    """Stamp ErrorKind from a TerminalFailure.reason at the sole mapping site (MOL-781)."""
    r = result.reason or ""
    if r.startswith("http_"):
        try:
            return error_kind_for_http_status(int(r.removeprefix("http_")))
        except ValueError:
            return ErrorKind.unknown
    if r == "missing_request_identity":
        return ErrorKind.bad_payload
    if r in ("connect_timeout", "idempotency_key_reused"):
        return ErrorKind.transient
    return ErrorKind.unknown


_log = logging.getLogger("fanops.post.zernio")
_MAX_RETRIES = 4
# Our retry budget per publish call, far inside the 24 h that Zernio keeps an Idempotency-Key (v2 createPost). Measured on time.monotonic() (immune to a wall-clock
# step / NTP correction / DST) and checked BEFORE each sleep so the next SEND — not the sleep — lands inside it.
_RETRY_DEADLINE_S = 240.0
_CREATE_TIMEOUT = (30, 300)  # connect, read — read matches media PUT
# PERMANENT constants. Changing either silently re-opens the double-post hole for every in-flight post
# (a retry would derive a DIFFERENT key than the send it is retrying, so Zernio would create a second post
# instead of replaying the first). Chosen once, 2026-07-17. Never regenerate, never "clean up".
_ZERNIO_REQ_NS = uuid.UUID("09105245-a8e0-4d28-ba02-c85ebab84cb3")
_REQ_NAME_V = "1"  # formula version — bump ONLY with a migration story for in-flight posts
_ACCOUNT_PAGES = 10  # GET /accounts pages of 100: a bound, never reached by a real workspace


class ZernioAccount(NamedTuple):
    """One connected Zernio account from GET /accounts. `id` (the doc's `_id`) is what accounts.json's
    per-platform integrations[platform] carries for a zernio surface. A typed row, not a bare dict."""

    id: str
    name: str
    platform: str


def _base(cfg: Config) -> str:
    return cfg.settings.ZERNIO_API_URL


def _key(cfg: Config) -> str:
    k = cfg.settings.ZERNIO_API_KEY
    if not k:
        raise ZernioAuthError("ZERNIO_API_KEY missing — cannot use the Zernio backend.")
    return k


def _request_id(post) -> str:
    """The Idempotency-Key for ONE create attempt: stable per (record incarnation x platform x RESOLVED Zernio
    account x send generation), so every retry of that attempt reuses it and Zernio replays rather than creating a
    second post.

    uuid5(ns, post.id) ALONE is INSUFFICIENT and was a false claim in report 11 Rev 2 (§0 D6): crosspost
    POPS a `failed`/`rejected` record and REMINTS it under the IDENTICAL post.id with a fresh created_at
    (crosspost.py `led.posts.pop(pid)` -> `add_post(Post(id=pid, ..., created_at=now))`), so one post.id
    denotes SEVERAL distinct create operations — a post.id-only name would hand a NEW incarnation the OLD
    incarnation's request identity, and Zernio would replay the old post instead of creating the new one.
    Hence the four-part name, and a fifth part once a create has failed:
      · post.id       — the logical surface (content-addressed clip x account x platform)
      · created_at    — the per-INCARNATION discriminator: written at BIRTH only, never mutated on an
                        existing record, and NOT in _NET_POST_FIELDS (so finalize cannot overwrite it).
                        The remint stamps a fresh one, which is exactly what makes a remint a new identity.
      · platform      — already hashed into post.id via surface_key(), so this is redundant-but-explicit:
                        the name stays correct if pid's derivation ever changes.
      · account_id    — the resolved Zernio account ACTUALLY receiving this request. A genuine addition:
                        post.id carries the HANDLE, not the Zernio integration id, and run.py refreshes
                        account_id at publish (a Go-Live remap) BEFORE poster.publish — the same field
                        build_zernio_payload reads, so the id and the payload's accountId cannot disagree.
      · send_generation — the per-CREATE discriminator, appended only once > 0. A key is burnt when the vendor
                        CONFIRMS its create failed (reconcile's `failed` write bumps it) or when Zernio answers
                        422 idempotency_key_reused to it (publish's key_burnt verdict bumps it), so the next
                        send is a new create under a new key.

    The caller MUST have passed _require_request_identity(post) first: this function never invents a
    missing component."""
    return str(uuid.uuid5(_ZERNIO_REQ_NS, _request_name(post)))


def _request_name(post) -> str:
    """The canonical UUIDv5 name — a JSON array with fixed separators, NOT a delimiter join.

    `"|".join(...)` was WRONG and is corrected here: a raw delimiter join ALIASES, because the delimiter
    can appear inside a component. `["a|b", "c"]` and `["a", "b|c"]` both flatten to `a|b|c` — two DIFFERENT
    identities collapsing onto ONE Idempotency-Key, which makes Zernio replay the wrong post. That is not
    theoretical: `account_id` is an operator-supplied Zernio integration id from accounts.json and is
    unconstrained, and `post.id` is only conventionally `post_<hex>`.

    JSON quotes and escapes every component, so the encoding is INJECTIVE: distinct tuples cannot produce
    the same name (a `"` or `|` inside a value is escaped/quoted, never confused with structure).
    `separators=(",", ":")` pins the bytes (no whitespace drift); `ensure_ascii=False` keeps Unicode literal,
    which `uuid.uuid5` then encodes as UTF-8 — deterministic either way, but fixed so it cannot drift.
    A list (not a dict) so ORDER is the schema and no key-sorting question exists.

    `send_generation` is appended ONLY when > 0 (a vendor-confirmed failed create burned the key before it). A
    generation-0 name is the five-element array byte for byte, so every key derived before the field existed —
    every in-flight post's — is unchanged, which is why `_REQ_NAME_V` stays "1"; and a six-element array never
    equals a five-element one."""
    name = [_REQ_NAME_V, post.id, post.created_at, post.platform.value, post.account_id]
    if post.send_generation > 0:
        name.append(post.send_generation)
    return json.dumps(name, ensure_ascii=False, separators=(",", ":"))


def _require_request_identity(post) -> TerminalFailure | None:
    """Refuse to POST when a request identity cannot be derived — returns TerminalFailure, or None to
    proceed. Called BEFORE the first send, so a refusal costs ZERO network calls (invariant I-10).

    Post.created_at is Optional[str] (models.py) — every row carries one in practice (all three mint sites
    stamp it; the v3 migration backfills any older row) but the TYPE permits None, and this design does not
    rest on an unenforced observation. Defaulting a missing component to "", to post.id, or to a fresh stamp
    is NOT an option: the first two make two different incarnations collide on ONE Idempotency-Key, the third
    makes every attempt unique and silently disables idempotency altogether. Failing loudly is the only
    correct behavior — the reason is precise, the operator sees it in Review, and the write stamps
    ErrorKind.bad_payload so the daemon never re-queues it as a blip (MOL-781)."""
    missing = [
        n
        for n, v in (
            ("created_at", post.created_at),
            ("account_id", post.account_id),
            ("platform", getattr(post.platform, "value", None)),
        )
        if not (v or "").strip()
    ]
    if missing:
        return TerminalFailure(
            "missing_request_identity", f"cannot derive Idempotency-Key: {','.join(missing)} absent — refusing to POST"
        )
    return None


def _parse_create_body(body) -> ZernioCreateResult:
    """Classify a 2xx create body — v2 answers the Post itself, 201 when it is not yet due and 202 when it is — into
    Created / ReconciliationRequired. NEVER returns TerminalFailure: a 2xx means Zernio accepted something, so "we
    can't read it" is ambiguous, never provably-not-accepted; it parks for reconcile (over-parking is free: a
    needs_reconcile post is structurally never re-POSTed; under-parking double-posts). A replay of the same key and
    body answers the first answer again, so it reads as the same Created."""
    if not isinstance(body, dict):
        return ReconciliationRequired("success_no_id", "2xx body is not an object (body withheld)")
    pid = body.get("id")
    if isinstance(pid, str) and pid:
        return Created(pid)
    return ReconciliationRequired("success_no_id", "2xx but no post id (body withheld)")


def _error_of(body) -> dict:
    """The v2 error envelope's `error` object, {} when the body is not the envelope."""
    err = body.get("error") if isinstance(body, dict) else None
    return err if isinstance(err, dict) else {}


def login_refusal(resp, what: str, channel: str | None = None) -> ZernioAuthError | None:
    """The refusal in an answer that refuses the login and not the request: the key, or the account of `channel` when the
    request names one. None for every other answer. The message holds Zernio's code and nothing else of the body."""
    if not 400 <= resp.status_code < 500:
        return None
    try:
        code = str(_error_of(resp.json()).get("code") or "")
    except ValueError:
        code = ""
    said = f"Zernio {resp.status_code} {code}".rstrip() + f" on {what}"
    if code in _KEY_REPAIR or (resp.status_code == 401 and not code):
        return ZernioAuthError(f"{said} — {_KEY_REPAIR.get(code, 'check ZERNIO_API_KEY')}")
    # Any other 401 passes on that the platform refused the account's credentials.
    if channel and (code in _ACCOUNT_CODES or resp.status_code == 401):
        return ZernioAuthError(f"{said} — reconnect {channel} in Zernio", login=channel)
    return None


def _extract_409_candidate(body) -> str | None:
    """A 409 duplicate_content's error.details.existingPostId — an UNPROVEN pointer, never an identity (report 11 §3).
    Absent / malformed -> None, never a raise: a 409 must reach needs_reconcile whatever its body looks like."""
    details = _error_of(body).get("details")
    v = details.get("existingPostId") if isinstance(details, dict) else None
    return v if isinstance(v, str) and v else None


def _retry_after_s(resp) -> float | None:
    """Retry-After in seconds, or None when absent/unparseable (the HTTP-date form is deliberately not
    parsed — the caller falls back to bounded backoff, which the deadline gates identically)."""
    v = (getattr(resp, "headers", None) or {}).get("Retry-After")
    if v is None:
        return None
    try:
        return max(0.0, float(str(v).strip()))
    except (TypeError, ValueError):
        return None


def _fits_deadline(cfg: Config, started: float, wait: float) -> bool:
    """True when sleeping `wait` still leaves the NEXT SEND inside _RETRY_DEADLINE_S. monotonic-based, so a
    wall-clock jump can neither extend nor collapse the budget."""
    return (cfg.host.monotonic() - started) + wait < _RETRY_DEADLINE_S


def _tiktok_options() -> dict:
    # v2 TikTokPlatformOptions: flat and camelCase only — a `tiktokSettings` wrapper, `platformSpecificData` or a
    # snake_case name answers 400. Privacy and the two consent flags the TikTok fields guide marks required
    # (docs.zernio.com/platforms/tiktok/fields); the v1 nested snake_case form these replace was production-accepted.
    return {
        "privacyLevel": "PUBLIC_TO_EVERYONE",
        "allowComment": True,
        "allowDuet": True,
        "allowStitch": True,
        "contentPreviewConfirmed": True,
        "expressConsentGiven": True,
    }


def _zernio_media_url(u: str) -> str:
    # A legacy upload cache stores "id|https://…"; Zernio needs the bare hosted URL only.
    if "|" in u:
        _, rest = u.split("|", 1)
        if rest.startswith("http"):
            return rest
    return u


def build_zernio_payload(
    *,
    account_id: str,
    platform: str,
    content: str,
    media_urls: list[str],
    scheduled_time: str | None,
) -> dict:
    # publishNow:true — FanOps owns the schedule (publish_due fired this post because it's due), so we do
    # NOT pass scheduledFor/timezone (kept in the signature for parity / future use). platforms[] targets
    # ONE Zernio account (a FanOps Post is one surface). mediaItems[] carries the `url` zernio_upload_media returns.
    # Each destination's own options ride platforms[].platformOptions (v2; `platformSpecificData` answers 400):
    # TikTok its privacy and consent flags; Instagram nothing — one video publishes as a Reel, its tags inside `content`.
    # IDEMPOTENCY: the Idempotency-Key is a HEADER, deliberately not built here — this function returns the
    # BODY, and the key is derived from the record's identity (post.id/created_at/platform/account_id), not
    # from the content. Two posts with byte-identical bodies are different creates; one record retried
    # twice is the SAME create. See _request_id + ZernioPoster._create (module docstring).
    # CROSS-PASS safety still rests on the queued-only claim check (run.py publish_due iterates
    # PostState.queued + the under-lock claim re-checks `queued`) AND on never downgrading needs_reconcile —
    # a submitting/submitted/needs_reconcile post is structurally never re-submitted.
    # See test_needs_reconcile_post_is_never_republished (tests/test_channel_provider.py).
    plat = {"platform": platform, "accountId": account_id}
    payload: dict = {"content": content, "publishNow": True, "platforms": [plat]}
    if platform == "tiktok":
        plat["platformOptions"] = _tiktok_options()
    media = [_zernio_media_url(u) for u in (media_urls or []) if u]
    if not media:
        raise ValueError(f"zernio {platform} post has no media — refusing to POST")
    payload["mediaItems"] = [{"type": "video", "url": u} for u in media]
    return payload


def _evidence(cfg: Config, resp) -> str:
    """Bounded, redacted RESPONSE evidence — closes the sibling-parity gap with zernio_list_accounts, which
    has always redact()ed its body while this path withheld it entirely. Carries `Allow` on a 405: RFC 9110
    REQUIRES the server to name the permitted methods there, so dropping it is why four burned posts yielded
    exactly one integer (report 09 §6.5). Signatures are scrubbed BEFORE the length cap, so a value straddling
    the cut can't survive it — the same redact-then-truncate rule redact() applies to keys."""
    allow = (getattr(resp, "headers", None) or {}).get("Allow")
    body = redact(scrub_signed(resp.text or ""), cfg.settings.ZERNIO_API_KEY, limit=400)
    return (f"Allow={allow!r} " if allow else "") + f"body={body!r}"


def _scrubbed_transport(exc: Exception, stage: str, cfg: Config | None = None) -> BaseException:
    """A requests exception raised off a SIGNED url is not safe to propagate: str(exc) embeds the full URL
    ("Max retries exceeded with url: /t/v.mp4?X-Amz-Signature=…") and exc.request.url holds a second copy,
    while run.py's publish handler redacts only the two API KEYS — so it would land verbatim in the ledger's
    error_reason, the Studio UI, and the log (report 09 §8.5).

    Re-raise the SAME CLASS, never RuntimeError: _is_transient_publish_error classifies a RequestException by
    TYPE (ConnectionError/Timeout -> transient, retried) but a RuntimeError by MESSAGE SUBSTRING — so a
    RuntimeError wrap would silently make a ConnectionError terminal and burn the post on the first network
    blip, while a Timeout, whose class name happens to contain "timeout", stayed transient (report 09 §8.4.1).
    The fresh instance also carries no request/response, so exc.request.url cannot leak either. A class that
    won't take a bare message degrades to RequestException — non-transient, the safe direction, and only an
    exotic non-transport error can land there."""
    name = type(exc).__name__
    if stage == "signed-put":
        msg = f"Zernio signed upload transport failed ({name})"  # class + stage ONLY: no str/repr, no host, no url
    else:
        detail = redact(scrub_signed(str(exc)), cfg.settings.ZERNIO_API_KEY if cfg else "", limit=200)
        msg = f"Zernio {stage} transport failed ({name}): {detail}"  # the presign url is not a credential
    try:
        return type(exc)(msg)
    except TypeError as build_exc:  # exotic exc class won't take a bare message -> safe RequestException
        _log.warning("_scrubbed_transport: could not rebuild %s (%s); degrading to RequestException", name, build_exc)
        return requests.exceptions.RequestException(msg)


def _put_signed(cfg: Config, upload_url: str, path: Path, ctype: str):
    """The signed PUT: raw bytes, matching Content-Type, and NO Authorization header — the URL carries the
    signature, and presenting the key would hand it to third-party storage. Transport errors are scrubbed."""
    with open(path, "rb") as fh:
        try:
            return cfg.host.http.put(upload_url, data=fh, headers={"Content-Type": ctype}, timeout=300)
        except requests.exceptions.RequestException as exc:
            raise _scrubbed_transport(exc, "signed-put") from None


def _media_post(cfg: Config, url: str, stage: str, *, headers: dict | None = None, **kw):
    """The media calls' one POST (create the upload, confirm it): Bearer auth, and transport errors scrubbed."""
    try:
        return cfg.host.http.post(
            url, headers={"Authorization": f"Bearer {_key(cfg)}", **(headers or {})}, timeout=30, **kw
        )
    except requests.exceptions.RequestException as exc:
        raise _scrubbed_transport(exc, stage, cfg) from None


def zernio_upload_media(cfg: Config, path: Path, *, cap: int | None = None) -> str:
    """Upload a local file to Zernio and return the public URL to reference in mediaItems[] (v2 `createMediaUpload` +
    `completeMediaUpload`, docs.zernio.com/v2/media/create-media-upload, Dec 2026):
      1) POST {base}/media/uploads {"filename","contentType","size"} + Idempotency-Key -> {id, uploadUrl, url, expiresIn}
      2) PUT <uploadUrl> raw bytes — Content-Type MUST match contentType, and NO Authorization
      3) POST {base}/media/uploads/{id}/complete -> {id, url, status:"completed"}; the caller puts `url` in mediaItems[]

    The upload's Idempotency-Key is fresh per call: an upload slot that is never used costs nothing, while a key
    reused with another file answers 422. A refused login -> ZernioAuthError; other non-2xx -> ZernioApiError carrying
    bounded, redacted evidence. There is deliberately NO fallback to v1's /media/presign or the end-user
    /media/upload-token route (report 09 §6, §8.6).

    `cap` is the post's upload ceiling (`compress.upload_cap_bytes`): TikTok's 4 MB, found live on the legacy
    upload route and kept for TikTok as its own fix (report 09 §4.5). None for Instagram, which uploads the render as
    is: an upload may be up to 5 GB."""
    ctype = "video/mp4"  # a contentType enum member
    if cap is not None:
        path = maybe_shrink_for_cap(cfg, path, cap, label="zernio")
    size = path.stat().st_size  # POST-shrink — pre-validation is only meaningful for the bytes we PUT
    if cap is not None and size > cap:
        get_logger(cfg)("publish", path.stem, "too_large", level="warning", bytes=size, limit=cap)
        raise ZernioApiError(f"zernio oversize: {size} bytes > {cap} — re-render short", ErrorKind.oversize)
    # Step 1 — the upload slot. Bearer REQUIRED here (unlike the PUT). `size` pre-validates, so a mismatch fails on
    # this cheap call instead of after a multi-MB PUT.
    r = _media_post(
        cfg,
        f"{_base(cfg)}/media/uploads",
        "media upload",
        headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid.uuid4())},
        json={"filename": path.name, "contentType": ctype, "size": size},
    )
    if (refusal := login_refusal(r, "media upload")) is not None:
        raise refusal
    if r.status_code >= 300:
        raise ZernioApiError(f"Zernio media upload failed ({r.status_code}): {_evidence(cfg, r)}")
    try:
        body = r.json()
        upload_id = body.get("id")
        upload_url = body.get("uploadUrl")
        public_url = body.get("url")
    except (ValueError, AttributeError) as exc:  # unparseable 2xx body -> fail loud below (no url)
        get_logger(cfg)("publish", "-", "zernio_upload_unparseable", err=str(exc)[:120])
        upload_id = upload_url = public_url = None
    if not upload_id or not upload_url or not public_url:
        raise ZernioApiError("Zernio media upload 2xx but no id/uploadUrl/url (body withheld)")
    # Step 2 — signed PUT. A 401 HERE is an upload failure, not a key problem: the signed url carries no
    # Bearer, so it must NOT raise ZernioAuthError (every Zernio post would wait because of one bad signature).
    resp = _put_signed(cfg, upload_url, path, ctype)
    if resp.status_code >= 300:
        raise ZernioApiError(f"Zernio signed upload failed ({resp.status_code}): {_evidence(cfg, resp)}")
    # Step 3 — confirm the file arrived; the documented flow references `url` only after it.
    c = _media_post(cfg, f"{_base(cfg)}/media/uploads/{quote(str(upload_id), safe='')}/complete", "media complete")
    if (refusal := login_refusal(c, "media complete")) is not None:
        raise refusal
    if c.status_code >= 300:
        raise ZernioApiError(f"Zernio media complete failed ({c.status_code}): {_evidence(cfg, c)}")
    return public_url


def _zernio_account_items(cfg: Config, key: str | None = None) -> list[dict]:
    """GET /accounts -> every connected account object, following `nextCursor` (v2 pages at most 100), dicts only.
    `key` instead of the stored one. A refused login -> ZernioAuthError; other non-2xx -> ZernioApiError."""
    key = key or _key(cfg)
    headers = {"Authorization": f"Bearer {key}"}
    out: list[dict] = []
    cursor = None
    for _ in range(_ACCOUNT_PAGES):
        params: dict = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        resp = cfg.host.http.get(f"{_base(cfg)}/accounts", headers=headers, params=params, timeout=30)
        if (refusal := login_refusal(resp, "accounts")) is not None:
            raise refusal
        if resp.status_code >= 300:
            raise ZernioApiError(f"Zernio accounts failed ({resp.status_code}): {redact(resp.text, key)}")
        body = resp.json()
        items = body.get("data") if isinstance(body, dict) else None
        out.extend(it for it in (items if isinstance(items, list) else []) if isinstance(it, dict))
        pag = body.get("pagination") if isinstance(body, dict) else None
        cursor = pag.get("nextCursor") if isinstance(pag, dict) and pag.get("hasMore") else None
        if not (isinstance(cursor, str) and cursor):
            break
    return out


def zernio_list_accounts(cfg: Config) -> list[ZernioAccount]:
    """List the accounts connected to the operator's Zernio workspace (GET /accounts) so the Go-Live tab
    can map each FanOps channel to a Zernio account _id WITHOUT hand-editing accounts.json. Returns
    [ZernioAccount(id, name, platform)]: the name is the account's `username` (its handle, which Go-Live matches
    against accounts.json), else its `displayName`. SKIPS an entry with no usable id rather than raise."""
    out: list[ZernioAccount] = []
    for it in _zernio_account_items(cfg):
        aid = it.get("id")
        if not (isinstance(aid, str) and aid):
            continue
        platform = it.get("platform") or ""
        name = it.get("username") or it.get("displayName") or platform or aid
        out.append(ZernioAccount(id=aid, name=str(name), platform=str(platform)))
    return out


def zernio_account_followers(cfg: Config) -> dict[str, int]:
    """Follower counts by Zernio account id: GET /accounts `followersCount`, which Zernio refreshes daily and sends
    only with analytics access (docs.zernio.com/products/analytics, Dec 2026). An account without one is absent."""
    out: dict[str, int] = {}
    for it in _zernio_account_items(cfg):
        aid, n = it.get("id"), it.get("followersCount")
        if isinstance(aid, str) and aid and isinstance(n, (int, float)) and not isinstance(n, bool):
            out[aid] = int(n)
    return out


def zernio_check_auth(cfg: Config, key: str | None = None) -> bool:
    """Whether Zernio takes the stored key, or `key` before it is stored: GET /accounts. True on success, raise
    ZernioAuthError when the login is refused (its message names the repair), False on
    any other failure (bad URL, 5xx, network) — the test must never crash the request handler. The
    swallowed failure is LOGGED with its type + truncated message; never logs the key."""
    try:
        _zernio_account_items(cfg, key)
        return True
    except (ZernioApiError, requests.exceptions.RequestException) as exc:
        _log.warning("Zernio auth probe failed (treating as unreachable): %s: %s", type(exc).__name__, str(exc)[:140])
        return False


def _zernio_platform_rows(body) -> list[dict]:
    """Per-platform publish rows from the live GET /posts/{id} shape (verified 2026-06-30): status + platformPostUrl
    live under post.platforms[], NOT at the top level — missing this stranded every TikTok reconcile as published-with-no-url.
    T8: ALSO scans the GET /metrics/posts?postId= rows (v2 `data[]`; v1's platformAnalytics[]) so the same permalink
    reader finds a url a Zernio analytics body carries (shareUrl/postUrl on the platform row) when the status
    endpoint returned none — the conditional capture fallback. A status body never carries platformAnalytics
    and vice-versa, so scanning both is additive and never crosses the two shapes."""
    if not isinstance(body, dict):
        return []
    out: list[dict] = []
    for node in (body, body.get("post"), body.get("data"), body.get("result")):
        if not isinstance(node, dict):
            continue
        for key in ("platforms", "platformAnalytics"):
            plats = node.get(key)
            if isinstance(plats, list):
                out.extend(p for p in plats if isinstance(p, dict))
    if isinstance(body.get("data"), list):  # v2 GET /metrics/posts: one row per publication
        out.extend(r for r in body["data"] if isinstance(r, dict) and r.get("platform"))
    return out


def _zernio_platform_post_id(body) -> str | None:
    """The platform's own id for the post (Instagram media id, TikTok video id): the first
    platform row's `platformPostId` (GET /posts/{id} and the create body carry it under post.platforms[])."""
    for p in _zernio_platform_rows(body):
        v = p.get("platformPostId")
        if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v).strip():
            return str(v).strip()
    return None


def _extract_zernio_permalink(body) -> str | None:
    for p in _zernio_platform_rows(body):
        for k in (
            "platformPostUrl",
            "permalink",
            "postUrl",
            "publicUrl",
            "url",
            "link",
            "shareUrl",
            "share_url",
            "releaseURL",
        ):
            v = p.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v
    if not isinstance(body, dict):
        return None
    for k in (
        "permalink",
        "postUrl",
        "publicUrl",
        "url",
        "link",
        "shareUrl",
        "share_url",
        "releaseURL",
        "platformPostUrl",
    ):
        v = body.get(k)
        if isinstance(v, str) and v:
            return v
    for wrap in ("post", "data", "result"):
        nested = body.get(wrap)
        if isinstance(nested, dict):
            u = _extract_zernio_permalink(nested)
            if u:
                return u
    return None


class ZernioPoster:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.base = _base(cfg)
        self.headers = {"Authorization": f"Bearer {_key(cfg)}", "Content-Type": "application/json"}
        self._create_2xx_body = None

    def _error_body(self, resp, post_id: str, site: str) -> tuple[object, bool]:
        """(the parsed error body, True) — or (None, False) when it does not parse, logged: "Zernio named no code"
        and "Zernio may have named one we could not read" are different facts."""
        try:
            return resp.json(), True
        except ValueError as exc:
            get_logger(self.cfg)(
                "publish",
                post_id,
                f"zernio_{site}_body_unparsed",
                site=f"zernio.{site}.parse",
                err=f"{type(exc).__name__}: {redact(str(exc), self.cfg.settings.ZERNIO_API_KEY, limit=120)}",
            )
            return None, False

    def _create(self, post, led: Ledger) -> ZernioCreateResult:
        """ONE create attempt (with its bounded, in-window retries) -> a typed result. PRIVATE: the result
        never leaves this class. Raises ZernioAuthError (the key or this account is refused, and nothing was created) and
        never-established transport (ConnectTimeout / refused / DNS), which `_publish_one` already classifies.

        Every send carries the SAME Idempotency-Key, so a retry after a lost response, a 429, or a crash is a
        REPLAY (the first answer again, the same post id), not a second post. Every boundary where the request
        MAY have reached Zernio returns ReconciliationRequired — never TerminalFailure, because `failed` is
        re-queueable and re-queueing a landed post is the double-post this exists to prevent."""
        bad = _require_request_identity(post)
        if bad is not None:
            return bad  # ZERO network calls (I-10) — never fabricate an id
        rid = _request_id(post)
        assert post.sent_content is not None  # the claim decided it
        payload = build_zernio_payload(
            account_id=post.account_id,
            platform=post.platform.value,
            content=post.sent_content,
            media_urls=post.media_urls,
            scheduled_time=post.scheduled_time,
        )
        headers = dict(self.headers)
        headers["Idempotency-Key"] = rid
        started = self.cfg.host.monotonic()
        delay, sent_any = 1.0, False
        for attempt in range(_MAX_RETRIES):
            try:
                resp = self.cfg.host.http.post(
                    f"{self.base}/posts", headers=headers, json=payload, timeout=_CREATE_TIMEOUT
                )
            except requests.exceptions.RequestException as exc:
                if isinstance(exc, requests.exceptions.ConnectTimeout) or (
                    _is_never_sent_transport(exc) and not sent_any
                ):
                    # The connection was never established, so THIS attempt sent nothing. Retry inside the
                    # deadline; past it re-raise so `_publish_one` queues. If an earlier attempt may have
                    # reached Zernio, park instead.
                    wait = delay + self.cfg.host.jitter(0, delay)
                    if attempt < _MAX_RETRIES - 1 and _fits_deadline(self.cfg, started, wait):
                        self.cfg.host.sleep(wait)
                        delay *= 2
                        continue
                    if not sent_any:
                        raise
                    return ReconciliationRequired(
                        "connect_timeout_after_send",
                        f"an earlier attempt reached Zernio and this one could not re-check "
                        f"within {_RETRY_DEADLINE_S:.0f}s — may be live",
                    )
                if isinstance(exc, requests.exceptions.ReadTimeout):
                    # The request left this host (same Idempotency-Key). Retry is a REPLAY, not a second
                    # create, as long as it lands inside the key's 24 h. Immediate park was
                    # the 176h-stuck TikTok: GET /posts/fanops_* 400s and never recovers.
                    sent_any = True
                    wait = delay + self.cfg.host.jitter(0, delay)
                    if attempt < _MAX_RETRIES - 1 and _fits_deadline(self.cfg, started, wait):
                        self.cfg.host.sleep(wait)
                        delay *= 2
                        continue
                    return ReconciliationRequired(
                        "network_error_may_be_live",
                        f"{type(exc).__name__}: {redact(str(exc), self.cfg.settings.ZERNIO_API_KEY, limit=160)}",
                    )
                # Other transport (connection reset after send): the body may have landed. Park; do
                # NOT re-POST. A retry here is not proven to be the same in-window replay.
                sent_any = True
                return ReconciliationRequired(
                    "network_error_may_be_live",
                    f"{type(exc).__name__}: {redact(str(exc), self.cfg.settings.ZERNIO_API_KEY, limit=160)}",
                )
            may_be_live, sent_any = sent_any, True  # a RESPONSE proves the request reached Zernio
            if 200 <= resp.status_code < 300:  # 201 not yet due, 202 due now (publishing is a job)
                parsed: ZernioCreateResult | None = None
                body = None
                self._create_2xx_body = None
                try:
                    body = resp.json()
                    parsed = _parse_create_body(body)
                except (AttributeError, LookupError, TypeError, ValueError) as exc:  # a 2xx body of any other shape
                    get_logger(self.cfg)(
                        "publish",
                        post.id,
                        "zernio_2xx_body_unparsed",
                        site="zernio.create.parse",
                        err=f"{type(exc).__name__}: {redact(str(exc), self.cfg.settings.ZERNIO_API_KEY, limit=120)}",
                    )
                    parsed = None
                if isinstance(parsed, Created):
                    self._create_2xx_body = body
                    return parsed
                if parsed is not None:
                    return parsed
                # Non-JSON / unreadable 2xx: Zernio accepted SOMETHING we cannot identify. NEVER terminal.
                return ReconciliationRequired(
                    "success_unreadable_body", "2xx but the body did not parse — body withheld"
                )
            if (refusal := login_refusal(resp, "create", channel_of(post))) is not None:
                if may_be_live:  # this answer created nothing, but an earlier attempt may have
                    return ReconciliationRequired(
                        "refused_after_send",
                        "an earlier attempt reached Zernio, then it refused the login — may be live",
                    )
                raise refusal
            if resp.status_code == 422:
                body, _read = self._error_body(resp, post.id, "422")
                if _error_of(body).get("code") == "idempotency_key_reused":
                    # The key was sent before with a different body, and this request created nothing: the key is
                    # burnt. `publish` moves the post to its next send generation, so its next send is a new create.
                    return TerminalFailure(
                        "idempotency_key_reused",
                        "(422) this post's Idempotency-Key was burnt by an earlier create; "
                        "the next send is a new create",
                    )
                return TerminalFailure("http_422", "(422) body withheld")
            if resp.status_code == 409:
                # R-3: a 409 is DUPLICATE-CONTENT and is NOT `failed`. Zernio is a hosted SCHEDULER, so this
                # proves only that Zernio holds a matching record within its 24h window — not platform
                # publication, not ownership by THIS post, not completion. The candidate is evidence for the
                # operator, never an identity (report 11 §3/§5).
                # A 409 must park whatever its body looks like — but the parse failure is NOT swallowed:
                # "Zernio named no post" and "Zernio may have named one we could not read" are DIFFERENT
                # facts, and only the second means the operator is missing a pointer that actually exists.
                # `read` is the sentinel that keeps them apart: cand=None alone is ambiguous
                # between "named no post" and "named one we could not read".
                body, read = self._error_body(resp, post.id, "409")
                code = _error_of(body).get("code")
                if code == "idempotency_conflict":
                    # Our own earlier send with this key is still in flight: wait and send again — the answer is
                    # then the first send's, replayed. Past the deadline, park.
                    wait = _retry_after_s(resp)
                    if wait is None:
                        wait = delay + self.cfg.host.jitter(0, delay)
                    if attempt < _MAX_RETRIES - 1 and _fits_deadline(self.cfg, started, wait):
                        self.cfg.host.sleep(wait)
                        delay *= 2
                        continue
                    return ReconciliationRequired(
                        "idempotency_conflict",
                        f"409 and the retry budget ({_RETRY_DEADLINE_S:.0f}s) is spent — an "
                        "earlier send with this key is still in flight; may be live",
                    )
                if read and code not in (None, "duplicate_content"):
                    return ReconciliationRequired("conflict_409", f"Zernio 409 {code} — reconcile by hand")
                cand = _extract_409_candidate(body) if read else None
                unread = "" if read else " (409 body unreadable — a candidate may exist but could not be read)"
                return ReconciliationRequired(
                    "duplicate_content_409",
                    "Zernio reports duplicate content in its 24h window — identity UNPROVEN, "
                    f"reconcile by hand{unread}",
                    candidate_post_id=cand,
                )
            if 500 <= resp.status_code < 600:
                return ReconciliationRequired(
                    "http_5xx", f"zernio {resp.status_code}, may be live (reconcile by hand) — body withheld"
                )
            if resp.status_code == 429:
                # The request REACHED Zernio, so the create may already have landed — this is exactly the
                # R-1 branch that used to re-POST bare. Retry only if the wait still lands the next SEND
                # inside the deadline (past the window the header is dead and a "retry" is a second post).
                wait = _retry_after_s(resp)
                if wait is None:
                    wait = delay + self.cfg.host.jitter(0, delay)
                if attempt < _MAX_RETRIES - 1 and _fits_deadline(self.cfg, started, wait):
                    self.cfg.host.sleep(wait)
                    delay *= 2
                    continue
                return ReconciliationRequired(
                    "rate_limited_may_be_live",
                    f"429 and the retry budget ({_RETRY_DEADLINE_S:.0f}s) is spent — the create "
                    f"may already have landed; body withheld",
                )
            # Other 4xx: a verdict re-sending cannot change. The body stays WITHHELD — display prose must
            # never carry a status dump that could confuse operators; classification is ErrorKind at write.
            return TerminalFailure(f"http_{resp.status_code}", f"({resp.status_code}) body withheld")
        # Unreachable: every branch returns or continues, and the last iteration cannot continue
        # (attempt < _MAX_RETRIES - 1 is False there). Belt-and-braces, never the re-queueable direction.
        return ReconciliationRequired("retries_exhausted", f"no verdict after {_MAX_RETRIES} attempts — may be live")

    def publish(self, led: Ledger, post_id: str) -> Ledger:
        """Poster protocol — the signature every provider shares (invariant I-11). The SOLE
        site mapping a Zernio create result onto the ledger, so each rule ("a 409 is never failed", "a
        candidate is never a submission_id", "a burnt key moves the send generation") has exactly one owner
        to review."""
        post = led.posts[post_id]
        result = self._create(post, led)  # a ZernioAuthError passes through: `_publish_one` gives the claim back
        if isinstance(result, Created):
            # `submitted` + a real id. A first create and a replay of the same key are the SAME logical submission.
            # Zernio usually returns no permalink at create; when the 2xx body carries one, persist it.
            led.set_post_state(post_id, PostState.submitted)
            post = led.posts[post_id]
            post.submission_id = result.post_id
            if self._create_2xx_body is not None:
                post.public_url = safe_public_url(_extract_zernio_permalink(self._create_2xx_body)) or safe_public_url(
                    post.public_url
                )
                if post.platform.value == "instagram" and not post.media_id:
                    post.media_id = _zernio_platform_post_id(self._create_2xx_body)  # the platform's own id
            self._create_2xx_body = None
        elif isinstance(result, ReconciliationRequired):
            cand = f" candidate={result.candidate_post_id}" if result.candidate_post_id else ""
            led.set_post_state(
                post_id,
                PostState.needs_reconcile,
                error_reason=f"zernio {result.reason}:{cand} {result.evidence}"[:400],
            )
            post = led.posts[post_id]
            post.reconcile_candidate_id = result.candidate_post_id  # NEVER submission_id (report 11 §5)
            # Mirror the candidate into error_reason too: models.py is extra="ignore" (deliberate, pinned
            # forward-compat), so an OLDER binary loading this ledger drops the new key entirely — the
            # mirror is then the only surviving copy. (error_reason set via set_post_state above.)
            # error_reason is not the operator's log: every park also writes one run.log line naming its kind.
            get_logger(self.cfg)(
                "publish",
                post_id,
                "parked_needs_reconcile",
                reason=result.reason,
                account=post.account,
                platform=post.platform.value,
            )
        else:  # TerminalFailure — the ONLY re-queueable verdict
            led.set_post_state(
                post_id,
                PostState.failed,
                error_kind=_error_kind_for_terminal(result),
                error_reason=f"zernio {result.reason}: {result.evidence}"[:400],
            )
            if result.reason == "idempotency_key_reused":  # a burnt key: the next send is a new create
                post = led.posts[post_id]
                post.send_generation += 1
                get_logger(self.cfg)(
                    "publish",
                    post_id,
                    "key_burnt",
                    account=post.account,
                    platform=post.platform.value,
                    send_generation=post.send_generation,
                )
        return led
