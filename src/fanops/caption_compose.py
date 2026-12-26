"""What a post says when it goes out: its stored sentence plus the tags of `tag_line`, decided at the claim
(`send_decision`). Whether it may send now is `send_hold`'s; see src/fanops/post/CLAUDE.md."""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from fanops.caption_ingest import is_tags_only_caption
from fanops.config import Config
from fanops.hashtags import split_posted_caption, without_tags
from fanops.ledger import Ledger
from fanops.models import LIVE_POST_STATES, Clip, MomentState, Platform, Post, SurfaceCaption, on_screen_hook
from fanops.tag_line import Reads, TagLine, tag_line

HOOK_UNBURNED = "hook_unburned"  # the media hold's leading token (Post.error_reason, run.log, Studio)


def compose_posted_caption(sentence: str, tags: list[str] | None, *, youtube: bool = False) -> str:
    """Vendor text: the stored sentence with every stored hash stripped, plus the tag line.

    IG/TT put the tags after the sentence; YouTube puts them first (it shows the first three by the
    title). No tags → the stripped sentence: a stale stored hash never ships. Strips `CAPTION_TAG_RE`
    matches and leftover `#` tokens, so a composed string composes to itself.
    """
    text = without_tags(sentence)
    line = " ".join(tok for raw in tags or [] if (tok := raw.strip()))
    if not line:
        return text
    if not text:
        return line
    return f"{line}\n{text}" if youtube else f"{text}\n{line}"


def _surface_entry(clip: Clip | None, post: Post) -> SurfaceCaption | None:
    """The clip's caption entry for this post's account and platform."""
    if clip is None:
        return None
    key, legacy = surface_keys(post)
    return clip.meta_captions.get(key) or clip.meta_captions.get(legacy)


def surface_keys(post: Post) -> tuple[str, str]:
    return f"{post.account}/{post.platform.value}", f"@{post.account}/{post.platform.value}"


def _posted_sentence(led: Ledger, post: Post) -> str:
    """The sentence a post ships: the stored `Post.caption`. When that caption is only a hashtag line (a post minted
    before captions carried a sentence), the clip's surface entry supplies the sentence instead. The tick never rewrites
    an existing entry (`pipeline._stage_refresh_caption_requests` asks only for surfaces with no entry), so the sentence
    Review shows at approval is the sentence the post ships. Hashes are stripped later, by compose."""
    if is_tags_only_caption(post.caption) and (entry := _surface_entry(led.clips.get(post.parent_id), post)):
        meta_sentence = entry["caption"].strip()
        if not is_tags_only_caption(meta_sentence):
            return meta_sentence
    return post.caption


def hook_hold(led: Ledger, clip: Clip | None) -> str | None:
    """Why this clip's file does not show the hook of its moment, else None: until the moment is `clipped`, the file at its
    path is the one of an earlier decision. A moment without a hook to show (`on_screen_hook`) is never held for it."""
    if clip is None:
        return None
    moment = led.moments.get(clip.parent_id)
    if moment is None or not on_screen_hook(moment.hook):
        return None
    if moment.state is not MomentState.clipped:
        return f"{HOOK_UNBURNED}: {clip.id} (not cut yet)"
    return None


def send_hold(
    cfg: Config,
    led: Ledger,
    post: Post,
    *,
    reads: Reads | None = None,
    now: datetime | None = None,
    line: TagLine | None = None,
) -> str | None:
    """THE answer to "may this post send now?": None, or why the claim holds it. The media first
    (`hook_hold`), then the tags (`tag_line`). Every hold reader asks this. `line` is the post's
    `tag_line` result when the caller already has it."""
    held = hook_hold(led, led.clips.get(post.parent_id))
    if held is not None:
        return held
    return (line if line is not None else tag_line(cfg, led, post, reads=reads, now=now)).reason


class SendDecision(NamedTuple):
    text: str  # vendor text for the post's platform: IG/TT tags last, YouTube tags first
    tags: list[str]  # `tag_line`'s ranked tags; exactly three when the post may ship
    reason: str | None  # None when the post may ship, else `send_hold`'s reason


def send_decision(
    cfg: Config, led: Ledger, post: Post, *, reads: Reads | None = None, now: datetime | None = None
) -> SendDecision:
    """What this post ships if claimed now: its sentence plus `tag_line`'s tags. `reason` set → hold
    (`send_hold`). The claim (`post.run._publish_one`) calls this with fresh reads and stamps `text` on
    the post."""
    line = tag_line(cfg, led, post, reads=reads, now=now)
    youtube = post.platform is Platform.youtube
    return SendDecision(
        compose_posted_caption(_posted_sentence(led, post), line.tags, youtube=youtube),
        list(line.tags),
        send_hold(cfg, led, post, line=line),
    )


def youtube_labels(hashtags: list[str]) -> list[str]:
    """The tags as YouTube names them, without the `#`. They stop before the 500 characters or so that YouTube takes: a list
    that is longer would fail the whole post."""
    out: list[str] = []
    for label in dict.fromkeys(h.lstrip("#").strip() for h in hashtags):
        if sum(map(len, out)) + len(label) > 480:
            break
        if label:
            out.append(label)
    return out


def send_caption(
    cfg: Config, led: Ledger, post: Post, *, reads: Reads | None = None, now: datetime | None = None
) -> tuple[str, list[str]]:
    """The one display of a post's send: `(text, tags)`.

    A post that reached a platform (`LIVE_POST_STATES`) shows what it sent: `Post.sent_content`, or
    the stored caption when an older send recorded none. Any other post shows `send_decision` — what a
    claim would send now, with fewer than three tags while the post is held. YouTube tags come back as
    `youtube_labels`.
    """
    if post.state in LIVE_POST_STATES:
        text = post.caption if post.sent_content is None else post.sent_content
        tags = split_posted_caption(text)[1]
    else:
        text, tags, _ = send_decision(cfg, led, post, reads=reads, now=now)
    if post.platform is Platform.youtube:
        return text, youtube_labels(tags)
    return text, tags


def caption_shown(cfg: Config, led: Ledger, post: Post) -> str:
    """Posted row and reconcile search: `Post.sent_content` when set, else the send text."""
    sent = getattr(post, "sent_content", None)
    if isinstance(sent, str):
        return sent
    return send_caption(cfg, led, post)[0]
