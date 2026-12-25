<!-- Edit-time rulebook for src/fanops/post/ (the sole network egress). Line anchors are a starting point, not a promise — trust the symbol, re-find the line. Approval/tab semantics = src/fanops/studio/CLAUDE.md. -->
# src/fanops/post — the publish path

The only place FanOps POSTs to a network. Get the invariants below wrong and you either publish an unapproved
post or break the reconcile handshake.

## One publish path, queued-only

- `publish_due` (`run.py::publish_due`, daemon/CLI) and `publish_now` (`studio/actions_publish.py::publish_now`, Studio) both funnel into
  `_publish_one` (`run.py::_publish_one`) — the SOLE caller of a real network POST (`ZernioPoster.publish`, `YouTubePoster.publish`),
  doing claim→`submitting`→network→finalize. Do not add a second network-POST caller;
  route new publish entry points through `_publish_one`.
- A post is unpublishable unless `state is queued`, and only `Ledger.approve_post` promotes it there. No approval
  → no POST, even live. (Verdict HOLDS, C6.)

## What goes on the wire (`content` / `mediaItems`)

Two facts, not one missing sentence. Neither is a reconcile / reauth / 400-parser job.

**Caption — `send_decision` is the one send decision, made at the claim.** `Post.caption` stores the
sentence; its hashes, and `Post.hashtags`, never ship. `send_decision` composes the sentence (hashes
stripped) with `tag_line`'s tags: exactly 3 catalog names the clip names, each with measured recent
activity on the post's own platform (`tag_activity.recent_activity`). IG/TT put the tags after the
sentence; YouTube puts them first. Fewer than 3 → the post is held: it stays `queued` in its slot with
`error_reason` `tags_incomplete: k/3 (...)` and is decided again every tick (`publish_due` judges a due
send before the catch-up re-slot; the `_publish_one` claim decides again with fresh reads). A post that
qualifies is stamped `sent_content` in the claim, and the claim clears any reason left from the wait.
The vendor sends exactly that text (`posted_text_for` returns `sent_content` on a `submitting` post).
Studio review, schedule and the publish queue read `send_caption` (= `send_decision` for an
unsent post). A posted row and reconcile's caption search show `Post.sent_content` when set, else the
stored caption. Call sites (symbols, re-find):

| Backend | Vendor field | Source |
|---|---|---|
| Zernio (Instagram, TikTok) | `content` | `posted_text_for` |
| YouTube Data API | `snippet.description` | `posted_text_for` |
| YouTube Data API | `snippet.tags`; `snippet.title` | the 3 tags in that description (`split_posted_caption`); the moment's hook (`youtube.py::_title`) |

There is no fallback: an empty lock, a missing catalog, an unjudged clip or a stale measurement holds
the post; nothing ships the stored line (`tests/test_tag_line.py`).

**Hold — `send_hold` is the one "may this post send now?" answer.** `send_decision.reason` is its
answer and every hold reader asks it, so a new hold reason is one change there. The media first
(`hook_hold`): a clip with `hook_burn_failed`, or in `error`, under a moment whose `on_screen_hook` is
text, holds the post as `hook_unburned: <clip> (...)` until `pipeline._heal_hookless_clips` re-renders it
with the hook. Then the tags (`tag_line`). The run.log outcome and the `publish_due` summary key are the
reason's leading token (`tests/test_hook_hold.py`).

No recaption from `moment.hook`. No HOLD of already-minted rows (`ingest_captions`
tags-only HOLD is ingest, not send).

**Media — one file.** A post's video is its clip's file. `_ensure_media` uploads it once per clip and puts the address on the
post; an address the post still carries from an earlier attempt is not used (`tests/test_publish_media.py`).

**Media — Zernio `mediaItems`.** `build_zernio_payload` raises `ValueError` matching `no media` when
`media_urls` is empty (`test_payload_omits_media_when_none`). Queued rows are `media_urls=[]` until
`_ensure_media`. `_publish_one` maps that `ValueError` to `failed`/`bad_payload`. A 400 is already
`TerminalFailure` — leave `reconcile.py` and `ZERNIO_API_URL` alone. Zernio API v2 takes each destination's options
in `platforms[].platformOptions`, flat camelCase (`zernio.py::_tiktok_options`); v1's nested `tiktokSettings` answers 400.

