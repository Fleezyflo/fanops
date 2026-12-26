"""Zernio publishes to Instagram and TikTok. It holds each platform's app review and login: the operator connects an
account in Zernio's dashboard, and accounts.json has the account's id there.

The API (v2, https://api.zernio.com/v2, `docs/design/zernio-switchover.md`), with `Authorization: Bearer <key>`:

- Upload: POST /media/uploads answers with a signed address. The bytes go there by PUT, without the key, and POST
  /media/uploads/{id}/complete confirms them.
- Create: POST /posts with `publishNow`, since FanOps sends a post when it is due. The answer is the post with its
  id. Publishing it is a job of Zernio's, so the post stays `submitted` until `reconcile` reads the outcome.
- GET /accounts lists the connected accounts.

No clip may go up twice because a request was repeated:

- Every create carries an `Idempotency-Key` (`_request_id`), which Zernio keeps for 24 hours. The same key with the
  same body answers with the first post. So a create may be sent again while its time lasts (`_RETRY_DEADLINE_S`).
- A key is used up when Zernio confirms that its create failed, or refuses it because it was sent with another body.
  The next send goes under a new one (`Post.send_generation`).
- What may have reached Zernio without a clear answer waits as `needs_reconcile` and is never `failed`: a failed post
  is sent again. A 409 waits too: Zernio holds a post with the same content, which does not prove that it is this
  one.
- Only a `queued` post is ever sent (`post.run`)."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import requests
from requests import Response

from fanops.config import Config
from fanops.errors import ErrorKind, ZernioApiError, ZernioAuthError, error_kind_for_http_status, redact, scrub_signed
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Post, PostState
from fanops.post.compress import maybe_shrink_for_cap
from fanops.post.publish_errors import channel_of, is_never_sent_transport
from fanops.post.zernio_outcome import Created, ReconciliationRequired, TerminalFailure, ZernioCreateResult
from fanops.shapes import Object, as_object, is_object, objects
from fanops.text import safe_public_url

WRAPS = ("post", "data", "result")  # a body may hold the post under one of these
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
    """What kind of failure a refused create is."""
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
# How long one create may be repeated, in seconds. The next send, not only the wait before it, has to begin within that
# time.
_RETRY_DEADLINE_S = 240.0
_CREATE_TIMEOUT = (30, 300)  # to connect, to read
# Never change these two: a create that is repeated would get another key than the one it repeats, and Zernio would make
# a second post.
_ZERNIO_REQ_NS = uuid.UUID("09105245-a8e0-4d28-ba02-c85ebab84cb3")
_REQ_NAME_V = "1"  # the version of `_request_name`
_ACCOUNT_PAGES = 10  # of 100 accounts each


class ZernioAccount(NamedTuple):
    """An account that is connected at Zernio. `id` is what accounts.json has under `integrations` for its platform."""

    id: str
    name: str
    platform: str


def zernio_key(cfg: Config) -> str:
    k = cfg.settings.ZERNIO_API_KEY
    if not k:
        raise ZernioAuthError("ZERNIO_API_KEY missing — cannot use the Zernio backend.")
    return k


def _request_id(post: Post) -> str:
    """The Idempotency-Key of a create. Every repetition of the create has the same one. Another create of the same post
    has a new one, because one of these changed:

    - `created_at`: a post that is made anew after a failure keeps its id and gets a new time;
    - `account_id`: Go-Live may give the channel to another account at Zernio;
    - `send_generation`: the key before it was used up.

    `_require_request_identity` has checked the post: nothing is made up here for what is missing."""
    return str(uuid.uuid5(_ZERNIO_REQ_NS, _request_name(post)))


def _request_name(post: Post) -> str:
    """What the key is made from, as a JSON array. JSON quotes each part, so two posts never give the same text.
    `send_generation` is left out while it is 0: the posts that are out were sent without it."""
    name: list[object] = [_REQ_NAME_V, post.id, post.created_at, post.platform.value, post.account_id]
    if post.send_generation > 0:
        name.append(post.send_generation)
    return json.dumps(name, ensure_ascii=False, separators=(",", ":"))


def _require_request_identity(post: Post) -> TerminalFailure | None:
    """Refuse a post that lacks a part of its key, before anything is sent. A part made up here would give two posts one
    key, or every repetition its own."""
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


def _parse_create_body(body: object) -> ZernioCreateResult:
    """What a 2xx answer to a create means: Created, or ReconciliationRequired when it cannot be read. Never a failure,
    because Zernio took the post."""
    if not is_object(body):
        return ReconciliationRequired("success_no_id", "2xx body is not an object (body withheld)")
    pid = body.get("id")
    if isinstance(pid, str) and pid:
        return Created(pid, safe_public_url(extract_zernio_permalink(body)), zernio_platform_post_id(body))
    return ReconciliationRequired("success_no_id", "2xx but no post id (body withheld)")


def _error_of(body: object) -> Object:
    """The `error` object of an answer, {} when it has none."""
    return as_object(as_object(body).get("error"))


def login_refusal(resp: Response, what: str, channel: str | None = None) -> ZernioAuthError | None:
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


def _extract_409_candidate(body: object) -> str | None:
    """The post that Zernio names in a 409 `duplicate_content`: a hint, never this post's id
    (`Post.reconcile_candidate_id`). None when it names none."""
    v = as_object(_error_of(body).get("details")).get("existingPostId")
    return v if isinstance(v, str) and v else None


def _retry_after_s(resp: Response) -> float | None:
    """How many seconds the answer asks to wait. None when it does not say, or names a date: then the backoff counts."""
    try:
        return max(0.0, float(resp.headers.get("Retry-After") or ""))
    except ValueError:
        return None


def _fits_deadline(cfg: Config, started: float, wait: float) -> bool:
    """Whether the next send still begins in time after a wait of `wait` seconds."""
    return (cfg.host.monotonic() - started) + wait < _RETRY_DEADLINE_S


def _tiktok_options() -> Object:
    # TikTok's options are flat and in camelCase. Any other form answers 400. Privacy and the two consent flags are
    # required (docs.zernio.com/platforms/tiktok/fields).
    return {
        "privacyLevel": "PUBLIC_TO_EVERYONE",
        "allowComment": True,
        "allowDuet": True,
        "allowStitch": True,
        "contentPreviewConfirmed": True,
        "expressConsentGiven": True,
    }


def _zernio_media_url(u: str) -> str:
    # An old upload is stored as "id|https://…". Zernio wants the address alone.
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
) -> Object:
    # `publishNow`, because a post is due when it gets here. A post is for one account, so `platforms` has one entry,
    # with that platform's own options: TikTok's privacy and consent flags. Instagram needs none, and makes a Reel of a
    # single video. The Idempotency-Key is a header and is not made from this body: two posts with the same body are two
    # creates.
    plat: Object = {"platform": platform, "accountId": account_id}
    payload: Object = {"content": content, "publishNow": True, "platforms": [plat]}
    if platform == "tiktok":
        plat["platformOptions"] = _tiktok_options()
    media = [_zernio_media_url(u) for u in media_urls if u]
    if not media:
        raise ValueError(f"zernio {platform} post has no media — refusing to POST")
    payload["mediaItems"] = [{"type": "video", "url": u} for u in media]
    return payload


def _evidence(cfg: Config, resp: Response) -> str:
    """What an answer said, short and without the key and signatures. A 405 names the methods that the address takes in
    `Allow`."""
    allow = resp.headers.get("Allow")
    body = redact(scrub_signed(resp.text or ""), cfg.settings.ZERNIO_API_KEY, limit=400)
    return (f"Allow={allow!r} " if allow else "") + f"body={body!r}"


def _scrubbed_transport(exc: Exception, stage: str, cfg: Config | None = None) -> BaseException:
    """The same error without the signed address, which it holds in its text and in its request, and which would end up
    in the log and on the page.

    It keeps its class, because that decides whether the send is tried again (`is_transient_publish_error`). A class
    that cannot be made from a text becomes a RequestException, which is not."""
    name = type(exc).__name__
    if stage == "signed-put":
        msg = f"Zernio signed upload transport failed ({name})"
    else:
        detail = redact(scrub_signed(str(exc)), cfg.settings.ZERNIO_API_KEY if cfg else "", limit=200)
        msg = f"Zernio {stage} transport failed ({name}): {detail}"  # this address has no signature
    try:
        return type(exc)(msg)
    except TypeError as build_exc:
        _log.warning("_scrubbed_transport: could not rebuild %s (%s); degrading to RequestException", name, build_exc)
        return requests.exceptions.RequestException(msg)


def _put_signed(cfg: Config, upload_url: str, path: Path, ctype: str) -> Response:
    """The bytes to the signed address, without the key: it would go to the storage behind that address."""
    with open(path, "rb") as fh:
        try:
            return cfg.host.http.put(upload_url, data=fh, headers={"Content-Type": ctype}, timeout=300)
        except requests.exceptions.RequestException as exc:
            raise _scrubbed_transport(exc, "signed-put") from None


def _media_post(
    cfg: Config, url: str, stage: str, *, headers: dict[str, str] | None = None, json: Object | None = None
) -> Response:
    """One of the two calls around an upload: with the key, and with transport errors as `_scrubbed_transport` leaves
    them."""
    try:
        return cfg.host.http.post(
            url, headers={"Authorization": f"Bearer {zernio_key(cfg)}", **(headers or {})}, timeout=30, json=json
        )
    except requests.exceptions.RequestException as exc:
        raise _scrubbed_transport(exc, stage, cfg) from None


def zernio_upload_media(cfg: Config, path: Path, *, cap: int | None = None) -> str:
    """Upload a file and return its public address, for the `mediaItems` of a post
    (docs.zernio.com/v2/media/create-media-upload): ask for a place, PUT the bytes there, confirm them.

    `cap` is how many bytes the platform takes (`compress.upload_cap_bytes`): 4 MB for TikTok, for which the file is
    compressed first. Without one the clip goes up as it was cut.

    A refused login raises ZernioAuthError, any other refusal ZernioApiError with what the answer said. The
    Idempotency-Key is new for each upload: a place that stays empty costs nothing, and a key used for another file
    is refused."""
    ctype = "video/mp4"
    if cap is not None:
        path = maybe_shrink_for_cap(cfg, path, cap, label="zernio")
    size = path.stat().st_size  # as it goes up, after compressing
    if cap is not None and size > cap:
        get_logger(cfg)("publish", path.stem, "too_large", level="warning", bytes=size, limit=cap)
        raise ZernioApiError(f"zernio oversize: {size} bytes > {cap} — re-render short", ErrorKind.oversize)
    # Zernio checks the size here, so a wrong one fails before the bytes are sent.
    r = _media_post(
        cfg,
        f"{cfg.settings.ZERNIO_API_URL}/media/uploads",
        "media upload",
        headers={"Content-Type": "application/json", "Idempotency-Key": str(uuid.uuid4())},
        json={"filename": path.name, "contentType": ctype, "size": size},
    )
    if (refusal := login_refusal(r, "media upload")) is not None:
        raise refusal
    if r.status_code >= 300:
        raise ZernioApiError(f"Zernio media upload failed ({r.status_code}): {_evidence(cfg, r)}")
    try:
        body = as_object(r.json())
    except ValueError as exc:
        get_logger(cfg)("publish", "-", "zernio_upload_unparseable", err=str(exc)[:120])
        body = {}
    upload_id, upload_url, public_url = body.get("id"), body.get("uploadUrl"), body.get("url")
    if not upload_id or not upload_url or not public_url:
        raise ZernioApiError("Zernio media upload 2xx but no id/uploadUrl/url (body withheld)")
    # A 401 here is about the signed address and not about the key. As a ZernioAuthError it would stop every Zernio
    # post.
    resp = _put_signed(cfg, upload_url, path, ctype)
    if resp.status_code >= 300:
        raise ZernioApiError(f"Zernio signed upload failed ({resp.status_code}): {_evidence(cfg, resp)}")
    # Confirm that the file arrived. Only then may a post use the address.
    c = _media_post(
        cfg, f"{cfg.settings.ZERNIO_API_URL}/media/uploads/{quote(str(upload_id), safe='')}/complete", "media complete"
    )
    if (refusal := login_refusal(c, "media complete")) is not None:
        raise refusal
    if c.status_code >= 300:
        raise ZernioApiError(f"Zernio media complete failed ({c.status_code}): {_evidence(cfg, c)}")
    return public_url


def _zernio_account_items(cfg: Config, key: str | None = None) -> list[Object]:
    """Every connected account, page by page, asked with `key` or else the stored one. A refused login raises
    ZernioAuthError, any other refusal ZernioApiError."""
    key = key or zernio_key(cfg)
    headers = {"Authorization": f"Bearer {key}"}
    out: list[Object] = []
    params: Object = {"limit": 100}
    for _ in range(_ACCOUNT_PAGES):
        resp = cfg.host.http.get(f"{cfg.settings.ZERNIO_API_URL}/accounts", headers=headers, params=params, timeout=30)
        if (refusal := login_refusal(resp, "accounts")) is not None:
            raise refusal
        if resp.status_code >= 300:
            raise ZernioApiError(f"Zernio accounts failed ({resp.status_code}): {redact(resp.text, key)}")
        body = as_object(resp.json())
        out += objects(body.get("data"))
        if (cursor := next_cursor(body.get("pagination"))) is None:
            break
        params = {**params, "cursor": cursor}
    return out


def next_cursor(pagination: object) -> str | None:
    """The page after this one, None when it is the last."""
    said = as_object(pagination)
    cursor = said.get("nextCursor") if said.get("hasMore") else None
    return cursor if isinstance(cursor, str) and cursor else None


def zernio_list_accounts(cfg: Config) -> list[ZernioAccount]:
    """The accounts that are connected at Zernio, for Go-Live, which matches their names with the handles in
    accounts.json. One without an id is left out."""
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
    """Whether Zernio takes the stored key, or `key` before it is stored. A refused login raises ZernioAuthError, whose
    text names the repair. Any other failure is logged and gives False."""
    try:
        _zernio_account_items(cfg, key)
        return True
    except (ZernioApiError, requests.exceptions.RequestException) as exc:
        _log.warning("Zernio auth probe failed (treating as unreachable): %s: %s", type(exc).__name__, str(exc)[:140])
        return False


def zernio_platform_rows(body: object) -> list[Object]:
    """The rows of a post, one for each platform, with its state and its link. GET /posts/{id} has them under
    `platforms`, and only there. GET /metrics/posts has them under `data`."""
    post = as_object(body)
    nodes = [post, *(as_object(post.get(wrap)) for wrap in WRAPS)]
    rows = [row for node in nodes for key in ("platforms", "platformAnalytics") for row in objects(node.get(key))]
    return rows + [row for row in objects(post.get("data")) if row.get("platform")]


def zernio_platform_post_id(body: object) -> str | None:
    """The platform's own id of the post, from the first of its rows that has one."""
    for p in zernio_platform_rows(body):
        v = p.get("platformPostId")
        if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v).strip():
            return str(v).strip()
    return None


