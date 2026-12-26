# FanOps runbook

How to bring FanOps to its first real post, how it runs after that, and what to do when something stands still. The settings
are in [CONFIG.md](CONFIG.md), publishing by hand and its safety in [GOLIVE.md](GOLIVE.md).

## The first run

Only the installation needs a terminal. Everything else happens in the Studio at http://127.0.0.1:8787.

**0 · Install.** `asr` recognises speech and `framing` finds the people in a wide video; without them no clip is cut.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e '.[studio,asr,framing]'
brew install ffmpeg-full          # one with libass, which draws the hook
claude auth login                 # with your own Claude account: it answers every question of a pass
fanops doctor                     # says what is missing and how to get it
fanops studio --install           # the Studio, started again whenever it ends
fanops daemon install             # the pump: a pass every ten minutes
```

**1 · Connect Zernio.** Connect the accounts at Zernio first
([what you do there](design/zernio-switchover.md#what-the-operator-does)). Then Go Live → *Zernio key* → paste it → **Save the
key**. The key is tried before it is stored, and no page shows it again.

**2 · Adopt the accounts.** Go Live → **Discover**: every channel that is connected at Zernio gets a row. Press **Adopt** in it,
after a look at its handle. A handle FanOps does not know becomes an account; give it a persona on the Personas page. A YouTube
channel never comes from Discover: `fanops youtube connect <handle>` ([steps](../README.md#connecting-youtube)).

**3 · Add a video.** Make → pick files → **Add**, or paste a link → **Fetch link**. A file over the page's limit goes into
`01_inbox/` in Finder; the next pass takes it in once the copy is complete. A file that is no video, or whose name says that it
is a private paper, lies in `01_inbox/refused/`, and `ingest/refused` in `run.log` says why.

**4 · Make the clips.** Make → name the batch, tick the accounts (none ticked means all active ones) → **Make clips**. The
moments, hooks and captions are written by the model, and the finished clips come to Review.

**5 · Review.** Review → pick the account → watch each clip → **Approve** or **Reject**. *Approve with my changes* takes a new
hook and caption and cuts the clip again.

**6 · Go live.** Go Live → *Readiness* names what is still missing. **Go live** in the row of any ready channel, and a yes, turns
publishing on for all of them. **Pause** on the same page stops everything until you resume.

**7 · Results.** The pump sends each approved post at its time. Its numbers come to the Results page once the platform has them,
which takes hours.

## What the pump does

One pass is `fanops run`; the pump runs it every ten minutes (`fanops daemon install --interval 10m`). A pass is a list of steps
(`cli_run.STEPS`): what is due is sent first, then clips are made, numbers are read and hashtags are measured. A step that fails
stops only the steps that need it.

- **`07_reports/run.log`** has one JSON line per event. A step says `step/ok` with its seconds, `step/failed` with the error, or
  `step/skipped` with the step it waited for. A pass that left a step undone exits 1.
- **`heartbeat/ok`** is the last line of a whole pass, with `published_in_run` and `last_published_age_hours`. A monitor of your
  own outside this Mac should ring when that line stops coming, or when `published_in_run` stays 0 for longer than you expect.
- **The data folder** has a rule for each kind of file (`retention.RULES`). Once a day a pass goes through them. Clips and videos
  always stay, and so does a file that no rule names; `fanops doctor` lists those. For now the log only says what would go
  (`clean/would_remove`).

`fanops status` says how much work stands at each stage and what comes next. `fanops daemon status` says whether the pump is
alive and what it is doing.

## When a post goes out

A post has no time until you approve it. Then `fanops.schedule` gives it one: two to three hours after the account's previous
post, inside the account's `daily_window`, and at most `FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY` a day, on your own clock
(`FANOPS_OPERATOR_TZ`).

- An approval moves no other post. A time you set yourself (Schedule → *Schedule…*, or a drag to another day) stays, unless it
  has passed by then.
- **Re-spread** gives every queued post, or those of one account, a new time, your own times too.
- A retried post gets a new time, and so does one that is late by more than two passes, after the Mac slept for example. So a
  backlog never goes out at once.
- **← Review** takes the approval and the time back.

A post goes out with exactly three hashtags: names of its video that the clip is about, each measured on the post's own
platform in the last seven days. While it has fewer it waits in its place and says so (`tags_incomplete`), and every pass looks
again.

## Results

Every pass asks each provider for the numbers of the posts it sent. Posts are compared by what they had at 72 hours, each with
the others of its account on the same platform (`track.standings`): 91% means that it beats 91% of them. Saves and shares count
most, then likes, then views.

When viewers saved or shared a clip, the Make page offers more moments of its video. Nothing is asked before you press *Find
more clips*. The new clips join those there are, and nothing is retired or deleted because of its numbers.

## What only you do

| | Where it stands in the code |
|---|---|
| **Approve a post.** Nothing goes out without it. | `Ledger.approve_post`; publishing looks at approved posts only |
| **Go live.** | `golive.go_live` asks for a yes. Pausing needs none. |
| **Adopt a channel**, one at a time. | `golive.adopt_channel` |
| **Let a new video into production**, and ask for more clips of one. | `actions_run.run_prepare`, `actions_run.release_reopens` |
| **Let a held clip go.** The brand check held its caption (begging, "official release", "link in bio"). | `caption.release_clip` |
| **Sign in to Instagram** in each account's Safari profile. | `ig_safari_shell.safari_logged_in` reads whether you are |
| **Sign in to claude, Zernio, Google and Meta.** FanOps never renews a login by itself. | `fanops doctor` names a login that is refused |

## The claude login

Every question goes to `claude -p` on your Claude plan, never to an API key. Before each one `claude auth status` is asked, which
costs nothing. When you are signed out, or your limit is used up, no question is asked until that has passed: what is due is
still sent, and the questions wait. `fanops doctor` says so.

A login ends after a while, and using it does not extend it; `fanops doctor` warns seven days before. For a Mac that runs by
itself, `claude setup-token` makes a token for a year. Put it into `.env` as `CLAUDE_CODE_OAUTH_TOKEN`, and nowhere else.

## When something stands still

Begin with `fanops doctor`: it prints what is wrong, the worst first, with the remedy. The Go Live page shows the same.

| What you see | What it is | What helps |
|---|---|---|
| Nothing is made or sent | The pump is paused, unloaded or crashed | What `fanops daemon status` says |
| Nothing arrives in Review | `claude` is signed out, or your limit is used up | `claude auth login`; the next pass goes on |
| A video says *error* | Its step failed three times, and the Library says why | **Try again** there |
| The banner says LIVE, and nothing goes out | No channel has a provider with a key | Go Live → the row of the channel |
| Posts of one account stay queued | Its login was refused (`auth_refused` in `run.log`) | Connect the account again at Zernio, or `fanops youtube connect` |
| A post waits for its link | The platform has not given one yet; TikTok can take days | Nothing. After a day it stands under *In flight* and is still asked about |
| A clip is held | The brand check, or its caption question failed three times | **Release** or **Ask again** on its card in Review |

What does not settle by itself has a command. Each is refused in one line when the id is wrong or the state does not fit.

| Command | When |
|---|---|
| `fanops resolve <post_id> published --url <link>` | You see on the platform that a post is live, and FanOps does not know it. `failed` when it is not: it then goes out again. |
| `fanops retry-source <source_id>` | The same as **Try again**. With `--from-stage catalogued --force` the speech is recognised from scratch, after a change of `FANOPS_ASR_LANGUAGE` for example; approved and sent posts stay. |
| `fanops retire-source <source_id>` | A video should not be used any more. It first shows what goes, and takes a copy of the ledger. |
| `fanops unhold <clip_id>` | The same as **Release**. |
| `fanops repost <account>` | Live posts of an account should go out once more. Each waits in Review. |
| `fanops retag-live <account>` | Live Instagram posts have the wrong hashtags. It corrects their captions in Safari. |

"The ledger is busy" is no fault: another process is writing. Try again. Only one process at a time makes clips
(`00_control/.run.lock`), and only one writes the ledger (`00_control/ledger.lock`); both locks go when their process ends.

## The ledger is gone or broken

Every command, the pump and the Studio then stop, and name the newest copy and the command that brings it back. Nothing starts an
empty ledger in its place.

```bash
fanops daemon stop
fanops restore <the copy that the message names>
fanops daemon install
```

A file that is no ledger is refused, and an older one is brought to today's shape on the way.

## A new version

A merge to `main` is a deploy. Every two minutes the keeper (`fanops daemon ensure`) brings the production checkout to `main`,
installs what `uv.lock` says, migrates the ledger and restarts the pump and the Studio. It waits while a pass runs.

`run.log` says how it went: `deploy/done` with both commits, `deploy/deferred` while it waits, `deploy/fetch_failed` when GitHub
does not answer. **`deploy/refused` needs you:** it names the changed files or the commit in the checkout that are in the way.
Until they are gone, production stays on the old code and Home says so.

A migration copies the ledger first and says `ledger/migrated` with the rows before and after. When it fails, the ledger is as it
was and nothing restarts.

**Back to the old version:** `git revert <commit>`, merge it, and the keeper brings it like any other. `fanops doctor` says
whether the pump runs the merged code.
