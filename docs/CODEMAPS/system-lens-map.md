> Frozen 2026-07-11 — invariants map, not auto-synced. When prose and code disagree, the code is right.

<!-- Generated: 2026-07-03 | Method: source read (large-chunk reads of ~40 src/fanops modules + studio routes + live control files), every claim carries a personally-verified file:line; no prior-conclusion inputs, navigation aids treated as maps not truth | Files read: 41 | Token estimate: ~7800 -->
# FanOps System Lens Map — three subsystem lenses + cross-cutting gates

Every statement below carries a `file:line` I verified against source. Where source could not settle a
question it is marked **UNRESOLVED**. Findings I observed (not descriptions) are quarantined in the final
`## Findings` section. Line numbers are as of the 2026-07-03 working tree.

---

## Lens 1 — Video from ingestion onward, and how every step is configured

### 1.1 The processing chain, function by function

Driver: `pipeline.advance(cfg)` (`pipeline.py::advance`). One pass = ingest (short txn) → lock-free
produce → one main txn of state-flip stages → reconcile (out of lock) → publish (out of lock) → summary.
The main-txn saves ONLY on clean exit; an uncaught raise rolls the whole pass back by design
(`pipeline.py::advance`).

**Intake paths (enumerated).** Three `source_origin` channels, all funnelling through one catalogue spine:
- **drop** — `ingest.ingest_drops(...)` default `origin="drop"` (`ingest.py::ingest_drops`), scanning `cfg.inbox`
  (`01_inbox`). Called inside `advance` in a short transaction FIRST (`pipeline.py::advance`).
- **url** — `ingest.download_url` shells `yt-dlp` into an isolated `.pull` stage (`ingest.py`), then
  `ingest_drops(origin="url", inbox=stage, origin_paths=produced)`. The CLI `pull` splits download-outside-lock
  from ingest-inside-txn.
- **scan** — `ingest.scan_local(roots)` enumerates local roots, returns paths (no catalogue); discover
  review-first intake copies approved files into `01_inbox/` for ordinary `ingest_drops`.
- **Studio browser upload** — the Run tab "Upload video" streams into `01_inbox` via
  `studio/actions_run.save_uploads` (atomic `.uploadpart`→`os.replace`, 2 GiB cap) then the operator clicks
  Ingest inbox → `ingest_drops`. (Contract described in CLAUDE.md; the streamed file is just another inbox
  drop consumed by `ingest_drops`.)

**Stage-by-stage (owning fn | reads | writes | shells+timeout+absent | failure posture):**

