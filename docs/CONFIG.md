# Settings

They stand in `$FANOPS_ROOT/.env`, one `NAME=value` a line, and are declared in `src/fanops/settings.py`. `fanops config`
shows what each one is now and who set it.

- `.env` wins over what a process was started with. The pump reads it before every turn, the Studio when its Go Live page
  opens, so a change needs no restart. Only `SENTRY_DSN` is read as a process starts.
- A name with nothing behind it is not set. A value that does not fit its type is refused, and no default takes its place:
  every command, the pump and the Studio's pages stop and name the setting, until it is corrected.
- A name in `.env` that is not in this table does nothing. The pump names those in `run.log` as `config/unknown`.
- On or off is said with `1` or `0`, `yes` or `no`, `on` or `off`, `true` or `false`.

The table is printed by `fanops config --table`; `tests/test_settings.py` compares the two.

| Name | Type | Default | What it does |
|---|---|---|---|
| `FANOPS_LIVE` | bool | off | Whether anything is published. Only the Go Live page turns it on. |
| `ZERNIO_API_KEY` | str | (none) | The key of your Zernio account, which sends to Instagram and TikTok. The Go Live page takes a new one. |
| `ZERNIO_API_URL` | str | https://api.zernio.com/v2 | The address of Zernio. |
| `FANOPS_ZERNIO_MAX_UPLOAD_MB` | int ≥ 1 | 4 | The largest file, in MB, that Zernio takes for TikTok. A larger clip is made smaller first. |
| `YOUTUBE_CLIENT_ID` | str | (none) | The Google client through which `fanops youtube connect` connects a YouTube channel. |
| `YOUTUBE_CLIENT_SECRET` | str | (none) | The secret of that client. |
| `FANOPS_ARTIST_NAME` | str | Moh Flow | The artist. It is the title of a YouTube video without a hook, and never a hashtag. |
| `FANOPS_OPERATOR_TZ` | ZoneInfo | UTC | Your time zone, such as `Europe/Berlin`. The pages show times in it, and the schedule counts days in it. |
| `FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY` | int ≥ 0 | 2 | The most posts of one account on one day, sent and waiting together. `0`: as many as fit, 8 to 12 a day. |
| `META_GRAPH_TOKEN` | str | (none) | The token for Meta's hashtag search, which is asked first about Instagram. |
| `META_IG_USER_ID` | str | (none) | The id of the Instagram business account in whose name Meta is asked. |
| `META_GRAPH_URL` | str | https://graph.facebook.com/v21.0 | The address of Meta's API. |
| `FANOPS_IG_SCRAPE_USER` | tuple[str, ...] | (none) | The Instagram logins, with commas between them, each signed in to its own Safari profile. They measure the hashtags that Meta has no number for, and correct the captions of live posts. |
| `FANOPS_HASHTAG_SCRAPE_DELAY` | tuple[float, float] | 1,3 | The shortest and the longest pause, in seconds, between two requests of one Instagram login. `0`: none. |
| `YOUTUBE_API_KEY` | str | (none) | The key of YouTube's Data API, which measures hashtags on YouTube. |
| `CLAUDE_CODE_OAUTH_TOKEN` | str | (none) | What `claude setup-token` printed. It keeps the pump signed in to your Claude plan. |
| `FANOPS_LLM_MODEL` | str | (none) | One Claude model for every question: `opus`, `sonnet`, `haiku`, or an id that begins with `claude-`. Unset: `opus`, and `sonnet` for captions. |
| `FANOPS_ASR_LANGUAGE` | str | en,ar | The language that is sung. One: every line is heard as that one. Several: Whisper tells the language of each line. |
| `FANOPS_ISOLATE_VOCALS` | bool | on | Whether the music is taken out before the words are recognised. |
| `FANOPS_ACCOUNT_CASTING` | bool | on | Whether a clip goes only to the accounts whose persona it was picked for. Off: to every account. |
| `FANOPS_SMART_FRAMING` | bool | on | Whether the crop of a wide video follows the people in it. Off: it shows the middle. |
| `FANOPS_SUBTITLE_FONT` | str | Arial Unicode MS | The typeface of the hook. It needs Arabic letters. |
| `FANOPS_UPLOAD_MAX_MB` | int ≥ 1 | 2048 | The largest file, in MB, that the Make page takes. Copy a larger one into `01_inbox`. |
| `FANOPS_AUTO_ADOPT` | bool | on | Whether the keeper takes over what was merged: it brings this checkout to it and restarts the pump. |
| `SENTRY_DSN` | str | (none) | The Sentry project that unhandled errors are reported to. Unset: they are only in the logs. |
| `FANOPS_ROOT` | str | (none) | The folder that holds `.env` and `MohFlow-FanOps/`. Set it in the shell: `.env` is found through it. |
| `FANOPS_DAEMON_INTERVAL` | int ≥ 60 | 600 | Seconds between two turns of the pump. `fanops daemon install` sets it. |
| `FANOPS_STUDIO_GENERATION` | str | (none) | Which installation of the Studio a process belongs to. `fanops studio --install` sets it. |

## Keys

`ZERNIO_API_KEY`, `META_GRAPH_TOKEN`, `YOUTUBE_CLIENT_ID` and `YOUTUBE_CLIENT_SECRET` are read from this Mac's keychain
first, and from `.env` when it has none. The Go Live page stores a new Zernio key in the keychain and takes the old line out
of `.env`. `fanops youtube connect` keeps each channel's grant in the keychain too, and nowhere else. No page, report or log
line shows a key.

`FANOPS_ROOT` belongs in the shell, because `.env` is found through it. Without it a command works on the current folder when
that holds `MohFlow-FanOps/`, and exits 2 anywhere else. It also exits 2 when the installed pump works on another folder
(`daemon.root_divergence`); only `fanops daemon status` still runs, and shows both.

Speech recognition checks its downloads with the certificates of `certifi`; `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` in the
environment name others.

## What is installed

| Extra | Needed for | Without it |
|---|---|---|
| `asr` | recognising speech | no video is transcribed, and the doctor fails |
| `framing` | `FANOPS_SMART_FRAMING` | no wide video is cut (`clip/render_deferred`, kind `toolchain`) |
| `youtube`, `keyring` | a YouTube channel | `fanops youtube connect` cannot sign in or keep the grant |

The keeper installs all of them in production (`daemon._DEPLOY_EXTRAS`).
