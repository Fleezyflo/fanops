---
name: fanops-hook-hashtag
description: Use when writing or reviewing on-screen HOOKS or HASHTAGS for FanOps clips, or when vendor content, send_decision, posted_text_for, tag_line, compose_posted_caption, a held post (tags_incomplete), empty Zernio caption, or recaptioning already-minted rows is in play. The hook is one short line: what would you say to keep the viewer watching? Every post ships EXACTLY 3 tags (catalog names this clip names, each with measured recent activity on the post's own platform) or it is held — never invented words, never a stored hash, never the 80-pile / store∪corpus, never AR floor / mega composition.
---

# FanOps Hooks & Hashtags — researched, platform-measured

> **Source of truth = code.** Hook patterns live in `prompts._hook_spec`. The posted
> tag line is `tag_line.tag_line`: exactly 3 (`TAGS_PER_POST`) names from the source
> catalog that THIS clip names, each with `tag_activity.recent_activity(...).value > 0`
> on the post's own platform, ranked by that value. Fewer than 3 → the post is held
> (`tags_incomplete`). `caption_compose.send_decision` decides it at the claim; vendor
> `content` is `posted_text_for` → `compose_posted_caption` — `src/fanops/post/CLAUDE.md`.
> No AR floor, no mega slot, no store ∪ corpus. `tests/test_skill_drift.py` keeps hook
> patterns and ship rules honest.

The knowledge that drives two things the engine generates: the **on-screen hook**
(big text in a clip's first ~2s) and the **posted tags** (exactly 3 per post). The
hook author is `prompts._hook_spec` (what would you say to keep the viewer watching).
Already-minted `Post.caption` is the sentence; its hashes never ship.

## Drift guards (machine-readable; mirror-tested against the code)

<!-- DRIFT-GUARD:patterns — load-bearing phrases of prompts._hook_spec; each must appear lowercased in prompts._hook_spec -->
```text
keep the viewer watching
```

<!-- DRIFT-GUARD:composition — size-band constants on the measurement cache (hashtags.py). Integers only; equals MEGA_MEDIA_FLOOR / MID_MEDIA_FLOOR / INT32_MEDIA_COUNT. NOT applied to the posted line. -->
```text
MEGA_MEDIA_FLOOR=2_000_000
MID_MEDIA_FLOOR=10_000
INT32_MEDIA_COUNT=2_147_483_647
```

<!-- DRIFT-GUARD:ship — the posted tag line. TAGS_PER_POST = tag_line.TAGS_PER_POST; TAGS_INCOMPLETE = tag_line.TAGS_INCOMPLETE (the hold reason's leading token); RECENT_DAYS = tag_activity.MAX_AGE in days. -->
```text
TAGS_PER_POST=3
TAGS_INCOMPLETE=tags_incomplete
RECENT_DAYS=7
```

## Operator hard rules (override any generic advice below)

1. **Hooks: what would you say to keep the viewer watching?** One short
   line. Do not teach formulas or banned-example lists to the
   author — Review sees the raw draft. The renderer ships the string unchanged.
   A clip that rendered without its hook holds its posts (`hook_unburned`,
   `caption_compose.send_hold`) until it re-renders with the hook.
2. **Exactly 3 hashtags per post. Hard.** Not 2, not 4. Enforced in code
   ([tag_line.py](../../../src/fanops/tag_line.py) `tag_line`, `TAGS_PER_POST`) and
   decided at the claim with fresh reads (`caption_compose.send_decision`), not by asking
   the model nicely. General guides say "use 20–30" — ignored; the operator rule wins.
   Fewer than 3 qualify → the post is **held**: it stays queued in its slot with
   `tags_incomplete: k/3 (...)` as its reason (the Schedule row shows it as `blocked`),
   is decided again every tick, and releases on its own once 3 qualify. It never ships
   short and never ships a stored hash. Do not invent a sentence from `moment.hook` for
   already-minted rows.
3. **Each tag names something in THAT clip and is active on THAT post's platform.**
   Candidates are the source catalog: the names `shortlist_source_tags` gave the video
   (`catalog`, stamped `catalog_at`), artist-name tag removed. Never words the model
   invents for the post, never the 80-pile / store ∪ corpus, never `Post.hashtags` or the
   hashes in `Post.caption`. Relevance: one LLM call per source judges which catalog names
   each clip names (`judge_relevance_if_due`, cached in `clip_tag_relevance.json` against
   `catalog_at`); a name off the catalog is dropped. Activity:
   `tag_activity.recent_activity(post.platform, tag).value > 0` (Instagram: the 7-day top
   Reel like max, from Meta Graph Hashtag Search, then Instagram's keyword search in each account's Safari window; TikTok: the tag's views from one tag-detail call; YouTube: Shorts published in 7 days). Rank by
   that value, highest first; the first 3 ship. Units differ per platform, so one line only
   compares one platform's numbers. `fanops hashtags renominate <source_id>` re-opens one
   source's catalog. No AR floor, no mega slot, no `VETTED` pool, no semantic ban-list on
   the ship path.

---

## Part 1 — On-screen hook

Source of truth: `prompts._hook_spec`. The author sees the clip's frames and writes
**one short line**: what would you say to keep the viewer watching?

No mechanism taxonomy, no formula list, no downstream strip. Review sees what
the LLM drafted.

HOOK placement is Alignment 5 (middle-centre), MarginV 0, `\fad(0,200)` in
`overlay.build_ass`. The renderer ships the string unchanged.

---

## Part 2 — Caption is language; tags are the clip's three

### Posted caption

Ingest may HOLD tags-only (`caption_tags_only`) — that is ingest, not send.
Already-minted `Post.caption` is the sentence. At the claim, `send_decision` composes
the vendor text with `compose_posted_caption`: every hash in the stored caption is
stripped, then the 3 tags go on their own line — after the sentence on Instagram and
TikTok, before it on YouTube (YouTube shows the first tags above the title). YouTube
`settings.tags` are the same 3. The claim stamps the text on `Post.sent_content`, and
the vendor sends exactly that (`posted_text_for`).

A post minted with a tags-only caption takes its sentence from its clip's surface entry
(`_posted_sentence`). The entry's hashtag picks and the source lock never decide that
sentence, and the tick never rewrites an existing entry: `_stage_refresh_caption_requests`
asks only for surfaces with no entry. The sentence Review shows at approval is the one
that ships.

On-screen hook stays the moment gate (`m.hook`). Do not add a caption-item `hook`
field. Do not recaption the queue from `moment.hook`.

### The posted line (`tag_line`)

- candidates: the source catalog (`catalog`, `catalog_at` set), artist-name tag dropped; no catalog yet → held
- relevance: the catalog names this clip names (`clip_tag_relevance.json`, judged once per clip per `catalog_at`); not judged yet → held
- activity: `recent_activity(post.platform, tag).value > 0`, measured within 7 days, in that platform's own unit
- rank: that value, highest first; exactly 3 ship, fewer → held (`tags_incomplete`)
- stored `Post.hashtags` and the hashes in `Post.caption` never ship: **no** fallback to them, ever
- **no** AR region floor, **no** mega/untrusted slot cap, **no** backfill
- no `VETTED` / `_MEGA` pool, no semantic ban-list
- no mega / relevance / discovery-slot recipe

The source lock (`lock_from_pile`: positive `current_top_reel_like_max_7d`, `like_rank_key`, cap 12) is
the Instagram measurement shortlist the caption prompt still sees as `hashtag_store`,
and `ship_from_lock` still writes caption-time picks ∩ lock onto the minted row.
Neither is the posted line. `media_count` / `size_band` / `size_rank_key` may order
cache chips; they are not the posted line either. **Never** the persona 80-pile
(`_per_account_hashtag_stores` / `_aligned_pool`) or store ∪ corpus.

`vet_hashtags` is deleted.

---

## Part 3 — The hashtag LIFECYCLE (where every posted tag comes from)

Authority: `docs/CODEMAPS/hashtag-lifecycle.md`. Summary:

1. **Source catalog + lock produce** (`shortlist_source_tags` names the video's
   candidates — `catalog`, `catalog_at` — with no scrape seat; Safari scrape stamps the
   lock with `lock_from_pile`) — per-source sidecar `source_tag_locks.json`.
2. **Tick measure** — `fanops_hashtags.refresh_store_if_due` remesures on Instagram the
   names unsent posts can ship first (`tag_line.demand`, most posts first, again before
   they go stale), then the other sidecar names; a due demanded name takes the tick's
   Safari slot ahead of the lock walk (`reserve_seat_for_demand`).
   `tag_activity.measure_activity_if_due` measures catalog names on TikTok and
   YouTube. **Not** persona discovery, **not** `persona_terms`, **not** vocab expand on
   the loop (HV1-PR4).
3. **Tick relevance** (`tag_line.judge_relevance_if_due`) — one source per tick, one LLM
   call: which catalog names each unsent clip names.
4. **Ship** (`_publish_one` claim → `send_decision` → `tag_line`) — exactly 3, ranked by
   the post's own platform's activity, or the post is held. That is every posted tag.
5. **Attribution severance** — a tag's worth is the platform's own number for the
   tag, never a post that used it (`tests/test_hashtag_attribution_severance.py`).

## Wiring (where this lives in the engine)

- [source_tags_scrape.py](../../../src/fanops/source_tags_scrape.py) — per-source lock produce; [source_tags_sidecar.py](../../../src/fanops/source_tags_sidecar.py) — the sidecar.
- [fanops_hashtags.py](../../../src/fanops/fanops_hashtags.py) — tick remesure
  (`refresh_store_if_due` / `_remesure_sidecar`); manual `refresh_store` for Layer A.
- [tag_line.py](../../../src/fanops/tag_line.py) — `tag_line` (the posted line, held when short) and
  `judge_relevance_if_due` (which catalog names each clip names).
- [tag_activity.py](../../../src/fanops/tag_activity.py) — `recent_activity` per platform.
- [caption_compose.py](../../../src/fanops/caption_compose.py) — `send_decision` / `posted_text_for` /
  `compose_posted_caption` (the vendor text).
- [hashtags.py](../../../src/fanops/hashtags.py) — `ship_from_lock` (caption-time picks ∩ lock on the minted row).
- [caption.py](../../../src/fanops/caption.py) — ingest calls `ship_from_lock`
  against the source lock.
- [prompts.py](../../../src/fanops/prompts.py) `caption_prompt` — per-surface
  `hashtag_store` is the source lock.
- [persona_research.py](../../../src/fanops/persona_research.py) — niche terms only; not the posted line.
- [ig_web_scrape.py](../../../src/fanops/ig_web_scrape.py) — Instagram keyword search in each account's Safari
  window (`safari_keyword`) for lock + remesure.
- [ig_hashtag_scrape.py](../../../src/fanops/ig_hashtag_scrape.py) — Layer A network helpers
  (manual refresh / harvest).

## Sources

- [vexub] https://vexub.com/blog/viral-short-form-video-hooks
- [OpusClip] https://www.opus.pro/blog/tiktok-hook-formulas
- [Terra Market Group] https://www.terramarketgroup.com/digital-marketing-2/short-form-video-hooks-7-formulas-for-70-retention/
- [go-viral.app] https://www.go-viral.app/blog/hook-first-3-seconds/
- [iqhashtags] https://iqhashtags.com/hashtags/hashtag/hiphop · /rap · /hiphopmusic
- [best-hashtags] https://best-hashtags.com/hashtag/hiphop/ · /rapper/
- [displaypurposes] https://displaypurposes.com/hashtags/hashtag/arabicmusic
- [Buffer] https://buffer.com/resources/tiktok-hashtags/
