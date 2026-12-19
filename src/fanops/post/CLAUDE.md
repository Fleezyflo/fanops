<!-- Edit-time rulebook for src/fanops/post/ (the sole network egress). Line anchors are a starting point, not a promise — trust the symbol, re-find the line. Approval/tab semantics = src/fanops/studio/CLAUDE.md. -->
# src/fanops/post — the publish path

The only place FanOps POSTs to a network. Get the invariants below wrong and you either publish an unapproved
post or break the reconcile handshake.

## One publish path, queued-only

- `publish_due` (`run.py::publish_due`, daemon/CLI) and `publish_now` (`studio/actions_publish.py::publish_now`, Studio) both funnel into
  `_publish_one` (`run.py::_publish_one`) — the SOLE caller of a real network POST (`PostizPoster.publish` /
  `ZernioPoster.publish`), doing claim→`submitting`→network→finalize. Do not add a second network-POST caller;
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
Studio review, schedule, the publish queue, and dryrun read `send_caption` (= `send_decision` for an
unsent post). A posted row and reconcile's caption search show `Post.sent_content` when set, else the
stored caption. Call sites (symbols, re-find):

| Backend | Vendor field | Source |
|---|---|---|
| Postiz (every platform) | `content` / YouTube description | `posted_text_for` |
| Postiz YouTube | `settings.tags` | the 3 tags in that content (`split_posted_caption`), shaped by `_youtube_tags` |
| Zernio | `content` / YouTube description | `posted_text_for` |
| Zernio YouTube | root `tags`; `platformSpecificData.title` | the 3 tags in that content (`split_posted_caption`); the moment's hook (`zernio.py::_youtube_title`) |
| dryrun | preview `text` | `send_caption` text (YouTube also writes the tag labels; a held post also writes `held`) |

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

**Media — Zernio `mediaItems`.** `build_zernio_payload` raises `ValueError` matching `no media` when
`media_urls` is empty (`test_payload_omits_media_when_none`). Queued rows are `media_urls=[]` until
`_ensure_media`. `_publish_one` maps that `ValueError` to `failed`/`bad_payload`. A 400 is already
`TerminalFailure` — leave `reconcile.py`, nested `tiktokSettings`, and `ZERNIO_API_URL` alone.

## Publish handshake (`_publish_one`, `run.py::_publish_one`)

`_publish_one` is the SOLE network-POST caller. Every publish entry point (`publish_due`, `publish_now`) funnels
here in three phases:

- **CLAIM (tight txn, `run.py::_publish_one`):** re-read the post under the ledger flock; publish ONLY if still
  `queued` (double-post guard — a lost race or already-`submitting` post is a clean no-op). Flip
  `queued→submitting` and persist **before** any network I/O (F11 crash-safety: a crash mid-network leaves the
  post `submitting`, healed by reconcile/`fanops resolve`).
- **NETWORK (lock-free, `run.py::_publish_one`):** on a throwaway loaded ledger, `_ensure_media` then
  `poster.publish`. On `submitted`, gate the `submitted→published` promotion on `safe_public_url(public_url)`:
  https permalink → `published`; leftover `dryrun://` / empty / non-https (the normal Postiz async-permalink
  case) → `needs_reconcile`, **never** `failed`. A FATAL `AuthError` **re-raises** to halt the run —
  never burn the queue. Empty integration id on a live backend un-claims `submitting→queued` (`run.py::_publish_one`).
- **FINALIZE (tight txn, `run.py::_publish_one`):** merge only the network-determined post fields (+ clip/render media
  cache) into a **freshly loaded** ledger — never persist the stale in-memory snapshot (B4 lost-update).

**Postiz permalink trap:** `_postiz_permalink` (`postiz.py::_postiz_permalink`) ALWAYS returns `None` by design, so a fresh
Postiz publish CANNOT self-promote to `published` — it parks in `needs_reconcile` and `reconcile.py` back-fills
the URL on the next pass. See also the traps section below.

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
  than the send it retries, silently re-opening the double-post hole for every in-flight post.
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
- **Idempotency does NOT replace the queued-only claim.** The ~5-min window cannot span the 600s daemon
  interval. The header closes the *within-attempt* hole; the claim closes the *cross-pass* hole. Both required.

