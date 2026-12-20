> Rewritten 2026-08-26 (HT6); scrape module table refreshed 2026-09-03 (SA-A5) — invariants map,
> not auto-synced. When prose and code disagree, the code is right.

# Codemap — hashtag lifecycle (catalog → measure → relevance → ship)

The end-to-end path that decides every **posted** hashtag. Posted tags come from
one place only: `tag_line.tag_line`, decided at the claim.

## The single rule everything else follows

**Every post ships exactly 3 tags (`TAGS_PER_POST`) or is held.** The candidates
are the source's `catalog` (names `shortlist_source_tags` gave the video, stamped
`catalog_at`) minus the artist-name tag. The ones this clip names
(`clip_tag_relevance.json`) that show `recent_activity(post.platform, tag).value > 0`
are ranked by that value; the first 3 ship. Fewer → the post stays `queued` in its
slot with `tags_incomplete: k/3 (...)` as its reason, is decided again every tick,
and releases on its own. The stored `Post.caption`'s hashes and `Post.hashtags`
never ship — there is no fallback (`src/fanops/post/CLAUDE.md`). No AR floor, no
mega slot, no store ∪ corpus, no 80-pile, no `vet_hashtags` on the posted line.

The source lock below is the Instagram measurement shortlist (and the caption
prompt's `hashtag_store`); it is not the posted line.

Lock membership is a positive `current_top_reel_like_max_7d` (the 7-day top Reel
like max, the number Instagram's posted line ranks by), order is `like_rank_key`, cap 12
(`hashtags.lock_from_pile`). The caption menu is that lock minus the artist-name
tag (`artist_tag_norms`), still in `like_rank_key` order. The choose-key is
`current_top_reel_like_max_7d`; the tie is `like_count`. `current_top_reel_like_max_7d`
then `like_count` ranks the tags that fit this window, the same order as `like_rank_key`.
It does not assign the highest `current_top_reel_like_max_7d` tags to every window.
`media_count` is a post
count on the row. `lock_from_shortlist` does not stamp the stored lock.

Studio `/hashtags` shows source locks (full cap-12 list) and a like-ranked
measurement cache. It does not show persona corpora as a caption menu.
`fanops hashtags discover` reports source locks.

Metric honesty for measurement rows: visibility is **only** Instagram fields
stored on the tag — never an invented blended `reach`. Persisted record shape is
`hashtags.RECORD_NUM_FIELDS` / `RECORD_STR_FIELDS`.

## Produce — per-source lock (Safari)

`source_tags` owns `00_control/source_tag_locks.json`. `shortlist_source_tags`
is the produce LLM pass (live: `research_fn` on `lock_ready_sources`), one
nomination per tick, newest source first. A nomination that fails for the video's
own reason stamps `catalog_failed_at` on its row, and the walk names other sources
until `source_tags_sidecar.retry_due`; a rate-limited one stamps nothing. Neither
ends the walk: it used no seat. Safari
scrape (`ig_web_scrape`: Instagram's keyword search, `ig_safari_shell.safari_keyword`) admits those names
(`researched_at` + `lock`). Graph may cache/confirm a `graph_metric`; Graph
never vetoes membership, never reorders the lock, and never withholds
`researched_at`. Empty `lock: []` means scrape finished with zero admits.

Caption surfaces read that lock, minus the artist-name tag and ordered by
`like_rank_key`, as `hashtag_store` (same list every surface of that source).
The numbers on the row are that lock row's measurements. Never the persona
store ∪ corpus.

## Tick — sidecar remesure (not persona discovery)

`cli._cmd_run_pass` → `fanops_hashtags.refresh_store_if_due` (facade →
`hashtag_refresh.refresh_store_if_due`):

- Remesure the names `hashtag_refresh._tick_visit` picks (`_remesure_sidecar` /
  `_refresh_pass(..., known_names=...)`): first the Instagram names unsent posts can
  ship (`tag_line.demand`: unsent posts per judged-relevant catalog name, exact misses
  removed), most posts first; then the other sidecar pile∪lock names.
- A demanded name in the top of that ranking is measured again before
  `recent_activity` calls it stale (`tag_activity.MAX_AGE` less two cadences); it is
  already counted in the quota window, so it takes no slot.
- Queue is **never** `persona_terms`. Vocab expand is **not** called from the
  run loop (HV1-PR4).
- Cadence gated on `last_complete_pass` (default 12h), exact-name quota ≤30 /
  7 days. A tick pass that reaches names, hits no platform stop and records none
  stamps `last_complete_pass` too (one try per cadence, not per tick).
- One tick slot mutex per tick (`ig_safari_shell`; names `lock` OR `remesure` — network opens via
  `ig_web_scrape.open_web_session`, the account's own Safari profile).
  `hashtag_refresh.reserve_seat_for_demand` runs at tick start (`cli_run.cmd_run_pass`, before `advance`):
  when a demanded name Instagram has already answered is due, it reserves the slot (`demand`), the lock walk
  yields that tick, and the remesure measures those names only. Otherwise the lock walk goes first.
- Meta Graph first: with `META_GRAPH_TOKEN` and `META_IG_USER_ID` set, `hashtag_refresh._refresh_pass`
  measures each name through Hashtag Search (`_graph_slice`): the cached node id or one
  `meta_graph.resolve_hashtag`, then one `{hid}/top_media` (`meta_graph.top_reel_likes`). Meta's quota
  (30 unique hashtags / 7 days, code 18 / 2207034) or a refused token (code 190: `scrape_outage
  reason=graph_token_expired`, and `fanops doctor` FAILs) hands the rest to Safari; a Graph throttle or outage
  ends the pass with what was measured. A Safari freeze does not stop Graph.
- Cooldown / UTC day budget / peer LRU: `hashtag_scrape_policy` (`.hashtag_scrape_cooldown.json`). Only
  Instagram's own login signals are a logout (a redirect to `/accounts/login`, JSON `require_login` /
  `login_required` / `logout_reason`); an HTTP 404 page is `endpoint_gone` on the ladder, any other HTML is
  `WebThrottled`.
- Lock produce and remesure share the Safari plane: `ig_web_scrape.open_web_session` seats each account's own
  logged-in Safari profile (`ig_hashtag_scrape.ensure_scrape_safari` reopens a closed profile window from
  Safari's File menu; a tab already on instagram.com is never reloaded).
- The Safari measure is Instagram's keyword search (`ig_safari_shell.safari_keyword`): Instagram retired every
  REST tag endpoint (404 HTML). One search per tag per session; at least one item resolves the tag, none is
  unresolved (not an error). The 7-day top Reel like max is the highest `like_count` of a `clips` item dated
  inside 7 days, hidden likes skipped — the same field and rule as Graph. It serves no play count, no tag id and
  no volume: a new record's `graph_id` is the tag's own name, which `_graph_slice` never sends to Graph. A
  `for (;;);` error body, a missing result and no answer within ~10 s ride the throttle ladder.

Manual `fanops hashtags refresh` is the same sidecar remesure
(`hashtag_refresh.cmd_hashtags_refresh` → `_remesure_sidecar`). Operator session
recovery: log in to Instagram in the account's Safari profile window, then
`hashtag_refresh.cmd_hashtags_scrape_login` (the Safari seat check: clears the auth-death hold of each account
whose Safari tab is logged in; no password, no Instagram API request). Live `hashtag_refresh.refresh_store()`
without an injected client aborts `safari_only` — Layer A instagrapi harvest requires an injected client.

## Tick — per-platform recent activity (`tag_activity`)

`cli._cmd_run_pass` → `tag_activity.measure_activity_if_due` (own try/except; never
raises). Manual: `fanops hashtags activity` (`cmd_hashtags_activity`, every due tag).

- Candidates: the `catalog` of every sidecar row with `catalog_at`, minus the
  artist-name tags (`candidate_tags`). Legacy slogan rows carry no `catalog_at`.
- Store: `00_control/tag_activity.json`, keyed platform → tag, with `measured_at`.
  A tag is due when unmeasured or its record is 7 days old; a TikTok reading with no
  usable baseline is due again once it is a day old (`_is_due`).
- Read: `recent_activity(platform, tag, ...)` → `Activity(value, reason,
  measured_at)`. `value=None` is unmeasured with a typed reason — never zero.
  - instagram: `current_top_reel_like_max_7d` — the most-liked Reel Meta dates inside
    7 days among a tag's top media — only while its own `current_top_reel_like_max_7d_at`
    is under 7 days old (`hashtags.json`). Likes, not plays: Meta serves no plays on a
    hashtag's top media. The play fields stay in the record as history.
  - youtube: `search.list` `pageInfo.totalResults` (short videos, published in
    the last 7 days, `q=#tag`); key in the `x-goog-api-key` header only.
  - tiktok: net new videos per day between two observations of the anonymous
    challenge-detail `statsV2.videoCount` (undocumented endpoint).
- Any platform-wide failure writes nothing, logs `unmeasured` with a typed
  reason, and holds that platform 12 h. No local quota meter.

## Tick — clip relevance (`tag_line.judge_relevance_if_due`)

`cli._cmd_run_pass` → `judge_relevance_if_due` (own try/except; never raises). One
source per tick — the one whose unsent post is due soonest — and one LLM call over its
catalog: which names each unsent clip names. Stored in `00_control/clip_tag_relevance.json`
as `{clip_id: {catalog_at, tags, judged_at}}`; a clip is judged again only when its
source's `catalog_at` changes. A name off the catalog, or an artist-name tag, never lands.
A judge call that fails for the source's own reason stamps `{source_id: {judge_failed_at}}`
there: the next tick judges the next source, and this one waits until `retry_due` (the
naming rule). A rate limit stamps nothing.
`fanops hashtags renominate <source_id>` drops one source's `catalog_at`: the walk names
it again (no seat needed) and its clips are judged against the new names.

## Ship — `tag_line.tag_line` at the claim

`publish_due` judges each due send before the catch-up re-slot (a held post keeps its
slot); the `_publish_one` claim decides again with fresh reads (`send_decision`) and
stamps the composed text on `Post.sent_content`, which is what the vendor sends.

- Candidates = source `catalog` (with `catalog_at`), artist-name tag dropped
- Relevance = the clip's judged names; not judged yet → held
- Activity = `recent_activity(post.platform, tag).value > 0`, per platform, 7-day window
- Order = that value, highest first; exactly 3 ship, fewer → held (`tags_incomplete`)
- Placement = after the sentence on Instagram / TikTok, first on YouTube (+ `settings.tags`)
- No floors, no backfill, no mega / AR composition, no fallback to stored tags

`hashtags.ship_from_lock` (picks ∩ lock, cap 4) is caption-time only: ingest writes it
onto the minted row's `meta_captions` / `Post.hashtags`. It does not reach the wire.

## Layer B — deleted

`vet_hashtags`, `derive_corpus`, `hashtag_vocab.py`, and `tag_outcomes.py` are
gone. Tombstone: `tests/test_hashtag_layer_b_tombstone.py`.

## Attribution severance

A tag's worth is its live platform number, **never** a post that used it.
Pinned by `tests/test_hashtag_attribution_severance.py`.

## Scrape/measurement module split (SA-A1–A4)

Public imports stay on `fanops_hashtags` (thin facade); implementation:

| Module | Responsibility |
|---|---|
| `hashtag_scrape_policy.py` | Cooldown ladder (30m→6h), UTC day budget (~40 req/day/account), auth-death freeze, `scrape_user_blocked`, peer LRU (`_healthy_scrape_users`) |
| `ig_safari_shell.py` | Instagram keyword search (`safari_keyword`: a recorder hook on Instagram's own `PolarisKeywordSearchExplorePageRelayQuery`, `pushState` + `popstate` to `/explore/search/keyword/?q=#tag`, answer polled ~10 s; no doc_id, token or header built), in-tab XHR (`safari_xhr` / `safari_fetch`, caption edit only), one gate (`_gate`), `pace_since_last`, per-tick slot (`mark_safari_tick_slot`), platform stop exceptions, `safari_logged_in` |
| `hashtag_refresh.py` | `refresh_store` / `refresh_store_if_due`, `_remesure_sidecar`, `_refresh_pass`, `cmd_hashtags_refresh`, `cmd_hashtags_scrape_login`, pass lease + sidecar quota |
| `fanops_hashtags.py` | Re-exports above + `cmd_hashtags_discover` only |
| `ig_web_scrape.py` | `IgWebSession`, `open_web_session` — lock scrape + remesure API duck-type over one keyword search per tag (resolved = at least one item; no tag id, no volume) |
| `ig_hashtag_scrape.py` | AppleScript Safari profile window/tab seat (`ensure_scrape_safari`), measure/harvest readers |

## Files

| Concern | File |
|---|---|
| the posted line (`tag_line`) + clip relevance (`judge_relevance_if_due`) | `src/fanops/tag_line.py` |
| send decision + vendor text (`send_decision`, `posted_text_for`) | `src/fanops/caption_compose.py` |
| caption-time picks (`ship_from_lock`) + lock menu helpers | `src/fanops/hashtags.py` |
| caption ingest / compose | `src/fanops/caption.py` |
| per-source lock producer | `src/fanops/source_tags_scrape.py` |
| Safari session + tag API (`open_web_session`, `IgWebSession`) | `src/fanops/ig_web_scrape.py` |
| in-tab XHR, pacing, tick slot, stop exceptions | `src/fanops/ig_safari_shell.py` |
| remesure orchestration + CLI refresh/scrape-login | `src/fanops/hashtag_refresh.py` |
| cooldown, budget, freeze, peer selection | `src/fanops/hashtag_scrape_policy.py` |
| facade re-exports + `cmd_hashtags_discover` | `src/fanops/fanops_hashtags.py` |
| per-platform recent activity (TikTok, YouTube; reads Instagram's) | `src/fanops/tag_activity.py` |
| run-loop tick wiring | `src/fanops/cli.py` (`_cmd_run_pass`) |
| Layer B observatory derivation | `src/fanops/persona_research.py` |
| Safari profile window seat + measure/harvest readers | `src/fanops/ig_hashtag_scrape.py` |
| Graph hashtag helpers (rank/cache; never lock veto) | `src/fanops/meta_graph.py` |

## Config

- `FANOPS_IG_SCRAPE_USER` + Safari profiles — remesure / lock scrape plane.
- `FANOPS_LOCK_TAGS_PER_PASS` (default 4) — max tags the unattended source-lock walk
  admits per Safari open (≤ `FANOPS_HASHTAG_SCRAPE_TRY_CAP`). See `docs/CONFIG.md`.
- Sidecar: `00_control/source_tag_locks.json`.
- Measurement cache: `00_control/hashtags.json` (remesure writes; not the
  caption membership set).
- Per-platform activity: `00_control/tag_activity.json`; `YOUTUBE_API_KEY`
  (absent → YouTube tags unmeasured, `key_missing`).
- Clip relevance: `00_control/clip_tag_relevance.json`.
- `FANOPS_CORPUS_TARGET` — Layer B observatory ceiling only.

## Tests

`tests/test_source_tag_lock.py` / `test_source_tags.py` (lock produce),
`test_tag_line.py` (the posted line, holds, relevance, renominate),
`test_caption.py` (compose + caption-time `ship_from_lock`), `test_hashtags.py` (helpers + legacy
`vet_hashtags`), `test_skill_drift.py` (skill honesty),
`test_fanops_hashtags.py` (tick remesure), `test_ig_web_scrape.py` (Safari keyword search + XHR),
`test_hashtag_attribution_severance.py` (severance invariant).
