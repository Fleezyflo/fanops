# Brief — One-step, self-healing system bring-up

**Unit tag:** `Unit: bringup`
**Status:** built — `fanops up` (`daemon.py::up`, `cli.py::cmd_up`). Rewritten 2026-12-19, when the
self-hosted publisher was retired ([zernio-switchover.md](../zernio-switchover.md)): the two planes this brief
first planned for it (its Docker stack, and a database self-heal for that stack) are gone. Zernio is hosted, so
bring-up has no publisher plane.
**Author context:** every manual step this brief eliminates was performed by hand on 2026-07-12 to get the system running after a code sync. This brief makes that sequence a single idempotent command that never needs a human again.

---

## 1. The operator's ask (verbatim intent)

> "Everything you just had to do needs to become an automated process… a simple one-step way to get everything up and running correctly [so] they never have to happen again."

**Achieved when:** one command — `fanops up` — takes the machine from *cold or half-broken* to *every plane healthy and on current code*, restarting a daemon that runs stale code, and printing a single honest READY/NOT-READY verdict. No `launchctl kickstart` by hand, ever again.

---

## 2. Forensic account — what "getting everything up" actually required by hand

The bring-up on 2026-07-12 touched the planes below (plus the self-hosted publisher's own stack, since retired). Each is listed with the exact manual action taken and the seam that must own it going forward.

| # | Plane | Manual action taken (by hand) | Owning seam today | Gap |
|---|-------|-------------------------------|-------------------|-----|
| A | **Git baseline** | Machine was on a stale branch; `git fetch`, discovered local `main` 7 behind, fast-forwarded `main` → `origin/main` `8c8a7e7` | — (none) | No bring-up step verifies the tree is current before launching services on it |
| B | **FanOps daemon** | Running 6h on pre-sync code; `launchctl kickstart -k gui/$UID/com.fanops.run` to restart onto `8c8a7e7`+U8; confirmed new PID and a clean tick | [`daemon.ensure`](../../../src/fanops/daemon.py) (`cli.py::cmd_daemon`) ensures *aliveness*, not *freshness* | **No "restart if running on stale code" step** — `ensure` leaves a 6h-old process untouched even after a sync |

**What already works and must NOT be rebuilt** (the brief builds on these, verbatim):
- `fanops daemon {install,ensure,stop,status,tail}` (`cli.py::cmd_daemon`) — launchd lifecycle already exists.
- The launchd job graph: `com.fanops.run` (daemon, RunAtLoad+KeepAlive), `com.fanops.keeper` (`fanops daemon ensure`, RunAtLoad).

---

## 3. Root-cause verdict (why one-step doesn't exist today)

**No composed entrypoint.** The pieces exist (`fanops daemon ensure`) but nothing chains them into one ordered, verified sequence with a single verdict. Plane A (git freshness) and Plane B (daemon *freshness*, not just aliveness) have no bring-up owner at all. **This is a composition job, not a rebuild.**

---

## 4. Design — the minimal surgical change

### 4.1 Daemon freshness (restart-if-stale)

**Where:** the new entrypoint (§4.2), not `daemon.ensure` (leave `ensure`'s aliveness contract intact — the keeper depends on it).

**Behaviour:** after ensuring the daemon is loaded, if it is **already running** and the operator is bringing the system up (implying code may have changed), `launchctl kickstart -k gui/$UID/com.fanops.run` to restart it onto current code, then confirm one clean heartbeat in `07_reports/daemon.err`/`.out` (the `{"heartbeat": …, "fanops_version": …}` line). A restart is safe: posts are born `awaiting_approval`, nothing publishes on restart (CLAUDE.md approval-lifecycle invariant).

**Open decision for the implementer (not the operator):** whether the kickstart is unconditional on every `up`, or conditional on a detected version/mtime delta. Default recommendation: **unconditional on explicit `up`** (cheap, deterministic, the operator asked to "get everything up correctly"), while the keeper's periodic `ensure` stays aliveness-only so it never thrashes a healthy daemon.

### 4.2 The single entrypoint

Add one command that chains the planes in dependency order, each step using the **existing** healthy-probe as its gate, and prints ONE verdict. Two viable homes — the implementer picks:

- **Option 1 (recommended): a `fanops up` CLI verb** — discoverable, testable, lives with the rest of the daemon lifecycle in `daemon.py`/`cli.py`, consistent with `fanops daemon ensure`.
- **Option 2: a top-level `bin/fanops-up` shell script** — thinner, but less discoverable and untested by the suite.

**Ordered sequence (idempotent, each gated on the prior's healthy signal):**
1. **Git freshness (advisory, non-fatal):** `git fetch` + report if the checkout's `main` is behind `origin/main`. Bring-up must NOT auto-merge or mutate the tree (that is an operator decision — cf. the "stale local main produced a false verdict" and "reset --hard clobbers accounts.json" lessons). Print the delta and continue; the operator syncs if they choose.
2. **Daemon:** ensure loaded (`fanops daemon ensure`) + freshness restart (§4.1). Gate: one clean heartbeat line newer than the restart.
3. **Studio:** confirm the Studio port answers; if not, report the exact launch command (`fanops studio --host 127.0.0.1 --port 8787`, already in `.claude/launch.json`). Studio is a foreground dev server, not a launchd job — bring-up **reports** its status; it does not daemonize it unless the implementer adds a `com.fanops.studio` job (out of scope unless the operator wants Studio always-on).
4. **Verdict:** print a 3-line status (git / daemon / studio) and a single `READY` or `NOT-READY: <first failing plane + its log tail>`.

**Fail posture:** any plane's healthy-probe failing → stop at that plane, print NOT-READY with the diagnostic (the log tail, not a generic message), non-zero exit. Never report READY on an unproven plane.

---

## 5. Acceptance (binary)

1. **Cold machine** (no daemon): one command → daemon loads + ticks, verdict READY. No manual step.
2. **Stale daemon:** daemon running on old code → the command kickstart-restarts it and confirms a fresh heartbeat; a *healthy current* daemon is not thrashed by the keeper's periodic `ensure`.
3. **Honest verdict:** with the daemon unable to come up, the command reports NOT-READY naming the daemon plane and its diagnostic.
4. **No approval bypass / no publish:** bring-up publishes nothing; all posts remain `awaiting_approval`; no `FANOPS_LIVE`/poster flip.

---

## 6. Non-goals (binding)

- **No auto-merge / tree mutation** during bring-up — git freshness is advisory; the operator decides to sync (cf. accounts.json-clobber and false-verdict lessons).
- **No change to `daemon.ensure`'s aliveness contract** — the keeper depends on it; freshness lives in the new entrypoint.
- **No new always-on Studio daemon** unless the operator explicitly asks — bring-up reports Studio status.
- **No dependency on this conversation** — the entrypoint is self-contained.

---

## 7. Files touched (implementation scope — for the worker, not this brief)

| File | Change |
|------|--------|
| `src/fanops/daemon.py` | Add freshness-restart helper (§4.1); a `up()` composer if Option 1 |
| `src/fanops/cli.py` | Register `fanops up` verb (Option 1) |
| `docs/CONFIG.md` | Document any new env knob (e.g. a `FANOPS_BRINGUP_*` toggle) if added |
| tests | Cover: the freshness restart, the composer's plane order, honest NOT-READY |

**Naming decision for the implementer:** `fanops up` vs `fanops bringup` vs `bin/fanops-up`. Recommendation: **`fanops up`** (shortest, discoverable, testable).

**Estimated scope:** one CLI composer verb + a freshness-restart helper + tests. Small. The launchd lifecycle already exists and is reused verbatim.

---

## 8. Risk notes

- **launchctl domain string** is `gui/$(id -u)/com.fanops.run` on this host (confirmed 2026-07-12). The implementer must resolve `$UID` at runtime, not hardcode.