`zernio_outcome.py`'s types are **private to the Zernio backend** — they must never cross the `Poster`
protocol (`publish(led, post_id) -> Ledger`). `postiz.py` / `dryrun.py` do not import them, by design.

## Traps that look like bugs but are by design

- **`_postiz_permalink` (`postiz.py::_postiz_permalink`) ALWAYS returns `None`** — Postiz returns no URL at publish time. So
  `_publish_one` CANNOT promote `submitted→published` on its own for a fresh Postiz publish; it parks the post in
  `needs_reconcile` (never `failed`), and `reconcile.py` backfills `public_url` later. This two-phase dependency
  is intentional — do not "fix" `_postiz_permalink` to fabricate a URL, and do not downgrade a `needs_reconcile`
  post to `failed`.
- **`failed`/`queued` with a real sid is still mirrored (`_MIRROR_HELD`, MOL-991).** `_RECONCILABLE` stays
  pending-only (QUEUE on a pending post is "not yet resolved"). A `failed` row whose Postiz id is now QUEUE
  must return to `queued` with the sid kept (`skip_resubmit`). Dropping `failed` from observation is how Studio
  kept showing errors after the vendor recovered. Resting `published` still must not be written `failed`.
- **`_publish_throttle_last` (`run.py::_publish_throttle_last`) is a module-level dict** — the one piece of true global mutable state,
  enforcing `postiz_publish_per_min`. In-process ONLY by design; it would need rework only if `fanops` ran as
  multiple concurrent processes. `reset_publish_throttle` (`run.py::reset_publish_throttle`) is test-only.
- **Postiz `Refresh channel needed` / `refresh_token` with an empty identifier on a channel that already PUBLISHED is addressing, not expired auth.** Wrong `settings.__type` (FanOps `instagram` vs connected `instagram-standalone`) or an unfetchable media host (`*.ts.net`) makes Postiz take a refresh path. Do not reconnect; fix the payload or host.

## Dryrun/live gates + the false-dead-code source

- Two independent gates (both must stay): `_post_provider` returns `"dryrun"` when `not cfg.is_live`
  (`run.py::_post_provider`); `get_poster` (`post/__init__.py::get_poster`) RAISES rather than build a
  `DryRunPoster` when live (`post/__init__.py::get_poster`). These are NOT in `providers.py`.
- **`providers.py` is a false dead-code source.** It resolves backends via lazy in-function import lambdas
  (`providers.py::_postiz_poster`, `providers.py::_zernio_poster`, `providers.py::_dryrun_poster`, and the three uploaders `providers.py::_postiz_uploader`, `providers.py::_zernio_uploader`, `providers.py::_dryrun_uploader`). The
  name-based call graph flags every one "zero callers" — all FALSE POSITIVES. Same for
  `post/compress.persist_post_shrink` (lazy-imported in `studio/actions_publish.py::publish_now`). Never declare a `post/` function
  dead without grepping for its lazy-import site. `DryRunPoster.publish` is effectively unreached post-M1 but is
  RETAINED as the `Poster`-protocol fallback — keep it.

## Credential lanes

Publish, reconcile, track metrics and follower counts use **Postiz / Zernio only** (Zernio for every platform once a
channel is adopted: `docs/design/zernio-switchover.md`). Meta Graph (`META_GRAPH_TOKEN`) is operator diagnostics
only: `fanops verify-live` and `fanops map-media` — never reconcile, track, follower counts, or Go-Live.

## Failure posture

`AuthError` HALTS the run (never burns the queue); every other publish error → per-post `failed` (re-queueable)
EXCEPT `needs_reconcile` (never downgraded). No bare `except:` in C6 — keep it that way.