| # | Stage | Owner (file:line) | Reads | Writes (ledger / disk) | External process (timeout; absent-binary) | Failure posture |
|---|-------|-------------------|-------|------------------------|-------------------------------------------|-----------------|
| 0 | Catalogue | `ingest.stage_inbox_candidates` + `ingest.ingest_staged` (`_stage_candidate` / `_mint_candidate`) | inbox files that nobody is writing any more (`ingest.py::_still_written`), sha256 | `Source` born `catalogued` or `pending` (queue-gate), copies bytes to `02_sources/<sid>.<ext>` via `.tmp`+`os.replace`; WRITE-ONCE `origin_kind`/`batch_id` | `ffprobe` for dims (`_run_ffprobe`, `_FFPROBE_TIMEOUT=30.0`); absent → `ToolchainMissingError` → clean exit 2 | **Mixed**: ffprobe ABSENT is fail-loud (typed error, exit 2); per-file ffprobe TIMEOUT is fail-soft (0×0 `degraded="probe_failed"`, re-probed next pass); copy ENOSPC = per-file skip, not pass-abort |
| 0b | Video-stream guard | `ingest.has_video_stream` (`media_probe.py::has_video_stream`) | ffprobe codec_type | audio-only drops moved to `01_inbox/refused`, with the pictures and the private papers (`ingest.py::stage_inbox_candidates`) | `ffprobe` (same wrapper) | Fail-loud on absent binary (must NOT drop a real video as audio, `media_probe.py::has_video_stream`) |
| 1 | Transcribe | `transcribe.transcribe_source` (`transcribe_engine.py::transcribe_source`) | `Source.source_path`, cached JSON | `Source.transcript`, `.language`, `meta.transcribed`, state→`transcribed` (`transcribe_engine.py::_produce_transcript`); JSON under `04_agent_io/transcripts` | faster-whisper via `python -m fanops._fwrun` else `whisper` CLI (`transcribe_engine.py::_produce_transcript`); `_WHISPER_TIMEOUT=2700.0` length-scaled ×1.5 (`transcribe_engine.py::_WHISPER_TIMEOUT`); optional Demucs vocal isolation (`vocals.isolate_vocals`, `transcribe_engine.py::_produce_transcript`) | **Fail-soft, per-source**: absent binary / timeout / no-JSON / malformed-JSON all → `SourceState.error` with a typed reason, `transcribed` unset so it re-runs (`transcribe_engine.py::_produce_transcript`); missing or failed Demucs → `ToolchainMissingError`, source error, mix not transcribed |
| 2 | Signals | `signals.detect_signals` (`signals.py::detect_signals`) | source path, sidecar | `Source.signal_peaks` (top-400 capped `signals.py::_MAX_PEAKS`), `.duration`, state→`signalled`; sidecar `04_agent_io/signals/<sid>.json` | 2× ffmpeg (`silencedetect`, `scdet`) + optional `ebur128`/astats energy (`signals.py::_silence_cmd`, `signals.py::detect_signals`); `_FFMPEG_TIMEOUT=600.0` (`signals.py::_FFMPEG_TIMEOUT`); absent → `ToolchainMissingError` | **Fail-loud on the two required passes** (typed error → per-source quarantine); the ENERGY pass is an ENHANCEMENT that fails SOFT to today's scoring (`signals.py::detect_signals`) |
| 3 | Request moments (pick) | `moments.request_moments` (`moments.py::request_moments`) | transcript (char-budget bounded `moments.py::_bounded_transcript`), peaks, 6 survey frames | opens `moments` agent gate, state→`moments_requested` | `keyframes.extract_keyframes` (fail-open `[]`) | LLM gate; per-source quarantine in pipeline (`pipeline.py::_stage_source_to_moments`) |
| 3b | Ingest picks | `moments.ingest_moments` (`moments.py::ingest_moments`) | agent response | `Moment` born `picked`, state→`picks_decided`; `[]` → non-terminal `moments_empty` (`moments.py::ingest_moments`); all-invalid → `error` (`moments.py::ingest_moments`) | none | Fail-visible: empty is LOUD but non-terminal, preserves prior moments; discards stale hook/casting gates (`moments.py::ingest_moments`) |
| 3c | Hook author (pass 2) | `moments.request_moment_hooks`/`ingest_moment_hooks` (`moments.py::request_moment_hooks`, `moments.py::ingest_moment_hooks`) | picked window + window frames + **owner-only** persona | per-pick `moment_hooks` gate; on ingest → `Moment.hook` (+ `hook_removed` when stripped), state `picked`→`decided`, source→`moments_decided` | `keyframes.extract_keyframes` over window (fail-open `[]`) | ATOMIC per source (waits for every pick); `is_weak_hook`+`brand_risk_flag` strip mechanical/off-brand hooks, PRESERVED for restore |
| 4 | *(no separate stage — routing is pick-stamped)* | `crosspost.affinity_admits` (`crosspost.py::affinity_admits`) gates crosspost mint + caption scope via `Moment.affinities` (stamped at pick in `moments.py::ingest_moments`; operator override `cast_add`/`cast_remove`) | owner handle(s) on each moment | same `affinities` list is the sole gate input | none | `cfg.account_casting` DEFAULT ON (`config.py::Config.account_casting`); `=0` ignores persisted affinities and fans all |
| 5 | Render | `clip.render_moment` (`clip.py::render_moment`), one 9:16 clip per moment; pipeline `_stage_render` (`pipeline.py::_stage_render`) | source, moment window, framing detect | `Clip` born `rendered` under `03_clips/<cid>.mp4`; state moment→`clipped`; render fingerprint sidecar (`clip.py::render_moment`) | ffmpeg (`ffmpeg_clip_cmd`/`ffmpeg_segments_cmd`), `_FFMPEG_TIMEOUT=600.0` (`clip_ffmpeg.py::_FFMPEG_TIMEOUT`); framing detect (YuNet, `[framing]` extra) fail-open | **Per moment** (`errors.py::RenderRefused`): a busy clip or a missing program waits, and nothing is stored; a hung, failed or empty ffmpeg counts (`Moment.render_attempts`), and the third pass in a row that fails ends in `MomentState.error` until Library's Try again (`pipeline.py::_stage_render`); smart framing fails OPEN to centered crop (`clip.py::_resolve_framing`) |
| 6 | Captions | `caption.request_captions`/`ingest_captions` (`caption.py::request_captions`, `caption.py::ingest_captions`); pipeline (`pipeline.py::_stage_refresh_caption_requests`, `pipeline.py::_stage_ingest_captions`) | clip, scoped surfaces, corpus, content tags | `Clip.meta_captions[surface]`, state→`captioned` (or `held`) (`caption.py::ingest_captions`) | none (LLM gate) | HOLD on brand-risk/language-mismatch (`caption.py::ingest_captions`) until `caption.py::release_clip`; an answer without a sentence for a channel is a failed try (`caption_ingest.py::unanswered`), and after the third the clip keeps the sentences it has, or is held when it lacks one (`caption.py::give_up_captions`) |
| 7 | Crosspost | `crosspost.crosspost_clips` → `_mint_surface_post` (`crosspost.py::crosspost_clips`, `crosspost.py::_mint_surface_post`); pipeline (`pipeline.py::_stage_crosspost`) | captioned clips, surfaces, selections, batch target | `Post` born `awaiting_approval` (`crosspost.py::_mint_surface_post`), clip state→`queued` once every channel it is meant for has its post or can never have one (`crosspost.py::_refusal`) | none | A channel without a sentence keeps the clip `captioned`, and the caption stage asks for it (`crosspost.py::_crosspost_clip`); one clip that fails is logged, and the others go on (`runner.py::run_each`) |
| 8 | Reconcile | `reconcile.reconcile_due` (`reconcile.py::reconcile_due`); the pass's step `pipeline.reconcile` (`pipeline.py::reconcile`) | stranded posts, backend status | back-fills `public_url`, `publish_hour`/`publish_dow` (`reconcile.py::reconcile_posts`) | backend status GETs (out of lock) | Gated `cfg.is_live_backend`; a refused login leaves its own posts unread, any other error stops this step alone (`runner.py::run_steps`) |
| 9 | Publish | `post.run.publish_due` → `_publish_one` (`run.py::publish_due`, `run.py::_publish_one`); the pass's step `pipeline.publish` (`pipeline.py::publish`), the first that does anything | queued+due posts | claim→`submitting`→`published`/`needs_reconcile`/`failed`; `published_at`+`publish_hour`/`dow` stamped (`run.py::_publish_one`); `06_published/<day>/<pid>.json` archive (`post/publish_archive.py::_archive_published`) | media upload + `poster.publish` (out of lock) | a refused login keeps its own posts `queued` (`run.py::publish_due`); other errors → per-post `failed` (re-queueable) except `needs_reconcile` (not downgraded, `run.py::_publish_one`) |
| 10 | Summary | `pipeline._build_summary` (`pipeline.py::_build_summary`) | post-publish reload | none | none | Read-only |

