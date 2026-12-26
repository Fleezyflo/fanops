<!-- Edit-time rulebook for src/fanops/studio/. Line anchors are a starting point, not a promise — trust the symbol, re-find the line. This file OWNS tab + approval-lifecycle semantics. -->
# src/fanops/studio — Flask cockpit rules

Localhost single-operator UI (`fanops studio`, `127.0.0.1:8787`, no auth by design — don't add CSRF/rate-limit
tickets; declined as out-of-scope for localhost). Template edits hot-reload on refresh; Python (`app.py`, routes,
actions, views) changes still require a Studio restart.

## Layer discipline (preserve it on every edit)

- **`app.py`** — `create_app` puts the app together: the addresses in `ROUTES`, the template filters, what every page gets,
  and the error pages. The `app_routes_*.py` files are one per page. Each ends with its own `ROUTES` table: the method, the
  address, and the function that answers it. That function takes the `Config` first, stands at module level, and its name is
  the endpoint for `url_for`. It stays thin: parse form → call ONE `actions_*` (mutate) or `views_*` (read) fn → render.
  Home (`app_routes_home.py::index`) must keep passing `zero_post_clips` to `render_template`: the template block renders
  nothing without it, and says nothing.
- **Every `POST` leaves one line in `00_control/studio_audit.log`, written in one place** (the `after_request` hook of
  `create_app`). A route hands its result to `app_request.acted`; the action names in `ActionResult.ids` the rows it
  changed, and writes no line itself. `tests/test_studio_audit.py` presses every `POST` route.
- **`actions*.py` mutate through exactly ONE `Ledger.transaction`** (the lock-safe load→mutate→save). Transactors:
  `actions_approve.py`, `actions_crosspost.py`, `actions_edit.py`, `actions_publish.py`, `actions_recover.py`, `actions_run.py`,
  `actions_schedule.py`. Helper (no transaction): `actions_common.py`. Never mutate the ledger outside a transaction.
- **`views*.py` are pure reads** — projections of `Ledger.load`, no ledger/control-file writes. The sanctioned
  live-GET exception is gone. `lineage_stats` (`views_posted.py`) returns new
  rows via `dataclasses.replace`, never the caller's changed in place. No module re-exports a name it imports.

## Approval lifecycle + tab semantics (this file owns them)

Nothing auto-publishes. A crossposted post is BORN `PostState.awaiting_approval`; `publish_due`/`publish_now`
iterate `queued` ONLY, so nothing publishes — even live, even under the daemon — until the operator approves.
`Ledger.approve_post` promotes awaiting→queued. `queued` means "approved AND scheduled"; `rejected` is an
operator discard. The tabs:

- **Review** — what waits, one account at a time. A card approves or rejects its post, and changes its hook and caption
  (*Approve with these changes*: `approve_with_edits`); the bar on top does the ticked cards, or all of the account's.
  Clips held back by the brand check are listed below, to let go.
- **Schedule** — the approved-posts bucket cockpit. Per row: *Schedule…* sets the operator's own time
  (`reschedule_post`), *Publish* sends at once, *← Review* takes the approval back. **Re-spread** gives all queued
  posts, or one account's, new slots (`reschedule_bucket`).
- **Posted** — the all-time shipped library (live URL + numbers) + **Post again** (`actions_crosspost.repost_post` mints a
  fresh awaiting_approval repost with an epoch-suffixed id — a repost, explicitly NOT a supersede).

**A post has no time until it is approved.** The approval gives each approved post a slot (`schedule.give_slots`) and
moves no other post. A time the operator set stays, unless it has passed by then. Every slot comes from
`fanops.schedule`, whoever asks (approval, re-spread, retry, overdue): a time written anywhere else breaks the gap and
the daily limit. `Ledger.approve_post` refuses a post without a time and `unapprove_post` takes the time off, so
`queued` always means approved AND scheduled, and a time on an unapproved post is always the operator's.

## Two local rules (the general pattern is in `src/fanops/CLAUDE.md`)

- **A slow call stays outside the ledger transaction** (a render, the model, a provider): the post is checked again in a
  short transaction afterwards. Holding the lock through a `claude -p` call of 180 s stops a concurrent run.
- **A read helper logs before it degrades.** `app_request.py` answers a bad query argument with the page's default.

## Gate orders you must not reorder or shortcut

- **Go-Live** (`golive.go_live`, `golive.py::go_live`): accounts-valid → ≥1 live-ready channel → past-due-backlog
  check (counts only drainable posts: live lineage, active account, not held by `send_hold`) →
  explicit `confirmed=True` → `_dual_write("FANOPS_LIVE", ...)` (`golive.py::_dual_write`, writes `.env` and the settings of this process).
  It names no provider: which one a channel has is `adopt_channel`'s, per channel. `set_pipeline_paused` (the safe
  direction) needs no confirm.

## Secrets & persona-tab boundaries

- **Every API key is write-only** (`ZERNIO_API_KEY`, `META_GRAPH_TOKEN`): set via
  `golive._dual_write`, NEVER rendered back into any template/response. Don't add a field that echoes one.
- **A persona has six fields** (name, voice, focus, kinds, scope, intensity) and each reaches a question to the model or
  the choice of peaks. An empty field clears it. Posted hashtags are `tag_line`'s three, never a persona's.

## Where to look

- Go-Live onboarding, per-(handle × platform) integration ids, and turning publishing on and off: `docs/GOLIVE.md`
  (`accounts.json` `integrations` is per-platform; a legacy single `account_id` remains the fallback).
- The Studio **Make** page's upload contract (`actions_run.save_uploads`, traversal-safe, inbox-bound, atomic, the
  htmx-200 oversize quirk).