**Media — YouTube.** A direct provider (`providers.py::is_direct`) uploads the local file itself: `_ensure_media` sets
`post.media_urls` to the `file://` of the post's clip and never writes `Clip.media_url`, which caches Zernio's upload.

## Publish handshake (`_publish_one`, `run.py::_publish_one`)

`_publish_one` is the SOLE network-POST caller. Every publish entry point (`publish_due`, `publish_now`) funnels
here in three phases:

- **CLAIM (tight txn, `run.py::_publish_one`):** re-read the post under the ledger flock; publish ONLY if still
  `queued` (double-post guard — a lost race or already-`submitting` post is a clean no-op). Flip
  `queued→submitting` and persist **before** any network I/O (F11 crash-safety: a crash mid-network leaves the
  post `submitting`, healed by reconcile/`fanops resolve`).
- **NETWORK (lock-free, `run.py::_publish_one`):** on a throwaway loaded ledger, `_ensure_media` then
  `poster.publish`. On `submitted`, gate the `submitted→published` promotion on `safe_public_url(public_url)`:
  https permalink → `published`; empty or non-https (the normal case: Zernio usually
  returns no permalink at create) → it stays `submitted`, logged as `publish/sent`. A refused login (`AuthError`) took nothing: the
  post goes back to `queued` with `error_kind=auth`. Empty integration id on a live backend un-claims
  `submitting→queued` (`run.py::_publish_one`).
- **FINALIZE (tight txn, `run.py::_publish_one`):** merge only the network-determined post fields (+ clip/render media
  cache) into a **freshly loaded** ledger — never persist the stale in-memory snapshot (B4 lost-update).

## Zernio idempotency — five things that look wrong and are not (report 11)