**Framing detail** (`clip._resolve_framing` `clip.py::_resolve_framing`): classifies the window
(`multi-speaker-talk | single | music | silent | no-people`), routes to active-speaker TRACK (segment-concat,
locked-off static crop per shot) / subject FOCUS / motion SALIENCY / centered. Zoom is face-size-adaptive
(`_adaptive_zoom_max` `reframe_vf.py::_adaptive_zoom_max`). Entirely gated by `cfg.smart_framing` (default ON) and FAIL-OPEN at
every step to the centered crop (`clip.py::_resolve_framing`).

### 1.2 Configuration layer — environment surface

Operator-facing names, defaults and meanings live in [`docs/CONFIG.md`](../CONFIG.md), which
`tests/test_config_doc_drift.py` holds equal to the `Settings` fields. This map copies none of it.

### 1.3 Cross-reference — Studio-settable vs .env-only

The ONLY Studio setter of environment variables is the Go-Live tab via `golive._dual_write`
(`studio/golive`), which writes BOTH `.env` and `os.environ`. Membership of the Studio-settable set is
`fanops.settings.STUDIO_SETTABLE` (a projection of the `EnvVar` marker on each `Settings` field).
Everything else is `.env`/shell-only from Studio's perspective — including trust-gate numerics and Phase-2 bias
kill switches. Operator surface: [`docs/CONFIG.md`](../CONFIG.md).

