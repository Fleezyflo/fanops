# Connecting Instagram accounts to FanOps

How a fan Instagram account becomes **publishable**. FanOps publishes and measures Instagram through
**Zernio** (hosted): Zernio holds Instagram's app review and each account's OAuth token; FanOps holds only
the Zernio API key and each account's Zernio id. The operator procedure (billing, connect, adopt) is
[`design/zernio-switchover.md` → What the operator does](design/zernio-switchover.md#what-the-operator-does).

Companion: [`CODEMAPS/account-connection.md`](CODEMAPS/account-connection.md) (code-anchored version).

---

## 1. "Connected" means two things

Publishing to an account needs **both**:

1. **Connected in Zernio** — Zernio dashboard → Connections → New connection → Instagram, with
   "Instagram login", in the same Zernio profile as the TikTok accounts. The account must be a Business or
   Creator account. Zernio stores the token; FanOps never sees it.
2. **Adopted in FanOps** — Studio Go-Live → **Discover channels (Zernio)** → tick the channel and
   **⚠ also route adopted channels to their scheduler** → **Adopt selected**. This writes `accounts.json`
   `integrations['instagram']` = the Zernio account id and `backends['instagram']` = `zernio`. Discover
   names each Zernio account by its username (`post/zernio.py::zernio_list_accounts`), so Adopt matches the
   accounts.json handle.

Go-Live → Discover lists what is connected in Zernio; the account's Go-Live card and `fanops doctor`
(*accounts.json valid*) show what is adopted.

## 2. What publishes

One rendered 9:16 video per post publishes as a **Reel** and is shared to the feed (Zernio's default); its
three tags ride in the caption (`content`). FanOps sends no Instagram-specific settings
(`post/zernio.py::build_zernio_payload`). The video is uploaded to Zernio first (presign + PUT,
`post/zernio.py::zernio_upload_media`). Reconcile records the permalink and the Instagram media id
(`Post.media_id`); the stats sweep reads the reel's metrics.

## 3. A channel still routed to a retired backend

An Instagram channel whose `backends` still names a retired backend routes nowhere until it is adopted: its
posts stay `queued` and its metrics are skipped — see
[`GOLIVE.md` → A channel still routed to a retired backend](GOLIVE.md#a-channel-still-routed-to-a-retired-backend). Once adopted,
the stats sweep reads its earlier reels by their Instagram media id (`Post.media_id`), so their stats
continue.

## 4. What does not go through Zernio

- **Caption edits on published reels** (`fanops retag-live`) use the account's own web session — Zernio
  cannot edit a published Instagram caption.
- **Hashtag measurement** is Meta's Hashtag Search first (`META_GRAPH_TOKEN` + `META_IG_USER_ID`),
  then Instagram's own search in each login's Safari (`FANOPS_IG_SCRAPE_USER`) — never Zernio.
- **`META_GRAPH_TOKEN`** is for read-only Graph reads (Instagram tag activity, `fanops map-media`,
  `fanops verify-live`) — not publishing. See [`META_CREDS_OPS.md`](META_CREDS_OPS.md).
