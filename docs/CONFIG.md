<!-- Generated: 2026-07-03 | Source: docs/CODEMAPS | Maintained by hand hereafter -->
# FanOps configuration reference

Every env var, its default and its effect. Each var is either **Studio-settable** (Go-Live tab via `golive._dual_write`, which
writes both `.env` and `os.environ`) or **`.env`/shell-ONLY** (no UI). `Set` column: **S** = Studio-settable,
**.env** = shell-only product knob, **shell** = bootstrap (not an operator `.env` row), **process** = daemon-written
(never operator). Defaults are the CODE defaults. (Absolute var counts are intentionally omitted — a
hardcoded total rots; the `FANOPS_*` name-set here is instead enforced against the code by
`tests/test_config_doc_drift.py`.)

## Install extras and failure posture

| Extra | When required | Absent / misconfigured behavior | Evidence |
|-------|----------------|----------------------------------|----------|
| [asr] | Transcribe (clip path) | Per-source `SourceState.error`; `ToolchainMissingError`; doctor fails faster-whisper | `transcribe.py` module docstring, `transcribe.py::_fw_available`; `doctor.py::_assemble_doctor_checks` |
| [framing] | `cfg.smart_framing` ON | `_framing_runtime_or_raise` fails loud; OFF → centered crop fail-open | `framing.py` module docstring, `framing.py::_framing_runtime_or_raise`; `pyproject.toml` `[framing]` |
| [youtube] + [keyring] | A YouTube channel | `fanops youtube connect` cannot run or store the grant; the channel stays not connected | `post/youtube.py`; `secret_provider.py`; `daemon.py::_DEPLOY_EXTRAS` installs both in production |
| [studio] | `fanops studio` server | `studio.app` imports Flask; `cmd_studio` → `create_app`; missing → `ImportError` | `pyproject.toml:21-22`; `cli.py::cmd_studio` |

## Bootstrap (process environment only)
| Var | Default | Effect | Set |
|---|---|---|---|
| `FANOPS_ROOT` | cwd | MohFlow-FanOps tree root; locates `.env`. **Shell/export only — never a `.env` key** (circular). | shell |
| `FANOPS_STUDIO_GENERATION` | (daemon) | Written by `daemon.install_studio` into the Studio plist; Studio reads at import. Never set in `.env`. | process |

Because `FANOPS_ROOT` is shell-only, an interactive shell that never exported it silently roots at `cwd` — a different ledger than the daemon (pinned via its plist `WorkingDirectory`). Any `fanops` CLI command other than `fanops daemon status` exits 2 with an `ERROR:` on stderr when it falls back to `cwd` while an installed daemon is pinned elsewhere (`daemon.root_divergence`); `daemon status` still runs and shows both roots. Export `FANOPS_ROOT` (or `cd` to the workspace) to clear it.

The pump re-reads a hand-edited `.env` at every tick, and Studio when its Go-Live page opens; other long-lived processes need a restart. Studio go-live/autopilot dual-writes (`os.environ` + `.env`) are live at once.

## Publish / live (the dryrun↔live boundary + credentials)
| Var | Default | Effect | Set |
|---|---|---|---|
| `FANOPS_LIVE` | derived | THE dryrun↔live switch (set only through `go_live`, confirm-gated) | S |
| `FANOPS_POSTER` | `dryrun` | Legacy global poster backend: `dryrun`, `zernio` or `youtube`; it only reaches the platforms that backend publishes. Any other value reads as dryrun + a warning. Studio can UNSET (clear) only | .env |
| `ZERNIO_API_URL` | `https://api.zernio.com/v2` | Zernio API base (Instagram, TikTok) | .env |
| `ZERNIO_API_KEY` | None | Zernio API key (write-only) | S |
| `YOUTUBE_CLIENT_ID` | None | The Google OAuth client (Desktop app) every YouTube channel is connected through: `fanops youtube connect <handle>`, after the steps in README.md → Connecting YouTube. Absent -> no YouTube channel publishes | .env |
| `YOUTUBE_CLIENT_SECRET` | None | That client's secret (never logged) | .env |
| `FANOPS_ZERNIO_MAX_UPLOAD_MB` | 4 | Zernio upload preflight cap (every Zernio upload) | .env |

## LLM gates (models)
| Var | Default | Effect | Set |
|---|---|---|---|
| `FANOPS_LLM_MODEL` | each call's tier | Force ONE Claude model on every LLM call: a tier alias (`opus`, `sonnet`, `haiku`) or a `claude-` model id. Unset: each call passes its tier as `--model` (`opus` for the moment gates, the tag nominator and the relevance judge; `sonnet` for captions), which claude resolves to its current model. Any other value (a leftover `grok-` id, `auto`) is ignored with a warning | .env |

