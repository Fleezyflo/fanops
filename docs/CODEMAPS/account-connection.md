> Rewritten 2026-12-19 — invariants map, not auto-synced. When prose and code disagree, the code is right.

<!-- Generated: 2026-06-21 | Rewritten: 2026-12-19 | Files scanned: config.py, accounts.py, post/zernio.py, post/youtube.py, post/run.py, studio/golive.py, reconcile_mirror.py, track.py, doctor.py | Full guide: docs/INSTAGRAM_CONNECT.md -->
# FanOps Account Connection

How a fan account becomes **publishable**, and what a channel still routed to a retired backend does.
Plain-language versions: [`../INSTAGRAM_CONNECT.md`](../INSTAGRAM_CONNECT.md),
[`../YOUTUBE_CONNECT.md`](../YOUTUBE_CONNECT.md). Operator procedures:
[`../design/zernio-switchover.md`](../design/zernio-switchover.md#what-the-operator-does) for Instagram and TikTok,
[`../../README.md`](../../README.md#connecting-youtube) for YouTube.

## Two live backends, each with its own platforms

```text
clip --crosspost--> Post(account_id = accounts.json integrations[platform])
                         |
                  post/run.py publish --> Zernio account (Zernio holds the token) --> Instagram / TikTok
                                     \--> YouTube Data API (FanOps holds the token) --> YouTube
```

- `config.py::_BACKEND_PLATFORMS`: **zernio** publishes Instagram and TikTok (`ZERNIO_API_KEY` and the channel's Zernio
  account id); **youtube** publishes YouTube (the OAuth client in `.env`, and the channel's refresh token in the Keychain).
- A stored backend that does not publish its platform routes nowhere (`accounts.py::Accounts.effective_provider`).
  `Accounts.unserved_routes` feeds a doctor WARN and the Go-Live card; it blocks no other channel.
- `meta_graph.py` (`META_GRAPH_TOKEN`) is **read-only** (Instagram tag activity remesure, `fanops map-media`,
  `fanops verify-live`) — no publish path, not referenced in `post/` or `crosspost.py`. A Meta token that can
  publish does NOT make FanOps publish. Hashtag Layer A measures through Graph Hashtag Search first, then Safari.

## "Connected"

**YouTube** is one step: `fanops youtube connect <handle>` (`post/youtube.py::connect`) stores the refresh token and writes
`integrations.youtube` = the channel id and `backends.youtube` = `youtube`.

**Instagram and TikTok** are two states, and publishing needs both:

| # | State | Where | Credential? |
|---|-------|-------|-------------|
| 1 | Connected in Zernio | Zernio's Connections (Zernio holds each platform's app review + the account's OAuth token) | **Yes** — held by Zernio; FanOps holds only `ZERNIO_API_KEY` |
| 2 | Adopted | `accounts.json` `integrations[platform] = <Zernio account id>` + `backends[platform] = zernio` | No — routing |

Go-Live writes state 2. `studio/golive.py::discover_channels` lists the Zernio accounts, each named by its
username (`post/zernio.py::zernio_list_accounts`); `studio/golive.py::adopt_channels` maps the id
(`accounts.py::write_integration`) and, only with the confirm ticked and the key present, routes it
(`accounts.py::set_backend`). Without the confirm the channel is mapped but unrouted.

## Structural gate

`crosspost` stamps `post.account_id` from `integrations[platform]` at birth (refreshed at publish);
`accounts.validate()` / `go_live` BLOCK go-live while any active channel is unmapped, or has an id without a
backend (or a backend without an id) ⇒ an unmapped account is structurally unpublishable.

## A channel still routed to a retired backend

`config.py::_RETIRED_BACKENDS` names the retired backends. A `backends[platform]` naming one:

- **loads** — kept verbatim by `accounts.py::_normalize_row_backends` (not a typo, not dropped), with its
  integration id;
- **routes nowhere** — `accounts.py::Accounts.resolve_backend` and `Accounts.effective_provider` return None
  and never bridge to `FANOPS_POSTER` (the id belongs to the retired backend). Its posts stay `queued`,
  reconcile skips them (`reconcile_mirror.py::_reconcilable_routing`), and `track.py::_default_list_posts`
  fetches no metrics for them;
- **is surfaced, not blocking** — it is not a `validate()` problem (that would block every run).
  `accounts.py::Accounts.retired_routes` feeds a doctor WARN and the Go-Live card, both worded by
  `accounts.py::retired_route_note` (the operator steps: connect the account in Zernio, then Go-Live →
  Discover → Adopt; for YouTube, `fanops youtube connect <handle>`);
- **clears on Adopt** — Adopt with the confirm ticked rewrites it to `zernio` + the Zernio id.
  `accounts.py::set_backend` refuses a retired backend.

A retired backend's id left on a post whose channel now routes to Zernio is visited but never polled
(`reconcile_mirror.py::_reconcile_reads`). The stats sweep reads a reel published before Zernio by its
Instagram media id (`Post.media_id`, `track.py::_default_list_posts`).
