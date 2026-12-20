"""Make a post's tag line qualify (U3): write the three files `tag_line.tag_line` reads. No network.

A post ships exactly three tags, each named by its clip and active on its platform; anything less holds
it. A test that expects a send calls `qualify` for that post; a test about the hold leaves it out.
Activity is fresh for 7 days from its stamp, so stamp it on the clock the test reads the line at: pass
`now=` the `publish_due(now=...)` clock (or a moved test clock's start); leave it out when the read is
on the real clock (publish_post, publish_now, advance, Studio pages)."""
from __future__ import annotations
import json
from datetime import datetime, timedelta, timezone

from fanops.hashtags import norm_tag
from fanops.timeutil import iso_z, parse_iso

TAGS = ("#syrianrap", "#arabrap", "#rapbattle")
CATALOG_AT = "2026-12-01T00:00:00Z"


def _edit(path):
    """(table, save) for one JSON control file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    table = json.loads(path.read_text()) if path.exists() else {}
    return table, lambda: path.write_text(json.dumps(table))


def _union(*seqs) -> list:
    return list(dict.fromkeys(norm_tag(t) for seq in seqs for t in (seq or []) if norm_tag(t)))


def name_tags(cfg, led, post, tags, *, catalog=(), named=None, catalog_at=CATALOG_AT) -> None:
    """The post's source catalog carries `tags` (and `catalog`), and its clip names `tags` (or exactly `named`)."""
    clip = led.clips[post.parent_id]
    sid = led.moments[clip.parent_id].parent_id
    locks, save = _edit(cfg.control / "source_tag_locks.json")
    row = dict(locks.get(sid) or {})
    row["catalog"] = _union(row.get("catalog") if row.get("catalog_at") == catalog_at else [], tags, catalog)
    row["catalog_at"] = catalog_at
    locks[sid] = row
    save()
    rel, save = _edit(cfg.control / "clip_tag_relevance.json")
    old = rel.get(clip.id) if isinstance(rel.get(clip.id), dict) else {}
    keep = old.get("tags") if old.get("catalog_at") == catalog_at else []
    rel[clip.id] = {"catalog_at": catalog_at, "judged_at": catalog_at,
                    "tags": _union(named) if named is not None else _union(keep, tags)}
    save()


def _clock(now) -> datetime:
    """`now` as an aware datetime: a datetime, an ISO string (the `publish_due(now=...)` form), or None for
    the real clock. Naive reads as UTC, the run.py convention."""
    if now is None:
        return datetime.now(timezone.utc)
    ts = parse_iso(now) if isinstance(now, str) else now
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def measure(cfg, platform, tag, value, *, now=None) -> None:
    """`tag` shows `value` recent activity on `platform`, measured an hour before `now` (default: real now)."""
    now = _clock(now)
    at, tag = iso_z(now - timedelta(hours=1)), norm_tag(tag)
    plat = str(getattr(platform, "value", platform))
    if plat == "instagram":
        store, save = _edit(cfg.hashtags_path)
        store[tag] = {"graph_id": f"g_{tag[1:]}", "measured_at": at,
                      "current_top_reel_like_max_7d": value, "current_top_reel_like_max_7d_at": at}
    else:
        store, save = _edit(cfg.control / "tag_activity.json")
        recs = store.setdefault(plat, {})
        if plat == "tiktok":                                     # a pair a day apart: `value` new videos a day
            recs[tag] = {"measured_at": at, "videos": 1000 + value,
                         "prev": {"measured_at": iso_z(now - timedelta(hours=25)), "videos": 1000}}
        else:
            recs[tag] = {"measured_at": at, "videos_7d": value}
    save()


def qualify(cfg, led, post, tags=TAGS, *, values=None, now=None, catalog=(), named=None) -> list[str]:
    """Make `tags` qualify for `post`: named by its clip and active on its platform. Tag i shows
    `values[i]` (default: descending from 300, so the given order is the ranked order); a value of None
    leaves that tag unmeasured, 0 measures it inactive. Returns the tags."""
    tags = list(tags)
    values = list(values) if values is not None else [100.0 * (len(tags) - i) for i in range(len(tags))]
    name_tags(cfg, led, post, tags, catalog=catalog, named=named)
    for tag, value in zip(tags, values):
        if value is not None:
            measure(cfg, post.platform, tag, value, now=now)
    return tags


def qualify_all(cfg, *, now=None) -> None:
    """Every post with a lineage (clip → moment) gets a complete tag line: TAGS, named by its clip, active on
    its platform. For the tests of the publish MECHANISM, whose posts are meant to ship; the tag decision
    itself is tests/test_tag_line.py's."""
    from fanops.ledger import Ledger
    led = Ledger.load(cfg)
    for post in led.posts.values():
        clip = led.clips.get(post.parent_id)
        if clip is not None and clip.parent_id in led.moments:
            qualify(cfg, led, post, now=now)


def line(tags=TAGS) -> str:
    """The tag line a qualified post ships: TAGS in rank order."""
    return " ".join(tags)