Anchored by SYMBOL, not line: these move. Full record: main history (the reconciliation archive landed in #718 and was consumed by #719);
tests `tests/test_zernio_idempotency.py`.

- **`_request_id` is NOT `uuid5(ns, post.id)` and must not be "simplified" to it.** It hashes a **canonical
  JSON array** `[ver, post.id, created_at, platform, account_id]` (`_request_name`, fixed separators) — NOT a
  delimiter join, which aliases the moment a component contains the delimiter (report 11 §15 C-2). `crosspost`
  **pops** a `failed`/`rejected` record and
  **remints it under the identical `post.id`** with a fresh `created_at`, and `_publish_one` refreshes
  `account_id` at publish — so one `post.id` denotes SEVERAL create operations. Dropping `created_at` hands a
  new incarnation the old one's identity and Zernio replays the dead post instead of creating the new one.
  `_ZERNIO_REQ_NS` and `_REQ_NAME_V` are **permanent**: changing either makes a retry derive a different key
  than the send it retries, silently re-opening the double-post hole for every in-flight post. The one
  addition is `send_generation`, appended only once > 0: a vendor-confirmed failed create (reconcile's
  `failed` write) and a 422 `idempotency_key_reused` (publish's key_burnt verdict) each burn the key and bump it,
  so the next send is a new create under a new key.
- **A 409 is NEVER `failed`.** It is duplicate-content, and `failed` is **re-queueable** — filing it there is a
  licence to post it again. Zernio is a hosted *scheduler*, so a 409 proves only that Zernio holds a matching
  record: not platform publication, not ownership by this post, not completion. It parks `needs_reconcile`.
- **`reconcile_candidate_id` is NOT a `submission_id` and must never be copied into one.** `_RECONCILABLE`
  includes `needs_reconcile`, so a candidate parked in `submission_id` would be polled, found live (of course —
  that is *why* Zernio rejected us as a duplicate) and promoted to `published` with **another post's
  permalink**. Never a poll key, never a promotion source, without an explicit operator identity decision.
- **A 4xx `TerminalFailure` withholds the response body ON PURPOSE.** Bodies may echo auth headers or
  vendor dumps that must never land in `error_reason` (display-only prose). Classification is
  `ErrorKind` at the write site (MOL-781) — never substring-scanned from the reason string. Bodies ride
  only `ReconciliationRequired` reasons, which are never auto-requeued.
- **Idempotency does NOT replace the queued-only claim.** Zernio keeps an `Idempotency-Key` 24 h, and the same
  key with a DIFFERENT body answers 422 `idempotency_key_reused`: the key is burnt, so the post fails transient at
  its next `send_generation` and its next send is a new create under a new key. The header closes the
  *within-attempt* hole; the claim closes the *cross-pass* hole. Both required.

`zernio_outcome.py`'s types are **private to the Zernio backend** — they must never cross the `Poster`
protocol (`publish(led, post_id) -> Ledger`).

## Traps that look like bugs but are by design

- **A fresh publish usually has no permalink** — Zernio returns a URL at create only when the 2xx body carries
  one (`zernio.py::ZernioPoster.publish`). So `_publish_one` usually CANNOT promote `submitted→published` on its
  own; the post stays `submitted`, and `reconcile.py` backfills `public_url`, the platform's own post id and the time it
  went out (`published_at`; the clock only when the provider names none, logged as `at=clock`). TikTok's link can come
  days later: a day after its send the post moves to `needs_reconcile`, where In flight shows it, and is asked about on
  every pass. No age makes it `rejected` or `failed`. Do not fabricate a URL, and do not downgrade a
  `needs_reconcile` post to `failed`.
- **A TikTok `failed` post with a real submission id is still polled** (`reconcile.py::reconcile_posts`).
  `_RECONCILABLE` stays pending-only. Zernio reporting it `scheduled` returns it to `queued` with the sid kept;
  `published` promotes it. Dropping `failed` from observation is how Studio kept showing errors after the vendor
  recovered. Resting `published` still must not be written `failed`.

## The publish switch + the false-dead-code source

- While publishing is off (`Config.is_live`) two doors are shut, and both must stay: `run.py::publish_due` and
  `run.py::publish_post` stop before any claim; `post/__init__.py::get_poster` RAISES, and the claim asks it before the
  post leaves `queued`. Neither is in `providers.py`.
- **`providers.py` is a false dead-code source.** It resolves backends via lazy in-function import lambdas
  (`providers.py::_zernio_poster`, `providers.py::_youtube_poster`, and the uploaders `providers.py::_zernio_uploader`, `providers.py::_local_file`). The
  name-based call graph flags every one "zero callers" — all FALSE POSITIVES. Never declare a `post/` function
  dead without grepping for its lazy-import site.

## Credential lanes

Instagram and TikTok publish, reconcile, metrics and follower counts use **Zernio** (`docs/design/zernio-switchover.md`).
YouTube publish, reconcile and metrics use the **YouTube Data API**, each channel with its own refresh token from the
keyring (`docs/YOUTUBE_CONNECT.md`). A channel whose accounts.json `backends` names the retired `postiz`, or a backend that
does not publish its platform, routes nowhere — nothing publishes, polls or measures its posts — until it is adopted to
Zernio or connected to YouTube (`accounts.py::Accounts.retired_routes`, `Accounts.unserved_routes`). Meta Graph (`META_GRAPH_TOKEN`)
is operator diagnostics only: `fanops verify-live` and `fanops map-media` — never reconcile, track, follower
counts, or Go-Live.

## Failure posture

A refused login (`AuthError`) stops the posts behind it and no others. `AuthError.login` names it: `zernio` for the key,
which stands before every channel Zernio publishes, or `<handle>/<platform>` for one account to reconnect at Zernio or one
YouTube grant. `publish_due` asks a refused login once per pass, leaves its posts `queued` at their time with
`error_kind=auth`, and lets one of them try again on the next tick; when that one is accepted, the overdue ones get new
slots. `reconcile_due` reads the same way. Both write one `auth_refused` error line per login, `fanops run` exits 1, and
`post/publish_errors.py::refused_logins` feeds the Home strip and the doctor. A refusal after an answer that may mean the
post was created parks it `needs_reconcile`. Every other publish error → per-post `failed` (re-queueable) EXCEPT
`needs_reconcile` (never downgraded). No bare `except:` in C6 — keep it that way.
