# FanOps Runbook — your first end-to-end run

One linear walkthrough: a brand-new video → reviewed → published live through Zernio → real numbers
on the Results page. Follow it top-to-bottom **once**; after that the daily loop is just steps 2–5 +
9. Everything but install and connecting your accounts in Zernio happens in the browser — no terminal, no
JSON editing.

**Before you start:** connect your accounts in Zernio and have your Zernio API key ready —
[`design/zernio-switchover.md` → What the operator does](design/zernio-switchover.md#what-the-operator-does).
Moving a host off the retired self-hosted backend? Do its one-time clean-up (step 4 of the same section) first.
Choosing a publishing path / safety reference lives in [`GOLIVE.md`](GOLIVE.md). This file is the script
you actually run.

Each step below names **the exact control**, **what success looks like**, and **which readiness check
turns green** (Go-Live tab → "4 · Readiness", which mirrors `fanops doctor`).

---

### 0 · Install

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e '.[studio,asr,framing]'      # studio = the web cockpit; asr = faster-whisper + Demucs; framing = OpenCV reframe (REQUIRED: smart framing defaults ON and refuses without it)
fanops doctor                              # read-only health screen — fix anything it flags
fanops studio --install                   # managed Studio at http://127.0.0.1:8787
```

· **Success:** `fanops doctor` shows ffmpeg/ffprobe/whisper ✓, faster-whisper ✓, and the Studio loads.

### 1 · Connect Zernio

Go-Live tab → **"1 · Connect Zernio"** → paste your **Zernio API key** → **Save & test**.
· **Success:** a green ✓ and the step reads *✓ Zernio*. (The key is stored write-only; you'll never see it
again — the field shows `•••••••• (set — re-enter to replace)`.)

### 2 · Upload footage

Run tab → **Upload video** (pick one or more video files) → then **Ingest inbox**.
· **Success:** the result reads *N saved, 0 skipped*, and the **sources** count goes up. (No Finder
needed — the file streams into `01_inbox/` and is catalogued.)
· **A file over 2 GB:** copy it into `01_inbox/` in Finder. The next run takes it in once the copy is complete.
· **Nothing came in:** a file that is no video, or whose name says that it is a private paper, lies in
`01_inbox/refused/`, and `run.log` says why (`ingest/refused`).

### 3 · Prepare the cut

Run tab → **Prepare everything**. · **Success:** finished clips appear in the **Review** tab — the
system writes its own captions and finishes the clips; no gates to answer by hand.

> Auto-answering uses your `claude` login (your Claude plan). Run `fanops autopilot` **once** to turn it on. Without it,
> the moment/caption gates wait for you in the **Gates** tab — see step 4.

### 4 · Answer gates (only if you skipped autopilot)

Gates tab → answer the **moments** gate → Run tab **Prepare everything** → answer the **captions** gate
→ **Prepare everything** again. · **Success:** clips render and land in **Review**.

### 5 · Review the cut

Review tab → watch each rendered clip; tweak the caption if you want. · **Success:** you're happy with
the clip + caption.

### 6 · Adopt your accounts

Go-Live tab → **"3 · Map channels & tune accounts"** → **Discover channels (Zernio)**: it lists every
account connected in Zernio. Tick each channel, check its handle, tick **⚠ also route adopted channels to
their scheduler**, then **Adopt selected**. Adopt adds a new handle as an account; **"2 · Add an account"**
is only for a handle you add by hand. · **Success:** each account card shows `<platform> → zernio` and its
channels ✓ mapped.

### 7 · Check readiness

Go-Live tab → **"4 · Readiness"**. · **Success:** *accounts.json valid (every active channel mapped to
an id)* ✓ and *Zernio backend auth ok* ✓.

### 8 · Go live

Go-Live tab → tick **⚠ I understand this publishes to REAL accounts** → **GO LIVE — publish for real**.
· **Success:** the banner flips to **● LIVE (zernio)**.

### 9 · Publish

Run tab → **Prepare everything** (or **Run one pass (advanced)**). On a live backend each carries a
confirm checkbox **⚠ publish to REAL accounts (mode: zernio)** — tick it, then run. Equivalently
`fanops run` from the CLI. · **Success:** the **published** count goes up; the post is live on its account.

### 10 · See the results

Results page. · **Success:** after the platform reports metrics (hours, not minutes), the page fills
with real numbers per clip. Until then it shows an honest empty state — that's expected, not a bug.

---

## If a step stalls

| Step | First thing to check |
|---|---|
| Any | `fanops doctor` / Go-Live "4 · Readiness" — it names the exact missing piece |
| 1 (Connect) | *Zernio auth failed* → re-enter the key · *could not reach Zernio* → try again |
| 2 (Upload) | only video files are accepted; oversize uploads re-render the panel with a "too large" note |
| 6 (Adopt) | a YouTube channel is never in Discover → `fanops youtube connect <handle>` ([README](../README.md#connecting-youtube)) · Discover finds nothing → connect the account in Zernio first ([`design/zernio-switchover.md`](design/zernio-switchover.md#what-the-operator-does)) · a card names a retired route → adopt that channel with the route confirm ticked ([`GOLIVE.md`](GOLIVE.md#a-channel-still-routed-to-a-retired-backend)) |
| 3/4 (Prepare) | no autopilot → the gates wait in the **Gates** tab |
| 9 (Publish) | a channel whose provider has no key sends nothing; its posts stay queued and say so — Readiness shows what's unset |
| 10 (Results) | empty is normal until the platform reports; come back later |