## Pipeline: ingest / transcribe / signals / framing
| Var | Default | Effect | Set |
|---|---|---|---|
| `FANOPS_CLIP_PROFILE` | `talk` | Leftover env name on disk. Clip length is the picker's start/end. Render copies that window (EOF clamp). This value is not a cut command | S |
| `FANOPS_VISUAL_START` | on | Strongest-opening-frame cut refinement | .env |
| `FANOPS_SMART_FRAMING` | on | Subject-aware reframe. ON REQUIRES the `[framing]` extra (opencv) — render REFUSES (`ToolchainMissingError`, exit 2) if cv2 absent, not a silent centre-crop. Set `0` to centre-crop without cv2 (a detection miss still fails open to centered) | .env |
| `FANOPS_QUEUE_GATE` | on | Hold new footage as pending until operator queues + releases; also PARKS machine-origin moment re-opens (`adjust.amplify`) on the source until the Make tab releases them (`0` restores auto-ingest and serves re-opens unparked) | .env |
| `FANOPS_AWARE_REFRAME` | off | Global top-third crop bias | .env |
| `FANOPS_WHISPER_MODEL` | duration-aware | Unused at transcribe time (faster-whisper only). Kept as a config knob; do not install the whisper CLI as a substitute for `[asr]` | .env |
| `FANOPS_ASR_MODEL` | duration-aware | faster-whisper model pin; unset = large-v3→medium→… by timeout budget. A pin wins verbatim and DISABLES the timeout downgrade — the 2026-07-12 subtitle-garbage incident was a stale `small` pin | .env |
| `FANOPS_ASR_LANGUAGE` | `en,ar` | Comma list enables faster-whisper `multilingual=True` (per-segment detection over all languages — NOT restricted to listed langs); a single value FORCES that language | .env |
| `FANOPS_ISOLATE_VOCALS` | on | Demucs beat-stripping before Whisper | .env |
| `FANOPS_BURN_SUBS` | on | Legacy transcript-caption toggle (render is hook-only since PR 994; flag ignored at render) | .env |
| `FANOPS_SUBTITLE_FONT` | `Arial Unicode MS` | .ass subtitle font | .env |
| `FANOPS_IMPACT_CUT` | off | Impact-cut stitch producer | .env |
| `FANOPS_INTRO_TEASE` | off | Intro-tease stitch producer | .env |
| `FANOPS_ARTIST_NAME` | `Moh Flow` | YouTube title fallback display name | .env |
| `XDG_CACHE_HOME` | `~/.cache` | Whisper checkpoint cache root | .env |
| `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` | certifi | TLS bundle for the faster-whisper runner (setdefault) | .env |

### Speech layers (always-on — no env toggle)

Every transcript segment is stamped `trust_tier` at finalize time (`transcribe._finalize_segments`):

| Tier | Meaning | Production effect |
|---|---|---|
| **full** | L1 decoder quality (`avg_logprob`, `compression_ratio`) AND L2 script coherence for the source language. `no_speech_prob` is stored on the sidecar, not a veto (window-level speech-vs-music prior; false-rejects sung/rapped lyrics) | Consumed by `trusted_segments`, `window_has_trusted_speech`, `excerpt_for_window`, and `segment_trusted` |
| **degraded** | Text present and script-coherent but missing one or more L1 quality keys (typical of legacy whisper-CLI cache) | **Re-transcribe signal**: `_adopt_cached_transcript` refuses incomplete caches (`_cache_is_quality_complete` → `False`), so the next pass re-runs ASR and overwrites with quality-complete segments |
| **rejected** | Empty text, script junk (e.g. Latin flap on an Arabic source), or L1 metadata out of threshold | Never admitted to subs burn, moment pick, hook excerpt, or framing speech classification |

Speech-trust filtering is **invariant always-on** — there is no env switch for it. Production paths never use raw transcript text without passing through the full-tier gate. `real_transcript_signal` is a separate E2E-only helper (proves whisper ran on real audio); do not use it for per-segment trust.

## Per-account differentiation
| Var | Default | Effect | Set |
|---|---|---|---|
| `FANOPS_ACCOUNT_CASTING` | on | Per-account moment casting | S |
| `FANOPS_HOOK_ROUTER` | off | Observe-only hook_strategy classifier | .env |

