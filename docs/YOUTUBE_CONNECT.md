# YouTube: how FanOps publishes to a channel

FanOps publishes and measures YouTube through the **YouTube Data API v3**, straight from this Mac. FanOps holds each
channel's OAuth grant; no scheduler is involved. How to connect a channel:
[README → Connecting YouTube](../README.md#connecting-youtube).

YouTube content ships as **Shorts**: FanOps renders the youtube surface at **9:16** and caps it at
**180s** (`models.PLATFORM_ASPECT` / `PLATFORM_MAX_SECONDS`). YouTube auto-classifies a vertical
≤3-min upload as a Short — FanOps sends no Shorts flag.

## What "connected" means

`fanops youtube connect <handle>` (`post/youtube.py::connect`) writes three things, and a channel publishes only with all
three and the OAuth client in `.env`:

| What | Where |
|---|---|
| the channel's refresh token | the macOS Keychain, as `YOUTUBE_REFRESH_TOKEN:<channel id>` |
| the channel id | accounts.json `integrations.youtube` |
| the route | accounts.json `backends.youtube` = `youtube` |

`fanops doctor` has one row per active YouTube channel, and Studio's Go-Live tab lists the same state. A channel that is
not connected stops no other channel: its posts stay queued.

## How FanOps fills the upload

One resumable `videos.insert` per post (`post/youtube.py::YouTubePoster`):

| YouTube field | Source |
|---|---|
| `snippet.title` (≤100) | the moment's on-screen hook, else `FANOPS_ARTIST_NAME` |
| `snippet.description` | `posted_text_for`: the post's three tags first, then the sentence |
| `snippet.tags` | the same three tags, `#` stripped |
| `snippet.categoryId` | `24` |
| `status.privacyStatus` | `public` |
| `status.selfDeclaredMadeForKids` | `false` |
| the file | the post's own variant render, else its clip, as rendered |

## What happens next

- YouTube processes the video. Reconcile reads its state each tick (`post/metrics/youtube_read.py`) and moves the post to
  `published`, with its Shorts URL, once it is processed and public.
- The stats sweep reads its views, likes and comments. The API gives no saves, shares or reach, so a YouTube post never
  proves the learning loop's metrics.

## When an upload fails

| What happened | The post | The run |
|---|---|---|
| the project's or the channel's daily limit | `failed`, sent again after the cool-off | goes on |
| no answer, or a YouTube server error | `failed`, sent again | goes on |
| YouTube refused the upload | `failed`; its reason names YouTube's code | goes on |
| Google refused the channel's grant | not sent | **stops**, and names the `fanops youtube connect` command |
