<!-- Edit-time rulebook for src/fanops/. Line anchors are a starting point, not a promise — trust the symbol, re-find the line. Routing = root CLAUDE.md; deep reference = docs/CODEMAPS/. -->
# src/fanops — invariants to obey before editing

## Never break these (each has a test that goes red if you do)

- **No-auto-publish.** Every `Post` is born `PostState.awaiting_approval` at one of THREE mint sites — all enter
  the approval gate, none auto-publish:
  (1) pipeline crosspost: `crosspost._mint_surface_post` (`crosspost.py::_mint_surface_post`);
  (2) Studio repost: `studio/actions_crosspost.py::repost_post`;
  (3) Studio cross-account reuse: `studio/actions_crosspost.py::crosspost_to_account` (bulk
  `crosspost_all_to_account` loops here, does NOT mint itself). Do NOT add a fourth `Post(...)` construction
  site and do NOT set a post's state to `queued` anywhere except `Ledger.approve_post` (`ledger.py::Ledger.approve_post`).
  Publish paths iterate `queued` only, so this is what makes an unapproved post structurally
  unpublishable even live.
- **Cascade protection.** `ledger._delete_moment_cascade` must keep gating deletes on
  `PROTECTED_POST_STATES` (live-states + awaiting_approval + queued + retired). Re-ingest / reconcile must
  never drop an in-review or approved post. A moment with an approved or sent post stays in use whatever a new pick
  says; only retiring its video takes it out (`Ledger.is_suppressed`). Don't add a delete path that skips this constant. The set — and
  every other partition of `PostState` — is DEFINED in `models.py` beside the enum, with a named complement
  and an exhaustiveness test (`test_post_state_sets`). A new `PostState` member
  must be classified there, never left to a set's unnamed complement.
- **One switch decides whether anything is sent** (`FANOPS_LIVE`), and it has two doors — keep
  both: `publish_due` and `publish_post` (`post/run.py`) stop before any claim and log `publish/not_live`, AND
  `post/providers.py::get_poster` builds no poster, which the claim asks before the post leaves `queued`
  (`tests/test_publish_live_switch.py`). `FANOPS_LIVE=1` may be set ONLY by `studio/golive.go_live`. Never add a code
  path that flips it.
- **A result only ever asks for more.** `adjust.offers` names the videos with a clip that viewers saved or shared and
  changes nothing (`tests/test_amplify.py::test_a_shared_clip_makes_one_offer`). The operator presses *Find more clips*,
  and new clips join those there are. A new use of results has the same shape: it never retires, deletes, publishes or
  moves a state by itself.
- **Opening the ledger neither replaces nor converts it.** A file that is gone is refused, never answered with an empty
  one (`ledger_sqlite.py::SqliteLedgerStore.exists`). A file of another version is refused too: `Ledger.migrate` alone
  migrates, and the keeper runs it on the deployed code. A new stored shape is a step in `_MIGRATIONS` and a higher
  `SCHEMA_VERSION`, never a conversion while reading.
- **Never run live `fanops` verbs speculatively** (they hit Zernio/Meta Graph).

## Traps that waste an edit or a deletion

- **"Zero callers" is a LEAD, not a verdict.** A search by name CANNOT see: aliased
  imports (`from x import f as _y`), a table of functions (`post/providers.py::PROVIDERS`, `retention.RULES`), Jinja filters, or argparse `type=` callbacks. Before deleting
  anything, grep the whole `src/fanops/` for `<name> as` and `import <name>`. The
  10 genuinely-dead functions enumerated in the issue register (R-028 / MOL-68) were re-verified and REMOVED
  (test-only callers removed, or converted to the live siblings — e.g. `is_due_or_past`, `download_url`).
- **Sibling parity is where the real bugs live.** Several defects are "one function guards the input, its twin
  doesn't." When you touch one, check its sibling — e.g. Studio `repost_post` vs `crosspost_to_account` in
  `studio/CLAUDE.md`. (`Accounts.load` and `Personas.load` both use MOL-79 per-row leniency now.)
- **An error is handled in one place, and that place logs it.** Where the caller can go on without the value, a plain
  `except` with the types the `try` body raises logs and returns the stated default; `errors.py` names the shared sets
  (`LEDGER_ERRORS`, `RENDER_ERRORS`, …). Where it cannot, nothing is caught and the error travels to the boundary.
  ruff's `BLE001` fails a catch-all. The boundary is `runner.run_each`: a pass is a list of steps (`cli_run.STEPS`), and a
  loop where one source, clip or post failing must not stop the rest hands its body to it, with a function that logs the
  failure. Do not add a catch-all of your own; the Studio's request error handler keeps its one.
- **A pass is a list of steps.** Something new the pump does is a `Step` in `cli_run.STEPS` with the steps it `needs`,
  never a call inside another step: a failing step stops only what needs it. Sends stay first. A question to the model
  that keeps failing is given up at `agentstep.ATTEMPT_CEILING`, the one limit for all.
- **Slow work is done before the ledger is locked.** Transcripts, sound, stills and clips are made by `produce.run_all` on a
  copy of the ledger; `pipeline._record` writes them down in the transaction after it
  (`tests/test_produce.py::test_no_render_happens_under_the_lock`). A video whose work stops goes through
  `Ledger.stop_source` with a kind, and only `busy` and `timeout` go on by themselves (`Source.resumes`).
- **JSON comes in through one door, with its shape.** A file of ours: `controlio.read_json(path, Shape)`, which refuses a wrong
  value by file and field (`tests/test_control_files.py`). An answer of claude's: `llm.answer_as`. A provider's answer, whose shape
  nobody promises: the helpers in `shapes.py`. basedpyright runs in strict mode, so a value without a type does not pass.
- **Atomic control-file writes** route through `controlio.write_json_atomic` / `write_text_atomic` /
  `write_bytes_atomic` (mkstemp same-dir + os.replace); ffmpeg/mpeg temps keep their own `.part` suffix (MOL-78).

## Where to look (open only what the task needs)

- A MOL-numbered task: read the Linear ticket body — it carries the `file:line` anchors. There is NO tracked
  defect register (`.reports/` is gitignored, so anything under it is one machine's local artifact).
- The live module list is `git ls-files 'src/fanops/**/*.py'`.
- A setting (type, default, what it does): `src/fanops/settings.py`, or its table in `docs/CONFIG.md`. A new one is a field
  there with its sentence; the code reads `cfg.settings.NAME`.
- Publish / schedule / reconcile internals, and the vendor wire (`Post.sent_content`, not `Post.caption`):
  `post/CLAUDE.md`. Studio routes/actions/views: `studio/CLAUDE.md`. Test traps: `tests/CLAUDE.md`.
