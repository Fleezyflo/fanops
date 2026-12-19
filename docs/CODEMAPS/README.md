> Frozen 2026-07-11 — invariants map, not auto-synced. When prose and code disagree, the code is right.

<!-- Generated: 2026-07-03 | Source: docs/CODEMAPS | Maintained by hand hereafter -->
# docs/CODEMAPS — index

Deep structural reference for `src/fanops/`. Nested `CLAUDE.md` files (package root, `studio/`, `post/`,
`tests/`) carry the token-lean per-package map + invariants and POINT here; read a codemap below only when
you need the full detail. Route yourself with the "read when…" column instead of reading everything.

**Frozen 2026-07-11** — these codemaps are hand-maintained invariants maps, not auto-synced to code.

| File | Read this when… |
|---|---|
| [anomalies.md](anomalies.md) | You need the FLAT ledger of every anomaly/dead-code lead/silent swallow, per cluster in file:line order — incl. the 5 "dead" flags corrected to live (aliased/lazy imports) and the closed `zero_post_clips` wiring item. |
| [system-lens-map.md](system-lens-map.md) | You need the EXHAUSTIVE 64-env-var table (13 Studio-settable / 51 shell-only), the ingestion chain stage-by-stage, the full hashtag-vet algorithm, or persona-field→downstream-consumer chains. Every claim carries a verified file:line. |
| [hashtag-lifecycle.md](hashtag-lifecycle.md) | You are touching hashtags: persona corpus → vet → post → live Graph reach → surfaced. |
| [insights-culmination.md](insights-culmination.md) | You are touching the reach-loop bias actuators (framing/timing/dim) — stamp → aggregate → actuator, all gated + amplify-only. (Casting reach prior removed P11.) |
| [account-connection.md](account-connection.md) | You are wiring an account to a publisher (Zernio account ids, per-platform channels, a channel still routed to the retired backend). |
| [../design/reframe/README.md](../design/reframe/README.md) | You are touching the reframe framing path (`framing.py` / `clip.py`): the `centered_multi_untracked` root-cause record, framing spec (F1–F6), remediation roadmap, and ADR-0103. Start here before changing the fallback composition or treatment routing. |

The env-var operator/dev reference distilled from the lens map is [../CONFIG.md](../CONFIG.md).
- [`r4-migration-record.md`](r4-migration-record.md) — R4 hashtag corpus governance: the live-data migration, its rollback, and the two daemon defects it surfaced (2026-07-16)