### 1.4 First quality/content judgment in the chain, and compute spent by then

The FIRST stage that can REJECT or park footage for **content** reasons is the **moments (pick) LLM gate**,
ingested by `moments.ingest_moments` (`moments.py::ingest_moments`). The model returning `[]` ("nothing worth posting")
parks the source in `moments_empty` (`moments.py::ingest_moments`); a wholly-invalid decision → `error`
(`moments.py::ingest_moments`). Everything upstream is content-BLIND: PII/legal name exclusion (`ingest.is_excluded`
`media_probe.py::is_excluded`) is a NAME filter not content judgment; the audio-only guard is structural; transcribe/signals
never judge worth.

**Compute spent before the first content gate:** full ingest (sha256 + ffprobe), full **Whisper transcription**
(the single most expensive local step, `_WHISPER_TIMEOUT` up to 2700s+, with optional Demucs isolation), full
**ffmpeg signal detection** (silence + scene + energy), and **6 survey-frame keyframe extractions**
(`moments.py::_AUTHOR_FRAME_COUNT`, `moments.py::_source_frames`). i.e. every heavy per-source subprocess has already run — the content gate is the LLM,
which sits AFTER transcribe+signals+keyframes by construction (`pipeline._stage_source_to_moments`
`pipeline.py::_stage_source_to_moments`).

---

## Lens 2 — Hashtags

One map holds it all, from naming a video to the vendor's text: [`hashtag-lifecycle.md`](hashtag-lifecycle.md). No
persona field and no model decides a posted tag, and no post's performance feeds back into one.

---

## Lens 3 — Persona fields: determination and downstream effects

### 3.1 The Persona data model (exact, from code)

`Persona(BaseModel)` (`personas.py::Persona`):
| Field | Type | Default | Validation | Notes |
|-------|------|---------|-----------|-------|
| `id` | str | (required) | slug (`_slug` `personas.py::_slug`) | the link key on `Account.persona_id` |
| `name` | str | "" | none | operator display name |
| `voice` | str | "" | none | the freeform string the pipeline reads |
| `hashtag_corpus` | nowhere | hydrated onto the account (`accounts.py::_hydrate_from_personas`); posted tags are `tag_line`'s |
| `intake` | dict | `{}` | only live field `genre` (`studio/personas.py` `_intake`, since removed) | seeds Graph research |
| `content_focus` | list[str] | `[]` | `CONTENT_FOCUS` = `_lever_vocab("content_focus")` (`personas.py::CONTENT_FOCUS`) | which moment KINDS (casting) |
| `energy` | Optional[str] | None | `ENERGY_LEVELS` (`personas.py`, since removed) | casting energy |
| `hook_angle` | Optional[str] | None | `HOOK_ANGLES` (`personas.py::HOOK_ANGLES`) | on-screen hook strategy |

