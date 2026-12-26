# FanOps

**MOH FLOW FAN OPS** — an intelligent clip + cross-post engine for fan accounts. FanOps ingests long-form video, picks the best moments for each account, cuts them into upright clips with a hook, writes captions, and cross-posts to Instagram and TikTok (via Zernio) and YouTube (via the YouTube Data API). A local web cockpit (**FanOps Studio**) is where you review clips, approve the queue, schedule posts, manage personas, and go live — without touching JSON or env vars by hand.

## Requirements

- Python 3.12 or 3.13
- ffmpeg and ffprobe with libass (`brew install ffmpeg-full`)
- the extras `asr` (faster-whisper and Demucs) and `framing` (OpenCV): without them no clip is cut
- Claude Code (`claude`), signed in on your Claude plan

## Install and first run

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e '.[studio,asr,framing]'      # and `dev` to work on the code
fanops doctor                               # what is missing, and how to get it
fanops studio --install                     # http://127.0.0.1:8787
```

In the Studio: connect Zernio and adopt the accounts on **Go Live**, add a video and press **Make clips** on **Make**, watch and
approve on **Review**, then **Go live**. [docs/RUNBOOK.md](docs/RUNBOOK.md) has each step, and what to do when something stands
still.

After that, add videos and approve clips: the pump (`fanops daemon install`) does the rest. The Studio's Home shows what waits for
you.

> **Nothing goes out without you.** Every post waits in Review until you approve it, and publishing is off until you press
> **Go live**. A post goes out with exactly three hashtags that fit its clip and are active on its platform, or it waits.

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
| `fanops doctor` | What keeps FanOps from working, the worst first; exits 1 while something is stopped |
| `fanops studio --install` | Local web UI (localhost:8787); its Go-Live page shows the doctor's report |
| `fanops run` | One pass: send what is due, make clips, read numbers, measure hashtags |
| `fanops status` | How much work stands at each stage, and the next step |
| `fanops daemon install` | Hands-off launchd driver (macOS) |
| `fanops youtube connect <handle>` | Connect one account's YouTube channel ([steps](#connecting-youtube)) |

Full CLI surface: `fanops --help`. Environment variables and defaults: [docs/CONFIG.md](docs/CONFIG.md).

## Documents

| Document | What it covers |
|-----|----------------|
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | The first run, what the pump does, and what to do when something stands still |
| [docs/GOLIVE.md](docs/GOLIVE.md) | What publishes where, posting by hand, and what is safe |
| [docs/CONFIG.md](docs/CONFIG.md) | Every setting with its default |
| [docs/design/zernio-switchover.md](docs/design/zernio-switchover.md) | Zernio, which publishes to Instagram and TikTok, and how to connect accounts to it |
| [docs/INSTAGRAM_CONNECT.md](docs/INSTAGRAM_CONNECT.md), [docs/YOUTUBE_CONNECT.md](docs/YOUTUBE_CONNECT.md), [docs/META_CREDS_OPS.md](docs/META_CREDS_OPS.md) | What a connected channel is on each, and Meta's token for hashtags |
| [docs/LEVERS.md](docs/LEVERS.md) | What each field of a persona changes |
| [docs/runbooks/RISK.md](docs/runbooks/RISK.md) | The risk of running several accounts, and that it was accepted |
| [AGENTS.md](AGENTS.md) | How the code is changed and landed |
| [docs/ENFORCEMENT.md](docs/ENFORCEMENT.md) | What enforces each rule |
| [docs/ENGINEERING_STANDARDS.md](docs/ENGINEERING_STANDARDS.md) | How code is written here |

## Development

```bash
make sync     # the environment CI's unit job uses
make test     # before every push: the unit tests your changes affect
make lint     # every pre-commit hook, on every file
make types    # a new type error fails CI
make fmt      # format, then apply ruff's safe fixes
make land     # once the PR is open: GitHub merges it on green
```

`make test` runs only the tests affected since its last run. The first run in a checkout runs the whole unit selection
once, serially, to build that data.

Install the git hooks once per clone, with the venv active. They lint what you stage, scan it for secrets, and refuse a
push to `main`, or one whose code has no true entry in the system map:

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
