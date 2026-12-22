# FanOps

**MOH FLOW FAN OPS** — an intelligent clip + cross-post engine for fan accounts. FanOps ingests long-form video, picks the best moments, cuts platform-ready clips (per-account length, framing, and hooks), writes captions, and cross-posts to Instagram and TikTok (via Zernio) and YouTube (via the YouTube Data API). A local web cockpit (**FanOps Studio**) is where you review clips, approve the queue, schedule posts, manage personas, and go live — without touching JSON or env vars by hand.

## Requirements

- Python 3.12 or 3.13
- ffmpeg / ffprobe on `PATH` (for clip rendering)
- `[asr]` extra (faster-whisper + Demucs) — required to cut clips. There is no whisper-CLI fallback.

## Install

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev,studio,asr,framing]'
```

## v0.1 quickstart

Prototype acceptance path — full checklist in **[docs/design/v0.1-ship-route.md](docs/design/v0.1-ship-route.md)**. Extended operator script: **[docs/RUNBOOK.md](docs/RUNBOOK.md)**.

1. **Install** — `python3.12 -m venv .venv && source .venv/bin/activate` then `pip install -e '.[dev,studio,asr,framing]'`
2. **Doctor** — `fanops doctor` exits 0 (green)
3. **Studio + Go Live intake (S04)** — `fanops studio --install` → http://127.0.0.1:8787; Go-Live tab: connect Zernio (API key, **Save & test**), then **Discover** → **Adopt** each channel connected in Zernio, and [connect each YouTube channel](#connecting-youtube); channel readiness matrix shows all active channels ready
4. **Upload (S02)** — Run tab: Upload video → Ingest inbox (chunked resumable upload)
5. **Prepare + Review focus (S07)** — Run tab: Prepare everything; Review tab: bare `/review` account-first picker/auto-focus, approve selected
6. **Schedule → publish** — Go live if not already (confirm checkbox); Schedule tab or Run tab publish with live confirm; post ships to real account
7. **Metrics** — Posted tab shows live URL; metrics arrive (timestamp). Every post ships exactly 3 tags — names from its video's catalog that the clip names, each with measured recent activity on that post's platform — or it is held, visibly, until 3 qualify.

Learning ships frozen-as-built (gated P4 dims + timing; hashtag judge = live Graph reach).

> **Safety:** Nothing auto-publishes. Every post is born `awaiting_approval`; only posts you approve in Review enter the publish queue.

## Daily loop

After the first run: upload → prepare → review/approve → schedule (if needed) → run pass. The Studio **Home** tab shows counts and links to whatever needs attention.

## Connecting YouTube

FanOps publishes to YouTube itself, through the YouTube Data API. Steps 1 to 5 are done once; step 6 once per channel.

1. **Create a project** in the [Google Cloud console](https://console.cloud.google.com/).
2. **Enable the API:** open the [API Library](https://console.cloud.google.com/apis/library), select
   **YouTube Data API v3** and click **Enable**.
3. **Configure the OAuth consent screen** with the user type **External**. Then, on its
   [Audience](https://console.developers.google.com/auth/audience) page, click **Publish app**: the publishing status must
   read **In production**. In **Testing**, Google expires every refresh token after 7 days
   ([Google's rule](https://developers.google.com/identity/protocols/oauth2#expiration)).
4. **Create the OAuth client:** on the [Clients](https://console.developers.google.com/auth/clients) page click
   **Create client**, select **Desktop app**, enter a name and click **Create**. Google shows its client ID and client secret.
5. **Put both in the workspace `.env`** (`~/FanOps/.env` on the production Mac):

   ```bash
   YOUTUBE_CLIENT_ID=
   YOUTUBE_CLIENT_SECRET=
   ```

6. **Connect each YouTube account:** `fanops youtube connect <handle>`. Google's consent page opens in the browser. Pick the
   Google account and the channel, and allow both permissions. Google first warns that the app is unverified: it is your own
   project, which Google has not reviewed. FanOps then prints the channel it connected.

A hand-made install needs two more extras for this: `pip install -e '.[youtube,keyring]'`. Production has both.

`fanops doctor` shows one row per YouTube channel. No Google audit is needed: since November 2, 2026, uploads from unverified
projects are public ([revision history](https://developers.google.com/youtube/v3/revision_history)).

**Quota.** One upload (`videos.insert`) costs 1 unit of a quota of its own: 100 a day per project, reset at midnight Pacific
Time ([quota costs](https://developers.google.com/youtube/v3/determine_quota_cost)).

**Hashtags.** A YouTube post is held until its three tags are counted on YouTube, which needs `YOUTUBE_API_KEY`: an API key of
the same project, also in `.env`.

## Commands (quick reference)

| Command | Purpose |
|---------|---------|
| `fanops doctor` | **Primary** machine-health / readiness screen |
| `fanops studio --install` | Local web UI (localhost:8787) — strip/Go-Live project doctor |
| `fanops run` | One pipeline pass (ingest → clip → crosspost → publish due) |
| `fanops status` | Ledger backlog counts (not a third healthy definition) |
| `fanops daemon install` | Hands-off launchd driver (macOS) |
| `fanops youtube connect <handle>` | Connect one account's YouTube channel ([steps](#connecting-youtube)) |

Full CLI surface: `fanops --help`. Environment variables and defaults: [docs/CONFIG.md](docs/CONFIG.md).
Machine-health channels: [docs/MACHINE_HEALTH.md](docs/MACHINE_HEALTH.md) (`/healthz` = process-only).

## Docs map

| Doc | What it covers |
|-----|----------------|
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | First end-to-end run (canonical operator script) |
| [docs/GOLIVE.md](docs/GOLIVE.md) | Publishing paths and safety |
| [docs/design/zernio-switchover.md](docs/design/zernio-switchover.md) | The Instagram and TikTok backend (Zernio) and how to connect accounts to it |
| [docs/YOUTUBE_CONNECT.md](docs/YOUTUBE_CONNECT.md) | How FanOps publishes to YouTube, and what happens when an upload fails |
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
make sync     # the environment CI's unit job uses
make test     # before every push: the unit tests your changes affect
make lint     # every pre-commit hook, on every file
make types    # a new type error fails CI
make fmt      # format, then apply ruff's safe fixes
make cov      # coverage of the lines your branch changed, from a coverage.xml
make land     # once the PR is open: GitHub merges it on green
```

