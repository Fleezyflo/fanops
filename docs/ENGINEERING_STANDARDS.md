# Engineering standards

How code is written here. This is guidance for whoever writes and reviews it. What a tool or a test enforces is in
[ENFORCEMENT.md](ENFORCEMENT.md), and what must not be broken in one part of the code stands in the `CLAUDE.md` beside it. When this page and the
code disagree, the code is right and this page is corrected.

## Names

- A function is `snake_case`, a class `PascalCase`, a constant `UPPER_SNAKE`. A leading underscore keeps a name in its module.
- A closed set of words is a `StrEnum` (`models.PostState`), so it is a word in the ledger and in JSON.
- A setting begins with `FANOPS_`, unless another company gave it its name.
- A stored id is its kind and twelve characters of a SHA-1 (`ids.make_id`). Never Python's `hash()`, which gives another
  number in every process.

## Modules

- A module does one thing and says it in its first sentence. One that grows a second thing is split along it. `post/` is the
  way out of the system and `studio/` the page; size alone makes no package.
- A module imports from its own layer and from those below (`pyproject.toml`, *Layers, from the host up to the surfaces*). What two
  modules both need moves down into the lower one.
- A function is imported from the module that defines it. No module passes on a name it has imported.
- A Studio address has a thin function in its page's `app_routes_*.py`: read the form, call one `actions_*` or `views_*`, draw.
- A new provider is one entry in `post/providers.py::PROVIDERS`: the platforms it serves, and who sends, uploads, reads a post's
  state and reads its numbers.
- Whatever is outside the process goes through `Config.host`: programs, requests, the clock, the keychain, an optional library
  (`host.Host.package`). A setting is read as `cfg.settings.NAME`.

## Errors

- An error is handled in one place, and that place logs it. Where the caller can go on without the value, it says with what.
  Where it cannot, nothing is caught.
- An error the operator can do something about lives in `errors.py`, and its text says what to do. `cli.run_command` turns it into
  one line and an exit code: 1 when trying again helps, 2 when something has to be repaired.
- What fails follows from what it costs. A number that cannot be read is left out and named. A clip that cannot be framed as asked
  is not cut (`errors.RenderRefused`), and a ledger that cannot be read stops the process.
- No text of a provider goes into a log or a page before `errors.redact` has taken the keys out.

## State

- What happened to a video, a clip or a post is a field of it. Nothing is worked out later from what is missing elsewhere.
- What can be worked out from the ledger is not stored a second time.
- The ledger changes in one `Ledger.transaction`. Whatever takes long is done before it.
- A stored shape changes with a step in `ledger._MIGRATIONS`. A field goes once nothing reads it any more.
- A control file is written through `controlio`: a new file beside the old one, then a rename. ffmpeg's own temporary files keep
  their ending, because it picks the format by it.

## Logs

- What the operator may need is an event: `get_logger(cfg)(stage, unit, outcome)`. What fails is logged at `warning` or `error`.
- A state that lasts is logged with `log.state`, once when it begins and once when it ends.
- A line names ids and numbers. It holds no key and no caption.

## Tests

- A change comes with the test that fails without it.
- A test drives the real code. What it needs changed is an argument, a file on disk or an answer from outside
  ([tests/CLAUDE.md](../tests/CLAUDE.md)).
- A test of a rule is run once against what the rule forbids.
- A marker says where a test runs: `integration` needs a real tool, `smoke` a browser, `asr` a speech model.

## Documents

- **`STD-DOC-01`: name the symbol, never the line.** `ledger.py::Ledger.approve_post` can be looked up; a line number is wrong after the next edit.
  `tests/test_docs.py` looks each of them up.
- A number that the code has is not copied into a document. The document says where it stands.
- A document that no longer holds is corrected or deleted in the change that made it wrong. `docs/design` keeps the plans and
  records of their day; nobody corrects those.
- Why something was decided is in the pull request that did it.

## Dependencies

- `pyproject.toml` says what is needed, `uv.lock` which version. After a change run `uv lock` and commit both. To move one on
  purpose: `uv lock --upgrade-package <name>`.
- An optional library has an extra, and the extra's comment says what happens without it.
- An action in `.github/workflows` is named by its full commit, with the version as a comment.
- The version of FanOps stands in `pyproject.toml` alone. A release is a merge to `main`.

## Deleting

- That nothing seems to call something is a lead. Look for `import … as`, for tables of functions and for templates before it
  goes; the map (`scripts/system_map.py`) follows all three.
- What replaces something deletes it in the same change.
- Build the smallest thing that is right. What nobody asked for is not built.
