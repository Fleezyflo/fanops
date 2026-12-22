# FanOps

**MOH FLOW FAN OPS** — an intelligent clip + cross-post engine for fan accounts. FanOps ingests long-form video, picks the best moments, cuts platform-ready clips (per-account length, framing, and hooks), writes captions, and cross-posts to Instagram, TikTok and YouTube (via Zernio). A local web cockpit (**FanOps Studio**) is where you review clips, approve the queue, schedule posts, manage personas, and go live — without touching JSON or env vars by hand.

## Requirements

- Python 3.12 or 3.13
- ffmpeg / ffprobe on `PATH` (for clip rendering)
- `[asr]` extra (faster-whisper + Demucs) — required to cut clips. There is no whisper-CLI fallback.

## Install

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev,studio,asr,framing]'
./scripts/setup-hooks.sh            # repo policy hooks (idempotent)
```

## v0.1 quickstart

Prototype acceptance path — full checklist in **[docs/design/v0.1-ship-route.md](docs/design/v0.1-ship-route.md)**. Extended operator script: **[docs/RUNBOOK.md](docs/RUNBOOK.md)**.

1. **Install** — `python3.12 -m venv .venv && source .venv/bin/activate` then `pip install -e '.[dev,studio,asr,framing]'` and `./scripts/setup-hooks.sh`
2. **Doctor** — `fanops doctor` exits 0 (green)
3. **Studio + Go Live intake (S04)** — `fanops studio --install` → http://127.0.0.1:8787; Go-Live tab: connect Zernio (API key, **Save & test**), then **Discover** → **Adopt** each channel connected in Zernio; channel readiness matrix shows all active channels ready
4. **Upload (S02)** — Run tab: Upload video → Ingest inbox (chunked resumable upload)
5. **Prepare + Review focus (S07)** — Run tab: Prepare everything; Review tab: bare `/review` account-first picker/auto-focus, approve selected
6. **Schedule → publish** — Go live if not already (confirm checkbox); Schedule tab or Run tab publish with live confirm; post ships to real account
7. **Metrics** — Posted tab shows live URL; metrics arrive (timestamp). Every post ships exactly 3 tags — names from its video's catalog that the clip names, each with measured recent activity on that post's platform — or it is held, visibly, until 3 qualify.

Learning ships frozen-as-built (gated P4 dims + timing; hashtag judge = live Graph reach).

> **Safety:** Nothing auto-publishes. Every post is born `awaiting_approval`; only posts you approve in Review enter the publish queue.

## Daily loop

After the first run: upload → prepare → review/approve → schedule (if needed) → run pass. The Studio **Home** tab shows counts and links to whatever needs attention.

## Commands (quick reference)

| Command | Purpose |
|---------|---------|
| `fanops doctor` | **Primary** machine-health / readiness screen |
| `fanops studio --install` | Local web UI (localhost:8787) — strip/Go-Live project doctor |
| `fanops run` | One pipeline pass (ingest → clip → crosspost → publish due) |
| `fanops status` | Ledger backlog counts (not a third healthy definition) |
| `fanops daemon install` | Hands-off launchd driver (macOS) |

Full CLI surface: `fanops --help`. Environment variables and defaults: [docs/CONFIG.md](docs/CONFIG.md).
Machine-health channels: [docs/MACHINE_HEALTH.md](docs/MACHINE_HEALTH.md) (`/healthz` = process-only).

## Docs map

| Doc | What it covers |
|-----|----------------|
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | First end-to-end run (canonical operator script) |
| [docs/GOLIVE.md](docs/GOLIVE.md) | Publishing paths and safety |
| [docs/design/zernio-switchover.md](docs/design/zernio-switchover.md) | The publishing backend (Zernio) and how to connect accounts to it |
| [docs/MACHINE_HEALTH.md](docs/MACHINE_HEALTH.md) | Primary = doctor; projections; `/healthz` process-only |
| [docs/ENFORCEMENT.md](docs/ENFORCEMENT.md) | What actually enforces each rule |
| [docs/ENGINEERING_STANDARDS.md](docs/ENGINEERING_STANDARDS.md) | Craft guidance (not a gate) |

## Rules and how they are enforced

A rule ships with the mechanism that enforces it, or it does not ship. Decision rationale lives in the pull request
that lands the change.

| Doc | What it covers |
|-----|----------------|
| [docs/ENFORCEMENT.md](docs/ENFORCEMENT.md) | **The index of what actually enforces** — the merge gate, guard tests, local hooks, runtime product gates |
| [docs/ENGINEERING_STANDARDS.md](docs/ENGINEERING_STANDARDS.md) | The **code-craft layer** (`STD-*`): naming, layout, boundaries, versioning, flags, test craft, observability — guidance, not a gate |

## Development

```bash
uv sync --frozen --python 3.12 --extra dev --extra framing --extra igscrape --extra studio
./scripts/check.sh                              # before every commit: scoped lint + test mapping
uv run pytest -q -n 0 tests/test_<x>.py         # before every push: the test files you touched
gh pr merge <n> --auto --squash --match-head-commit "$(git rev-parse HEAD)"   # land: GitHub merges on green
```

The repo pins one uv version (`[tool.uv] required-version`); `uv self update <version>` installs it. After changing a
dependency in `pyproject.toml`, run `uv lock` and commit both files.

Never run the full suite locally; CI runs it on the pull request. The `unit` job is the required check, and the
real-tooling `e2e` job runs nightly. See [AGENTS.md](AGENTS.md), [docs/ENFORCEMENT.md](docs/ENFORCEMENT.md) and
[tests/CLAUDE.md](tests/CLAUDE.md).

## License

Private operator project — see repository settings.
