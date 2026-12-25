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
turns green** (Go Live page → *Readiness*, which mirrors `fanops doctor`).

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

Go Live page → *Zernio key* → paste your **Zernio API key** → **Save the key**. The key is tried first; one that Zernio
refuses is not stored.
· **Success:** *✓ Zernio took the new key, and it is stored*. No page ever shows the key again.

### 2 · Upload footage

Make page → pick one or more video files → **Add**, or paste a link → **Fetch link**.
· **Success:** the page counts them under *Make clips*. (No Finder needed — the file streams into `01_inbox/`.)
· **A file over 2 GB:** copy it into `01_inbox/` in Finder. The next run takes it in once the copy is complete.
· **Nothing came in:** a file that is no video, or whose name says that it is a private paper, lies in
`01_inbox/refused/`, and `run.log` says why (`ingest/refused`).

### 3 · Make the clips

Make page → name the batch, tick the accounts → **Make clips**. · **Success:** finished clips appear in the **Review**
tab — the system picks the moments and writes hooks and captions itself.

> The answers use your `claude` login (your Claude plan).

### 4 · If nothing arrives in Review

`fanops doctor` names what stops the model: `claude` is missing or logged out. The questions wait; the next run after the
login answers them.

### 5 · Review the cut

Review page → pick the account → watch each clip → **Approve** or **Reject**. *Hook and caption* on the card changes both
texts; *Approve with these changes* cuts the new hook into the clip and approves the post. · **Success:** the post is on
the Schedule page.

### 6 · Adopt your accounts

Go Live page → **Discover**: every channel connected in Zernio gets a row. Press **Adopt** in the row, after a look at
its handle. A handle that FanOps does not know becomes an account; give it a persona on the Personas page. · **Success:**
the row says *Ready*, and *On* once publishing is on.

### 7 · Check readiness

Go Live page → *Readiness*. · **Success:** *accounts.json valid (every active channel mapped to
an id)* ✓ and *Zernio backend auth ok* ✓.

### 8 · Go live

Go Live page → **Go live** in the row of any ready channel → confirm. It turns publishing on for all of them. **Pause**
on the same page stops everything until you resume.
· **Success:** the banner says **● LIVE**.

### 9 · Publish

The background run sends each approved post at its time. To send one at once: Schedule → **Publish**. A whole pass by hand is
`fanops run`. · **Success:** the **published** count goes up; the post is live on its account.

### 10 · See the results

Results page. · **Success:** after the platform reports metrics (hours, not minutes), the page fills
with real numbers per clip. Until then it shows an honest empty state — that's expected, not a bug.

---

## If a step stalls

| Step | First thing to check |
|---|---|
| Any | `fanops doctor` / Go Live → *Readiness* — it names the exact missing piece |
| 1 (Connect) | Zernio refused the key → copy it again · Zernio did not answer → try again |
| 2 (Upload) | only video files are accepted; oversize uploads re-render the panel with a "too large" note |
| 6 (Adopt) | a YouTube channel is never in Discover → `fanops youtube connect <handle>` ([README](../README.md#connecting-youtube)) · Discover finds nothing → connect the account in Zernio first ([`design/zernio-switchover.md`](design/zernio-switchover.md#what-the-operator-does)) |
| 3/4 (Make clips) | no `claude` login → the questions wait; `fanops doctor` says so |
| 9 (Publish) | a channel whose provider has no key sends nothing; its posts stay queued and say so — Readiness shows what's unset |
| 10 (Results) | empty is normal until the platform reports; come back later |
