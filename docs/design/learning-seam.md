# Future Milestone (OUT OF SCOPE for the Account-First Studio program): Per-batch / per-account learning

This program ingests + publishes **per-account** (named, account-targeted batches; per-account hooks/captions/
casting) but does **not** *learn* per-account. Per-account / per-batch learning is a separate, larger track —
correctly sequenced LAST, and deliberately **not built** here. This file is the handoff a future session picks
up; it is a plan, not code.

## The seam (no new write path)

- `track.record_metrics` (`src/fanops/track.py::record_metrics`) is the **sole** writer of `Post.metrics[LIFT_SCORE]`
  (`track.py::record_metrics`; `LIFT_SCORE = "lift_score"`, `models.py`). `adjust` and the Studio only **read**
  `Post.metrics`.
- The future per-batch rollup **reader** groups those EXISTING per-post metrics by `Post.batch_id`
  (`models.py`) — **no schema change beyond the `batch_id` Face 1 already added, no new writer**. A
  `batch_id is None` lineage (un-batched ingest, `crosspost_to_account`, broken lineage) → tolerate `None` as
  **"Ungrouped"**, mirroring Face 4's Review grouping.
- Face 5 already ships a **display-only** sibling: `views.posted_batch_rollup(rows)` ("N posted · mean lift")
  over `PostedRow.lift_score`. It is a pure read, computes no learning, and writes nothing — it is the shape the
  future reader generalizes, NOT a learner.

## Order of the work (none of it in this program)

1. **(future build)** The per-batch rollup READER: group `Post.metrics[LIFT_SCORE]` by `Post.batch_id`; `None` →
   Ungrouped. Pure read, additive — generalizes `posted_batch_rollup`.
2. **(future build, optional)** A per-account feedback view in Studio that closes the loop from results → the
   next batch's casting/hook choices.
