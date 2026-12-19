# FanOps — Go-Live Runbook

How to take FanOps from the offline `dryrun` default to actually publishing. Pick **one** of two
publishing paths. Everything before the publish step is identical and runs offline with no account,
key, or service.

> **Just want the linear first-run script?** See [`RUNBOOK.md`](RUNBOOK.md) — this file is the
> "choose a path + safety" reference; the runbook is the step-by-step you follow once.

> The honest constant across all paths: **you must onboard each fan account on each platform
> yourself** (create it, connect it via the platform's OAuth). That "platform tax" is unavoidable on
> any publisher — paid or free. And coordinated multi-account posting is detectable by the platforms
> regardless of how you publish (see `docs/runbooks/RISK.md`). No tooling removes either fact.

---

## 0. Prerequisites (all paths)

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev,studio,asr,framing]'  # asr = faster-whisper (REQUIRED to cut clips; no whisper-CLI fallback); studio = the web cockpit; framing = OpenCV subject-aware reframe (REQUIRED: smart framing is ON by default and refuses without it)
brew install ffmpeg                             # macOS; ffmpeg >= 6 (ffprobe ships with it)
fanops doctor                                   # read-only health screen — fix anything it flags
```

`fanops doctor` checks the toolchain, `accounts.json`, the poster + key for your chosen backend, and
prints the exact next action for anything missing. Run it whenever a path step fails.

## 1. Produce content offline (no publishing yet)

Either from the **Run** tab in Studio (`fanops studio --install`, then http://127.0.0.1:8787; Upload video → Ingest inbox → Prepare everything) or
from the CLI:

```bash
cp ~/footage/*.mp4 MohFlow-FanOps/01_inbox/ && fanops ingest   # or: fanops pull <url>
fanops advance        # transcribe → moments gate
fanops respond        # (llm responder) or answer the moments gate in Studio → Gates
fanops advance        # render clips → captions gate
fanops respond        # answer captions
fanops advance        # crosspost → queue; in dryrun this writes payloads, posts NOTHING
```

Finished clips are real `.mp4`s in `MohFlow-FanOps/03_clips/` and visible in **Studio → Review**.
At this point you have a full content pipeline with zero external dependencies. Now choose a path.

---

## Path A — Zernio (hosted; publishes AND learns)

The full path: [Zernio](https://docs.zernio.com) publishes your clips to Instagram, TikTok and YouTube **and**
reads the per-post analytics that drive the learning loop (lift-by-variant, amplify, reconcile). Zernio holds
each platform's app review and OAuth tokens; FanOps holds only the Zernio API key and each account's Zernio
id. Billing and cost: [`design/zernio-switchover.md`](design/zernio-switchover.md).

1. **Connect the accounts in Zernio** — follow
   [`design/zernio-switchover.md` → What the operator does](design/zernio-switchover.md#what-the-operator-does)
   (billing, then Connections → New connection for each account).
2. **Connect Zernio in the Studio** — Go-Live tab → **"1 · Connect Zernio"**: paste your Zernio **API key**
   → **Save & test**. The key is stored write-only (never shown back).
3. **Adopt the channels** — **"3 · Map channels & tune accounts"** → **Discover channels (Zernio)** → tick
   each channel, tick **⚠ also route adopted channels to their scheduler** → **Adopt selected**. This writes
   each channel's Zernio account id (`integrations`) and `backends: zernio` into `accounts.json`, and adds
   the account if it is new. Every channel has its own Zernio id — a handle's Instagram and TikTok are
   different accounts. **No JSON editing**: the mapping lives entirely in this tab.
4. **Go live** — Go-Live → tick the confirm box → **GO LIVE — publish for real**. The banner flips to
   `● LIVE (zernio)`. Publish from the Run tab (**Prepare everything**, confirm checkbox) or `fanops run`.
5. **The learning loop runs on Zernio** — one Zernio analytics sweep per pass → `lift_score` → the **Lift**
   tab populates (after the platform reports, hours later).
6. **Learning validates itself** — the first real, complete live metric stamps `metrics_confirmed` in
   `00_control/cutover.json`, and Go-Live **"6 · Learning validation"** shows ✓. Until then variant-amplify
   stays inert by design (OFF-until-proven). There is no step to run.

The full cold walkthrough is [`RUNBOOK.md`](RUNBOOK.md).

**Go autonomous (optional):** `fanops autopilot` enables the `llm` responder durably (the pipeline
answers its own moment/caption gates) **and** installs the supervising launchd daemon (every 10m,
survives logout, restarts on crash). It is dryrun-safe — it only publishes once you've gone live above.
The pieces by hand: `fanops daemon install --interval 10m` / `fanops daemon status` / `fanops daemon stop`.

That launchd loop is **the** autonomous publish+reconcile trigger: each fire's `fanops run` publishes
every `queued` post whose operator-set time is now due **and** heals parked posts: the reconciler reads
each pending post's status from Zernio and promotes it to `published` (recording its permalink and the
platform's own post id) or `failed`. Without the daemon installed, a due post fires only on a manual
`fanops run` / Studio **Publish now**.

### A channel still routed to a retired backend

A channel whose `backends` names a retired backend (`config.py::_RETIRED_BACKENDS`) loads and keeps its
integration id, but routes nowhere: its posts stay `queued`, its metrics are skipped, and `FANOPS_POSTER`
never bridges it. It does not block the other channels. `fanops doctor` warns and its Go-Live card names the
fix (`accounts.py::retired_route_note`). Adopting the channel (Path A step 3, route confirm ticked) rewrites it
to `zernio` and its Zernio id; `accounts.py::set_backend` refuses a retired backend. Details:
[`design/zernio-switchover.md`](design/zernio-switchover.md#a-channel-still-routed-to-the-retired-backend).

## Path B — Manual (free, zero service)

No external service at all. FanOps produces the clips + captions; you post them by hand. No metrics,
no learning loop by definition.

- **Studio → Publish**: each queued post shows the clip (download) + the caption (copy) + **Mark posted**.
  Record the real platform submission id and permalink. A `fanops_` birth token is not a published post.
- Or CLI: `fanops publish-queue` lists the worklist; post each by hand, then
  `fanops resolve <post_id> published --url <permalink> --submission-id <real-id>`.

Stays in `dryrun` (`FANOPS_POSTER=dryrun`) — nothing is ever transmitted automatically.

---

## The zero-terminal flow (Studio)

`pip install -e '.[studio]'` → `fanops studio --install` → http://127.0.0.1:8787:

**Run** (Upload video → Ingest inbox → Prepare everything) → **Gates** (answer moments, then captions,
re-running a pass between — *only if you skipped `fanops autopilot`*) → **Review** (watch the cuts) →
**Go Live** (Connect Zernio → Discover → Adopt → GO LIVE) → **Run** again to publish due (a confirm
checkbox guards a live backend), or **Publish** to post by hand → **Lift** (real per-variant lift, once
the platform reports; learning validates itself on the first real metric).

## Rollback / safety

- The default `dryrun` backend transmits nothing — exercise the entire flow offline first. An
  unknown/typo'd `FANOPS_POSTER` falls back to dryrun (never a false LIVE banner).
- `advance`/`run` refuse to start (exit 2) if the env would publish credentialless nothing (preflight).
- **Back to dryrun anytime:** Go-Live → **Back to dryrun (stop publishing)** — the safe direction, no
  confirm needed.
- Learning validation posts nothing: it reads the first real live metric and writes
  `00_control/cutover.json`, never the ledger.
- Every publish is crash-safe (submit intent persisted before the network call) and never blind-retries
  an ambiguous failure (no double-post).

### needs_reconcile

Posts parked in `needs_reconcile` had an ambiguous publish outcome (a network drop, a 5xx, a 409
duplicate, or a 429 past the retry budget, after the body was sent). Zernio's `x-request-id` dedupes only
the retries of one attempt (`post/zernio.py::_request_id`). Run reconcile first (Studio **Schedule →
Reconcile**, or let `fanops run` reconcile on its pass) and confirm live state before any manual
re-queue or re-POST — otherwise you risk a double-post.