**Retired fields (documented in code):** per-persona `clip_profile`/`framing` PINS retired M3
(`personas.py::Persona` — a clip is as long as its moment's window, and no persona or account sets its crop); the 3 freeform
per-dimension OVERRIDES (casting/hook/caption_directive) retired M3e (`personas.py::Persona`); `tag_lean` folded
into the corpus M3 (an M3 note in `hashtags.py`, since removed; `persona_levers.py::PERSONA_EDITABLE_CHANNELS`).

### 3.2 Determination — every write path + its validation

- **Studio create** — `studio/personas.create_persona` → `core.add_persona` (`studio/personas.py::create_persona`);
  validates non-blank name + each lever at the A1 boundary (`personas.py` re-exports `persona_store`).
- **Studio edit** — `edit_persona` → `update_persona` (`studio/personas.py::edit_persona`); form AUTHORITATIVE (blank
  clears a lever); unknown lever/blank name → ValueError → clean one-line error.
- **Studio delete** — `delete_persona` (`studio/personas.py::delete_persona`).
- **Corpus mutation** — `add_corpus_tag`/`remove_corpus_tag` (`studio/personas.py`, both since removed); normalize,
  dedupe, cap; corpus-full surfaced not silently dropped.
- **Live compose preview** — `preview_compose` (`studio/personas.py::preview_compose`) validates levers against
  `CONTENT_FOCUS/ENERGY_LEVELS/HOOK_ANGLES` (`studio/personas.py::preview_compose`); builds a TRANSIENT Persona, never
  persists.
- **Niche** — declared niche via `/personas/niche`. Nothing reads it but the persona's own page.
- **Migration** — `migrate_from_accounts` lifts inline persona strings into records + links
  (`studio/personas.py::run_migration`, `persona_store.migrate_from_accounts`).
- **Load validation** — `Personas.load` raises `ControlFileError` on a hand-edit typo (`personas.py::Personas.load`);
  each field validated by pydantic against the lever vocabularies.

Write boundary vocabularies all project from the single `LEVER_REGISTRY` (`persona_levers.py::LEVER_REGISTRY`), so the
validation vocab, clause maps, and catalog cannot drift (the `persona_levers.py` module docstring).

### 3.3 Linking + hydration

`Account.persona_id` (`accounts.py::Account.persona_id`) is the link. `link_persona`/Studio `connect_account`
(`accounts.py::link_persona`, `studio/personas.py::connect_account`) sets it atomically; blank clears it. At `Accounts.load`,
`_hydrate_from_personas` (`accounts.py::_hydrate_from_personas`) runs:
- Resolves the Persona via `_persona_for_account` — explicit `persona_id` first, else an exact inline-voice
  match (`accounts.py::_persona_for_account`).
- Copies IN MEMORY: `acc.persona = per.voice` (`accounts.py::_hydrate_from_personas`), `acc.hashtag_corpus = per.hashtag_corpus`
  (`accounts.py::_hydrate_from_personas`), `acc.content_focus/energy/hook_angle` (`accounts.py::_hydrate_from_personas`).
- **Persists NOTHING** — hydration is in-memory only; the corpus is never stored on the account row
  (`accounts.py::Account.hashtag_corpus`). `set_*` mutators write the raw accounts.json dict, not hydrated values.

**Link-failure behavior:** FAIL-OPEN. A dangling `persona_id`, absent/corrupt personas.json, or any error
leaves the account's inline values intact — byte-identical when unlinked (`accounts.py::_hydrate_from_personas`). **Observable?**
The failure itself is SILENT (no log/badge — the `except Exception: return` at `accounts.py::_hydrate_from_personas` swallows).
Downstream, `Accounts.validate` (`accounts.py::Accounts.validate`) surfaces a "no persona linked" or "cut spec matches
global" problem string when `creative_variation` is on, and `advance` logs those as `differentiation_warn`
(`pipeline.py::advance`). So a link that fails to resolve is not itself flagged, but its DOWNSTREAM effect
(no differentiation) is a validate-time warning. `delete_persona` deliberately leaves accounts with a dangling
id that falls open (`studio/personas.py::delete_persona`).

### 3.4 Downstream effects — every consumer of every field

| Field | Lands at (payload/render key) | Full chain (file:line) |
|-------|-------------------------------|------------------------|
| `voice` | casting/hook/caption prompt per-account slot | `_base_voice` (`persona_directives.py::_base_voice`) → leads `casting_directive` (`persona_directives.py::casting_directive`), `hook_directive` (`persona_directives.py::hook_directive`), `caption_directive` (`persona_directives.py::caption_directive`) → carried in casting `personas[].persona` (`casting.py` `request_moment_casting`, since removed), hook `personas[].persona` (`moments.py::request_moment_hooks`), caption `surfaces[].persona` (`caption.py::request_captions`) |
| `content_focus` | casting SELECTION language | `_FOCUS_CLAUSE` → `casting_directive` "Clip for this account: ..." (`persona_directives.py::casting_directive`). The length of a clip is the picked window |
| `energy` | casting energy clause | `_ENERGY_CLAUSE` → `casting_directive` (`persona_directives.py::casting_directive`) |
| `hook_angle` | on-screen hook strategy | `_ANGLE_CLAUSE` → `hook_directive` (`persona_directives.py::hook_directive`) → `hook_author_slot` → owner-only hook gate (`moments._hook_personas_for_moment` `moments.py::_hook_personas_for_moment`) → `Moment.hook` → burned at render (`clip.py::render_moment`) → surfaced as `variant_hook` in Studio |
| `hashtag_corpus` | caption hashtags (deterministic post-step) | hydrated `acc.hashtag_corpus` → `corpora[handle]` in caption request (`caption.py::request_captions`) → surface `corpus` key (`caption.py::request_captions`) → prompt "PREFER ... corpus" (`prompts_caption.py::caption_prompt`) AND `vet_hashtags(corpus=...)` float+floor+backfill (`caption.py::ingest_captions`, `hashtags.py` `vet_hashtags`, since removed) |
| `niche` | the persona's own page | `persona_directives.persona_facts` |

**Lever/vocabulary machinery + consistency.** One registry `LEVER_REGISTRY` (`persona_levers.py::LEVER_REGISTRY`) is the
UPSTREAM of three projections: the validation vocabularies (`personas.CONTENT_FOCUS/ENERGY_LEVELS/HOOK_ANGLES`
= `_lever_vocab(...)` `personas.py::CONTENT_FOCUS`), the clause maps
(`persona_directives._FOCUS_CLAUSE/_ENERGY_CLAUSE/_ANGLE_CLAUSE`
`persona_directives.py::_FOCUS_CLAUSE`), and the operator catalog (`lever_catalog` → `build_catalog`
`persona_directives.py::lever_catalog`). Coherence is a SEPARATE facet declaration
`PERSONA_EDITABLE_CHANNELS` (`persona_levers.py::PERSONA_EDITABLE_CHANNELS`) mapping each editable field to the output channel(s) it
owns, enforced by the "≤1 owner per channel" rule; `compose_breakdown`/`manifest` derive the live "what this
persona produces" from the SAME resolvers the pipeline runs (`persona_directives.py::compose_breakdown`, `persona_directives.py::manifest`) — so the
operator view cannot drift from output. Pinned by `tests/test_persona_lever_coherence.py`,
`test_persona_lever_editor_parity.py`, `test_persona_lever_registry.py`.

### 3.5 Feedback — does performance flow back into persona fields?

**NO.** Persona field values are write-once-by-operator. I checked every reach/lift/metrics consumer:
- ~~`casting_bias.casting_reach_prior`~~ — **REMOVED P11** (was a read-only casting-brief hint; never mutated a Persona).
- `adjust.amplify` re-opens a moment request on a source — never a persona field.
- `persona_facts`/`compose_breakdown` SURFACE derived stats (lead tags, cut band) but only from persona
  values + the reach store, not into the persona (`persona_directives.py::persona_facts`, `persona_directives.py::compose_breakdown`).

No proposal/surfaced-stat/auto-update writes any persona field. Persona values change ONLY via the Studio
Personas write routes (§3.2).

### 3.6 Live state (counts only)

`MohFlow-FanOps/00_control/personas.json` readable: **3 personas** (`craft-curator`, `underground-zine`,
`burner-bold`), **3 distinct voices**. `MohFlow-FanOps/00_control/accounts.json` readable: **5 accounts, all
active; 5 linked by `persona_id`; 0 inline-only; 0 unlinked.** No tokens/keys read or shown.

---

## Cross-cutting — the gates that frame all three lenses

### C.1 Post construction and initial state

Posts are constructed at three mint sites, all birthing `PostState.awaiting_approval`:
(1) pipeline crosspost: `crosspost._mint_surface_post` → `led.add_post(Post(...))` (`crosspost.py::_mint_surface_post`);
(2) Studio repost: `studio/actions_crosspost.py::repost_post`;
(3) Studio cross-account reuse: `studio/actions_crosspost.py::crosspost_to_account` (bulk
`crosspost_all_to_account` loops here). **Every birth is `awaiting_approval`** (model default
`models.py::Post.state`) with `submission_id="fanops_<hash>"` (client idempotency token),
`media_urls=[]`, and P1/P3 attribution dims stamped on the pipeline path (`cut_seconds`,
`batch_id`, `variation_axis`, `crosspost.py::_mint_surface_post`). A `Post` model_validator
refuses `published`/`analyzed`/`retired` without a non-empty `public_url` (R1 terminal-URL invariant,
`models.py::Post._enforce_published_url_invariant`).

### C.2 Promotion toward publishing; the operator gate

Only `queued` posts can publish: `post.run.publish_due` filters `posts_in_state(PostState.queued)`
(`src/fanops/post/run.py::publish_due`; `models.py::PostState`), and the Studio's `publish_now`
(`src/fanops/studio/actions_publish.py::publish_now`) drives the same queued-only path via `post.run.publish_post`
(`src/fanops/post/run.py::publish_post`) — an unapproved post is structurally unpublishable even on a live backend. **The operator gate is `Ledger.approve_post`** promoting
`awaiting_approval`→`queued` (the Studio Review tab; CLAUDE.md, `models.py::PostState`). `queued` means
"approved + scheduled": a post is born without a time and gets a slot with its approval (`schedule.py::give_slots`);
`approve_post` refuses one without a time. `_publish_one` (`run.py::_publish_one`) does claim→`submitting`→network→finalize; a
a send without a URL yet stays `submitted` (`run.py::_publish_one`), and moves to `needs_reconcile` a day after it; a timeless queued post
parks and does NOT auto-publish (`run.py::_due_or_fail`). While publishing is off (`Config.is_live`) no post is
claimed: every one stays `queued` (`run.py::publish_due`).

### C.3 What a result may change by itself

`cli_run.learn_pass` pulls the numbers of live posts once per pass. One step may act on them:

| Step | Switch (default) | Bounds |
|------|------------------|--------|
| `adjust.amplify` — re-open a moment request on the source of a winner someone saved or shared, which makes new moments → clips → posts | `FANOPS_LEARN_AMPLIFY` (OFF) | the best `winner_pct` of the measured posts (default `0.3`, `adjust.classify_outcomes`), never one whose score misses a primary count; at most `adjust.MAX_AMPLIFY_PER_SOURCE` times per source; under `FANOPS_QUEUE_GATE` the request waits for the operator |

It touches no moment, clip or post, and a new post still waits for approval. Output quality rests on the craft: the
moment pick and the frame-seeing hook (`prompts.py::_hook_spec`), the tag checks, personas, framing and the approval gate.

---

## Findings (observed in source, strictly separated from the map above)

1. **The first content gate sits after the full expensive per-source pipeline.** Whisper transcription (up to
   2700s+, optional Demucs), ffmpeg signal detection, and 6 keyframe extractions all run BEFORE the moments
   LLM gate — the earliest step that can reject/park footage for content reasons (`moments.py::ingest_moments`,
   `pipeline.py::_stage_source_to_moments`). A dead-footage source burns the entire transcribe+signals+keyframes compute before
   any "is this worth posting" judgment. Evidence: `pipeline._stage_source_to_moments` ordering.

2. **Studio does not expose every env var.** Membership is `settings.STUDIO_SETTABLE`; see §1.3. The rest is set in `.env`
   or the shell.

3. **A persona-link resolution failure is silent at the point of failure and only surfaces indirectly.**
   `_hydrate_from_personas` swallows every exception with `return` (`accounts.py::_hydrate_from_personas`); a dangling
   `persona_id` leaves inline values with NO log/badge. The downstream "no differentiation" is only caught by
   `Accounts.validate` → `differentiation_warn` and ONLY when `creative_variation` is on
   (`accounts.py::Accounts.validate`, `pipeline.py::advance`). Evidence: the two cited spans.

4. **Hashtag ranking is fully severed from post performance — the tag's OWN live platform measurement is
   the sole judge, enforced by an invariant test.** `_W` carries no hashtag dimension and the store ranks
   by `METRIC_FIELD = "like_count"` — Meta's own field, read off the first `top_media` item that carries
   one by `measure_and_harvest` — never by a post that used the tag (`hashtags.py::METRIC_FIELD`, `hashtags.py::ranked_tags`,
   `meta_graph.py::measure_and_harvest`, `track.py::_W`), pinned by `tests/test_hashtag_attribution_severance.py`.
   Combined with `vet_hashtags`' hard `[:4]` cap and the never-empty provenance label
   (`hashtags.py` `vet_hashtags` and `_tag_source`, both since removed), no model-invented or performance-derived tag can ever ship. Evidence: the
   attribution-severance test names + the vet algorithm.

**UNRESOLVED:** None material to the mapped questions.
