# RUNTIME.md — operating the Moh Flow Fan-Ops pipeline

How to run the system day to day, how the unattended loop behaves, the two model
seams (LLM responder, MCP poster), the human-only steps, the integration checkpoints
to confirm before a live run, and the backlog of deferred work.

The pipeline is a stage DAG (`src/fanops/pipeline.py::advance`). `advance` runs the
deterministic chain as far as it can and **pauses at each agent gate** — the moment
decision and the caption set. Those gates are answered either by a human writing the
response files, or by the LLM responder. Everything else (ingest, transcribe, signals,
render, crosspost, publish) is automatic.

CLI surface (all commands):

```
fanops status
fanops discover <folder>
fanops intake
fanops ingest
fanops pull <url>
fanops advance [--base-time T]
fanops respond
fanops reconcile
fanops track  [--window 30d]
fanops adjust [--winner-pct 0.3] [--retire-pct 0.2] [--lift-floor 20.0]
fanops amplify-variants                 # v3 variant-gated amplification (inert unless FANOPS_VARIANT_AMPLIFY=1)
fanops gc     [--keep-days 30]
fanops resolve <post_id> <published|failed> [--url U]
fanops unhold <clip_id>
fanops retry-source <source_id>
fanops retry-metrics <post_id>
fanops digest
fanops run    [--base-time T]
```

Environment variables (read at runtime from `.env`, see `src/fanops/config.py`):