`make test` runs only the tests affected since its last run. The first run in a checkout runs the whole unit selection
once, serially, to build that data.

Install the git hooks once per clone, with the venv active. They lint what you stage, scan it for secrets, and refuse a
push to `main`:

```bash
git config --unset core.hooksPath          # only an older clone has it set
pre-commit install --hook-type pre-commit --hook-type pre-push
```

If the second line refuses because your global git config sets `core.hooksPath`, use the two lines under Verification in
[AGENTS.md](AGENTS.md).

The repo pins one uv version (the `deploy` extra in `pyproject.toml`); `uv self update <version>` installs it. After
changing a dependency in `pyproject.toml`, run `uv lock` and commit both files.

If `uv sync` or the hooks' first run stops on `CERTIFICATE_VERIFY_FAILED`, your Python has no CA bundle, as python.org's
macOS build ships it. Set `SSL_CERT_FILE=/etc/ssl/cert.pem` for that command, or run `Install Certificates.command` from
`/Applications/Python 3.12/` once.

CI runs every test on the pull request. The `unit`, `render smoke` and `studio smoke` jobs are required, and the
real-tooling `e2e` job runs nightly on GitHub's runners. See [AGENTS.md](AGENTS.md),
[docs/ENFORCEMENT.md](docs/ENFORCEMENT.md) and [tests/CLAUDE.md](tests/CLAUDE.md).

## License

Private operator project — see repository settings.
