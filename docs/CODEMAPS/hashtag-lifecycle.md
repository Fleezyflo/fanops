# Codemap — hashtag lifecycle (name → judge → measure → ship)

The end-to-end path that decides every **posted** hashtag. When prose and code disagree, the code is right.

## The single rule everything else follows

**Every post ships exactly 3 tags (`TAGS_PER_POST`) or is held.** The candidates are its video's `catalog` (the names
`shortlist_source_tags` gave the video, stamped `catalog_at`) minus the artist-name tag. The ones this clip names
(`clip_tag_relevance.json`) that show `recent_activity(post.platform, tag).value > 0` are ranked by that value; the
first 3 ship. Fewer → the post stays `queued` in its slot with `tags_incomplete: k/3 (...)` as its reason, is decided
again every tick, and releases on its own. The stored `Post.caption`'s hashes and `Post.hashtags` never ship: there is
no fallback (`src/fanops/post/CLAUDE.md`). The caption question asks for the sentence alone.

## One tick (`cli_run.STEPS`)

Every pass runs these steps once, after the clips are made, in this order. One that fails stops none of the others:

| Step | Function | What it does |
|---|---|---|
| Name a video | `source_tags_shortlist.name_next_source` | One LLM call for the newest video that is transcribed and has no names. The names go into `tag_catalogue.json`. A call that fails for the video's own reason stamps `catalog_failed_at`, and the video waits until `retry_due` (12 h) while others are named; a rate, quota or login refusal stamps nothing |
| Judge its clips | `tag_line.judge_relevance_if_due` | One LLM call for the video whose unsent post is due soonest: which of its names each unsent clip names. Judged once per clip and `catalog_at`; a failed call stamps `judge_failed_at` and waits the same 12 h |
| Measure Instagram | `hashtag_refresh.measure_instagram` | The names unsent Instagram posts can ship, the next slot's first (`tag_line.demand`), when they have no number or it is 6 days old |
| Measure TikTok and YouTube | `tag_activity.measure_activity_if_due` | Up to 4 due catalogue names per platform |
| Count | `tag_line.log_waiting` | `tags/waiting` in run.log: per platform, the posts due within 7 days and how many of them have no three tags yet |

`fanops hashtags renominate <source_id>` drops one video's `catalog_at`: the next tick names it again and judges its
clips against the new names. `fanops hashtags activity` counts every due name on TikTok and YouTube at once.

## Instagram's number

The most likes of a Reel posted under the name in the last 7 days, hidden likes skipped: `current_top_reel_like_max_7d`
with the time it was read, in `00_control/hashtags.json`. Likes, not plays: Meta serves no plays on a hashtag's top
media. A name without a recent Reel has its answer too (`measured_at`); an older number stays with its own date and
stops counting when that is 7 days old. Every row names its `source`.

1. **Meta's Hashtag Search first** (`meta_graph`), with `META_GRAPH_TOKEN` and `META_IG_USER_ID`. It answers for 30
   different names in any 7 days. `recently_searched` asks Meta which ones count now, so nothing is counted here; a name
   among them is asked again for nothing. One `resolve_hashtag` and one `top_reel_likes` per new name. Meta can only add
   a number: its list holds the most popular posts, so a missing Reel proves nothing, and the name goes on to Safari.
   **Until 16 February 2027 that list holds photos and carousels alone**
   ([top_media](https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-hashtag/top-media)):
   one look at it (`GraphListsNoReels`) and Safari takes every name.
2. **Instagram's own search in Safari** takes the rest: one name for each login per tick. A refused name, a refused
   token (code 190, and `fanops doctor` FAILs), a spent week, a throttle or an outage of Meta (`tags/meta_stopped`) all
   end here too.

Each answer is stored at once and logged as `tags/measured` with its source, `graph` or `safari`.

## A login in Safari

Instagram accepts a session only from the browser that holds it, so every request runs inside the login's own Safari
profile window. Three modules, from the outside in:

| Module | Responsibility |
|---|---|
| `ig_web_scrape.py` | `open_web_session` → `IgWebSession`: `top_reel_likes` (a search) and `edit_caption` (`fanops retag-live`) |
| `ig_safari_shell.py` | The one way to Instagram (`_request`): refused while the login has to wait, spaced by `FANOPS_HASHTAG_SCRAPE_DELAY`, counted, and a stop holds the login. `safari_keyword` lets Instagram's own page send the search and records the answer (a hand-built request is refused); `safari_fetch` sends one request of the web API |
| `ig_hashtag_scrape.py` | The profile's window: `ensure_scrape_safari` reopens a closed one from Safari's File menu and waits until Instagram's page is loaded in it. A tab already on instagram.com is never loaded again: that ends the session |

What an answer means (`_answer`): a redirect to `/accounts/login` or `/challenge/`, or Instagram's JSON saying so, is
`LoginRequired` / `ChallengeRequired`; "wait", 429 and the like are `WebThrottled`; a 404 page is `EndpointGone`;
nothing within 10 s, an error body or a page is `NoAnswer`. `NotSent` is a search Instagram's page never sent, as the
recorder in it knows. A word on a page is never a logout.

`hashtag_scrape_policy.py` keeps `.hashtag_scrape_cooldown.json`: 40 requests per login and UTC day; after a stop 30
min, 1 h, 2 h, then 6 h; after a logout until the operator logs in again in that profile's window and runs `fanops
hashtags scrape-login`. A login that stops leaves its name to the next one. A name whose search went out and got no
answer steps aside for a day, so it cannot hold up the names behind it.

## TikTok and YouTube (`tag_activity`)

- Store: `00_control/tag_activity.json`, keyed platform → tag, with `measured_at`. `_is_due` is the one re-measure rule,
  for Instagram too.
- Read: `recent_activity(platform, tag, ...)` → `Activity(value, reason, measured_at)`. `value=None` is unmeasured with a
  typed reason, never zero.
- youtube: `search.list` `pageInfo.totalResults` (short videos, published in the last 7 days, `q=#tag`); the key rides
  the `x-goog-api-key` header only. Without `YOUTUBE_API_KEY` its names stay unmeasured (`key_missing`).
- tiktok: the tag's views, `statsV2.viewCount`, from one anonymous tag-detail call (undocumented endpoint).
- A platform-wide failure writes nothing, logs `unmeasured` with a typed reason, and holds that platform
  (`_hold_length`).

## Ship — `tag_line.tag_line` at the claim

`publish_due` judges each due send before the catch-up re-slot (a held post keeps its slot); the `_publish_one` claim
decides again with fresh reads (`send_decision`) and stamps the composed text on `Post.sent_content`, which is what the
vendor sends. The tags stand after the sentence on Instagram and TikTok, first on YouTube (and in `snippet.tags`).

## Attribution severance

A tag's worth is its live platform number, **never** a post that used it. Pinned by
`tests/test_hashtag_attribution_severance.py`.

## Tests

`test_tag_catalogue.py` (naming), `test_tag_line.py` (the posted line, holds, relevance), `test_tag_measure.py`
(Instagram), `test_ig_safari_shell.py` and `test_hashtag_scrape_policy.py` (a login), `test_meta_graph.py` (Meta),
`test_tag_activity.py` (TikTok, YouTube, the readers), `test_skill_drift.py` (the skill tells the same).
