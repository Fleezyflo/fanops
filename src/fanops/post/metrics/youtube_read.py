"""YouTube reads through the Data API: a video's processing state for reconcile, and its counts for the learning loop."""

from __future__ import annotations

from collections.abc import Iterable

from fanops.config import Config
from fanops.errors import YouTubeApiError, YouTubeAuthError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import ErrorKind, Platform, Post
from fanops.post.youtube import api_errors, client

# videos.list `statistics` -> lift key. Counts arrive as strings; a count the owner hides does not arrive.
_STATS = {"viewCount": "views", "likeCount": "likes", "commentCount": "comments"}
_BATCH = 50  # videos.list takes at most 50 ids


def _videos(cfg: Config, post: Post, part: str, ids: list[str]) -> list[dict]:
    """videos.list with the grant of the channel `post` went to. A refused grant stops that channel's reads only, so it
    is raised as YouTubeApiError and never halts the other channels' pass."""
    try:
        with api_errors(post.account, "videos.list"):
            request = client(cfg, post.account_id).videos().list(part=part, id=",".join(ids))
            return request.execute().get("items") or []
    except YouTubeAuthError as e:
        raise YouTubeApiError(str(e), ErrorKind.auth) from None


class YouTubeStatusClient:
    """`get_status(video_id)`: the dict reconcile_posts reads, shaped as ZernioStatusClient's."""

    def __init__(self, cfg: Config, led: Ledger | None):
        self.cfg = cfg
        posts = led.posts.values() if led is not None else ()
        self._posts = {p.submission_id: p for p in posts if p.platform is Platform.youtube and p.submission_id}

    def get_status(self, video_id: str) -> dict:
        post = self._posts.get(video_id)
        if post is None:
            raise YouTubeApiError(f"no YouTube post holds the video {video_id}", ErrorKind.unknown)
        items = _videos(self.cfg, post, "status,processingDetails", [video_id])
        if not items:
            return {"status": "failed", "errorMessage": "video not found"}
        status = items[0].get("status") or {}
        uploaded, privacy = status.get("uploadStatus"), status.get("privacyStatus")
        if uploaded in ("failed", "rejected", "deleted"):
            why = (
                status.get("failureReason")
                or status.get("rejectionReason")
                or (items[0].get("processingDetails") or {}).get("processingFailureReason")
            )
            return {"status": "failed", "errorMessage": f"YouTube reports it {uploaded}" + (f": {why}" if why else "")}
        if uploaded != "processed":
            return {"status": "scheduled"}  # still processing
        if privacy != "public":
            return {"status": "failed", "errorMessage": f"YouTube processed it but keeps it {privacy}"}
        return {
            "status": "published",
            "publicUrl": f"https://www.youtube.com/shorts/{video_id}",
            "releaseId": video_id,
        }


class YouTubeMetricsClient:
    """The {postSubmissionId, metrics, _raw_labels} rows pull_metrics reads for `posts`. A channel that cannot be read
    leaves its posts' last numbers standing."""

    def __init__(self, cfg: Config, posts: Iterable[Post]):
        self.cfg = cfg
        self._channels: dict[str, list[Post]] = {}
        for p in posts:
            self._channels.setdefault(p.account_id, []).append(p)

    def list_posts(self, window: str = "30d") -> list[dict]:
        rows = []
        for channel_id, posts in self._channels.items():
            try:
                for i in range(0, len(posts), _BATCH):
                    batch = posts[i : i + _BATCH]
                    ids = [p.submission_id for p in batch if p.submission_id]
                    rows += [_row(item) for item in _videos(self.cfg, batch[0], "statistics", ids)]
            except YouTubeApiError as e:
                get_logger(self.cfg)("youtube_metrics", channel_id, "read_failed", level="warning", err=str(e))
        return rows


def _row(item: dict) -> dict:
    stats = item.get("statistics") or {}
    metrics = {key: int(stats[name]) for name, key in _STATS.items() if name in stats}
    return {"postSubmissionId": item["id"], "metrics": metrics, "_raw_labels": list(stats)}