| Var | Values | Effect |
|---|---|---|
| `FANOPS_POSTER` | `dryrun` (default) \| `zernio` \| `youtube` | Legacy global publish backend hint. **Per-channel routing in `accounts.json` is the source of truth** — set backends in the Studio Go-Live tab. `dryrun` never hits the network. Any other value reads as `dryrun` with a warning. |
| `FANOPS_LIVE` | `0` (default) \| `1` | Global live/dryrun switch. Set **only** via Studio Go-Live (`golive.go_live`). When unset/`0`, every publish path halts at the dryrun boundary even if a channel is routed live. |
| `ZERNIO_API_KEY` | string | Zernio API key. Required when any channel routes to `zernio` (Instagram, TikTok). |
| `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET` | string | The Google OAuth client. Required when any channel routes to `youtube`; each channel also needs `fanops youtube connect <handle>` ([README](../../README.md#connecting-youtube)). |
| `claude` (CLI, logged in) | — | Required. Claude Code is the only gate binary, on the operator's Claude plan: a `claude auth login` with their Claude account, or a `claude setup-token` token in `CLAUDE_CODE_OAUTH_TOKEN` — **no `ANTHROPIC_API_KEY`**. Never `--bare`: it reads only an API key, never that login. `claude` absent ⇒ a failing dependency row (LLM stages stop; publish and reconcile still run); logged out, or signed in a way that bills the Anthropic API or a cloud provider ⇒ `advance`/`run` exit 2. |
| `FANOPS_ARTIST_NAME` | string (optional) | Artist **display name** used as the YouTube title fallback when a post has no explicit title (audit h). Default `"Moh Flow"` (unchanged). Distinct from the `@mohflow` caption mention (`tagging.ARTIST_HANDLE`). |
| `FANOPS_BURN_SUBS` | `1`/`true`/… (default **ON**) \| `0`/`false`/`no`/`off` | **Legacy** transcript-caption toggle — **ignored at render since PR 994** (hook-only overlay). Render always burns the retention hook (`Moment.hook`) when present; transcript captions are never layered. Kept for settings/doctor registration parity only. See `docs/CONFIG.md`. |
| `FANOPS_SUBTITLE_FONT` | string (optional) | Font face for the `.ass` subtitles. Default `"Arial Unicode MS"` — an Arabic-capable face so RTL captions render. Override if the host lacks that font or you prefer another Unicode/Arabic typeface. |
| `FANOPS_ASR_MODEL` | string (default **`medium`**) | faster-whisper model for the `[asr]` extra (`python -m fanops._fwrun`). An explicit pin wins verbatim; short sources may upgrade to `large-v3` on the legacy `whisper` CLI fallback only. See `docs/CONFIG.md`. |
| `FANOPS_ASR_LANGUAGE` | string (default **`en,ar`**) | Whisper **candidate languages**. A **comma list** (e.g. `en,ar`) enables per-segment detection (`multilingual=True`) so English directing lines and Arabic verses in the **same** source both transcribe. A **single value** (e.g. `ar`) **forces** that language for the whole source — faster and often more coherent on Arabic-primary rap, but wrong if the track is genuinely bilingual. Unset/empty in code falls back to `en,ar`; see *ASR language pinning — code-switched rap* below before changing the default. |
| `FANOPS_ISOLATE_VOCALS` | `1`/`true`/… (default **ON**) \| `0`/`false`/`no`/`off` | Strip the beat with Demucs **before** ASR (`vocals.isolate_vocals`). The biggest accuracy lever for music/rap. **Fail-closed**: if Demucs is missing, times out, exits nonzero, or leaves no stem, isolation raises and the source is set to error. The mix is not transcribed. |
| ~~`FANOPS_CREATIVE_VARIATION`~~ | — | **REMOVED** — not a live flag. `Config.creative_variation` does not exist; `tests/test_no_ghosts.py` bans the name. Setting the env var does nothing. Today one owner-moment hook burns at crosspost. See [docs/FLAGS.md](../FLAGS.md). |
| `FANOPS_ACCOUNT_CASTING` | `1`/`true`/`yes`/`on`/unset (default **ON**) \| `0`/`false`/`no`/`off` | Account-First per-account MOMENT casting (Face 3). When ON, each active account is cast up to `FANOPS_CAST_PICK_BUDGET` of its best persona-fit moments (LLM-driven selection, bounded by the batch target); crosspost then fans a cast moment ONLY to its accounts (an uncast moment falls through to fan-to-all). **DEFAULT ON** — set `FANOPS_ACCOUNT_CASTING=0` to restore the legacy fan-to-all path. **Fail-open**: any casting error ⇒ the moment fans to all (today's behavior). |
| `FANOPS_VARIANT_LEARNING` | `1`/`true`/`yes`/`on` (default **OFF**) \| unset/`0`/`false`/… | Creative variation **v2** — closes the A/B loop on the caption-bias side (backlog j follow-up). When ON, `request_captions` asks the gated scorer (`variant_learning.best_hooks`) for each surface's trustworthy winning hook and appends a `learned_hooks` style cue to the caption request (`caption_prompt` renders it as "lean toward this STYLE, do NOT copy verbatim"), so the next caption is biased toward what already won. Independent of the removed creative-variation flag (see FLAGS.md). **DEFAULT OFF** — opt-in. **Fail-open**: gate not met / any error / old ledger ⇒ no hint, today's behavior (a learning failure can never block a caption or hold a clip). **Reversible**: flip OFF and the very next request reverts (nothing persisted but this opt-in hint). Touches **none** of the amplify/`_delete_moment_cascade` path (C1) — auto-propagation into amplify is still out of scope. The digest's "Lift by variant" section shows each surface's loop state ("learning ACTIVE" vs "gathering data") via the same scorer. |
| `FANOPS_VARIANT_MIN_POSTS` | int (default **3**) | Trust-gate part 1 for `FANOPS_VARIANT_LEARNING`: the minimum analyzed posts a hook variant must carry before its measured lift is trusted enough to bias the next caption. The early-noise guard (with 2 accounts, acting on 1–2 data points is the noise-amplification trap). A non-int value falls back to the default. |
| `FANOPS_VARIANT_MIN_GAP` | float (default **10.0**) | Trust-gate part 2 for `FANOPS_VARIANT_LEARNING`: the leader's mean `lift_score` must beat the runner-up's by at least this margin to emit a hint (same lift_score scale as the HOLD-gate lift floor — a real margin, not noise). Below it ⇒ no hint, the loop stays open for that surface until data accrues. A non-float value falls back to the default. |
| `FANOPS_VARIANT_AMPLIFY` | `1`/`true`/`yes`/`on` (default **OFF**) \| unset/`0`/`false`/… | Creative variation **v3 — variant-gated AMPLIFICATION** (the auto-propagate follow-up, backlog j). The **first** feature to touch the amplify/`_delete_moment_cascade` path (audit C1), so it is the **KILL SWITCH** and **DEFAULT OFF**. When ON, a per-account hook variant that has earned a **SUSTAINED** win auto-amplifies its source via the existing `adjust.amplify` (reopen source → mine more moments), injecting the winning hook as `extra_guidance` so new moments inherit the winning creative. Runs as a SEPARATE, independently-guarded pass in `fanops run` (its own flag + the live-backend+key guard + its own try/except), and is also runnable via **`fanops amplify-variants`**. **AMPLIFY-ONLY** — it never calls `retire`/`_delete_moment_cascade`/`set_*_state(retired)` (AST-proven), so a wrong "this won" signal can never delete/unpublish LIVE content; the C1 cascade's live-lineage preservation is inherited unchanged (the amplify it triggers retires the already-posted winning *moment* with its live post preserved, exactly as the v1/v2 learn-loop already does). **Fail-SAFE**: flag off / gate unmet / any error ⇒ ledger CONTENT byte-identical (the streak counters are inert when off). **Reversible**: flip OFF and v3 stops acting immediately. The digest's "Variant amplification" section shows each surface's streak state ("amplified" / "building streak (n/MIN)" / "gathering data"). |
| `FANOPS_VARIANT_AMPLIFY_MIN_POSTS` | int (default **8**) | v3 trust-gate part 1 (stronger than v2's `FANOPS_VARIANT_MIN_POSTS`=3): the winning hook must carry at least this many analyzed posts before its win is trusted enough to AMPLIFY (a far more consequential act than v2's caption-bias). A non-int value falls back to the default. |
| `FANOPS_VARIANT_AMPLIFY_MIN_GAP` | float (default **25.0**) | v3 trust-gate part 2 (stronger than v2's `FANOPS_VARIANT_MIN_GAP`=10): the winner's mean `lift_score` must beat the runner-up's by at least this margin. A non-float value falls back to the default. |
| `FANOPS_VARIANT_AMPLIFY_MIN_STREAK` | int (default **3**) | v3 trust-gate part 3 — the core NEW safety property (no v2 analogue): the SAME hook must have led the gate across at least this many DISTINCT evidence windows (new analyzed-post batches) before amplifying. `≥ 2` means "never act on a single window". A non-int value falls back to the default. |
| `FANOPS_VARIANT_UCB` | `1`/`true`/`yes`/`on` (default **OFF**) \| unset/`0`/`false`/… | Creative-variation **v3**: select the deterministic **UCB1 bandit** (`variant_learning.ucb_rank`) as the OWN-surface caption-bias allocator instead of v2 gated-greedy `best_hooks` (balances explore vs exploit; never silent once any variant data exists). INDEPENDENT of `FANOPS_VARIANT_LEARNING` (still the master gate — UCB is inert if learning is OFF). Does **NOT** affect amplify (keeps the `best_hooks` floor — the exploratory bandit can never become a C1 amplify authorization; tested + mutation-proven). **DEFAULT OFF** — opt-in; unset/empty/other ⇒ v2 greedy behavior. |
| `FANOPS_VARIANT_UCB_C` | float (default **√2 ≈ 1.414**) | UCB exploration weight `c` in `score = mean_lift + c·sqrt(ln N / n)`. `0` = pure greedy (mean decides); larger = more exploration of under-sampled hooks. Negative/unparseable ⇒ default. |
| `FANOPS_VARIANT_TRANSFER` | `1`/`true`/`yes`/`on` (default **OFF**) \| unset/`0`/`false`/… | Cross-account / cross-surface learning **transfer** (v2 follow-up, backlog j). When ON, `request_captions` may bias a **COLD** recipient surface (no trustworthy winner of its own yet) toward a hook STYLE proven on **other same-platform** surfaces — fed in as `learned_hooks_transferred` (a SEPARATE, weaker payload key than v2's `learned_hooks`; `caption_prompt` renders it BELOW the own-surface block as a lighter "working elsewhere on this platform — don't copy verbatim" nudge). Gate is STRICTER than v2's: a style must be the v2-gated winner on `≥ FANOPS_VARIANT_TRANSFER_MIN_DONORS` (default **2**) distinct donor surfaces, capped at `FANOPS_VARIANT_TRANSFER_MAX_HOOKS` (default **2**). Independent of the removed creative-variation flag / `FANOPS_VARIANT_LEARNING`. **DEFAULT OFF** — opt-in. **Fail-open**: flag off / no qualifying donor / no accounts registry / any error / old ledger ⇒ no prior, today's behavior. **Anti-homogenization**: a surface with its OWN winner borrows nothing (own-wins); transfer is STYLE not verbatim; persona-ranked (deterministic). Touches **none** of the amplify/`_delete_moment_cascade` path (C1) — enforced by the isolation tests. The digest's "Lift by variant" section shows a cold surface as "borrowing platform signal". |
| `FANOPS_VARIANT_TRANSFER_MIN_DONORS` | int (default **2**) | Transfer gate (stricter than v2's): a hook style transfers to a cold recipient only if it is the v2-gated winner on at least this many DISTINCT other same-platform donor surfaces. One surface's local win is not yet a platform-level signal. A non-int value falls back to the default. |
| `FANOPS_VARIANT_TRANSFER_MAX_HOOKS` | int (default **2**) | Cap on how many borrowed styles a single caption request may carry (anti-homogenization — even a popular style-cluster cannot flood one caption). A non-int value falls back to the default. |
| `FANOPS_ESCALATION_BUDGET_USD` | float (optional) | Spend cap knob. |

**Optional override file — `00_control/tuning.json`** (audit b). An operator can re-tune the
brand-risk HOLD gate and the optimization target **without a code change** by writing this
OPTIONAL file (`cfg.tuning()`, `src/fanops/config.py`):

```jsonc
{ "offbrand_en": ["...regex...", "..."],   // REPLACES caption._OFFBRAND_EN when present
  "offbrand_ar": ["...regex...", "..."],   // REPLACES caption._OFFBRAND_AR when present
  "lift_weights": { "saves": 4.0, "shares": 4.0, "retention": 3.0, "reach": 0.001, "likes": 0.05 } }
```

An **absent file or a missing key falls back to the in-code default** (so existing behavior is
unchanged and no new REQUIRED file is introduced). It is read at most once per stage and **not
cached**, so an edit takes effect on the next stage with no process restart. Unlike a control
file (`accounts.json`/`ledger.sqlite`), a corrupt/unreadable `tuning.json` **never crashes** an
autonomous run — it logs a warning and falls back to all defaults.

### Cutover-safety preflight — the silent-zero-output guard (SAFETY feature)

`fanops advance` and `fanops run` call `_check_preflight(cfg)` (`src/fanops/cli.py`) **before**
doing any work, right after `_check_accounts`. It **refuses to run (exit 2, one-line message to
stderr, no traceback)** for the env mismatches that would otherwise make the pipeline do
credentialless *nothing* — the #1 cutover trap (LLM-CLI login, Zernio). When `claude`
(`cfg.llm_cli_binary`) is on PATH, preflight
requires its login probe, `claude auth status --json` (no tokens spent), to pass:

- **`claude` is on PATH but not signed in on the Claude plan** — the probe fails, reports `loggedIn`
  false, or names an auth method other than `claude.ai` (a `claude auth login`) or `oauth_token` (a
  `claude setup-token` token): `api_key` / `api_key_helper` bill the Anthropic API, `third_party` a cloud
  provider. Every LLM call would be refused, so the run stops before the first one. Run
  `claude auth login` with your Claude account; for unattended runs, see setup step 5. A missing `claude`
  binary is not this refusal: it is a failing dependency row — LLM stages stop, publish and reconcile
  still run.
- **Any channel routed to `zernio` but `ZERNIO_API_KEY` unset** — publishing would fail auth.

The **default `dryrun` + `manual` config (no keys) trips neither and passes cleanly (exit 0)**,
so the offline pipeline is unaffected. This is a *safety* feature: a misconfigured live cutover
now fails loudly and immediately rather than running green-but-empty until a monitor notices.

---

## Content discovery + review intake (pre-ingest, optional)

Before the pipeline ever runs, you can scan a folder of your own footage for candidates and
**approve only the keepers** — so rejects never cost a clip/transcribe/LLM cycle. This stage is
**cheap by design**: a filesystem scan + one `ffprobe` + one thumbnail frame per candidate, and
**no transcription, no LLM, no signal detection** (that expensive work happens only after intake,
on approved items). It does not touch the existing pipeline — it only decides what reaches
`01_inbox/`.

1. **`fanops discover <folder>`** — scans `<folder>` for media files (the same media-extension
   + **PII-filename exclusion** as `ingest`, so a `passport scan.jpg` or `tax return.mp4` is never
   listed). For each **new** candidate it writes a `<id>.jpg` thumbnail + a cheap-metadata entry
   (bytes, mtime, dimensions, duration) into `00_review/manifest.json`. The originals are **not**
   copied (least cost). Re-scanning is idempotent and **dedups against the ledger** — content whose
   SHA-256 is already a known Source is skipped, so you never re-review what's already ingested. An
   unknown/empty `<folder>` exits 2 with a one-line message (no traceback).
2. **Review `00_review/` in Finder** and **move the keeper thumbnails into `00_review/approved/`**.
   The thumbnail filename is the entry id, so moving it is the approval — drop the rejects, keep the
   winners. (ffmpeg absent ⇒ the candidate is still listed from metadata, just without a thumb.)
3. **`fanops intake`** — for each approved thumbnail, resolves its original via the manifest and
   **copies that original into `01_inbox/`**. Only approved content enters the pipeline; rejects
   never do. Intake is **idempotent** (an already-intaken entry is recorded in
   `00_review/intaken.json` and not re-copied) and **missing-safe** (a stale/vanished original is
   reported as `missing`, never a crash).
4. **`fanops advance` / `fanops run`** then clips + captions + schedules the approved originals
   through the normal loop below.

```bash
fanops discover ~/Footage/raw   # scan a folder -> thumbnails + metadata into 00_review/ (CHEAP: no LLM)
# … browse 00_review/ in Finder, move keepers into 00_review/approved/ …
fanops intake                   # copy ONLY the approved originals into 01_inbox/
fanops advance                  # now the normal pipeline clips/captions/schedules them
```

---

## Daily loop (hand-answering gates)

Gates are answered ONLY by the LLM (`fanops respond`/`run` shell `claude`), but you can still
review and hand-answer them in the Studio Gates tab — or, at the file layer, by writing the
`*.response.json` files yourself. This section describes that human-in-the-loop cadence.

1. **`fanops advance`** — ingests any drops, transcribes, detects signals, and opens the
   pending **moment** requests. It pauses there; `status`/`digest` show
   `awaiting_moments`.
2. **Answer the pending requests** in `04_agent_io/requests/` by writing the matching
   `*.response.json` files. A moment response is a `MomentDecision`; a caption response
   is a `CaptionSet`. (Each request carries a `request_id` you echo back so the response
   correlates — see `agentstep.py`.) The creative instructions you are answering *to*
   live in `context.md` and are injected into each request as `guidance`.
   - Or run **`fanops respond`** to answer them automatically with the LLM responder
     (`claude`, on your Claude plan login — this is the default answer path).
3. **`fanops advance`** again — ingests the moment decisions, renders the per-aspect
   clips, and opens the **caption** requests. Answer those the same way (or `respond`),
   then `advance` once more to crosspost and publish what is due.
4. **On a cadence (e.g. daily/weekly): `fanops track` then `fanops adjust`** — pull
   performance and amplify winners / retire losers (see *The feedback loop* below).
5. **`fanops gc` weekly** — reclaims disk by deleting the `.mp4` files of
   retired/analyzed clips older than `--keep-days` (default 30). The ledger record and
   the post's cached media URL persist; only the dead local file is removed. Transcripts
   are tiny and left in place.

`fanops digest` rewrites `00_control/ledger_digest.md` (counts, holds, failures,
pending) on demand; most commands also refresh it. Among its sections is an explicit
**`## Pending agent gates (responder has not cleared)`** block (E3) that lists every
unanswered gate by **kind + key** (`- moments: <key>` / `- captions: <key>`) — the word
"pending" is the searchable signal an operator/monitor greps for. A gate the responder has
**cleared** (its `*.response.json` echoes the latest `request_id`) drops out of the section,
so a gate that **persists** there across runs is a real stuck/unanswered gate (see *Heartbeat
/ dead-man's-switch* — a persistently-pending gate + `published_in_run==0` is the signature of a
silently-unauthed responder).

---

## Unattended loop

```
fanops run [--base-time T]
```

`run` drives the gates with the LLM responder and advances until the pipeline is
**stable** (no pending moments **and** no pending captions), up to **10 iterations**. Gates
are answered ONLY by the LLM, so unattended operation just needs `claude` on `PATH` and
logged in on your Claude plan (`claude auth login` — see below); the preflight hard-fails (exit 2) if it
is not logged in.

**The learning loop closes inside `run` (E1).** After the respond→advance loop converges,
`run` runs one `track`+`adjust` pass — `pull_metrics → classify_outcomes → amplify → retire`
(`src/fanops/cli.py`) — so an unattended deployment makes more of what works without a
separate `track`/`adjust` cron. It is **gated by the identical reconcile guard**
(`cfg.is_live and cfg.live_route_exists`, matching the live reconcile guard at `pipeline.py`): in the default **dryrun** backend (or with no key) the
pass is **never entered** — no metrics fetch, no amplify, no state change — so the offline
pipeline behaves exactly as before. The pass runs in its **own** `Ledger.transaction` (lock-safe;
it cannot race the next advance) and runs **once**, textually after the bounded respond/advance
loop, so it can never fire before convergence or twice. Any failure (`pull/classify/amplify/retire`
hiccup) is logged as `learn error` to `run.log` and **swallowed** — it can never crash the
unattended run; the exit code stays 0. Amplification is bounded per source (see *The feedback
loop* → `max_amplify_per_source`) so the autonomous responder can't grow one source endlessly.

### Heartbeat / dead-man's-switch (B5 / E2)

Every `run` and `advance` emits **one** heartbeat line: printed to **stdout** as JSON **and**
appended (mode `a`) to `07_reports/run.log` via `get_logger`. It is emitted once per command —
never inside the `range(10)` loop. An **external** monitor (a `cron`+`mail` job, or PagerDuty)
diffing consecutive run.log lines uses it to distinguish *alive-but-idle* from *cron is dead*:

```json
{"heartbeat": "2026-06-02T10:03:24.582671+00:00", "fanops_version": "0.3.0", "published_in_run": 0, "last_published_age_hours": null}
```

| Field | Meaning | How a monitor alerts on it |
|---|---|---|
| `heartbeat` | a **live** ISO-8601 UTC clock (`datetime.now(timezone.utc)`) — changes every invocation | the timestamp is **frozen / no new line** ⇒ **the cron itself is dead** (the process never ran). The changing ts is the load-bearing signal; a present-but-stale file would otherwise hide a dead scheduler. |
| `fanops_version` | the running build | a stale binary is visible in the alert stream |
| `published_in_run` | posts published **this run** (a set-difference THIS-RUN delta, **not** the cumulative total) | **`0` across N consecutive runs** ⇒ the pipeline is stuck — alert on "0 published in N runs" |
| `last_published_age_hours` | hours since the most-recent published post's scheduled time (2 dp; `null` when nothing published / the time is unparseable) | alert on "last post age > threshold" |

Example external monitor (out of repo scope, like the cron itself): a job that tails the last
two `\theartbeat\t` lines in `run.log` and pages if (a) the latest `heartbeat` ts equals the
prior one or is older than the cron interval (cron dead), (b) `published_in_run == 0` for the
last N lines (stuck pipeline), or (c) `last_published_age_hours` exceeds a threshold.

**Catching a silently-unauthed responder.** Because the responder shells `claude` using
the host's Claude login (see *the autonomous LLM
responder* below) — a responder that is **running but logged out** (the login ended, or
`claude auth login` was never run on the host) clears nothing and publishes nothing, **without
crashing**: its first refused call trips the breaker, which holds every LLM call and burns no gate
attempt (run.log `llm login_required_tripped`, `responder … login_required`; `fanops doctor` names the
login). The dead-man's-switch is how you catch this failure:
`published_in_run` stays **0 forever** *and* the digest's **"Pending agent gates"** section keeps
naming the same unanswered gates. The heartbeat proves the cron is alive; the zero delta + the
pending-gates list prove it is making no progress — so the operator knows to fix the **login**
(grep `run.log` for `login_required`), not the scheduler.

**Graceful degradation on a fatal auth error.** If a fatal Zernio auth error escapes
the publish step (bad or missing API key, or a `401`), `run` does **not** crash
with a traceback. It prints `run halted: <Error>: <message>` to **stderr** and exits with
**code 1**. This is deliberate: a bad key would otherwise fail every post in turn, so the
run **halts rather than burning the queue** — fix the key and re-run. (A *per-post*
failure such as a media-upload 5xx does not halt; that post is marked `failed`,
retryable, and the run continues.)

**Scheduling** is out of repo scope — the repo ships no cron/launchd entries. Schedule
`run` externally. Example crontab entry (every 30 minutes):

```cron
*/30 * * * * export FANOPS_ROOT=$HOME/FanOps && cd "$FANOPS_ROOT" && /path/to/.venv/bin/fanops run >> run.out 2>&1
```

The `cd /path/to/workspace` is **mandatory when `FANOPS_ROOT` is unset**: without it, `Config()` falls
back to cwd and silently reads/writes the wrong ledger. **Canonical root:** export `FANOPS_ROOT` to the
directory that *contains* `MohFlow-FanOps/` (live default: `~/FanOps`). Launchd plists bake
`WorkingDirectory=$FANOPS_ROOT`; cron/SSH shells must export the same var (or `cd` there) before any
`fanops` verb.

**Overlapping runs — three locks, three scopes.** FanOps uses three distinct `fcntl.flock` locks; they
do NOT substitute for each other:

| Lock | Path | Scope | What it serializes |
|---|---|---|---|
| **Run lease** | `00_control/.run.lock` | per-workspace | the **respond→write_request→advance** converge loop (one driver at a time). A second `fanops run`, Studio Prepare, or standalone `advance` gets a typed `RunBusyError` (`run busy (pid N)`) and does **nothing** — no gate is re-seeded mid-model-call. The daemon `--loop` acquires per iteration and skips a tick on busy. `kill -9` self-heals (kernel releases the flock). Probe liveness with a non-blocking acquire, **not** lockfile existence. |
| **Ledger lock** | `00_control/ledger.lock` | per-workspace | **commit** — each `Ledger.transaction` holds the flock across load→mutate→save. Slow I/O (metrics fetch, reconcile polls, `yt-dlp`) stays OUTSIDE. Overlapping writers wait briefly, then `LockBusyError` — never a clobber. |
| **Stage lock** | `04_agent_io/.locks/<stage>/<key>.lock` | per-(stage,source) | **slow producer subprocess** (transcribe/framing/keyframes) — so two whisper runs on the same audio never stack. |

Each `advance()` pass runs inside a **run lease** when invoked as a top-level driver (`fanops run`,
`fanops advance`, Studio Prepare/Advance). `advance()` called **inside** an already-leased driver does
not re-acquire. Recovery verbs (`retry-source`, `resolve`, …) use only the **ledger lock** — a mid-run
commit can still surface `LockBusyError`; retry the mutate, not the run.

The slow claude responder call runs **outside** the ledger flock (by design) but **inside** the
run lease when a driver holds it — the `request_id` TOCTOU guard in `responder.py` detects a mid-call
re-seed but cannot repair it; the run lease is the cross-driver prevention it always lacked.

**Recovery verbs and concurrent runs:** because they only mutate the local ledger under the flock,
they are safe while no driver holds the run lease; if a `run` is mid-pass they wait briefly on the
ledger lock, then `LockBusyError`-skip.

On macOS a launchd `StartInterval` agent is the equivalent. Note that creating those
scheduled jobs (CronCreate / system scheduled-tasks) is an environment concern, **not**
something this repo manages.

---

## Recovery verbs — manual intervention for non-self-resolving states

Four verbs are the operator's hands-on surface for the states the automatic pipeline
**cannot** resolve on its own. Each is a tight, **local-only** `Ledger.transaction` (no
network call, so no auth needed), and each exits **2** with a one-line message if the
target id doesn't exist or is in the wrong state — never a traceback. Source:
`src/fanops/cli.py`.

| Verb | When | What it does |
|---|---|---|
| `fanops resolve <post_id> <published\|failed> [--url U]` | a post is stuck in `needs_reconcile`/`submitting` and `fanops reconcile` can't auto-resolve it (the scheduler never returns a terminal status), or you do not want to wait the day a post with no real submission id takes to go back in the queue — the operator checks the platform by hand | forces the post's state to ground truth. `published` (optionally records the live URL via `--url`) or `failed` (safe to re-queue). The documented human-reconcile escape hatch (audit H1). |
| `fanops unhold <clip_id>` | a clip is parked `held` by the brand-risk gate and a human has reviewed/corrected the caption | clears `held`/`held_reason` and resets the clip to `captions_requested` so the next `advance` re-ingests the corrected captions. |
| `fanops retry-source <source_id> [--from-stage auto\|catalogued\|transcribed] [--force]` | a source is quarantined in `error` / `moments_empty`, or a terminal source (`moments_decided`, …) needs a full T0 rewind | **AUTO** (default): an errored source with a good transcript resumes at `transcribed` (re-enters at signals — MOL-121). `--from-stage catalogued` clears `meta["transcribed"]` for a full re-transcribe (but on-disk whisper JSON may still short-circuit adoption). **`--force --from-stage catalogued`** (MOL-471): explicit operator gate — purge transcript/signals/vocals caches, discard `moments` + `moment_hooks` gates, `reconcile_moments` away (respects protected posts), clear transcript/language, rewind to `catalogued`. Refuses terminal sources without `--force` (exit **2**). |
| `fanops retry-metrics <post_id>` | a `published` post's metrics never landed in a `track` pass | a no-op state confirmation — the post stays `published` so the next `track` re-pulls its metrics. Exits **2** if the post isn't `published` (nothing to re-pull). |

These are the manual counterpart to the automatic reconcile/quarantine machinery: the
pipeline quarantines a bad unit (per-unit `error` state) and parks an ambiguous post
(`needs_reconcile`) on its own, but a **human** decides when the underlying problem is
fixed and the unit should re-enter the flow. Because they only mutate the local ledger
under the flock, they are safe while no driver holds the run lease; if a `run` is mid-pass they wait
briefly on the ledger lock, then `LockBusyError`-skip (see *Overlapping runs — three locks* above).

---

## Speech-trust tier upgrade — pre-PR #619 sources

Sources transcribed **before** the speech-trust layers landed (PR #619) may still carry ledger rows
or on-disk whisper JSON whose segments lack a persisted `trust_tier` stamp (legacy transcript
shape). **Runtime production gates are safe without migration:** `segment_trusted` /
`trusted_segments` / `window_has_trusted_speech` live-evaluate via `_trust_tier` when the stamp is
absent, so subs, snap, pick prompts, hook excerpts, and framing classify still consume **full-tier
only**. Studio Library and Gates may show `degraded` / `rejected` chips on those rows for operator
honesty.

When an operator wants **fresh full-tier stamps** on disk (clean Library transcript, re-opened
moment gates on trusted speech, or a source stuck on degraded cache that `_adopt_cached_transcript`
refuses):

1. **Force T0 rewind** — purge stale whisper/signals caches so adoption cannot short-circuit:

   ```bash
   fanops retry-source <source_id> --from-stage catalogued --force
   ```

   (MOL-471: also discards `moments` + `moment_hooks` gates and reconciles away unprotected
   moments; respects protected posts.)

2. **Re-transcribe** — `fanops advance` (or `fanops run` until the source passes transcribe).
   `_finalize_segments` stamps `trust_tier` + `trusted` on every segment; incomplete quality
   metadata is refused at adopt and triggers a real whisper run.

3. **Verify** — open Studio **Library** for the source (tier chips) or inspect
   `04_agent_io/transcripts/<stem>.json` — each segment should carry `trust_tier: "full"` when L1+L2
   pass.

**Stale pending gates:** gates opened **before** upgrade may still show untrusted segments in the
transcript panel; click-to-fill skips `degraded` / `rejected` rows (`gates.js`). Discard or
re-request those gates after the force-retry transcribe completes.

Without `--force`, `--from-stage catalogued` alone clears ledger transcribed state but **on-disk
whisper JSON may still be adopted** if it passes the quality-complete check — use `--force` when the
goal is a guaranteed re-run with fresh stamps.

---

## ASR language pinning — code-switched rap (MOL-475)

**Problem.** The default `FANOPS_ASR_LANGUAGE=en,ar` sets `multilingual=True` in
`src/fanops/_fwrun.py` — faster-whisper then runs **per-segment language detection over its full
supported language set** (the comma list does **not** restrict candidates to EN and AR only). On
Arabic-primary rap with occasional English ad-libs, that can **flap** between scripts mid-verse —
gibberish or wrong-script lines in the transcript, which then poisons moment selection and burned-in subs.

**Phase 1 (least intervention — operator pin, no code default change).** For an Arabic-rap batch where
the verses are Arabic-primary, set in the **runtime `.env`** (repo root, read at process start):

```bash
FANOPS_ASR_LANGUAGE=ar
```

A single value forces `language="ar"` with `multilingual=False` for the whole source — typically
~3× faster decode and more coherent Arabic lyrics when English is sparse. **Do not change the code
default** (`en,ar`) without A/B evidence; mixed EN directing + AR verses in one take still need the
comma list.

**Required A/B diagnostic (on a T0-reset source).** Run this once per problematic source (or a
representative clip from the batch) before committing to the pin:

1. **T0 reset** — purge stale transcript caches so the next transcribe is fresh (MOL-471):

   ```bash
   fanops retry-source <source_id> --from-stage catalogued --force
   ```

2. **Arm A — default multilingual** — ensure `FANOPS_ASR_LANGUAGE` is **unset** or explicitly
   `en,ar` in `.env`. Run **`fanops advance`** (or `fanops run` until the source transcribes).
   Open `04_agent_io/transcripts/<stem>.json` and **listen/read** the lyrics (operator ear is the
   judge).

3. **T0 reset again** — same `--force --from-stage catalogued` (step 1). Stale on-disk JSON would
   otherwise short-circuit adoption.

4. **Arm B — Arabic pin** — set `FANOPS_ASR_LANGUAGE=ar` in `.env` (restart any long-lived `fanops
   studio` / daemon so the env reloads). **`fanops advance`** again on the same source.

5. **Decide from evidence:**
   - **`ar` coherent, `en,ar` flappy** → keep `FANOPS_ASR_LANGUAGE=ar` for this batch (Phase 1 pin).
   - **Genuinely bilingual** (substantial English and Arabic both need correct text) → **do not force
     `ar`**; file a follow-up for segment-aware language handling instead.
   - **Ambiguous / unsure** → leave default `en,ar`, ship T0+T2, re-run A/B on another representative
     clip before pinning.

**Wiring (for operators tracing config).** `FANOPS_ASR_LANGUAGE` → `Config.asr_language`
(`src/fanops/config.py`) → `fw_cmd(..., cfg.asr_language)` → `fanops._fwrun --language …`
→ `_fwrun.transcribe_to_json` (comma list ⇒ `multilingual=True` over all Whisper languages, **not**
a candidate pin; single value ⇒ forced language for the whole source).
Demucs vocal isolation (`FANOPS_ISOLATE_VOCALS`, default ON) should stay on for rap regardless of
language pin.

---

## Scheduling vs publishing — IMPORTANT (deviation from the original plan)

The original plan implied `--base-time` *was* publish time. **It is not.** The real
behavior:

- **`--base-time T` is the schedule ANCHOR only.** Crosspost
  (`src/fanops/crosspost.py::surface_time`) staggers each surface's `scheduled_time` to a
  point **after** T — a per-(account, platform, clip) deterministic offset (anchor up to
  ~50 min) plus a fixed 40-min step per index with a bounded 0–29 min jitter. The step
  strictly exceeds the jitter so the schedule is **monotonic** in index (a later post can
  never land before an earlier one), and the clip is part of the seed so two clips never
  collide on the same minute on one surface (AUDIT H1/H2). Staggering is an **opsec**
  requirement: the "independent" accounts must not post in lockstep.
- **The publish step publishes whatever is due as of REAL wall-clock NOW**, *not* as of
  `base_time`. `advance` calls `publish_due(led, cfg, now=None)`, and `now=None` means
  `datetime.now(timezone.utc)` (`src/fanops/post/run.py`). A post is published only when
  its staggered `scheduled_time <= actual now`.

**Consequence:** a single `advance` (or `run`) **schedules into the future**; a *later*
pass — run after those staggered times have arrived in real time — is what actually
publishes them. You schedule now, you publish later.

**Same-pass publish (e.g. a backfill you want live immediately):** pass a `--base-time`
that is **in the past**, far enough back that even the staggered offsets (anchor + up to
~50 min + index spread) land *behind* real-now. Then the same pass that schedules them
also finds them due and publishes them. Picking `T = now` will **not** publish in the
same pass, because every staggered time is pushed after `T`.

---

## The feedback loop — `track` then `adjust`

**`fanops track [--window 30d]`** pulls per-post metrics and moves published posts to
`analyzed`:

- On a **live backend with creds**, pulls metrics from the live publish backend (Zernio) and moves
  published posts to `analyzed`. If no live route / backend creds, it **skips cleanly** —
  `track skipped: ...` — rather than erroring.
- Matches metric rows to posts by `submission_id`; **failed posts are skipped** (they
  have no real lift and must never enter the winners pool).
- Computes a **`lift_score`** that weights **saves / shares / retention over likes**
  (likes are near-noise). The default weights live in `track._W`
  (`saves 4.0, shares 4.0, retention 3.0, reach 0.001, likes 0.05`). Re-weight either in code,
  or — without a code change — via `00_control/tuning.json` → `lift_weights` (audit b; see
  *Optional override file* above), if the backend exposes different fields or you want
  engagement-rate over raw reach.

**`fanops adjust [--winner-pct 0.3] [--retire-pct 0.2] [--lift-floor 20.0]`** ranks the
analyzed posts and acts on the tails (`src/fanops/adjust.py`):

- **Winners — amplify the top `--winner-pct` (default 0.3).** For each winner it
  **re-opens a fresh moment search on that winner's SOURCE**, injecting the winning
  moment's signature as guidance ("a moment like X hit hard — find MORE in that vein,
  don't repeat the timestamps"). This is *make more of what works*: the next `advance`
  answers the fresh request and reconciles new clips into the set.
  - **Per-source amplify budget (E1).** `amplify(led, cfg, winners, *, max_amplify_per_source=3)`
    caps how many times a single source can be re-mined, tracked on
    `src.meta["amplify_count"]` (a **missing** key counts as 0, so existing sources keep
    amplifying until they hit the cap). At/over the cap the source is **skipped entirely** —
    no fresh moment request is written, no `moments_requested` state flip — so the autonomous
    learning loop inside `fanops run` cannot grow one viral source without bound. Only a
    **successful** amplify increments the count (a winner whose lineage no longer resolves to a
    source is skipped without consuming budget).
- **Losers — the floor is the trigger; `--retire-pct` is only a cap.** A post retires when it
  scored **below a fraction of the pool's own median** (`adjust._RETIRE_LIFT_RATIO`), and
  `--retire-pct` (default 0.2) bounds how many one pass may take. Ranking alone never retires
  anything: `round(n * retire_pct)` over a bottom slice always names somebody, so while rank
  decided retirement the pass could not retire *nothing*. A pool whose worst posts sit near its
  middle now retires **nobody**. `--lift-floor` survives as an **additional operator ceiling**
  (applied with `min()`), so it can only make a pass more conservative — raising it can no
  longer force the whole bottom slice out.
- **A pool, not a data point.** No retirement at all below `adjust._MIN_SCORED_N` scored posts
  or `_MIN_DISTINCT_SCORES` distinct scores — the signal thresholds every sibling actuator
  already carries (`validation_gate._MIN_ATTRIBUTED_N` / `_MIN_VALUES`, `variant_min_posts`). A
  post whose lift is `lift_degraded` is spared. **Winners are gated by none of this** — amplify
  only mints work. The intent is to drop genuine duds without **draining the artist's
  catalogue** every pass.
- **Retiring suppresses the whole lineage.** `retire` calls `retire_clip`, and **if no
  sibling clip of that moment is still live, it retires the MOMENT too** — otherwise the
  render guard would re-render the moment into a fresh live clip on a later pass and
  silently undo the retirement.

> Ranking is currently **global** across all sources, not per-source. Because the floor is
> derived from the ranked pool's median, a low-reach source's clips are judged against that
> shared median rather than their own — per-source ranking is in the backlog.

---

## The autonomous LLM responder (F02 / F13; audit B1 / H2 / N1)

The system answers its own gates autonomously with a model — no human in the loop. The responder (`src/fanops/responder.py::LlmResponder`) reads each
pending request, calls the model, validates the output against the gate's schema, and writes
the response file. **`get_responder(cfg)` returns a working responder out of the box** — `claude`
is the only CLI; there is no stub to fill.

**Transport — the Claude Code CLI, not an SDK.** The default model (`_default_claude_model`) shells
`claude -p` via `src/fanops/llm.py::claude_json` → `_claude_json_meta`: one invocation for every call,
`--safe-mode --input-format stream-json --output-format stream-json --verbose --json-schema <schema>
--tools "" --no-session-persistence --model <tier>`, from a fresh temp dir. stdin carries one user
message: the frames as inline base64 image blocks, then the prompt. `--json-schema` is the structured
path (`structured_output` on the result line); `--tools ""` keeps the call a pure generator;
`--safe-mode` loads no CLAUDE.md, hooks, skills, plugins or MCP servers. Each call asks for a tier alias
that claude resolves to its current model — `opus` for the moment gates, the tag nominator and the
relevance judge, `sonnet` for captions — unless `FANOPS_LLM_MODEL` names one Claude model for every
call. Chosen over an SDK to keep
one toolchain (no second SDK dependency) and fit the codebase's shell-a-binary idiom (like
ffmpeg/whisper). The prompt is built from a **committed template**
(`src/fanops/prompts.py::moment_pick_prompt` / `src/fanops/prompts.py::moment_hook_prompt` / `src/fanops/prompts_caption.py::caption_prompt`) and paired with the gate's exact
pydantic JSON schema, so most "LLM returned malformed JSON" risk collapses into
`structured_output`.

**Requirement — `claude` on `PATH` AND logged in on the operator's Claude plan (load-bearing).**
The login is the operator's Claude plan — a `claude auth login` with their Claude account, or a
`claude setup-token` token in `CLAUDE_CODE_OAUTH_TOKEN` (setup step 5) — never an API key. Never `--bare`:
under `--bare`, Anthropic auth is STRICTLY `ANTHROPIC_API_KEY` and OAuth/keychain are NEVER read.
`_claude_env` drops every `ANTHROPIC_*` variable from the child env, so a leftover key, proxy or model
pin cannot reach the call, and every `CLAUDE*` variable an enclosing Claude Code session sets
(`CLAUDECODE`, `CLAUDE_CODE_*`, `CLAUDE_EFFORT`, …) except `CLAUDE_CODE_OAUTH_TOKEN` and
`CLAUDE_CONFIG_DIR` (the directory that holds the login). Cron/launchd read the user's login. Failure
modes, both **quarantined per request** (not a crash): if `claude` is absent, `claude_json` raises
`ToolchainMissingError` (a failing dependency row; LLM stages stop); if `claude` is present but not
signed in, the preflight refuses `run`/`advance`, and a call that still runs (Studio Regenerate, a login
that ends mid-run) fails as `LlmAuthError` — held by the breaker below like a quota refusal, so no gate
attempt burns and no source flips to `error`; the probe every window clears it once the login is back
(so a logged-out host yields **zero autonomous content** — check `run.log` for `login_required`, and run
`claude auth login`). `fanops doctor`'s `claude on PATH` row names the login method and, for a stored
login, its end date, with a WARN inside the last 7 days.

**Per-request quarantine (audit H2 / N1).** `answer_pending` isolates each gate: one bad
request logs and leaves *that* gate pending, and never halts the others (mirrors `advance()`'s
per-unit quarantine). A **present-but-schema-invalid** response (`ValidationError`) is logged
with outcome `invalid` and the gate stays pending — distinct from a transient/CLI **`error`**
(audit N1: a malformed answer must not look identical to an absent one). Validation happens
*before* the write, so a rejected response leaves **no** `*.response.json` on disk (never a
half-write). A gate whose call fails (any failure but a rate, quota or login refusal, below) is tried **once
per run pass**: the pass builds one responder, and that responder does not call a request again after
its attempt failed, however many of the loop's respond→advance rounds (`for _ in range(10)`) follow;
`run` then exits cleanly with the gate still awaiting. Its attempt ceiling (`escalation.ATTEMPT_CEILING`)
therefore spans passes, not rounds. At the ceiling a `moments` gate flips its source to `error` and
discards every account's `moments` gate of that source, so no further `moments` call targets the errored
source; it waits for `retry-source`. A `moment_hooks` or `captions` gate at the ceiling writes an empty
answer instead (fail-open).

**Rate, quota and login refusals — one breaker for every LLM call.** A claude refusal for rate, quota or
login is never the gate's or the video's fault: it burns no attempt, logs no `research_fail`, and records
nothing against the source. Quota is the plan's usage limit — a `rate_limit_event` with status `rejected`
on claude's stream, or its `usage limit` / `limit reached` / `You've hit your … limit` wording on a failed
call — and any use of paid overage (`isUsingOverage`), which is never spent silently. A call that times
out while claude waits out a usage limit is quota, not a timeout. A login refusal (`LlmAuthError`) is
claude's wording for a missing, ended or revoked login (`Not logged in`, `Failed to authenticate: …`,
`OAuth token revoked`, …) or a 401. The first refusal trips the breaker in `00_control/llm_breaker.json`
— a quota or login refusal at once (neither clears within a call), a per-minute refusal
(`api_error_status` 429/503/529, or rate wording on a failed exit) after the in-call backoff.
Until the window (`llm._BREAKER_COOLDOWN`) runs out, every LLM call — the three gates, the tag nominator,
the relevance judge, Studio Regenerate, in any process — raises `LlmCallHeldError` without spawning
claude. Then one call probes: a refusal holds
every call for another window; any other answer clears it. `run.log` gets one `llm rate_limit_tripped`
(`login_required_tripped` for a login) line per trip and one `llm rate_limit_cleared`
(`login_required_cleared`), never a line per held call, and `fanops doctor` shows the hold (WARN), naming
the login when that is the cause, until it clears.

**Schemas / payloads** (the model returns a dict that must validate against the gate kind):

- **`kind == "moments"`** → must validate as **`MomentDecision`**. Request `payload` fields the
  prompt sees: `source_id`, `duration`, `transcript`, `signal_peaks`, `language`, `guidance`.
  The schema asks for `{"picks": [{start, end, reason, transcript_excerpt, signal_score}, ...]}`.
  The responder stamps **both** `request_id` (from the live request) and `source_id` (forced
  from the **gate** payload — the gate is authoritative, so a model-hallucinated `source_id`
  cannot win), since both are required by `MomentDecision`.
- **`kind == "captions"`** → must validate as **`CaptionSet`**. Request `payload` fields:
  `clip_id`, `surfaces` (list of `{surface, platform}`), `transcript_excerpt`, `language`,
  `guidance`. The schema asks for `{"items": [{surface, caption, hashtags, language?}, ...]}`
  answering **every** requested surface with the surface key verbatim. `CaptionItem` now carries
  an **optional per-item `language`** field that the model self-declares (committed
  `caption_prompt` requires it); `ingest_captions` validates each declared language against the
  source `language` — normalizing to the base IETF subtag (`en-US`/`EN` == `en`) — and **holds**
  the clip on a true mismatch (AUDIT H5). It is therefore no longer only a HARD RULE in the prompt
  but an enforced ingest check. The responder stamps `request_id` automatically (`CaptionSet`
  needs only `request_id` + `items`).

The `guidance` in both payloads is the verbatim text of `context.md` — the committed prompt
templates pass it through so the model follows the creative brief. Semi-trusted transcript text
is JSON-quoted inside the prompts (injection isolation), so a crafted transcript line cannot
forge instructions.

**To use a different model** (e.g. for tests or an alternate backend): inject a callable —
`LlmResponder(cfg, model=my_callable)`, where `my_callable(kind, payload) -> dict`. The default
claude path is used only when no model is injected.

---

## Publish backends (Zernio, YouTube)

Instagram Reels and TikTok publish through **Zernio** (hosted — `docs/design/zernio-switchover.md`). YouTube Shorts publish
through the **YouTube Data API**, from this Mac (`docs/YOUTUBE_CONNECT.md`). The earlier self-hosted scheduler and the Blotato
`rest`/`mcp` backends were removed — valid `FANOPS_POSTER` values are `dryrun | zernio | youtube`.

**Per-channel routing in `accounts.json` is the source of truth** (set in Studio Go-Live). The global
`FANOPS_POSTER` env var is a legacy bridge only.

- **Zernio** — `ZERNIO_API_KEY`; each channel connected in Zernio and adopted in Go-Live routes to the Zernio
  backend.
- **YouTube** — `YOUTUBE_CLIENT_ID` and `YOUTUBE_CLIENT_SECRET`; `fanops youtube connect <handle>` routes the channel. Its
  metrics are the API's views, likes and comments.
- **A channel still routed to a retired backend** loads and keeps its integration id but routes nowhere: its
  posts stay `queued`, its metrics are skipped, and `FANOPS_POSTER` never bridges it. `fanops doctor` warns and
  Go-Live names it until it is adopted to Zernio (`docs/GOLIVE.md`, *A channel still routed to a retired
  backend*).
- **Metrics** — one Zernio analytics sweep per pass reads every Zernio-routed post, matched by Zernio's post id or
  the platform's own post id (`Post.media_id`), so reels another backend published are read too. Follower counts
  come from Zernio's connected accounts. Meta Graph is not on the `fanops track` path (#1196).

Setup walkthrough: `docs/GOLIVE.md` (choose a path) and `docs/RUNBOOK.md` (linear first run).

A host that ran the retired self-hosted backend has a one-time clean-up (launchd agents, `.env` lines, the
`FANOPS_POSTER` value): `docs/design/zernio-switchover.md`, *What the operator does*, step 4.

---

## Three human-only steps

These cannot be automated and gate a live run:

1. **Create the fan accounts** on the platforms (Instagram, TikTok).
2. **Connect the accounts in Zernio, then adopt them in the Studio Go-Live tab** — connect Zernio (API
   key), Discover → Adopt each channel, `fanops youtube connect <handle>` for each YouTube channel, then go live when
   readiness checks pass.
   See `docs/RUNBOOK.md` steps 1–8. Until an account is `active` with mapped integrations, it is not
   a posting surface.
3. **Review brand-risk HOLDs in the digest.** Clips that tripped the caption guardrails
   (begging / "official" / "link in bio", EN or AR) are held with a reason and never
   post until a human clears them.

   **Clearing a brand-risk hold:** a clip in `held` state is paused for human review (it appears in the digest's "Brand-risk holds" section with the matched reason). To clear it: (1) edit the offending caption(s) in the clip's `*.response.json` under `04_agent_io/requests/` so they pass the EN+AR brand-risk screen, then (2) run **`fanops unhold <clip_id>`** — it clears the hold and resets the clip to `captions_requested`; the next `fanops advance` re-ingests the corrected captions. (See *Recovery verbs* above.)

---

## Human gates (KEEP — confirm-gated by design)

These authority boundaries are **human-by-design**: no flag, daemon tick, or self-heal may
cross them. Each is enforced at the cited symbol, not by convention. Removing a confirm here
is a product change, never a "cleanup".

| Gate | Where enforced | Why it stays human |
|---|---|---|
| **Review → approve** | `ledger.approve_post` — the ONLY promotion `awaiting_approval → queued`; publish paths iterate `queued` only. Bulk approve adds a batch confirm above `actions_approve.BULK_APPROVE_CONFIRM_AT` (15). | Approval is the single structural barrier to a live post. Approved ≠ live; nothing auto-promotes. |
| **Go live** | `golive.go_live(confirmed=True)` — accounts-valid → ≥1 live-ready channel → backlog check → explicit confirm → `_dual_write("FANOPS_LIVE", …)`. `go_dryrun` (safe direction) needs no confirm. | The dryrun↔live flip is the blast-radius switch; a stray POST must never flip it. |
| **Route a channel live** | `golive.set_account_backend(confirmed=True)` (creds present + confirm); `golive.adopt_channels(confirmed=True)`. | Each maps a REAL account to a live provider — creds alone are not consent. |
| **Wipe ledger** | `actions_wipe.confirm_wipe` — typed `CONFIRM_WORD = "REMOVE"` → mandatory snapshot → `snapshot_is_restorable` → `execute_wipe` (re-checks confirm). | Ledger state is production data; a typed word + restorable snapshot is the floor. |
| **Hashtag scrape login** | Log in to Instagram in the account's Safari profile window ("mark", "Personal", "perca"), then `fanops hashtags scrape-login` → `cmd_hashtags_scrape_login`: the Safari seat check. Per scrape user it seats the profile (`ensure_scrape_safari`, reopening a closed window from Safari's File menu) and reads `safari_logged_in` (tab location + DOM, no Instagram API request); a logged-in account's auth hold clears. No instagrapi, no password. Lock produce and remesure measure through the same Safari tab (`ig_web_scrape.open_web_session`). | Instagram refuses instagrapi sessions for these accounts; the Safari profile is the only seat that holds. Reloading a tab already on instagram.com kills the session, so nothing reloads it. |
| **Meta token mint / rotation** | Off-platform + Studio Go-Live write (`META_GRAPH_TOKEN` / `META_GRAPH_TOKEN__<slug>`, write-only). See `docs/META_CREDS_OPS.md`. | Minting/rotating a Graph token is a human credential act. `fanops doctor` makes no `debug_token` call; it FAILs "Instagram tag activity source" once the hashtag remesure saw Meta refuse the token (code 190, `scrape_outage reason=graph_token_expired` in run.log), and the next pass Meta answers clears it. |
| **Release parked footage / re-opens** | `FANOPS_QUEUE_GATE` (default ON) holds new footage pending and PARKS machine-origin re-opens (`adjust.amplify`); the operator releases via the Studio **Make** tab (`actions_run.release_reopens` / `release_batch` / `release_all_held`, live path requires `confirmed=True`). | Auto-ingest and machine re-opens are held so a human decides what enters production. |

**Explicitly OUT OF SCOPE (do not build):** a CLI `approve` that bypasses `ledger.approve_post`;
auto-promotion of `awaiting_approval → queued`; daemon self-heal of IG/Meta credentials
(re-login, token mint/rotate). These are human gates on purpose.

## Named wedges — surface honesty, not auto-ship

Failure classes where the system keeps *looking* healthy while making no real progress. The
design goal is **honest surfacing** (a loud doctor check / logged breadcrumb), NOT auto-remediation
— each fix is an operator act. Point `fanops doctor` at these; do not silence them.

| Wedge | Surfaced by | Operator fix |
|---|---|---|
| **Half-live / one-valid-channel** (banner says LIVE, every publish halts in `queued`) | doctor check *"live route exists (FANOPS_LIVE=1 actually publishes)"* (`is_live and not live_route_exists`); a route-read hiccup logs a `half_live_error` breadcrumb rather than a silent pass. | Route a channel to a provider with creds in Go-Live, or `fanops` back to dryrun. |
| **`FANOPS_ROOT` shell vs daemon plist divergence** (CLI roots at cwd, daemon pinned elsewhere → two ledgers) | `daemon.root_divergence` → `ERROR` + exit 2 on every verb except `fanops daemon status` (which prints both roots). See `docs/CONFIG.md` (Bootstrap). | Export `FANOPS_ROOT` (or `cd` to the workspace) so shell and daemon share one ledger. |
| **Credentials soft-stall** (creds present but dead/logged-out → keeps running, ships/verifies nothing, no crash) | doctor checks *"`claude` on PATH"* (logged-in responder), *"Zernio backend auth ok"*; at runtime the heartbeat's `published_in_run == 0` across N runs + the digest's **Pending agent gates** list. | Re-auth the named surface (`claude auth login`, fix the key) — grep `run.log` for repeated `Not logged in`. |
| **Daemon stale heartbeat** (pump dead/stopped → approved posts silently never send) | doctor check *"publish daemon alive + queue draining (heartbeat + past-due backlog)"* (`_daemon_liveness_check`; FAIL-CLOSED when the heartbeat is absent or older than 3× the tick, or queued posts are past-due). | Restart the pump (`fanops daemon install` / `fanops daemon status`). |
| **Responder pending-forever** (gates never clear → pipeline alive but stuck) | the digest's **`## Pending agent gates (responder has not cleared)`** section (same gate re-named across runs) + the heartbeat zero-delta; doctor's LLM-CLI-on-PATH check catches the misconfig up front. | Fix the login, not the scheduler: `claude auth login`, then re-run. |

**Explicitly OUT OF SCOPE (do not build):** daemon self-heal of IG/Meta credentials, and any
auto-remediation that ships or promotes content to clear a wedge. Wedges are surfaced for a
human to resolve.

---

## Operator runbook — fresh checkout → first real post

The bridge from "code-complete" to "live." Everything below the dashed line in step 5 is
already built and tested; steps 1–3 and the credential exports are the **only** work that
cannot be automated (real accounts, Zernio connections, and secrets). Run the steps
**in order** from the repo root — the canonical script is **`docs/RUNBOOK.md`**.

**1. Create the real fan accounts** *(human-only)* — make the actual Instagram / TikTok
   accounts you intend to post from. This is off-platform; FanOps never creates accounts.

**2. Connect the accounts in Zernio + connect Zernio in Studio** *(human-only)* — follow
   `docs/design/zernio-switchover.md` (*What the operator does*), then Studio Go-Live → **Connect Zernio**
   (API key).

**3. Adopt the accounts in Studio** — Go-Live → **Discover channels (Zernio)** → tick each channel and the
   route confirm → **Adopt selected**. Per-platform integration ids live in `accounts.json`.

**4. Set publish env in `.env`.** Copy `.env.example` → `.env`. The Zernio key lives in the keychain
   (step 2), not here:

```bash
cp .env.example .env
# FANOPS_POSTER=dryrun   # legacy hint; per-channel backends are set in Go-Live
```

**5. Ensure `claude` is logged in on the host** *(required for the autonomous LLM responder)* —
   the responder shells Claude Code (`claude -p`), so it uses your **Claude account login** (your
   Claude plan) — **no API key needed**. Do not set `ANTHROPIC_API_KEY`: the responder drops it from
   the child env, and never uses `--bare` (which would read only that key). Log in once:

```bash
claude auth login                         # one-time: sign in with your Claude account on this host
claude auth status                        # smoke: authMethod claude.ai = your Claude plan (no tokens spent)
```
   NOTE: cron/launchd runs as your user and reads the same login, so a `claude auth login` done
   once in your shell is available to the scheduled `fanops run`. No `ANTHROPIC_API_KEY` export is
   required.

   **Unattended runs.** A `claude auth login` is a stored login that ends: `claude auth status --text`
   shows when on its `Sign-in ends` line, `fanops doctor` names the date and WARNs inside its last 7 days,
   and using claude does not extend it. When it ends, the daemon stops calling the LLM (every call is held,
   no gate attempt burns) until you sign in again. `claude setup-token` makes a one-year token for
   unattended runs: it opens the same browser approval as a login, then prints the token without saving
   it. Put it in the root's
   `.env` (`$FANOPS_ROOT/.env`, e.g. `~/FanOps/.env`), which every tick re-reads, as the line
   `CLAUDE_CODE_OAUTH_TOKEN=…`. Never paste a token anywhere but that line: not in a chat, a ticket, a
   commit or a shell command. `claude auth status` then reports `oauth_token`, which the preflight and
   doctor accept as your Claude plan.
   ──────────────────────────────────────────────────────────────────────────────
   *Everything below is already built — these are verification + scheduling steps.*

**6. Run `fanops doctor` and a dryrun pipeline pass** — confirm toolchain + accounts readiness
   before going live in Studio (Go-Live → readiness checks). The Zernio key is tested when
   you Save & test in the Go-Live tab. The doctor screen requires the ASR engine
   (`faster-whisper`, the `[asr]` extra). Transcribe refuses without it; there is no whisper CLI
   fallback. Install the extra:

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e '.[asr]'
fanops doctor
fanops run    # dryrun default — schedules payloads, posts nothing
```
   Resolve any readiness failures **before** flipping live in Studio.

**7. Schedule `fanops run` + a dead-man's-switch monitor.** Prefer `fanops daemon install` (launchd;
   `WorkingDirectory=$FANOPS_ROOT`) over raw cron. For cron, export `FANOPS_ROOT` (or `cd` to the
   workspace root that contains `MohFlow-FanOps/`) before `fanops run`. `run` responds
   to gates, advances the pipeline, and — on a live backend with a key — closes the learning
   loop (`track`+`adjust`) once per pass:

```cron
*/30 * * * * export FANOPS_ROOT=$HOME/FanOps && cd "$FANOPS_ROOT" && /path/to/.venv/bin/fanops run >> run.out 2>&1
```
   (No `ANTHROPIC_API_KEY` in the cron line — the responder uses the host's Claude login. The cron
   job runs as your user and reads that login, so the one-time `claude auth login` from step 5
   covers it.)
   Then point an **external monitor** at the heartbeat (see *Heartbeat / dead-man's-switch*
   above): page if the `heartbeat` ts stops advancing (cron is dead), or if
   **`published_in_run == 0` for N consecutive runs** (the pipeline is alive but stuck — most
   often a silently-unauthed responder; grep `run.log` for repeated `Not logged in`). This
   monitor is the difference between "a 3am failure looks like it's working" and "you get paged."

After step 7 the system runs unattended. The recovery verbs (*Recovery verbs* above) are your
manual surface when the monitor fires: `unhold` a reviewed clip, `resolve` an ambiguous post,
`retry-source` a quarantined source, `retry-metrics` an unmeasured post.

---

## Integration checkpoints — confirm BEFORE the first live run

Confirm these via `fanops doctor` and the Studio Go-Live readiness panel:

- **Zernio connectivity** — `ZERNIO_API_KEY` set; Save & test succeeds in Go-Live; doctor *"Zernio backend auth ok"*.
- **Per-channel mapping** — every active channel has a Zernio integration id and `backends: zernio`; no doctor warning naming a retired route.
- **Meta Graph (imported-media insights)** — optional: `META_GRAPH_TOKEN` / per-handle tokens for `fanops map-media` and imported-row insights (`pull_imported_insights`). Authored-post lift metrics come from Zernio, not Graph. Scope blocks surface on the Studio Home strip (`insights_blocked.json`), not in `fanops doctor`.
- **Metrics field shape** — IG reach/engagement keys match `track._W`; re-weight via `tuning.json` if needed.

Historical Blotato MCP/rest integration notes were removed — those backends no longer exist in `src/`.

---

## §Backlog — deferred enhancements

Institutional memory of what was intentionally **not** built and why. Two groups:
deferred from the original plan, and surfaced during the build.

**Deferred from the plan**

- **Burned-in hook overlay rendering — DONE (hook-only since PR 994).** `overlay.py` builds a
  styled hook-only `.ass` (top-third `Moment.hook`, Arabic/RTL-safe); `clip.py` burns it via
  the ffmpeg `subtitles` filter chained AFTER the reframe. Transcript captions are **not**
  burned at render (`_transcript_burn_enabled` is always False). **Fail-open**: if this ffmpeg
  lacks the text filter or the hook is empty, the clip renders plain (one `subs_skipped` log
  line) — a clip is never blocked on on-screen text. **Requires a text-capable ffmpeg
  (libass)** — the project's `ffmpeg-full` build has the `subtitles`/`ass` filter; a stripped
  ffmpeg without it falls open (no on-screen text, logged). Font is `FANOPS_SUBTITLE_FONT`
  (default `"Arial Unicode MS"`). `FANOPS_BURN_SUBS` is legacy (ignored at render).
- **Trending-audio selection** — no automatic choice of trending sounds per platform.
- **Timezone / daypart scheduling optimization** — staggering is opsec spread, not
  audience-time-of-day tuning.
- **Per-surface best-window learning** — no learned "best time to post" per surface.
- **Multi-artist tenancy** — single-artist only; no tenancy/isolation for more artists.
- **Richer secrets manager beyond `.env`** — secrets are read from `.env` only.

**Surfaced during the build**

- **(a) Reconcile step (`submitting` + `needs_reconcile`) — DONE (audit H4; refined in Phase D).**
  `fanops reconcile` (and an automatic pass inside `advance`/`run` before publishing) polls
  `GET /v2/posts/{postSubmissionId}` for any stranded post that **has a submission id** and
  resolves it: `published → published` (+ public_url), `failed → failed` (safe to re-queue),
  `in-progress`/`scheduled → left parked`. **Phase D (audit H1):** every crossposted post is now
  stamped at birth with a stable **client idempotency token** (`submission_id = f"fanops_{_hash('idemp',
  post.id)}"`), so a post parked after a pure network timeout is no longer id-less — it carries a
  `fanops_` token and IS polled. A real `postSubmissionId` from the response (2xx or an ambiguous-5xx
  body) overwrites the token. A synthetic client token is not a real scheduler id, so polling it may **404**;
  `reconcile_posts` now **contains that per-post poll error** (mirrors `publish_due`): a fatal
  `AuthError` propagates (halt — every poll will 401), any other poll error leaves THAT post
  **parked, never `failed`** (a poll error is not evidence the post failed — it may be live) and the
  loop continues so later posts still reconcile. A post with no real id (its client token, or nothing once a
  re-queue cleared the token) is not polled: each pass looks for it in Zernio's list by its text, on TikTok only,
  and a day after its last send, still not found, it goes back to a future slot
  (`reconcile.py::_remint_birth_tokens`).
- **(b) Externalize the tunable lists to config — DONE (tail).** The brand-risk anti-pattern
  lists (`caption._OFFBRAND_EN` / `_OFFBRAND_AR`) and the lift weights (`track._W`) are now
  operator-overridable via the **optional `00_control/tuning.json`** (`cfg.tuning()`) →
  `offbrand_en` / `offbrand_ar` / `lift_weights`. When a key is present its list **REPLACES**
  the in-code default; an absent file or missing key keeps the default, so existing behavior is
  unchanged and no new REQUIRED file is introduced. The file is OPTIONAL: a corrupt/unreadable
  `tuning.json` logs a warning and falls back to defaults rather than crashing the run. See the
  *Optional override file* block under *Environment variables* above.
- **(c) REST backoff jitter — DONE (Phase D, D4).** Zernio's create retries are jittered:
  `delay + random.uniform(0, delay)`, doubling (`post/zernio.py::ZernioPoster._create`), so retries no
  longer fire in lockstep across surfaces. They are bounded by `_MAX_RETRIES` and a deadline inside the
  idempotency window, and every retry carries the same `x-request-id`. A `429` past that budget parks
  `needs_reconcile`, never `failed` — the create may already have landed. *(Network errors: a connect that
  never reached Zernio is retried; a read timeout is retried in-window as a replay; any other drop after the
  body was sent parks `needs_reconcile` rather than re-POST — retrying it could double-post.)*
- **(d) Per-source ranking in `adjust`.** Ranking is global; the retirement floor is derived
  from that one global median, so cross-source unfairness is damped but not solved.
- **(e) Media size cap / size-aware upload timeout — DONE (tail).** `upload_media`
  (`src/fanops/post/media.py`) now **rejects an oversize file pre-network** (`_MAX_UPLOAD_BYTES`
  = 500 MB; raises before any HTTP call) and **scales the PUT timeout to the file size**
  (`_put_timeout_for`: ~2 s/MB over a 120 s base, clamped at a 600 s ceiling) so a flat 120 s no
  longer kills a large-but-valid upload mid-stream nor makes a tiny upload wait forever.
- **(f) Operator-recovery verbs (`unhold` / `resolve` / `retry-source` / `retry-metrics`) — DONE (Phase F).**
  The four states that previously required hand-editing the ledger — a brand-risk `held` clip, an
  ambiguous `needs_reconcile`/`submitting` post, a quarantined `error` source, a `published`-but-unmeasured
  post — each now have a one-verb operator path (see *Recovery verbs* above). This closes the audit's
  recurring "operability gap" (every recovery needed a manual ledger edit) and H1's missing human-reconcile
  path. Each is a tight local-only `Ledger.transaction`; unknown id → exit 2, never a traceback.
- **(g) Per-platform duration clamp — DONE (tail), real enforcement.** Crosspost
  (`src/fanops/crosspost.py`) now enforces `PLATFORM_MAX_SECONDS` per surface: the clip's
  playable duration is its moment window (`end - start`), and if that duration is **known
  (> 0) and exceeds the platform's cap**, that **one surface is skipped** (the clip still posts
  to platforms whose cap it satisfies — conservative, never wedges the whole clip). **Unknown
  duration (None/≤0) or a platform with no cap → fail-open (do not skip)**, so the change can
  never silently drop a post on missing data. This replaces the removed false-contract dict
  with real enforcement.
- **(h) Externalize the hardcoded YouTube title fallback — DONE (tail).** The YouTube title
  fallback is now `cfg.artist_name` (`src/fanops/config.py`), set by the optional
  **`FANOPS_ARTIST_NAME`** env var; default `"Moh Flow"` is byte-identical to the old hardcoded
  value, so existing behavior is unchanged. (This is the artist **display name** — distinct from
  the `@mohflow` caption mention in `tagging.ARTIST_HANDLE`; the two are intentionally not
  unified.)
- **(i) Lint + dedup — DONE (tail).** `ruff` is now a dev dependency and lint is enforced
  (`ruff check src/` is green). The duplicated `_parse` ISO-8601 helpers were consolidated into
  a single `timeutil.parse_iso`, and poster base URLs were consolidated — both
  formerly copy-pasted across `run.py`, `crosspost.py`, `tagging.py`, `media.py`,
  the retired scheduler client, `metrics.py`.
- **(j) Per-account creative variation — v1 DELETED + v2 DONE (caption-bias loop).**
  **v1** (`FANOPS_CREATIVE_VARIATION`): **REMOVED** — not a live flag (see [docs/FLAGS.md](../FLAGS.md) /
  `tests/test_no_ghosts.py`). Setting the env var does nothing. Today one owner-moment hook burns at
  crosspost; per-account **cut** (length/framing) is `Account.clip_profile`/`framing`, never this flag.
  **v2** (`FANOPS_VARIANT_LEARNING=1`, independent flag, default OFF): **closes the A/B loop on the
  cheap/reversible CAPTION-BIAS side.** Once a surface's hook variant earns a trustworthy win
  (>= `FANOPS_VARIANT_MIN_POSTS` analyzed posts AND beating the runner-up by >= `FANOPS_VARIANT_MIN_GAP`),
  `request_captions` feeds that winning hook back into the next caption request as a STYLE cue
  (`variant_learning.best_hooks` is the gate; `caption_prompt` renders "lean toward, don't copy
  verbatim"), so creative compounds instead of firing near-arbitrary hooks forever. Pure/read-only,
  fail-open, fully reversible (flip the flag off → next request reverts). The digest annotates each
  surface's loop state ("learning ACTIVE" vs "gathering data"). **v3 bandit allocator**
  (`FANOPS_VARIANT_UCB=1`, independent flag, default OFF): swaps the caption-bias allocator from
  gated-greedy `best_hooks` to a deterministic **UCB1 bandit** (`variant_learning.ucb_rank`,
  exploration weight `FANOPS_VARIANT_UCB_C`, default √2) — balances exploiting a proven hook against
  exploring under-sampled ones (and is never silent once any variant data exists). It governs ONLY
  this caption-bias side and **does NOT touch amplify** (which keeps the `best_hooks` floor — the
  exploratory bandit can never become a C1 amplify authorization; tested + mutation-proven).
  **Still out of scope:** auto-propagating
  winners into `amplify`/`_delete_moment_cascade` (the C1-risk cascade-delete path) — v2 deliberately
  stays on the caption-request side of that line; the amplify path remains blind to the learner
  (enforced by an isolation grep test).
  **v3 — variant-gated AMPLIFICATION** (`FANOPS_VARIANT_AMPLIFY=1`, independent flag, default OFF):
  the auto-propagate feature — the **first** to touch the amplify/`_delete_moment_cascade` path (C1).
  When a per-account hook variant earns a **SUSTAINED** win — v2's `best_hooks` gate as a FLOOR, plus
  `≥ FANOPS_VARIANT_AMPLIFY_MIN_POSTS` (8) posts, `≥ FANOPS_VARIANT_AMPLIFY_MIN_GAP` (25) lead, AND
  the same hook leading across `≥ FANOPS_VARIANT_AMPLIFY_MIN_STREAK` (3) DISTINCT evidence windows
  (never a single window) — its source is auto-amplified via the existing `adjust.amplify`, with the
  winning hook injected as `extra_guidance`. Runs as a separately-guarded pass in `fanops run` and via
  `fanops amplify-variants`. **AMPLIFY-ONLY**: `variant_amplify` never calls `retire`/
  `_delete_moment_cascade`/`set_*_state(retired)` (two AST isolation tests + a mutation-proven streak
  gate), so a wrong winner can never delete/retire real content; the C1 live-lineage preservation is
  inherited. Deterministic streak state (`Ledger.variant_streaks`, mirrors `tag_log`), fail-SAFE,
  reversible (flip OFF → stops acting). The digest's "Variant amplification" section shows each
  surface's streak state. **Still out of scope:** cross-PLATFORM transfer, bandit/decay scheduling
  (the bandit follow-up remains spec-only), and any change to the EXISTING single-snapshot
  `classify_outcomes`/amplify+retire trigger (v3 only ADDS a harder-gated amplify path).
  **v3 — cross-account/cross-surface transfer** (`FANOPS_VARIANT_TRANSFER=1`, independent flag,
  default OFF): a hook STYLE proven (v2-gated) on `≥ FANOPS_VARIANT_TRANSFER_MIN_DONORS` distinct
  same-platform surfaces is offered to a COLD recipient surface (no own winner) as a demoted,
  persona-ranked weak prior (`learned_hooks_transferred`, rendered below the own-surface block).
  Same-platform is a HARD gate; cross-platform is out of scope. Anti-homogenization: own-winner-wins,
  style-not-verbatim, `MAX_HOOKS` cap. Stays on the caption-request side; the amplify/C1 path remains
  blind (isolation tests extended to `variant_transfer` — both the data-flow check and a
  `transferred_hooks` positive-lock). The digest shows a cold surface as "borrowing platform signal".
  This is ORTHOGONAL to the amplify v3 above: amplify acts on a surface's OWN sustained winner via the
  C1 path; transfer is a cold-start caption-bias prior from OTHER surfaces. **Still out of scope:**
  cross-PLATFORM transfer, bandit/decay scheduling.

---

## Brief 04 Phase B — move live data out of the repo (operator runbook)

Phase A (this repo PR) untracks `MohFlow-FanOps/` from git and relocates operator docs to
`docs/runbooks/`. **Phase B is a physical move on the operator Mac** — run it only after Phase A
merges and you have pulled the result. Do **not** move disk before the PR lands.

### Merge ordering (non-negotiable)

1. Merge the Brief 04 Phase A PR to `main`.
2. `git pull` on the operator machine (confirms `.gitignore` backstop + untracked tree).
3. Only then execute the steps below.

### 1. Preflight gate (Brief 02/03 must be on `main`)

```bash
python -c "from fanops.config import Config; c=Config(); assert c.base.name=='MohFlow-FanOps', c.base"
fanops daemon install --help   # Brief 03 direct-exec daemon CLI present
fanops doctor                  # read-only; fix anything flagged
```

Confirm `FANOPS_ROOT` resolves as expected when set:

```bash
export FANOPS_ROOT=$HOME/FanOps   # or your chosen workspace root
python -c "from fanops.config import Config; print(Config().base)"
```

### 2. Capture cadence before bootout

Record the installed daemon intervals and loaded state **before** stopping anything:

```bash
fanops daemon status
launchctl print "gui/$(id -u)/com.fanops.run" 2>/dev/null | rg -i 'interval|throttle|program'
launchctl print "gui/$(id -u)/com.fanops.keeper" 2>/dev/null | rg ThrottleInterval || true
```

Note the main pump interval (`fanops daemon status` prints it) — you will pass the same value to
`fanops daemon install --interval …` after the move.

### 3. Stop every launchd label + process checks

Boot out every FanOps LaunchAgent (main pump, keeper, studio):

```bash
UID=$(id -u)
for lbl in com.fanops.run com.fanops.keeper com.fanops.studio; do
  launchctl bootout "gui/$UID/$lbl" 2>/dev/null || true
done
pgrep -fl 'fanops (run|studio|daemon)' || echo "no fanops processes"
```

Confirm nothing is still loaded:

```bash
launchctl list | rg 'com\.fanops\.' || echo "fleet unloaded"
```

### 4. Full-tree backup + sqlite counts

```bash
STAMP=$(date +%Y%m%d-%H%M%S)
cp -a MohFlow-FanOps "$HOME/FanOps-preflight-backup-$STAMP"
sqlite3 MohFlow-FanOps/00_control/ledger.sqlite "select 'sources', count(*) from sources union all select 'posts', count(*) from posts;"
```

Keep the backup until post-move verification passes.

### 5. Move to `~/FanOps`

From the directory that currently contains `MohFlow-FanOps/` (today: the git repo root):

```bash
mkdir -p "$HOME/FanOps"
mv MohFlow-FanOps "$HOME/FanOps/"
ls "$HOME/FanOps/MohFlow-FanOps/00_control/ledger.sqlite"
```

The repo checkout should no longer contain a live `MohFlow-FanOps/` tree (only a gitignored ghost if
something recreates it).

### 6. Shell env — `FANOPS_ROOT` in login profiles

Add to **`~/.zshenv`** (zsh) and **`~/.bash_profile`** or **`~/.profile`** (bash):

```bash
export FANOPS_ROOT="$HOME/FanOps"
```

Open a **new** terminal and confirm: `echo $FANOPS_ROOT` → `/Users/you/FanOps`.

### 7. Reinstall daemon + studio

From the repo venv, with `FANOPS_ROOT` exported:

```bash
export FANOPS_ROOT=$HOME/FanOps
cd /path/to/fanops/repo
source .venv/bin/activate
fanops daemon install --interval <captured-interval>    # com.fanops.run + com.fanops.keeper
fanops studio --install                               # com.fanops.studio KeepAlive resident
```

### 8. Verify with `FANOPS_ROOT` set

```bash
export FANOPS_ROOT=$HOME/FanOps
fanops status
fanops daemon status
fanops doctor
```

Confirm heartbeat advances after one `fanops run` cycle and Studio opens on `127.0.0.1:8787`.

### 9. Rollback

If anything looks wrong, stop the fleet (step 3), restore from the preflight backup:

```bash
rm -rf "$HOME/FanOps/MohFlow-FanOps"
cp -a "$HOME/FanOps-preflight-backup-$STAMP/MohFlow-FanOps" .
```

Then reinstall daemons against the restored tree before debugging further.

### Ledger restore (INV-07)

When `ledger.sqlite` is gone, every command, the pump and the Studio stop with the name of the newest copy and the command
that brings it back (`ledger/missing` in `run.log`). Nothing starts an empty ledger in its place.

Before `fanops restore`, stop the pump: `fanops daemon stop` (unload `com.fanops.run`) — belt-and-
suspenders. D3 unified the lock domain: `SqliteLedgerStore.lock()` nests `_file_lock(cfg.lock_path)`
before `BEGIN IMMEDIATE`, and `restore_snapshot`'s os.replace fallback takes the same file lock
`Ledger.transaction` uses — so a concurrent writer blocks restore with `LockBusyError`
instead of racing it. A file that holds no ledger is refused, and rows of an older version are migrated on the way.

### Deploy

A merge to `main` is the deploy. The keeper (`fanops daemon ensure`, every 120 s) fast-forwards the production checkout,
then on every pass where the pump is settled and no run holds the flock it syncs that venv to `uv.lock`
(`daemon._sync_locked_deps`), and then has the deployed code migrate the ledger (`python -m fanops.ledger migrate`).
When the code or a package changed it restarts the pump and Studio. A sync that changed
something ends the keeper's line in `07_reports/daemon-keeper.out` with `; deps synced`.

A migration takes a snapshot first and says so in `run.log`: `ledger/migrated`, with the rows per table before and after.
If it fails, the ledger is as it was, nothing restarts, and `daemon/failed` says why every two minutes. A process on
older code that opens a migrated ledger is refused, and so is one on newer code that opens an old one.

The sync is exact: it removes every package outside `daemon._DEPLOY_EXTRAS`. `fanops up` runs the same sync on the venv
it starts from, so run it from the production venv, never a development one.

### Code rollback

To roll back code: `git revert <sha>` (or checkout the previous commit), then `fanops up`, then
verify with `fanops doctor` — the deploy check must be green (`publish daemon running current code`,
D4). Optionally confirm that the newest tick record from the pump's pid in `07_reports/run.log`
(`stage=="run"`, `outcome=="tick"`, `pid` from `fanops daemon status`) carries a `code` that matches
`git rev-parse HEAD` on disk. The pump writes it at the top of every tick, so it is readable seconds
after a restart; the loop heartbeat lands only when a whole pass completes.