_LINKS = (
    "platformPostUrl",
    "permalink",
    "postUrl",
    "publicUrl",
    "url",
    "link",
    "shareUrl",
    "share_url",
    "releaseURL",
)


def extract_zernio_permalink(body: object) -> str | None:
    """The first link of a platform's row, else of the post itself."""
    for row in zernio_platform_rows(body):
        for key in _LINKS:
            if isinstance(v := row.get(key), str) and v.startswith("http"):
                return v
    post = as_object(body)
    for key in _LINKS:
        if isinstance(v := post.get(key), str) and v:
            return v
    return next(
        (u for wrap in WRAPS if is_object(post.get(wrap)) and (u := extract_zernio_permalink(post[wrap]))), None
    )


@dataclass(frozen=True, slots=True)
class _Again:
    """The create may go out once more under the same key: after the time Zernio names, else after the backoff. When the
    budget leaves no room for that, `spent` is what came of it."""

    spent: ReconciliationRequired | requests.exceptions.RequestException
    wait: float | None = None


class ZernioPoster:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.base = cfg.settings.ZERNIO_API_URL
        self.headers = {"Authorization": f"Bearer {zernio_key(cfg)}", "Content-Type": "application/json"}

    def _error_body(self, resp: Response, post_id: str, site: str) -> tuple[object, bool]:
        """The body of an error answer, and whether it could be read. One that could not is logged: it may have named a
        reason."""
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

    def _create(self, post: Post) -> ZernioCreateResult:
        """One create, sent again while that helps and the budget lasts. Raises ZernioAuthError when the login is refused,
        and the transport error when no attempt left this host: nothing was created, so the post may be queued again.

        Every send carries the same Idempotency-Key, so another one is a replay of the first and never a second post.
        Whatever may have reached Zernio ends as ReconciliationRequired, never as TerminalFailure: a failed post can be
        queued again, and one that landed would then go up twice."""
        bad = _require_request_identity(post)
        if bad is not None:
            return bad
        assert post.sent_content is not None
        payload = build_zernio_payload(
            account_id=post.account_id,
            platform=post.platform.value,
            content=post.sent_content,
            media_urls=post.media_urls,
        )
        headers = {**self.headers, "Idempotency-Key": _request_id(post)}
        host = self.cfg.host
        started, delay, tries, may_be_live = host.monotonic(), 1.0, 0, False
        while True:
            tries += 1
            try:
                resp = host.http.post(f"{self.base}/posts", headers=headers, json=payload, timeout=_CREATE_TIMEOUT)
            except requests.exceptions.RequestException as exc:
                stayed = isinstance(exc, requests.exceptions.ConnectTimeout) or (
                    is_never_sent_transport(exc) and not may_be_live
                )
                said = self._no_answer(exc, stayed=stayed, may_be_live=may_be_live)
                may_be_live = may_be_live or not stayed
            else:
                said = self._answer(resp, post, may_be_live=may_be_live)
                may_be_live = True
            if not isinstance(said, _Again):
                return said
            wait = delay + host.jitter(0, delay) if said.wait is None else said.wait
            if tries == _MAX_RETRIES or not _fits_deadline(self.cfg, started, wait):
                if isinstance(said.spent, ReconciliationRequired):
                    return said.spent
                raise said.spent
            host.sleep(wait)
            delay *= 2

    def _no_answer(
        self, exc: requests.exceptions.RequestException, *, stayed: bool, may_be_live: bool
    ) -> ReconciliationRequired | _Again:
        """The request got no answer. One that stayed on this host can go again, and so can one whose answer did not come in
        time: the same key answers with the first post. A connection that broke in between proves neither, so it parks."""
        if stayed and not may_be_live:
            return _Again(exc)
        if stayed:
            return _Again(
                ReconciliationRequired(
                    "connect_timeout_after_send",
                    f"an earlier attempt reached Zernio and this one could not re-check "
                    f"within {_RETRY_DEADLINE_S:.0f}s — may be live",
                )
            )
        said = f"{type(exc).__name__}: {redact(str(exc), self.cfg.settings.ZERNIO_API_KEY, limit=160)}"
        parked = ReconciliationRequired("network_error_may_be_live", said)
        return _Again(parked) if isinstance(exc, requests.exceptions.ReadTimeout) else parked

    def _answer(self, resp: Response, post: Post, *, may_be_live: bool) -> ZernioCreateResult | _Again:
        """What Zernio's answer to a create means. The text of a refusal stays out of it: it could hold the key."""
        status = resp.status_code
        if 200 <= status < 300:
            return self._accepted(resp, post)
        if (refusal := login_refusal(resp, "create", channel_of(post))) is not None:
            if may_be_live:  # this answer created nothing, but an earlier attempt may have
                return ReconciliationRequired(
                    "refused_after_send", "an earlier attempt reached Zernio, then it refused the login — may be live"
                )
            raise refusal
        if status == 409:
            return self._conflict(resp, post)
        if status == 429:  # it reached Zernio, so the create may have landed
            return _Again(
                ReconciliationRequired(
                    "rate_limited_may_be_live",
                    f"429 and the retry budget ({_RETRY_DEADLINE_S:.0f}s) is spent — the create "
                    f"may already have landed; body withheld",
                ),
                _retry_after_s(resp),
            )
        if 500 <= status < 600:
            return ReconciliationRequired(
                "http_5xx", f"zernio {status}, may be live (reconcile by hand) — body withheld"
            )
        if (
            status == 422
            and _error_of(self._error_body(resp, post.id, "422")[0]).get("code") == "idempotency_key_reused"
        ):
            # The key was sent before with a different body, and this request created nothing: the key is burnt.
            # `publish` moves the post to its next send generation, so its next send is a new create.
            return TerminalFailure(
                "idempotency_key_reused",
                "(422) this post's Idempotency-Key was burnt by an earlier create; the next send is a new create",
            )
        return TerminalFailure(f"http_{status}", f"({status}) body withheld")

    def _accepted(self, resp: Response, post: Post) -> ZernioCreateResult:
        try:
            return _parse_create_body(resp.json())
        except ValueError as exc:
            get_logger(self.cfg)(
                "publish",
                post.id,
                "zernio_2xx_body_unparsed",
                site="zernio.create.parse",
                err=f"{type(exc).__name__}: {redact(str(exc), self.cfg.settings.ZERNIO_API_KEY, limit=120)}",
            )
            return ReconciliationRequired("success_unreadable_body", "2xx but the body did not parse — body withheld")

    def _conflict(self, resp: Response, post: Post) -> ReconciliationRequired | _Again:
        """A 409 is never a failure. Our own earlier send with this key may still be under way: sending again answers with
        its post. Or Zernio holds a post with the same content: that proves neither that it is this one nor that it is up,
        so the id it names is a hint for the operator and never this post's id."""
        body, read = self._error_body(resp, post.id, "409")
        code = _error_of(body).get("code")
        if code == "idempotency_conflict":
            return _Again(
                ReconciliationRequired(
                    "idempotency_conflict",
                    f"409 and the retry budget ({_RETRY_DEADLINE_S:.0f}s) is spent — an "
                    "earlier send with this key is still in flight; may be live",
                ),
                _retry_after_s(resp),
            )
        if read and code not in (None, "duplicate_content"):
            return ReconciliationRequired("conflict_409", f"Zernio 409 {code} — reconcile by hand")
        unread = "" if read else " (409 body unreadable — a candidate may exist but could not be read)"
        return ReconciliationRequired(
            "duplicate_content_409",
            f"Zernio reports duplicate content in its 24h window — identity UNPROVEN, reconcile by hand{unread}",
            candidate_post_id=_extract_409_candidate(body) if read else None,
        )

    def publish(self, led: Ledger, post_id: str) -> Ledger:
        """Send one post, with the signature that every provider has, and write what came of it into the row: Zernio's
        id, or why it failed or waits."""
        post = led.posts[post_id]
        result = self._create(post)  # a ZernioAuthError passes through: `_publish_one` gives the claim back
        if isinstance(result, Created):
            # Zernio seldom has the link this early. `reconcile` reads it later.
            led.set_post_state(post_id, PostState.submitted)
            post = led.posts[post_id]
            post.submission_id = result.post_id
            post.public_url = result.link or safe_public_url(post.public_url)
            if post.platform.value == "instagram" and not post.media_id:
                post.media_id = result.media_id
        elif isinstance(result, ReconciliationRequired):
            cand = f" candidate={result.candidate_post_id}" if result.candidate_post_id else ""
            led.set_post_state(
                post_id,
                PostState.needs_reconcile,
                error_reason=f"zernio {result.reason}:{cand} {result.evidence}"[:400],
            )
            post = led.posts[post_id]
            post.reconcile_candidate_id = result.candidate_post_id
            get_logger(self.cfg)(
                "publish",
                post_id,
                "parked_needs_reconcile",
                reason=result.reason,
                account=post.account,
                platform=post.platform.value,
            )
        else:  # a TerminalFailure: nothing was created
            led.set_post_state(
                post_id,
                PostState.failed,
                error_kind=_error_kind_for_terminal(result),
                error_reason=f"zernio {result.reason}: {result.evidence}"[:400],
            )
            if result.reason == "idempotency_key_reused":  # the next send is a new create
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
