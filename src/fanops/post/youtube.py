"""YouTube publishes through the YouTube Data API v3, straight from this Mac. FanOps holds each channel's OAuth grant: a
refresh token in the keyring, written by `fanops youtube connect <handle>` (`connect`).

Google's libraries (the `youtube` extra) take a third of a second to load, so the host loads each when it is first used."""

from __future__ import annotations

import contextlib
import http.client
import json
from collections.abc import Generator, Mapping
from pathlib import Path
from typing import Any

from fanops.accounts import Accounts, set_backend, write_integration
from fanops.config import Config
from fanops.errors import ErrorKind, YouTubeApiError, YouTubeAuthError, error_kind_for_http_status
from fanops.hashtags import split_posted_caption
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Platform, Post, PostState, validate_account_handle
from fanops.secret_provider import youtube_token_key
from fanops.shapes import Object, as_object, objects

_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]
_AUTH_URI, _TOKEN_URI = "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token"
_ENTERTAINMENT = "24"  # snippet.categoryId
# A limit that lifts by itself: the project's daily quota (403 quotaExceeded), the channel's daily uploads
# (400 uploadLimitExceeded), and the short-term request rate (403, "wait and retry").
_LIMIT_REASONS = {"quotaExceeded", "uploadLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded"}


class _Transport:
    """The host's HTTP client as Google's libraries call theirs, `request` of httplib2, token refreshes included."""

    def __init__(self, cfg: Config) -> None:
        self.host = cfg.host

    def request(
        self, uri: str, method: str = "GET", body: Any = None, headers: Mapping[str, str] | None = None, **_: object
    ) -> tuple[Any, bytes]:
        # 308 is YouTube's word for "send the rest of the file", not another address
        got = self.host.http.request(method, uri, data=body, headers=headers, timeout=60, allow_redirects=False)
        return self.host.package("httplib2").Response({**got.headers, "status": str(got.status_code)}), got.content

    def close(self) -> None:
        pass


def client(cfg: Config, channel_id: str) -> Any:
    """The Data API client for one connected channel."""
    token = cfg.host.secret(youtube_token_key(channel_id))
    if token is None:
        raise YouTubeApiError(f"YouTube channel {channel_id} is not connected", ErrorKind.auth)
    return _client(
        cfg,
        cfg.host.package("google.oauth2.credentials").Credentials(
            None,
            refresh_token=token,
            token_uri=_TOKEN_URI,
            client_id=cfg.settings.YOUTUBE_CLIENT_ID,
            client_secret=cfg.settings.YOUTUBE_CLIENT_SECRET,
        ),
    )


def _client(cfg: Config, credentials: Any) -> Any:
    http = cfg.host.package("google_auth_httplib2").AuthorizedHttp(credentials, http=_Transport(cfg))
    return cfg.host.package("googleapiclient.discovery").build("youtube", "v3", http=http)


def _reasons(content: bytes) -> list[str]:
    """YouTube's reason codes in an error body, e.g. ["quotaExceeded"]."""
    try:
        errors = as_object(as_object(json.loads(content)).get("error")).get("errors")
    except ValueError:
        return []
    return [e["reason"] for e in objects(errors) if isinstance(e.get("reason"), str)]


@contextlib.contextmanager
def api_errors(cfg: Config, handle: str, doing: str) -> Generator[None]:
    """Google's exceptions as FanOps's own: a refused grant is YouTubeAuthError, everything else YouTubeApiError."""
    api, auth, http2 = map(cfg.host.package, ("googleapiclient.errors", "google.auth.exceptions", "httplib2"))
    try:
        yield
    except api.HttpError as e:
        reasons = _reasons(e.content)
        text = f"YouTube answered {e.status_code} on {doing}" + (f" ({', '.join(reasons)})" if reasons else "")
        if e.status_code == 401:
            raise YouTubeAuthError(f"{text} — run `fanops youtube connect {handle}`", f"{handle}/youtube") from None
        if _LIMIT_REASONS.intersection(reasons):
            kind = ErrorKind.rate_limit
        elif e.status_code >= 500:
            kind = ErrorKind.transient
        else:
            kind = error_kind_for_http_status(e.status_code)
        raise YouTubeApiError(text, kind) from None
    except auth.RefreshError as e:
        if e.retryable:
            raise YouTubeApiError(f"Google's token server failed on {doing}", ErrorKind.transient) from None
        raise YouTubeAuthError(
            f"Google refused {handle}'s YouTube grant ({str(e.args[0])[:80]}) — run `fanops youtube connect {handle}`",
            f"{handle}/youtube",
        ) from None
    except (auth.GoogleAuthError, http2.HttpLib2Error, http.client.HTTPException, OSError) as e:
        raise YouTubeApiError(f"no answer from YouTube on {doing} ({type(e).__name__})", ErrorKind.transient) from None


