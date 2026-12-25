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

`env` is all the settings that this `Config` has: nothing of the shell or of the operator's `.env` reaches a test. `FakeHost`
(`tests/fakes.py`) stands for the Mac and the network. It answers from its tables, refuses every program and request the
test did not declare, and its clock moves only when the code sleeps. An answer may be a value, an exception, a function
or a list that is used up in its order. A test that wants to see the calls of one function of the host gives it a
`Spy(answer)`, `cfg.host.http.get = spy = Spy((200, []))`, and reads `spy.calls`. Nothing of FanOps is replaced: what a
test needs changed is an argument, a file on disk or an answer from outside. `monkeypatch` is switched off
(`pyproject.toml`) and `unittest.mock` is banned (`tests/ruff.toml`).

Stand-ins for what sits behind a program or a request, each with answers in the real shape:

- the fixture `zernio`: a small Zernio on a port of this Mac; `Config(tmp_path, env=zernio.env)` sends there.
- `FakeMac(cfg)` in `fakes.py`: launchd with its jobs, git, GitHub, uv and the Studio, for the keeper and the daemon.
- `claude_fakes.py`: a `claude` that is signed in and what it prints, `FakeHost(run={"claude": Claude(answer(…))})`.
- `instagram_fakes.py`: `Safari` for `run={"osascript": …}`, a login's profile window with Instagram's page in it, and
  `Meta` for `http=`, the Hashtag Search with its 30 names in seven days.
- `youtube_fakes.py`: a channel's grant and Google's answers.
- `tag_line_fakes.py`: the files that give a post its three tags, for every test that expects a send.

The fixture `opened` lists every file the process opens. `run_cli(cfg, "status")` runs a command on a `Config` of the test;
the start of a process itself is `main([...], env)`. Import from `tests.fakes`, never from `fakes`: the two would be two
modules with two states.

Defect-fix tasks: take the `file:line` + class from the Linear ticket body and write the failing regression test
against the named SYMBOL (anchors drift; the line number in a ticket is a starting point). There is no tracked
defect register — `.reports/` is gitignored.
