"""The operator's edits to a post's caption and to the hook in its clip (no Flask)."""

from __future__ import annotations

from datetime import datetime

from fanops.caption_compose import surface_keys
from fanops.caption_ingest import brand_risk_flag
from fanops.clip import cutting, record_cut
from fanops.config import Config
from fanops.errors import LEDGER_ERRORS, RenderRefused
from fanops.hashtags import split_posted_caption
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Post, PostState, SurfaceCaption
from fanops.schedule import imminent
from fanops.studio.actions_common import ActionResult
from fanops.timeutil import iso_z


def guard_editable_post(led: Ledger, post_id: str, now: datetime) -> tuple[Post | None, str | None]:
    """(post, None) for a post that can still be changed: one that waits in Review, or an approved one whose time is not
    here yet. Else (None, why not)."""
    p = led.posts.get(post_id)
    if p is None:
        return None, f"no such post: {post_id}"
    if p.state is PostState.awaiting_approval:
        return p, None
    if p.state is not PostState.queued:
        return None, f"post {post_id} is {p.state.value}; only awaiting-approval or queued posts are editable"
    if imminent(p.scheduled_time, now):
        return None, f"post {post_id} is imminent/already due — shipping now, cannot edit"
    return p, None


def _write_clip_caption(led: Ledger, post: Post, sentence: str) -> None:
    """The clip's `meta_captions` entry for this post's surface gets the new sentence too. Key is `account/platform`, or
    the legacy `@` key when that is the one present; the rest of an old entry stays."""
    clip = led.clips.get(post.parent_id)
    if clip is None:
        return
    key, legacy = surface_keys(post)
    use = legacy if legacy in clip.meta_captions and key not in clip.meta_captions else key
    written: SurfaceCaption = (
        {**clip.meta_captions[use], "caption": sentence} if use in clip.meta_captions else {"caption": sentence}
    )
    clip.meta_captions = {**clip.meta_captions, use: written}


def edit_caption(cfg: Config, post_id: str, caption: str, *, now: datetime | None = None) -> ActionResult:
    """Store the box as the post's sentence. A hashtag typed into it is dropped: `tag_line` decides the tags. The brand
    check that a written caption passes holds for a typed one, too."""
    now = now or cfg.host.now()
    sentence, _ = split_posted_caption(caption)
    flag = brand_risk_flag(sentence)
    with Ledger.transaction(cfg) as led:
        p, err = guard_editable_post(led, post_id, now)
        if p is None:
            return ActionResult(ok=False, error=err)
        if flag:
            return ActionResult(ok=False, error=f"caption rejected — {flag}. Edit it to stay on-brand.")
        p.caption = sentence
        _write_clip_caption(led, p, sentence)
        p.edited_at = iso_z(now)
    return ActionResult(ok=True, ids=(post_id,), detail={"post_id": post_id, "caption": sentence})


def reburn_hook(cfg: Config, post_id: str, hook: str, *, now: datetime | None = None) -> ActionResult:
    """Cut the post's clip again with another hook. The cutting runs outside the ledger's lock; when it fails, or the post
    cannot be edited any more when it is done, the old hook and the old clip stay."""
    now = now or cfg.host.now()
    led = Ledger.load(cfg)
    p, err = guard_editable_post(led, post_id, now)
    if p is None:
        return ActionResult(ok=False, error=err)
    clip = led.clips.get(p.parent_id)
    moment = led.moments.get(clip.parent_id) if clip is not None else None
    if moment is None:
        return ActionResult(ok=False, error=f"no clip for post {post_id}")
    changed = {"hook": hook, "hook_removed": None}
    led.moments[moment.id] = moment.model_copy(update=changed)
    try:
        with cutting(led, cfg, moment.id) as cut, Ledger.transaction(cfg) as led:
            p, err = guard_editable_post(led, post_id, cfg.host.now())
            if p is None:
                return ActionResult(ok=False, error=err)
            cut.put()
            led.moments[moment.id] = led.moments[moment.id].model_copy(update=changed)
            record_cut(led, cut.row)
            p.edited_at = iso_z(now)
    except RenderRefused as exc:
        get_logger(cfg)("reburn", post_id, "reburn_render_failed", err=str(exc)[:160], stderr_tail=exc.stderr_tail)
        return ActionResult(ok=False, error=f"re-burn render failed: {str(exc)[:120]}")
    except LEDGER_ERRORS as exc:
        get_logger(cfg)("reburn", post_id, "reburn_write_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"re-burn failed: {str(exc)[:160]}")
    return ActionResult(ok=True, ids=(post_id,), detail={"post_id": post_id, "hook": hook})
