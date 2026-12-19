# Connecting a YouTube channel (Shorts) via Zernio

FanOps publishes and measures YouTube through **Zernio** (hosted), exactly like Instagram: connect the
channel in Zernio, then adopt it in Studio Go-Live. Zernio holds the Google app and the channel's OAuth
token; FanOps holds only the Zernio API key and the channel's Zernio id. This is the YouTube analog of
[INSTAGRAM_CONNECT.md](INSTAGRAM_CONNECT.md); the operator procedure is
[`design/zernio-switchover.md` → What the operator does](design/zernio-switchover.md#what-the-operator-does).

YouTube content ships as **Shorts**: FanOps renders the youtube surface at **9:16** and caps it at
**180s** (`models.PLATFORM_ASPECT` / `PLATFORM_MAX_SECONDS`). YouTube auto-classifies a vertical
≤3-min upload as a Short — FanOps sends no Shorts flag.

## "Connected" = two states (same as Instagram)

1. **Connected in Zernio** — Zernio dashboard → Connections → New connection → YouTube. Pick the Google
   identity that **owns the channel** and **accept the analytics permission**: without it, YouTube stats
   calls fail with 412.
2. **Adopted in FanOps** — Studio Go-Live → **Discover channels (Zernio)** → tick the channel and
   **⚠ also route adopted channels to their scheduler** → **Adopt selected**. This writes `accounts.json`
   `integrations['youtube']` = the Zernio account id and `backends['youtube']` = `zernio`.

A youtube channel whose `backends` still names a retired backend routes nowhere until it is adopted —
see [`GOLIVE.md` → A channel still routed to a retired backend](GOLIVE.md#a-channel-still-routed-to-a-retired-backend).

## How FanOps fills the YouTube post

`post/zernio.py::build_zernio_payload`:

| Zernio field | Source |
|---|---|
| `platformSpecificData.title` (≤100) | the moment's on-screen hook, else `FANOPS_ARTIST_NAME`, cut to 100 characters (`post/zernio.py::_youtube_title`) |
| `content` (the description) | `posted_text_for`: the post's three tags first, then the sentence |
| root `tags` | the same three tags, `#` stripped |
| `platformSpecificData.visibility` | `public` |
| `platformSpecificData.madeForKids` | `false` |
| `mediaItems` | the single rendered 9:16 mp4, uploaded via Zernio presign + PUT (`post/zernio.py::zernio_upload_media`) |

## First live post — confirm

- it publishes and renders as a **Short** (9:16, ≤180s) on the channel;
- reconcile records its URL and the YouTube video id (`Post.media_id`);
- the next stats sweep fills its metrics (a 412 means the analytics permission is missing: reconnect the
  channel in Zernio and accept it).
