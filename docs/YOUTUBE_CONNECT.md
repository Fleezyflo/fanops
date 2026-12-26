# YouTube: how FanOps publishes to a channel

FanOps publishes and measures YouTube through the **YouTube Data API v3**, straight from this Mac. FanOps holds each
channel's OAuth grant; no scheduler is involved. How to connect a channel:
[README → Connecting YouTube](../README.md#connecting-youtube).

YouTube content ships as **Shorts**: every clip is **9:16** (`clip.SHAPE`), and one longer than
**180s** gets no YouTube post (`models.PLATFORM_MAX_SECONDS`). YouTube auto-classifies a vertical
≤3-min upload as a Short — FanOps sends no Shorts flag.

## What "connected" means

`fanops youtube connect <handle>` (`post/youtube.py::connect`) writes three things, and a channel publishes only with all
three and the OAuth client in `.env`:

| What | Where |
|---|---|
| the channel's refresh token | the macOS Keychain, as `YOUTUBE_REFRESH_TOKEN:<channel id>` |
| the channel id | accounts.json `integrations.youtube` |
| the route | accounts.json `backends.youtube` = `youtube` |

`fanops doctor` has one row per active YouTube channel, and the Go Live page shows the same. A channel that is
not connected stops no other channel: its posts stay queued.

## How FanOps fills the upload

One resumable `videos.insert` per post (`post/youtube.py::YouTubePoster`):

| YouTube field | Source |
|---|---|
| `snippet.title` (≤100) | the moment's on-screen hook, else `FANOPS_ARTIST_NAME` |
| `snippet.description` | `Post.sent_content`: the post's three tags first, then the sentence |
| `snippet.tags` | the same three tags, `#` stripped |
| `snippet.categoryId` | `24` |
| `status.privacyStatus` | `public` |
| `status.selfDeclaredMadeForKids` | `false` |
| the file | the post's clip, as rendered |

## What happens next

- YouTube processes the video. Reconcile reads its state each tick (`post/metrics/youtube_read.py`) and moves the post to
  `published`, with its Shorts URL, once it is processed and public.
- Each pass reads its views, likes and comments. The API gives no saves, shares or reach, so a YouTube video is ranked by
  likes and views alone.

## When an upload fails

| What happened | The post | The run |
|---|---|---|
| the project's or the channel's daily limit | `failed`, sent again after the cool-off | goes on |
| no answer, or a YouTube server error | `failed`, sent again | goes on |
| YouTube refused the upload | `failed`; its reason names YouTube's code | goes on |
| Google refused the channel's grant | stays `queued` | goes on with the other channels, and names the `fanops youtube connect` command |