## Learning / bias switches (all default OFF, validation-frozen — see system-lens-map §C.3)
| Var | Default | Effect | Set |
|---|---|---|---|
| `FANOPS_VARIANT_LEARNING` | off | A/B hook-learning master gate | S |
| `FANOPS_VARIANT_MIN_POSTS` | 3 | Variant trust: min analyzed posts | .env |
| `FANOPS_VARIANT_MIN_GAP` | 10.0 | Variant trust: min lift margin | .env |
| `FANOPS_LEARN_AMPLIFY` | off | Learn-pass source amplify, for winners someone saved or shared — **mints new moments/clips/posts unattended**; this flag is the whole gate | S |
| `FANOPS_LEARN_RETIRE` | off | Learn-pass loser retire — **suppresses the loser's clip, moment and unshipped posts unattended**; this flag is the whole gate | S |
| `FANOPS_VARIANT_AMPLIFY` | off | Variant-driven source amplify | S |
| `FANOPS_VARIANT_AMPLIFY_MIN_POSTS` | 8 | Amplify trust: min posts | .env |
| `FANOPS_VARIANT_AMPLIFY_MIN_GAP` | 25.0 | Amplify trust: min gap | .env |
| `FANOPS_VARIANT_AMPLIFY_MIN_STREAK` | 3 | Amplify trust: min distinct windows | .env |
| `FANOPS_VARIANT_UCB` | off | UCB1 bandit caption bias | S |
| `FANOPS_VARIANT_UCB_C` | sqrt(2) | UCB exploration weight | .env |
| `FANOPS_VARIANT_TRANSFER` | off | Cross-surface hook-style transfer | S |
| `FANOPS_VARIANT_TRANSFER_MIN_DONORS` | 2 | Transfer: min donor surfaces | .env |
| `FANOPS_VARIANT_TRANSFER_MAX_HOOKS` | 2 | Transfer: max borrowed styles/caption | .env |
| `FANOPS_ADJUST_PER_SURFACE` | off | Per-surface winner ranking | .env |
| `FANOPS_P4_DIM_BIAS` | off | Creative-dim reach amplify (length/opening/framing) | .env |
| `FANOPS_TIMING_BIAS` | off | Reach-winning publish-hour schedule bias | .env |
| `FANOPS_MOMENT_HOOK_LEARNING` | off | Feed winning hook styles to the moment author | .env |
| `FANOPS_IG_RETENTION_PROOF` | off | Require IG retention to prove learning | .env |
| `FANOPS_P4_MIN_REACH_GAP` | 0.0 | P4/timing comparative reach margin | .env |
| `FANOPS_REQUIRE_FULL_OBJECTIVE` | off | Refuse to amplify a lift-degraded winner | .env |