def _title(cfg: Config, led: Ledger, post: Post) -> str:
    """The moment's on-screen hook, else the artist name, cut to YouTube's 100 characters."""
    clip = led.clips.get(post.parent_id)
    moment = led.moments.get(clip.parent_id) if clip is not None else None
    hook = ((moment.hook if moment is not None else None) or "").strip()
    return (hook if len(hook) >= 2 else cfg.settings.FANOPS_ARTIST_NAME)[:100]


class YouTubePoster:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def publish(self, led: Ledger, post_id: str) -> Ledger:
        """Upload the post's own file. Success leaves it `submitted` with the video id and no URL, so `_publish_one` parks
        it submitted until YouTube has processed the video. A YouTubeAuthError passes through: `_publish_one` gives
        the claim back."""
        post = led.posts[post_id]
        assert post.sent_content is not None  # the claim decided it
        body = {
            "snippet": {
                "title": _title(self.cfg, led, post),
                "description": post.sent_content,
                "tags": [t.lstrip("#") for t in split_posted_caption(post.sent_content)[1]],
                "categoryId": _ENTERTAINMENT,
            },
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
        }
        try:
            video_id = self._insert(post, body)
        except YouTubeApiError as e:
            led.set_post_state(post_id, PostState.failed, error_kind=e.kind, error_reason=f"youtube: {e}")
            get_logger(self.cfg)(
                "publish",
                post_id,
                "youtube_failed",
                level="warning",
                account=post.account,
                kind=e.kind.value,
                err=str(e),
            )
            return led
        led.set_post_state(post_id, PostState.submitted)
        led.posts[post_id].submission_id = video_id
        return led

    def _insert(self, post: Post, body: Object) -> str:
        """One resumable videos.insert; returns the video id. An interrupted upload is not resumed here: the post fails
        transient and the daemon sends it again."""
        path = Path(post.media_urls[0].removeprefix("file://"))
        uploads = self.cfg.host.package("googleapiclient.http")
        media = uploads.MediaFileUpload(str(path), mimetype="video/mp4", chunksize=-1, resumable=True)
        with api_errors(self.cfg, post.account, "videos.insert"):
            videos = client(self.cfg, post.account_id).videos()
            request = videos.insert(part="snippet,status", body=body, media_body=media)
            response = None
            while response is None:
                _, response = request.next_chunk()
        return response["id"]


def connect(cfg: Config, handle: str) -> tuple[str, str]:
    """Connect one account's YouTube channel through Google's consent page. Returns (channel title, channel id).

    Raises ValueError for what the operator can fix: no such account, no `youtube` platform on it, no OAuth client, a
    permission not granted, a Google account with no channel."""
    handle = validate_account_handle(handle)
    account = next((a for a in Accounts.load(cfg).accounts if a.handle == handle), None)
    if account is None:
        raise ValueError(f"no account {handle} in accounts.json")
    if Platform.youtube not in account.platforms:
        raise ValueError(f"{handle} does not carry youtube — add the platform to the account first")
    if not cfg.backend_has_creds("youtube"):
        raise ValueError(f"set YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET in {cfg.root / '.env'} first")
    flow = cfg.host.package("google_auth_oauthlib.flow").InstalledAppFlow.from_client_config(
        {
            "installed": {
                "client_id": cfg.settings.YOUTUBE_CLIENT_ID,
                "client_secret": cfg.settings.YOUTUBE_CLIENT_SECRET,
                "auth_uri": _AUTH_URI,
                "token_uri": _TOKEN_URI,
            }
        },
        _SCOPES,
    )
    try:
        # select_account: two handles' channels may sit under two Google accounts. consent: always a new refresh token.
        credentials = flow.run_local_server(port=0, prompt="select_account consent")
    except (
        cfg.host.package("oauthlib.oauth2").OAuth2Error,
        Warning,
    ) as e:  # oauthlib raises a Warning when one of the two permissions was left unticked
        raise ValueError(f"Google did not grant both YouTube permissions: {e}") from e
    if not credentials.refresh_token:
        raise ValueError("Google sent no refresh token — run the command again")
    with api_errors(cfg, handle, "channels.list"):
        said = _client(cfg, credentials).channels().list(part="snippet", mine=True).execute()
    channels = objects(as_object(said).get("items"))
    if not channels:
        raise ValueError("this Google account has no YouTube channel")
    channel_id, title = channels[0]["id"], channels[0]["snippet"]["title"]
    cfg.host.set_secret(youtube_token_key(channel_id), credentials.refresh_token)
    write_integration(cfg, handle, Platform.youtube.value, channel_id)
    set_backend(cfg, handle, Platform.youtube.value, "youtube")
    get_logger(cfg)("youtube", handle, "connected", channel_id=channel_id)
    return title, channel_id
