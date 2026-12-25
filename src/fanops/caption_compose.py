"""What a post says when it goes out: its stored sentence plus the tags of `tag_line`, decided at the claim
(`send_decision`). Whether it may send now is `send_hold`'s; see src/fanops/post/CLAUDE.md."""

from __future__ import annotations

import re
from typing import NamedTuple

from fanops.caption_ingest import is_tags_only_caption
from fanops.config import Config
from fanops.hashtags import CAPTION_TAG_RE
from fanops.ledger import Ledger
from fanops.models import _LIVE_POST_STATES, MomentState, PostState, on_screen_hook
from fanops.tag_line import tag_line

HOOK_UNBURNED = "hook_unburned"  # the media hold's leading token (Post.error_reason, run.log, Studio)


def _hash_stripped(text: str) -> str:
    """Strip `CAPTION_TAG_RE` matches and leftover `#` tokens, then collapse whitespace."""
    text = CAPTION_TAG_RE.sub("", text or "")
    text = re.sub(r"#\S*", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def compose_posted_caption(sentence, tags, *, youtube: bool = False) -> str:
    """Vendor text: the stored sentence with every stored hash stripped, plus the tag line.

    IG/TT put the tags after the sentence; YouTube puts them first (it shows the first three by the
    title). No tags → the stripped sentence: a stale stored hash never ships. Strips `CAPTION_TAG_RE`
    matches and leftover `#` tokens, so a composed string composes to itself.
    """
    text = _hash_stripped(sentence or "")
    line = " ".join(tok for tok in (str(raw).strip() for raw in (tags or []) if raw is not None) if tok)
    if not line:
        return text
    if not text:
        return line
    return f"{line}\n{text}" if youtube else f"{text}\n{line}"


def split_posted_caption(text) -> tuple[str, list[str]]:
    """Split a composed send string into `(sentence, tag_tokens)`.

    The sentence is `_hash_stripped` — the same strip `compose_posted_caption` uses.
    Tag tokens are `CAPTION_TAG_RE` matches, then leftover `#…` tokens that regex did not take.
    """
    raw = text or ""
    tokens = list(CAPTION_TAG_RE.findall(raw))
    rest = CAPTION_TAG_RE.sub("", raw)
    for tok in re.findall(r"#\S*", rest):
        body = tok[1:] if tok.startswith("#") else tok
        if body:
            tokens.append(tok)
    return _hash_stripped(raw), tokens


def _platform_value(post) -> str:
    plat = getattr(post, "platform", None)
    return str(getattr(plat, "value", None) or plat or "")


def _surface_entry(clip, post) -> dict | None:
    """The clip's caption entry for this post's account and platform."""
    key, legacy = _surface_keys(post)
    meta = getattr(clip, "meta_captions", None) or {}
    if not isinstance(meta, dict):
        return None
    rec = meta.get(key)
    if not isinstance(rec, dict):
        rec = meta.get(legacy)
    return rec if isinstance(rec, dict) else None


def _surface_keys(post) -> tuple[str, str]:
    account = str(getattr(post, "account", "") or "")
    plat = _platform_value(post)
    return f"{account}/{plat}", f"@{account}/{plat}"


def _posted_sentence(led: Ledger, post) -> str:
    """The sentence a post ships: the stored `Post.caption`. When that caption is only a hashtag line (a post minted
    before captions carried a sentence), the clip's surface entry supplies the sentence instead. The tick never rewrites
    an existing entry (`pipeline._stage_refresh_caption_requests` asks only for surfaces with no entry), so the sentence
    Review shows at approval is the sentence the post ships. Hashes are stripped later, by compose."""
    sentence = post.caption or ""
    if is_tags_only_caption(sentence):
        entry = _surface_entry(led.clips.get(post.parent_id), post) or {}
        meta_sentence = (entry.get("caption") or "").strip()
        if not is_tags_only_caption(meta_sentence):
            return meta_sentence
    return sentence


def hook_hold(led: Ledger, clip) -> str | None:
    """Why this clip's file lacks the hook its renderer meant to burn, else None. "Meant to" is the
    renderer's own predicate, `on_screen_hook(moment.hook)`: a moment with no hook, or with a decision
    envelope stored as its hook, ships clean on purpose and is never held. A clip whose moment is not `clipped`
    is held too: until it is cut, the file at its path is the one of an earlier decision."""
    moment = led.moments.get(clip.parent_id) if clip is not None else None
    if moment is None or not on_screen_hook(moment.hook):
        return None
    if clip.hook_burn_failed:
        return f"{HOOK_UNBURNED}: {clip.id} (rendered without its hook)"
    if moment.state is not MomentState.clipped:
        return f"{HOOK_UNBURNED}: {clip.id} (not cut yet)"
    return None


def send_hold(cfg: Config, led: Ledger, post, *, reads=None, now=None, line=None) -> str | None:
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


def send_decision(cfg: Config, led: Ledger, post, *, reads=None, now=None) -> SendDecision:
    """What this post ships if claimed now: its sentence plus `tag_line`'s tags. `reason` set → hold
    (`send_hold`). The claim (`post.run._publish_one`) calls this with fresh reads and stamps `text` on
    the post."""
    line = tag_line(cfg, led, post, reads=reads, now=now)
    youtube = _platform_value(post) == "youtube"
    return SendDecision(
        compose_posted_caption(_posted_sentence(led, post), line.tags, youtube=youtube),
        list(line.tags),
        send_hold(cfg, led, post, line=line),
    )


def _youtube_tags(hashtags) -> list[dict]:
    # YouTube tags are bare keywords — strip a leading '#', dedupe, drop empties, and stop before YouTube's
    # ~500-character tag budget so a long hashtag list can't fail the whole post. Best-effort SEO, never
    # load-bearing. send_caption shows these labels for a YouTube post.
    out, used = [], 0
    for h in hashtags or []:
        t = (h or "").lstrip("#").strip()
        if not t or any(t == o["label"] for o in out):
            continue
        if used + len(t) > 480:
            break
        out.append({"value": t, "label": t})
        used += len(t)
    return out


def send_caption(cfg: Config, led: Ledger, post, *, reads=None, now=None) -> tuple[str, list[str]]:
    """The one display of a post's send: `(text, tags)`.

    A post that reached a platform (`_LIVE_POST_STATES`) shows what it sent: `Post.sent_content`, or
    the stored caption when an older send recorded none. Any other post shows `send_decision` — what a
    claim would send now, with fewer than three tags while the post is held. YouTube tags come back as
    the bare labels `_youtube_tags` shapes.
    """
    if getattr(post, "state", None) in _LIVE_POST_STATES:
        sent = getattr(post, "sent_content", None)
        text = sent if isinstance(sent, str) else (getattr(post, "caption", None) or "")
        tags = split_posted_caption(text)[1]
    else:
        text, tags, _ = send_decision(cfg, led, post, reads=reads, now=now)
    if _platform_value(post) == "youtube":
        return text, [row["label"] for row in _youtube_tags(tags)]
    return text, tags


def posted_text_for(cfg: Config, led: Ledger, post) -> str:
    """Vendor `content` (Zernio, every platform). A claimed post (`submitting`) sends the text
    its claim decided, `Post.sent_content`; any other post gets what `send_decision` decides now."""
    sent = getattr(post, "sent_content", None)
    if getattr(post, "state", None) is PostState.submitting and isinstance(sent, str):
        return sent
    return send_decision(cfg, led, post).text


def caption_shown(cfg: Config, led: Ledger, post) -> str:
    """Posted row and reconcile search: `Post.sent_content` when set, else the send text."""
    sent = getattr(post, "sent_content", None)
    if isinstance(sent, str):
        return sent
    return send_caption(cfg, led, post)[0]
