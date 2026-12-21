# Zernio switchover: one hosted backend for publishing and stats

Decided 2026-12-19. Status: built in two units.
- **Unit `zernio-switchover`:** Zernio publishes and measures Instagram, TikTok and YouTube.
- **Unit `retire-postiz`:** removes Postiz.

## Decision

[Zernio](https://docs.zernio.com) is FanOps's only publishing and stats backend: Instagram Reels, YouTube Shorts and
TikTok. Zernio holds every platform's app review and OAuth tokens; FanOps sends an API key and the Zernio account
ids. The self-hosted Postiz (Docker) is retired.

## Why

- Postiz cannot run on the host: Docker is not installed. Instagram last published on Nov 5, 2026, and YouTube never
  has. Every stats pass also logged one failed Postiz call per Instagram post: 31,974 of the log's 34,411 lines in the
  24 hours to Dec 19, 16:56 UTC.
- Zernio already publishes TikTok in production (453 live posts) and reads its stats.
- Zernio reads stats for posts it did not publish (external posts, about 12 months per connected account), keyed by
  the platform's own post id. 404 of the 405 live Instagram reels already carry that id in `Post.media_id` (Postiz's
  release id is the Instagram media id), so their stats continue with no backfill.
- Cost: usage-based billing, $6 per connected account per month for accounts 1 to 10, with a $12 monthly credit and
  analytics included. Seven accounts (3 Instagram, 2 TikTok, 2 YouTube) cost $30 a month; five (without the retired
  YouTube channel) cost $18 ([pricing](https://docs.zernio.com/pricing/social), Dec 2026).

## What changes in code (unit `zernio-switchover`)

1. **Routing.** `config.py::_BACKEND_PLATFORMS` lists Zernio as serving all three platforms. A channel routes by its
   accounts.json `backends` and `integrations`, set from Studio's Go-Live tab (Discover, then Adopt with confirm).
2. **Payload** (`post/zernio.py::build_zernio_payload`), in Zernio API v2's `platformOptions` (see "Zernio API v2"):
   - **Instagram:** no platform options. One video publishes as a Reel and shares to the feed by default; the three
     tags are in `content`.
   - **YouTube:** `title`, `visibility: public`, `madeForKids: false` and the three tags (`tags`). `content` is the
     description, tags first. The title is the moment's hook, else the artist name, cut to 100 characters
     (`post/zernio.py::_youtube_title`).
   - **TikTok:** privacy and the consent flags (`post/zernio.py::_tiktok_options`).
3. **The platform's own post id.** Zernio's `platformPostId` becomes `Post.media_id` for Instagram and YouTube, at
   publish when the create body carries it (`post/run.py::_NET_POST_FIELDS` keeps it through finalize) and at
   reconcile promotion (`reconcile.py::_MEDIA_ID_PLATFORMS`).
4. **An unconfirmed Instagram publish stays pending.** Zernio re-sends an Instagram publish it could not confirm (at 30
   minutes, 2 hours and 6 hours). `post/metrics/zernio_read.py::ZernioStatusClient` reads that state as pending,
   never failed, because a failed post is re-queueable and could post twice (`_UNCONFIRMED_PREFIX`).
5. **Stats: one sweep, not a request per post** (`post/metrics/zernio_read.py::ZernioMetricsClient`).
   - The client pages `GET /analytics` (`source=all`, from the oldest post's day) and matches each row by Zernio's
     post id (`latePostId`) or the platform's id (`platforms[].platformPostId`).
   - `track.py::_default_list_posts` gives it both keys for every Zernio-routed post, and `track.py::pull_metrics`
     matches either.
   - The per-post reads it replaces timed out about 300 times a day.
   - Only `synced` rows are recorded. A pending row reads 0 for every metric, and recording it would zero the post.
6. **Account stats.** `fanops_account_stats.py::refresh_account_stats_if_due` reads each connected channel's
   `followersCount` from `GET /accounts` (`post/zernio.py::zernio_account_followers`). This replaces the
   Instagram-only Meta Graph snapshot.
7. **Go-Live discovery** names a Zernio account by its `username` (`post/zernio.py::zernio_list_accounts`), so Adopt
   matches the accounts.json handle. v1 accounts have no `name` field; the display name was the fallback before.
8. **Upload size** (unit `zernio-upload-cap`). Only TikTok keeps the 4 MB ceiling (`post/compress.py::upload_cap_bytes`,
   `FANOPS_ZERNIO_MAX_UPLOAD_MB`), found live on Zernio's old upload route. Instagram and YouTube upload the render as
   is: presign accepts up to 5 GB. The uploader applies whatever ceiling the post's publish passes it
   (`post/zernio.py::zernio_upload_media`); before this, it shrank every upload to 4 MB.

## What changes in code (unit `retire-postiz`)

1. **Backends.** `config.py::_VALID_BACKENDS` is `dryrun` and `zernio`; `config.py::_LIVE_BACKENDS` is `zernio`;
   `config.py::_RETIRED_BACKENDS` is `postiz`. `FANOPS_POSTER=postiz` is an unknown value: dryrun with a warning,
   like any typo.
2. **A channel still routed to Postiz** (in accounts.json `backends`):
   - It loads and keeps its integration id (`accounts.py::_normalize_row_backends`).
   - It resolves to no provider (`accounts.py::Accounts.resolve_backend`, `Accounts.effective_provider`), and
     `FANOPS_POSTER` never bridges it. Its posts stay queued; stats and reconcile skip them
     (`reconcile_mirror.py::_poll_backend_for_sid` no longer sends a channel with no provider to the global backend).
   - It is not a `validate()` problem, which would block every run. Doctor warns, and the Go-Live channel shows the
     same note (`accounts.py::retired_route_note`, `Accounts.retired_routes`).
   - `accounts.py::set_backend` refuses `postiz`. Go-Live Adopt writes the Zernio id and `zernio`.
3. **Deleted:**
   - The modules: `post/postiz.py`, `post/postiz_errors.py`, `post/metrics/postiz_read.py`, `postiz_lifecycle.py`,
     `cutover.py` and `cutover_postiz.py`.
   - The CLI's `fanops cutover` verb and `fanops init`'s Postiz flags.
   - The `POSTIZ_*`, `R2_*`, `FANOPS_MEDIA_PUBLIC_BASE` and `FANOPS_POSTIZ_*` settings.
   - The Postiz plane of `fanops up` and the `com.fanops.postiz-reaper` agent.
   - The Postiz and Docker health rows and doctor checks.
   - Go-Live's Postiz connect, refresh and validate routes. Discover lists Zernio channels only.
   - The digest's mirror-drift section.
4. **Reconcile** (`reconcile.py::reconcile_due`, `reconcile_mirror.py::_reconcile_reads`). The bulk Postiz mirror is
   gone. Zernio is polled per post for pending posts and for a TikTok `failed` post with a real id; nothing else is
   observed. `reconcile.py::pending_lateness` no longer reads `postiz_state`.
5. **Publish.**
   - The Postiz throttle and R2 mirror are gone. Media uploads are Zernio's presign and PUT only.
   - The 429 half of the publish circuit is gone: Zernio parks a 429 as `needs_reconcile`. The circuit now trips
     only on an unreachable provider (`post/run.py::publish_due`).
   - `post/publish_requeue.py::_requeue_rate_limited_for_daemon` stays for rate-limited rows already in the ledger.
     It re-queues them for now.
6. **Stats.**
   - One lift-key set serves every platform (`track.py::_LIFT_KEYS`).
   - Doctor's field-shape section reads `post/metrics/zernio_read.py::_ZERNIO_LABEL_MAP` through
     `track.py::_default_list_posts`.
7. **Learning validation.** The first real, complete live metric writes the `metrics_confirmed` stamp
   (`track.py::_stamp_metrics_confirmed`) that `validation_gate.py::learning_validated` reads. No operator step.
8. **Persisted data is kept.** Every model field stays, `Post.postiz_state` included: old rows still load.
   `reconcile_mirror.py::_POSTIZ_CUID` keeps a leftover Postiz id from being sent to Zernio.

With no Postiz stats calls left, the log flood goes too.

## What the operator does

1. **Billing.** In Zernio, use usage-based billing with a card on file; Zernio requires the card before a third
   account. Cost is above.
2. **Connect the accounts** (Zernio dashboard, then Connections, then New connection, in the same profile as the
   TikTok accounts):
   - **Instagram:** markmakmouly, perca.late and cisumwolfhom, each a Business or Creator account, with "Instagram
     login".
   - **YouTube:** mohflow. Pick the Google identity that owns the channel and accept the analytics permission;
     without it, YouTube stats calls fail with 412.
3. **Adopt them in Studio.** Go-Live, then Discover, then tick each channel and Confirm. This writes `integrations` and
   `backends: zernio` for each.
Host clean-up, done 2026-12-20:
- The Postiz reaper `com.molham.postiz-ondemand-reap` was installed outside the repo. Every 10 minutes it ran
  `~/postiz-selfhost/postiz-ondemand.sh reap`. It was booted out and its plist moved to the Trash.
- `com.fanops.postiz-reaper` and `com.fanops.media-sync` were never installed.
- The live `.env` sets `FANOPS_LIVE=1` and no `FANOPS_POSTER`, so the deployment stays live.
- Nothing reads the `.env`'s leftover `POSTIZ_*`, `R2_*`, `FANOPS_MEDIA_PUBLIC_BASE` and `FANOPS_POSTIZ_*` lines.
- A deployment whose only live switch was `FANOPS_POSTER=postiz` would read as dryrun now. Go-Live's Go live writes
  `FANOPS_LIVE=1`.

From then on:
- The daemon publishes each queued post through Zernio when it is due and its three tags are measured.
- Reconcile records the permalink and the platform's own post id.
- The next stats sweep reads the post's metrics, including the reels Postiz published.

## A channel still routed to the retired backend

Until it is adopted, an accounts.json channel whose `backends` still names `postiz`:
- loads, keeps its integration id, and publishes nothing: its posts stay queued and its stats are not read;
- does not block the other channels (it is not a `validate()` problem);
- shows on `fanops doctor` as a warning and on its Go-Live card as the note
  "{handle}/{platform} routes to Postiz, which is retired: connect the account in Zernio, then Go-Live → Discover →
  Adopt".

Adopting it with the route confirm ticked rewrites it to `zernio` and its Zernio id. Without the confirm only the
id changes, and the channel still publishes nothing.

## Not changed, and why

- **Instagram caption edits** (`fanops retag-live`) stay on the account's own Safari session. Zernio cannot edit a
  published Instagram caption: Meta's API allows only `comment_enabled` to change.
- **Tag-activity measurement** (Instagram scrape, the TikTok challenge read, YouTube search) is not a Zernio
  capability. Zernio's Instagram hashtag search needs Facebook Login, allows 30 tags per 7 days per account, and
  returns no volume.

## Zernio API v2 (unit `zernio-v2`, 2026-12-20)

Zernio opened v2 on 2026-12-07. v1 gets fixes until 2027-03-07 and keeps working after, with no sunset date. Every
FanOps call moved to v2 (`config.py::Config.zernio_url` defaults to `https://api.zernio.com/v2`). Sources: the v2
OpenAPI (2.20261219.172856), the v1→v2 migration guide and the v2 reference pages. The read shapes were also checked
live with read-only calls on 2026-12-20; the publish shapes follow the spec, and the first live publish confirms them.

| Call | v1 | v2 |
|---|---|---|
| Media upload | `POST /media/presign` → PUT | `POST /media/uploads` (with an `Idempotency-Key`) → PUT → `POST /media/uploads/{id}/complete`; `url` replaces `publicUrl` (`post/zernio.py::zernio_upload_media`) |
| Create | `POST /posts` + `x-request-id`; 201 / 207 / 200 replay | `POST /posts` + `Idempotency-Key`; 202 for a post due now, outcome read later from its legs; no 207 (`post/zernio.py::ZernioPoster`) |
| Options | `platformSpecificData` (TikTok `tiktokSettings`, snake_case) | `platforms[].platformOptions`, flat camelCase; YouTube tags in `platformOptions.tags` (root `tags` are Zernio labels) |
| Errors | per-route bodies | one envelope, `error.{code, details, retryable}`; the duplicate's `existingPostId` is under `error.details` |
| Post status | `GET /posts/{id}` → `{post}` | `GET /posts/{id}` → the Post; a leg's `username` and `error.message` (`post/metrics/zernio_read.py::ZernioStatusClient`) |
| Post list | page numbers, `dateFrom` dates | cursor (`nextCursor`, `hasMore`), `fromDate`/`toDate` date-times (`post/metrics/zernio_read.py::zernio_list_posts`) |
| Stats | `GET /analytics` (one row per post) | `GET /metrics/posts?syncStatus=synced` (one row per publication; `postId` replaces `latePostId`) |
| Accounts | `{accounts:[{_id}]}`, unpaged | `{data:[{id}]}`, cursor-paged (`post/zernio.py::zernio_list_accounts`) |
| Health | GET the base | the bare v2 base answers 404, so an authenticated `GET /accounts?limit=1` (`health_probes.py::zernio_dep_health`) |

**Idempotency on v2.** The key is unchanged (`post/zernio.py::_request_id`, the same permanent namespace and formula),
now sent as `Idempotency-Key`, which Zernio keeps 24 h:
- The same key and body answers the first answer again: the same post id, the same `submitted`.
- The same key with a different body answers 422 `idempotency_key_reused`, and creates nothing. The key is burnt: the
  post fails transient at its next `send_generation`, so its next send is a new create under a new key.
- A key still in flight answers 409 `idempotency_conflict`. It is retried inside the deadline, like a 429.
- `duplicate_content` and every other 409 park, as before. A 401 `invalid_credentials` halts the run (a bad key); a
  401 `reconnect_required` fails only that post, as `auth`.
- v1 and v2 keys are separate at Zernio. A post claimed on v1 is never re-sent (a `submitting` or `needs_reconcile`
  post is structurally never re-POSTed), so no post crosses the switch.

## Verification

- **Unit tests (CI):**
  - Instagram and YouTube payloads.
  - The publish that records `media_id`.
  - The unconfirmed-Instagram status.
  - Reconcile keeping the platform id.
  - The stats sweep: one request, paging, unsynced rows, a Postiz-era reel matched by `media_id`.
  - Follower counts from `GET /accounts`.
- **Live, after the operator's steps:**
  - The first Instagram and YouTube posts publish.
  - Reconcile records the URL and `media_id`.
  - The next sweep fills metrics for both new posts and Postiz-era reels.
  - Studio Home shows followers for every channel.
