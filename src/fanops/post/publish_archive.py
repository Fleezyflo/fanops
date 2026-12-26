"""A file for every post that went out, by its day, for a person to look through."""

from __future__ import annotations

import json
import logging

from fanops.caption_compose import send_caption
from fanops.config import Config
from fanops.controlio import write_text_atomic
from fanops.errors import ControlFileError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Post
from fanops.timeutil import operator_local_day


def _moment_hook(led: Ledger, post: Post) -> str:
    clip = led.clips.get(post.parent_id)
    if clip is None:
        return ""
    m = led.moments.get(clip.parent_id)
    return (m.hook or "").strip() if m is not None else ""


def archive_published(cfg: Config, led: Ledger, post: Post) -> None:
    """Write `06_published/<day>/<post id>.json`: the text it went out with, its tags and its link. The day is the
    operator's, on which it was published. Nothing depends on the file, so one that cannot be written is a line in
    the log and no more."""
    try:
        stamps = (post.published_at, post.created_at, post.scheduled_time, cfg.host.now())
        d = cfg.published / next(
            day for ts in stamps if (day := operator_local_day(ts, cfg.settings.FANOPS_OPERATOR_TZ))
        )
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        text, tags = send_caption(cfg, led, post)
        sent = post.sent_content
        caption = sent if isinstance(sent, str) else text
        rec = {
            "post_id": post.id,
            "clip_id": post.parent_id,
            "account": post.account,
            "platform": post.platform.value,
            "caption": caption,
            "hashtags": list(tags),
            "public_url": post.public_url,
            "scheduled_time": post.scheduled_time,
            "created_at": post.created_at,
            "published_at": post.published_at,
            "hook": _moment_hook(led, post),
            "media": (post.media_urls[0] if post.media_urls else None),
        }
        ap = d / f"{post.id}.json"
        # Only for the owner to read.
        write_text_atomic(ap, json.dumps(rec, indent=2, ensure_ascii=False), mode=0o600)
    except (ControlFileError, OSError, TypeError, ValueError) as exc:
        try:
            get_logger(cfg)("publish", post.id, "archive_error", err=str(exc)[:160])
        except OSError as log_exc:  # the log cannot be written either
            logging.getLogger("fanops.post.run").warning(
                "archive_published: breadcrumb write failed for %s (%s)", post.id, log_exc
            )
