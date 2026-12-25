<!-- Edit-time rulebook for tests/. Line anchors are a starting point, not a promise — trust the symbol, re-find the line. Commands = root CLAUDE.md. -->
# tests — traps when writing or fixing a test

## How the suites run

Before every push, run `make test` in your worktree. It runs the unit tests affected since its last run (pytest-testmon).
The first run in a checkout runs the whole unit selection once, serially, to build that data.

testmon follows Python code only. After changing a template, a doc or a workflow, also run the tests that read it:
`uv run pytest -q -n 0 <files>`.

CI still runs everything:

- Required on every PR: the `unit` job, `uv run pytest -q -n auto -m "not integration and not smoke"`
  (hermetic, no ffmpeg/whisper/network); the `render smoke` job, two `tests/integration/` files on real ffmpeg; and the
  `studio smoke` job, `tests/smoke/` in Chromium.
- CI `e2e` job — `ci-e2e.yml`, on the 04:00 UTC schedule. A green PR has NOT run it, so an `integration`
  test you add is unproven until the nightly: give that marker only to a test that needs a real tool. It runs
  `-m integration` (real ffmpeg/whisper/TTS; `FANOPS_REQUIRE_E2E=1` turns a skip into a FAILURE).

## Hard rules

- **The 60s global timeout (`timeout = 60` in `pyproject.toml`, pytest-timeout) is a DEADLOCK GUARDRAIL** — it exists so a
  concurrency regression that self-deadlocks on the ledger SQLite busy_timeout fails fast instead of hanging. A hanging test
  IS the bug. NEVER raise the timeout to make a test pass.

## Settings and the outside world are arguments

```python
cfg = Config(tmp_path, env={"FANOPS_LIVE": "1"}, host=FakeHost(run={"ffprobe": "{}"}, http={("GET", url): (200, [])}))
```

`env` stands in for the process environment in everything read through that `Config`. `FakeHost` (`tests/fakes.py`) answers
from its tables, refuses every program and request the test did not declare, and its clock moves only when the code sleeps.
A module that still calls `subprocess`, `requests` or `time` itself is not reached this way. The clients of Zernio are such
modules: the fixture `zernio` is a small Zernio on a local port, and `Config(tmp_path, env=zernio.env)` sends there.

Stand-ins for what sits behind a program or a request, each with answers in the real shape:

- `claude_fakes.py`: a `claude` that is signed in and what it prints, `FakeHost(run={"claude": Claude(answer(…))})`.
- `instagram_fakes.py`: `Safari` for `run={"osascript": …}`, a login's profile window with Instagram's page in it, and
  `Meta` for `http=`, the Hashtag Search with its 30 names in seven days.
- `tag_line_fakes.py`: the files that give a post its three tags, for every test that expects a send.

## The os.environ leak gotcha (bites new-flag/new-credential tests)

`conftest.py` strips a `_LEAKY_ENV` allowlist (`conftest.py::_LEAKY_ENV`) before every test via the autouse `_hermetic_publish_env`
fixture (`conftest.py::_hermetic_publish_env`), because a test that calls `load_dotenv` pulls the OPERATOR's live repo `.env`
(`FANOPS_LIVE=1`, a real `ZERNIO_API_KEY`, default-ON flags like `FANOPS_CREATIVE_VARIATION=1`) into
`os.environ` — and `load_dotenv` does NOT override an already-set var, so a leaked value would silently make the
test assert against the operator's config instead of the CODE default.

- A test that WANTS a live backend or a non-default flag sets it explicitly via `monkeypatch` (clean teardown).
- A registered `FANOPS_*` bool (a `Settings` field annotated `BoolEnv`/`BoolFlag`/`LiveSwitch`) is scrubbed
  automatically — that half of `_LEAKY_ENV` is derived from `settings.BOOL_ENV_FIELDS`, so declaring the field
  IS adding it here. Only a var with NO such registration (a credential, a tuning number, or one `config.py`
  reads directly with no `Settings` field) still needs a hand-added entry, and it goes in `_NON_FLAG_LEAKY`.
- `monkeypatch.delenv(..., raising=False)` is the safe form for a possibly-absent key (this gotcha bit the
  Go-Live tests).

Defect-fix tasks: take the `file:line` + class from the Linear ticket body and write the failing regression test
against the named SYMBOL (anchors drift; the line number in a ticket is a starting point). There is no tracked
defect register — `.reports/` is gitignored.