## Hashtags / Meta Graph
| Var | Default | Effect | Set |
|---|---|---|---|
| `FANOPS_CORPUS_TARGET` | 80 | Ceiling on a persona's DERIVED corpus (never padded to reach it) | .env |
| `FANOPS_IG_SCRAPE_USER` | None | Instagram username(s) for hashtag scrape. Comma-separated membership + LRU tiebreak. Lock picker is LRU + freeze-skip; lock/remesure through each account's own logged-in Safari profile window (`open_web_session`). After logging in there, `fanops hashtags scrape-login` checks the Safari login and clears that account's auth hold. Unattended tick: up to `FANOPS_LOCK_TAGS_PER_PASS` tags per pass, `delay_range` on each request | .env |
| `FANOPS_LOCK_TAGS_PER_PASS` | 4 | Max tags the unattended source-lock walk admits per Safari open (capped by `FANOPS_HASHTAG_SCRAPE_TRY_CAP`). Incomplete lock does not stamp `researched_at` | .env |
| `FANOPS_HASHTAG_SCRAPE_TRY_CAP` | 25 | Max tags per **injected/manual** remesure client this pass (`_user_attempt_room`). Lock walk budget is `FANOPS_LOCK_TAGS_PER_PASS` (≤ try_cap). Incomplete remesure does not advance `last_complete_pass` | .env |
| `FANOPS_HASHTAG_SCRAPE_COTAG_ENQUEUE` | 40 | Max NEW co-tags enqueued to measure per Layer A scrape pass | .env |
| `FANOPS_HASHTAG_SCRAPE_PARALLEL` | 1 | Tags per Layer A wave. Layer A is single-client and serialized (`client_lock`) since MOL-698 — the session-clone fan-out that made this concurrent on the wire earned an account lock, and instagrapi is not thread-safe. Raising it groups tags into a wave; it does NOT emit concurrent requests | .env |
| `FANOPS_HASHTAG_SCRAPE_DELAY` | `1,3` | instagrapi `delay_range`: random sleep **after each request** (`Client.delay_range = [1, 3]`). Same pair on every live Safari request (`safari_fetch`, `safari_keyword`). `"lo,hi"` seconds. `0` disables. Malformed keeps `1,3`. Each live request also +1 `accounts[user].used`; a tag's keyword search is one request per session | .env |
| `META_GRAPH_TOKEN` | None | Meta Graph token for IG insights / media verification and Instagram tag activity (the hashtag remesure measures through Hashtag Search first; write-only). Expired → `fanops doctor` FAILs | S |
| `META_GRAPH_TOKEN__<SLUG>` | falls back to global | Per-handle Graph token (dynamic key, write-only) | S |
| `META_IG_USER_ID` | None | IG Business account id (insights; the `user_id` Hashtag Search requires for the Instagram tag remesure; set into accounts.json) | .env |
| `META_GRAPH_URL` | `https://graph.facebook.com/v21.0` | Graph base (overridable) | .env |
| `YOUTUBE_API_KEY` | None | YouTube Data API v3 key for per-tag recent activity (`tag_activity`: one `search.list` call per due tag; the project's own `search.list` quota is the only limit). Sent only as the `x-goog-api-key` header (write-only; never logged). Absent -> YouTube tags stay unmeasured (`key_missing`) | .env |

## Scheduling / infra / Studio
| Var | Default | Effect | Set |
|---|---|---|---|
| `FANOPS_OPERATOR_TZ` | `UTC` | Operator timezone for scheduling/buckets (fails closed to UTC) | .env |
| `FANOPS_REALISTIC_CADENCE` | off | 2–3h jittered cadence band | .env |
| `FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY` | 2 | Hard cap of queued slots per handle per operator-local day (Approve + Re-spread). `0` = unlimited. Stops a bulk-approve from laying 8–12 posts/day on a 2–3h gap × 24h window | .env |
| `FANOPS_PUBLISH_LEAD_MINUTES` | 0 | Editorial lead window (clamped ≥0) | .env |
| `FANOPS_CONCURRENT_SOURCES` | off | Parallel per-source pipeline | .env |
| `FANOPS_CONCURRENT_WORKERS` | 4 | Concurrency pool size (clamped ≥1) | .env |
| `FANOPS_GC_KEEP_DAYS` | 30 | Manual-gc retention (clamped ≥1) | .env |
| `FANOPS_UPLOAD_MAX_MB` | 2048 | Studio upload body ceiling per request — legacy single-shot POST and each chunked PUT (clamped ≥1) | .env |
| `FANOPS_SOURCE_SHARD_MIN` | 45 | Native inbox videos longer than this (minutes) split once at catalogue into stream-copy parts; 0 = off (clamped ≥0) | .env |
| `FANOPS_SHOW_EXTRAS` | off | Show Footage + Stitches in the Studio Library rail group (U13); default OFF hides the power-user extras | .env |
| `SENTRY_DSN` | None | Sentry project DSN. Unset: error reporting is off. Put it in `~/FanOps/.env`; the pump and the Studio pick it up on their next restart. Unhandled tick, request and process errors are then sent, with this installation's credentials and signed-URL credentials removed (`log.init_sentry`) | .env |
| `FANOPS_AUTO_ADOPT` | on | Daemon code-drift self-heal: the keeper kickstarts the pump when the SHA its live process attests at the top of every tick differs from the SHA on disk (`daemon.ensure`). A registered `BoolEnv` — off-words disable, a typo keeps the default ON (was a raw `!= "0"` read where `false`/`off` stayed ON) | .env |

**Machine health:** primary operator channel is `fanops doctor` over `build_health_report`. Studio Home /
Go-Live / `/metrics` are projections of that report. `/healthz` is process liveness only; `fanops up`
is bring-up, not machine-healthy. Channel registry + CI ratchets: [MACHINE_HEALTH.md](MACHINE_HEALTH.md).

**Coverage note:** every trust-gate numeric and every Phase-2 reach-loop bias kill switch is `.env`/shell-only —
an operator-only (Studio-only) deployment cannot turn on the bias actuators or tune their thresholds without
shell access. This is by design (system-lens-map Finding 2).

## Secrets storage (M4 — keychain, not `.env`)

Studio Go-Live now persists the operator secrets it sets (`ZERNIO_API_KEY`, `META_GRAPH_TOKEN`
and per-handle `META_GRAPH_TOKEN__<slug>`) in the **OS keychain only** — never plaintext `.env`. New writes
scrub the key from `.env`, but **pre-existing plaintext copies are not auto-removed**: rotate or delete any
stale `KEY=...` lines in `.env` by hand (or re-save via Go-Live, which unsets them). `fanops config` labels
a keyring-backed secret `keychain` even when a stale `.env`/`os.environ` copy remains. Non-secret config still
lives in `.env` (owner-only `0600` after every `set_env_var` write).

`fanops youtube connect` stores each channel's refresh token there too, as `YOUTUBE_REFRESH_TOKEN:<channel id>`. It is the only
copy: a machine without the `[keyring]` extra cannot connect a channel.
