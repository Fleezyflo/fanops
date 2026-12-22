# src/fanops/hashtag_refresh.py
"""Hashtag measurement cache refresh/remesure orchestration (00_control/hashtags.json).

Live tick: `refresh_store_if_due` remeasures the Instagram names unsent posts can ship
(`tag_line.demand`), most-demanded first and before they go stale, then the other sidecar pile ∪ lock
names. With META_GRAPH_TOKEN and META_IG_USER_ID set, each name is measured through Meta Graph Hashtag Search
first (`_graph_slice`); what Graph does not reach goes through each scrape account's own logged-in Safari
profile (`ig_web_scrape.open_web_session`).
`reserve_seat_for_demand` gives a due demanded name the
tick's Safari slot ahead of the lock walk. Operator `cmd_hashtags_refresh` runs the same remesure path.
Layer A discovery harvest lives in `refresh_store` / `_refresh_pass` when `known_names` is None."""

from __future__ import annotations
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from fanops.config import Config
from fanops.log import get_logger
from fanops.hashtags import RECORD_NUM_FIELDS, _norm, _metric, _num, _scrape_number, load_measurements, ranked_tags
from fanops.controlio import write_json_atomic
from fanops.hashtag_scrape_policy import (
    _COOLDOWN_NAME,
    _OUTAGE_REMEDY,
    _account_rec,
    _charge_scrape_user,
    _clear_cooldown,
    _freeze_for,
    _healthy_scrape_users,
    _load_cooldown_blob,
    _outage_level,
    _persist_cooldown,
    _pick_healthy_scrape_user,
    _read_active_cooldown,
    _user_attempt_room,
    scrape_user_blocked,
)
from fanops.ig_safari_shell import mark_safari_tick_slot, safari_tick_slot_claimed

_MAX_AGE_DAYS = 90  # a measurement older than this is history, not evidence — pruned on write
_VOLUME_MAX_AGE_DAYS = 30  # `media_count` re-resolve age (aligned with remesure; MOL-855). Volume moves
# slowly — the 12h trend pass must not spend hashtag_info every tick (MOL-691).
_MEASURE_MAX_AGE_DAYS = 30  # remesure (medias_top) only when measured_at is older than this (MOL-855)
_COMPLETE_KEY = "last_complete_pass"  # sibling of tag records; gates the 12h tick (NOT file mtime)
_REFRESH_CADENCE_S = 12 * 60 * 60  # the tick's refresh window, and the yardstick an outage is measured in
_EXACT_NAME_QUOTA = 30  # remesure at most this many unique sidecar names / window (HV1-PR4)
_EXACT_NAME_WINDOW_DAYS = 7
_DEMAND_SEAT = "demand"  # the tick's Safari slot, reserved at tick start for demanded names
# A torn cooldown file makes every policy read raise ControlFileError: no peer scrapes and no ladder clears it.
_COOLDOWN_UNREADABLE_REMEDY = (
    "repair 00_control/" + _COOLDOWN_NAME + " to a JSON object (only the account records "
    "you restore survive) or delete it (every scrape account's auth hold, backoff and "
    "UTC-day request count is forgotten); fanops hashtags scrape-login does not clear it"
)
# Scrape is ~5–7s/tag. Caps bound a pass so co-tag harvest cannot run unbounded; incomplete passes do NOT
# stamp last_complete_pass. Caps come from Config (env overrides); tests set FANOPS_HASHTAG_SCRAPE_*.
# MOL-854: try_cap is a small per-pass ceiling (25); the UTC day budget on the cooldown blob is the
# local governor (~40 request-units/day). Due-tiered queue (MOL-855) means the cap need not clear every
# cached tag each pass — only unmeasured anchors + aged volume + ≥30d remesure + co-tag headroom.
# FANOPS_HASHTAG_SCRAPE_PARALLEL read retained via cfg; fetch sequential (MOL-855/912).


def _graph_ready(cfg: Config) -> bool:
    """Meta Graph Hashtag Search is the first Instagram source whenever its credentials are set."""
    return bool(cfg.meta_graph_token and cfg.meta_ig_user_id)


def _stamp_or_carry(rec: dict, prev: dict, field: str, stamp: str, *, with_: tuple = ()) -> None:
    """A 7-day Reel max this sample measured is dated `stamp`. A Reel-less sample carries the previous max (and
    the `with_` fields) with the time it was measured (MOL-691), so the max goes stale 7 days after its Reel."""
    if field in rec:
        rec[field + "_at"] = stamp
        return
    for fk in (field, *with_):
        fv = _num(prev.get(fk))
        if fv is not None:
            rec[fk] = fv
    at = prev.get(field + "_at")
    if field in rec and isinstance(at, str) and at:
        rec[field + "_at"] = at


def _scrape_parallel() -> int:
    return Config().hashtag_scrape_parallel


def _scrape_try_cap() -> int:
    return Config().hashtag_scrape_try_cap


def _scrape_cotag_enqueue_cap() -> int:
    return Config().hashtag_scrape_cotag_enqueue


def _read_complete_pass(cfg: Config) -> str | None:
    """The ISO stamp of the last NON-throttled pass, or None. Fail-open on any read/parse miss."""
    p = cfg.hashtags_path
    if not p.exists():
        return None
    try:
        import json

        raw = json.loads(p.read_text())
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    v = raw.get(_COMPLETE_KEY)
    return v if isinstance(v, str) and v else None


def _age_s(stamp: str | None, now: datetime) -> float | None:
    """Seconds since an ISO stamp, or None when it is absent or unparseable — "how old" is unknown, which
    is NOT the same as zero and must never read as fresh."""
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        ts = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (now - ts).total_seconds()


def _complete_pass_age_s(cfg: Config, now: datetime) -> float | None:
    """Seconds since the last COMPLETE pass. None = no stamp we can read, so the tick is due."""
    return _age_s(_read_complete_pass(cfg), now)


def _posting_persona_ids(cfg: Config) -> set[str]:
    """The persona ids linked to an ACTIVE account — i.e. the personas that actually post. Empty set means
    "unknown, do not narrow" (absent/corrupt accounts.json, or no active account carries a persona), so the
    caller falls back to every persona. Never raises: the cache must not depend on accounts.json being
    readable, and a torn control file must not shrink discovery."""
    try:
        from fanops.accounts import Accounts

        return {pid for a in Accounts.load(cfg).active() if (pid := (a.persona_id or "").strip())}
    except Exception as e:  # noqa: BLE001 — fail-open by design, but say so once
        get_logger(cfg)("hashtags", "terms", "accounts_unreadable", err=str(e)[:120])
        return set()


def _posting_personas(cfg: Config) -> list:
    """The persona RECORDS whose descriptions root discovery. Narrowed to personas linked to an active
    account: discovery seeded from personas that post nothing is wrong by construction, and it was not
    theoretical — five DORMANT personas put `#science`, `#gossip`, `#celebritygossip` and `#drama` into a
    Syrian rapper's menu through their `niche`. FAIL-OPEN: no readable accounts.json, or no active
    account carrying a persona -> every persona (a missing control file must not silently stop discovery).
    A CORRUPT personas.json raises ControlFileError, which refresh_store turns into a loud abort."""
    from fanops.personas import Personas

    personas = Personas.load(cfg).all()  # corrupt personas.json -> ControlFileError propagates
    live = _posting_persona_ids(cfg)
    if live:
        personas = [p for p in personas if p.id in live] or personas  # `or personas`: never derive from nothing
    return personas


def _volume_due(rec, cutoff: datetime) -> bool:
    """True when a cached tag must enter the queue for missing / aged Instagram VOLUME (`media_count`).

    Volume was previously fetched only on a tag's very first pass: once `graph_id` was cached the
    hashtag_info call was skipped forever, so 131 of 300 live records carried no `media_count` at all
    and could never acquire one (MOL-691). Queue membership ages on its OWN `media_count_at` stamp — a
    legacy row falls back to `measured_at`. Once a tag is due (this tier or remesure), `_fetch` always
    runs hashtag_info + medias_top together (MOL-856) — there is no volume-only / medias_top-only split."""
    if not isinstance(rec, dict):
        return True
    if _num(rec.get("media_count")) is None:
        return True  # never measured -> backfill
    at = rec.get("media_count_at") or rec.get("measured_at")
    try:
        ts = datetime.fromisoformat(at) if isinstance(at, str) else None
    except ValueError:
        return True
    if ts is None:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts < cutoff


def _measured_due(rec, cutoff: datetime) -> bool:
    """True when `measured_at` is missing, unparseable, or older than cutoff (MOL-695 due tiers)."""
    if not isinstance(rec, dict):
        return True
    at = rec.get("measured_at")
    try:
        ts = datetime.fromisoformat(at) if isinstance(at, str) else None
    except ValueError:
        return True
    if ts is None:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts < cutoff


def _staleness_sort_key(tag: str, cache: dict) -> tuple:
    """Oldest measured_at first, then tag — deterministic within a due tier (MOL-695)."""
    rec = cache.get(tag) if isinstance(cache.get(tag), dict) else {}
    return (rec.get("measured_at") or "", tag)


def _fresh(rec: dict, cutoff: datetime) -> bool:
    """True when a record's measurement is inside the retention window. An unparseable stamp is KEPT (we
    do not delete data we cannot judge); the corpus gate rejects it on its own freshness check."""
    at = rec.get("measured_at")
    try:
        ts = datetime.fromisoformat(at) if isinstance(at, str) else None
    except ValueError:
        return True
    if ts is None:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts >= cutoff


def _records_for_write(cache: dict, *, anchor_set: set[str], cutoff) -> dict:
    """Persist anchors + inbound-aligned tags only. Prune dead `from` keys; drop outbound-only orphans.

    `from` is membership evidence (niche seen on THIS tag's Top). Discovery enqueue must not leave edges.
    Non-anchor tags with no live-anchor `from` are evicted so remesure cannot burn budget on punchlines
    orphans / one-hit outbound megatags."""
    out: dict = {}
    for t in ranked_tags(cache):
        rec = cache.get(t)
        if not isinstance(rec, dict) or not _fresh(rec, cutoff):
            continue
        raw_from = rec.get("from") if isinstance(rec.get("from"), dict) else {}
        frm = {
            k: int(v)
            for k, v in raw_from.items()
            if k in anchor_set and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
        }
        if t not in anchor_set and not frm:
            continue
        clean = {k: v for k, v in rec.items() if k != "from"}
        if frm:
            clean["from"] = frm
        out[t] = clean
    return out


@contextmanager
def _pass_lease(cfg: Config):
    """Exclusive NON-BLOCKING writer lease on the cache, yielding True when held and False when another
    pass owns it. Same primitive as stage_lock / reframe_apply: an fcntl.flock the KERNEL releases if the
    holder dies, so a crash can never wedge measurement. The lockfile carries no data."""
    import fcntl

    path = cfg.control / "hashtags.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _sidecar_tick_names(cfg: Config) -> list[str]:
    """Union of sidecar pile ∪ lock names, first-seen order. Missing/corrupt sidecar → []."""
    from fanops.source_tags_sidecar import load_source_tag_locks

    table = load_source_tag_locks(cfg)
    out: list[str] = []
    seen: set[str] = set()
    for sid in sorted(k for k in table if isinstance(k, str)):
        rec = table.get(sid)
        if not isinstance(rec, dict):
            continue
        for key in ("pile", "lock"):
            raw = rec.get(key)
            if not isinstance(raw, list):
                continue
            for t in raw:
                n = _norm(t) if isinstance(t, str) else ""
                if n and n not in seen:
                    seen.add(n)
                    out.append(n)
    return out


def _quota_sidecar_names(
    names: list[str],
    cache: dict,
    now: datetime,
    *,
    demand: dict[str, int],
    limit: int = _EXACT_NAME_QUOTA,
    window_days: int = _EXACT_NAME_WINDOW_DAYS,
) -> list[str]:
    """The names to remesure now, inside the exact-name quota: at most `limit` unique names measured per
    `window_days` (a name counts once however often it is measured).

    `demand` (tag -> unsent Instagram posts that can ship it) comes first, most posts first. The top `limit`
    demanded names are kept fresh: one already counted in the window is measured again once it is
    `tag_activity.MAX_AGE` less two cadences old, before `recent_activity` calls it stale, and takes no slot.
    A name outside the window takes a free slot: demanded names by rank, then the other sidecar names,
    oldest first."""
    from fanops.tag_activity import MAX_AGE

    window = now - timedelta(days=window_days)
    counted = {n for n in {*names, *demand} if not _measured_due(cache.get(n), window)}
    ranked = sorted(demand, key=lambda t: (-demand[t], t))
    stale_by = now - (MAX_AGE - timedelta(seconds=2 * _REFRESH_CADENCE_S))
    again = [t for t in ranked[:limit] if t in counted and _measured_due(cache.get(t), stale_by)]
    rest = sorted(
        (n for n in names if n not in counted and n not in demand), key=lambda t: _staleness_sort_key(t, cache)
    )
    slots = max(0, int(limit) - len(counted))
    return again + ([t for t in ranked if t not in counted] + rest)[:slots]


def _tick_visit(cfg: Config, now: datetime, names: list[str]) -> tuple[list[str], list[str]]:
    """(visit, seat). `visit`: the names this pass remesures (`_quota_sidecar_names`, Instagram demand
    first). `seat`: the part of it that may take the tick's Safari slot ahead of the lock walk —
    demanded names Instagram has already answered with a number (a hashtags.json record or the lock
    walk's stored meter: `_scrape_number`, the lock walk's own test). A name the lock walk found
    Instagram does not have (`exact_miss`) and that nothing ever measured is neither demanded nor
    visited: it never gets a record, so it would be due, and first, on every pass."""
    from fanops.ledger import Ledger
    from fanops.source_tags_sidecar import _union_lock_meters, load_source_tag_locks
    from fanops.tag_line import demand

    table = load_source_tag_locks(cfg)
    cache = load_measurements(cfg)
    meters = dict(cache)
    _union_lock_meters(table, meters)
    answered = {t for t, r in meters.items() if _scrape_number(r) is not None}
    missing = {
        _norm(t)
        for row in table.values()
        if isinstance(row, dict)
        for t in (row["exact_miss"] if isinstance(row.get("exact_miss"), list) else [])
        if isinstance(t, str)
    } - answered
    want = {t: n for t, n in demand(cfg, Ledger.load(cfg), "instagram", locks=table).items() if t not in missing}
    visit = _quota_sidecar_names([n for n in names if n not in missing], cache, now, demand=want)
    return visit, [t for t in visit if t in want and t in answered]


def refresh_store(cfg: Config, *, scrape_client=None, now=None) -> dict:
    """One measurement pass under an EXCLUSIVE writer lease. See `_refresh_pass` for the pass itself.

    The cache is rewritten whole from an in-memory snapshot, so two concurrent passes (a run-loop tick and
    an operator `fanops hashtags refresh`, or two daemons) each overwrite the other's tags — minutes of
    scrape bought and silently discarded. A pass already in flight ABORTS this one (cache untouched, no
    fetch spent) rather than waiting: the work is idempotent and the next tick picks it up."""
    with _pass_lease(cfg) as held:
        if not held:
            get_logger(cfg)("hashtags", "-", "pass_busy", reason="another measurement pass holds the lease")
            return {
                "written": False,
                "aborted": "busy",
                "reason": "another Layer A measurement pass holds 00_control/hashtags.lock",
            }
        return _refresh_pass(cfg, scrape_client=scrape_client, now=now)


def _refresh_pass(cfg: Config, *, scrape_client=None, now=None, known_names=None, tick=False) -> dict:
    """Run one measurement pass and rewrite the cache. Returns a summary dict.

    `known_names` is the HV1-PR4 tick remesure path: measure exactly those names, no
    niche_terms / cotag harvest / Layer B. Default None is the manual Layer A pass.
    `tick` (the run loop's remesure only): a pass that reached names, hit no platform stop and
    recorded none still stamps `last_complete_pass`, so the same names are tried once per cadence.

    Order of work (MOL-855 due tiers — NOT every cached tag every pass):
      1. unmeasured anchors (niche roots never measured)
      2. records missing / due `media_count` (rare volume backfill; `_VOLUME_MAX_AGE_DAYS`)
      3. remesure only when `measured_at` is older than `_MEASURE_MAX_AGE_DAYS` (oldest first)
      4. novel (uncached) co-tags inserted mid-pass ahead of remaining remesure (existing cotag cap)
    Within each pre-built tier: oldest `measured_at` then tag. A co-tag already in the cache is left
    to the due tiers, never re-measured just for appearing on an anchor's Top.
    Co-tags harvested from ANCHOR Tops are ENQUEUED for measurement only (discovery) — they must NOT
    write membership edges. Membership `from` is INBOUND only: a measured tag whose own Top captions
    mention a live niche anchor. Outbound-into-`from` was the megatag magnet (one caption hit × huge plays).

    Network work is STRICTLY SEQUENTIAL (MOL-855): one client, one tag at a time, no ThreadPool /
    Lock / wave batching. Pace with the client's own `delay_range`. Concurrent private-API calls from
    clone-clients that share one device fingerprint earned the 2026-07-29 lock (MOL-698); instagrapi
    is not thread-safe.

    Live multi-account (MOL-900): scrape identity is not bound for the whole due queue. Qualifying
    users from `_healthy_scrape_users` (LRU; env list = membership/tiebreak) each open alone, measure
    one tag on the unattended tick (`delay_range` on each request), then the next user
    continues the same queue cursor. Account platform stop (via `_freeze_for`) stops that user only —
    peers keep the pass. Injected `scrape_client` keeps the single-client path. `_pick_healthy_scrape_user`
    (LRU head) remains for cooldown gates.

    Remesure (`known_names`) with Meta Graph credentials set measures through Graph first (`_graph_slice`);
    Graph's quota or a refused token hands the rest to Safari, a Graph throttle or outage ends the pass.
    All Safari opens go via `ig_web_scrape.open_web_session(cfg, user=u)` — the account's own Safari
    profile. Default harvest without injected client aborts `safari_only`; operator refresh remesures sidecar.

    Layer B runs ONCE, when the pass ENDS (complete or early-stopped) and only when `measured>0`
    (MOL-694). A mid-pass flush is measurement durability alone — deriving on each one recomputed every
    posting persona ~measures/5 times per pass. A measured==0 pass whose write projection equals the tag
    map ALREADY ON DISK skips the write too (byte/mtime-identical; prior `last_complete_pass` kept); a
    projection that differs — orphan eviction, dead-`from` prune, 90d expiry — still WRITES at
    measured==0, but does not derive: the moved file changes the input fingerprint that
    `persona_research.refresh_corpora_if_due` gates on, so the next tick derives from it.

    ABORTS without writing when personas.json is CORRUPT, or when scrape cannot open (`no_scrape`).
    `last_complete_pass` advances ONLY when the due queue was finished (throttled is False), or on a
    `tick` pass that recorded none (above).

    Every platform failure that means "stop touching this account" arms that account's cooldown via
    `_freeze_for` + `_persist_cooldown` (HT3/MOL-858): auth death → indefinite hold; else the
    exception class name on the ladder. OUR-state `ScrapeUnavailable` stays `no_scrape` (no freeze).

    PROGRESS and the STOP SIGNAL are INDEPENDENT (MOL-727): measuring a tag resets the streak, but a
    same-pass platform stop still arms a fresh cooldown from streak 1 for that user."""
    from fanops.errors import ControlFileError
    from fanops.ig_hashtag_scrape import (
        ScrapeUnavailable,
        measure_and_harvest_scrape,
        resolve_hashtag_scrape,
        scrape_users,
    )

    now = now or datetime.now(timezone.utc)
    stamp = now.isoformat()
    harvest = known_names is None
    if harvest and scrape_client is None:
        return {
            "written": False,
            "aborted": "safari_only",
            "reason": "Layer A instagrapi harvest requires an injected scrape_client",
            "backend": "instagrapi",
        }
    if harvest:
        from fanops.persona_research import niche_terms

        try:
            personas = _posting_personas(cfg)
        except ControlFileError as e:  # corrupt personas.json: ABORT, cache UNTOUCHED
            return {"written": False, "aborted": "corrupt_personas", "reason": str(e)}
    else:
        personas = []

    injected = scrape_client is not None
    graph = not harvest and _graph_ready(cfg)
    listed: list[str] = [] if injected else scrape_users(cfg)

    def _cooldown_abort() -> dict | None:
        # Only short-circuit when a freeze/budget actually blocks every Safari peer (MOL-858).
        if injected or not listed or _pick_healthy_scrape_user(cfg, now) is not None:
            return None
        cool = _read_active_cooldown(cfg, now)
        if cool is None:
            return None
        return {
            "written": False,
            "aborted": "cooldown",
            "reason": cool.get("reason") or "cooldown",
            "backend": "scrape",
            "cooldown_until": cool.get("until"),
            "cooldown_streak": cool.get("streak"),
        }

    if not graph and (cool_out := _cooldown_abort()) is not None:  # Graph needs no Safari seat
        return cool_out

    prev_complete = _read_complete_pass(cfg)
    cache: dict[str, dict] = dict(load_measurements(cfg))
    ids: dict[str, str] = {t: r["graph_id"] for t, r in cache.items()}
    attribution: dict[str, dict] = {t: dict(r.get("from") or {}) for t, r in cache.items()}
    anchors: list[str] = []
    if harvest:
        for per in personas:
            for term in niche_terms(per):
                a = _norm("#" + term)
                if a and a not in anchors:
                    anchors.append(a)
        # MOL-739: Layer A discovery MUST only proceed if niche seeds exist.
        if not anchors:
            get_logger(cfg)("hashtags", "-", "discovery_skip_no_niche", level="info")
            return {
                "written": False,
                "aborted": "discovery_skip_no_niche",
                "reason": "no personas have a declared niche",
            }
    anchor_set = set(anchors)
    volume_cutoff = now - timedelta(days=_VOLUME_MAX_AGE_DAYS)
    measure_cutoff = now - timedelta(days=_MEASURE_MAX_AGE_DAYS)
    pre_write = {t: dict(r) for t, r in cache.items()}
    if harvest:
        unmeasured_anchors = [t for t in anchors if t not in cache]
        queue: list[str] = list(unmeasured_anchors)
        queued: set[str] = set(queue)

        def _extend_tier(candidates: list[str]) -> None:
            for t in sorted(candidates, key=lambda x: _staleness_sort_key(x, cache)):
                if t not in queued:
                    queued.add(t)
                    queue.append(t)

        _extend_tier([t for t in cache if _volume_due(cache[t], volume_cutoff)])
        _extend_tier([t for t in cache if _measured_due(cache[t], measure_cutoff)])
    else:
        queue = [_norm(t) for t in (known_names or []) if _norm(t)]
        queued = set(queue)

    def _persist_anchors() -> set[str]:
        if harvest:
            return anchor_set
        return set(cache) | set(queue)

    measured = 0
    discovered = 0
    throttled = False
    tried = 0
    cotag_enqueued = 0
    platform_stop = False
    stop_reason_word: str | None = None
    unresolved: list[dict] = []
    log = get_logger(cfg)
    try_cap = _scrape_try_cap()
    cotag_cap = _scrape_cotag_enqueue_cap()
    _ = _scrape_parallel()  # retain env read (MOL-912); value unused — fetch is sequential
    client = scrape_client
    scrape_user = None
    cooldown = None
    i = 0

    def _fetch(tag: str):
        """Resolve+measure one tag. Returns (status, tag, hid|None, media_count|None, metrics|None, cotags|exc).

        MOL-856: a due visit always spends BOTH hashtag_info (volume) and medias_top (visibility). On Safari both
        read ONE keyword search (`IgWebSession`), which serves no volume. Fresh tags stay off the queue (MOL-855);
        there is no path that remesures Top while skipping volume, and no volume-only remesure split."""
        try:
            hid, media_count = resolve_hashtag_scrape(client, tag)
            if not hid:
                return ("no_match", tag, None, None, None, {})
            metrics, cotags = measure_and_harvest_scrape(client, tag, now=now)
            return ("ok", tag, hid, media_count, metrics, cotags)
        except Exception as e:  # noqa: BLE001 — platform errors flow as payload
            get_logger(cfg)("hashtags", tag, "unresolved", reason="error", message=str(e), tried=tried)
            return ("error", tag, None, None, None, e)

    def _measure_slice(user_cap: int) -> tuple[int, BaseException | None]:
        """Measure up to user_cap tags from shared queue cursor. Returns (user_tried, stop_exc|None).

        Continue-on-tag only for ClientNotFoundError (lazy isinstance); any other platform error stops."""
        nonlocal i, tried, measured, discovered, cotag_enqueued
        try:
            from instagrapi.exceptions import ClientNotFoundError
        except ImportError:
            ClientNotFoundError = ()  # fail closed: never continue-classify without the lib
        user_tried = 0
        while i < len(queue) and user_tried < user_cap:
            tag = queue[i]
            i += 1
            user_tried += 1
            tried += 1
            status, tag, hid, media_count, metrics, payload = _fetch(tag)
            if status == "error":
                e = payload
                unresolved.append(
                    {"tag": tag, "reason": "refused", "code": getattr(e, "code", None), "message": str(e)}
                )
                if isinstance(payload, ClientNotFoundError):
                    continue
                return user_tried, e
            if status == "no_match":
                unresolved.append({"tag": tag, "reason": "no_match"})
                continue
            ids[tag] = hid
            cotags = payload if isinstance(payload, dict) else {}
            if harvest and tag in anchor_set:
                for co in cotags:
                    if co in anchor_set or co in cache:
                        continue
                    if co not in queued and cotag_enqueued < cotag_cap:
                        queued.add(co)
                        queue.insert(i, co)
                        discovered += 1
                        cotag_enqueued += 1
            if harvest:
                for co, n in cotags.items():
                    if co in anchor_set and co != tag:
                        attribution.setdefault(tag, {})
                        attribution[tag][co] = attribution[tag].get(co, 0) + n
            if isinstance(metrics, dict) and _metric(metrics) is not None:
                prev = cache.get(tag) or {}
                rec = {"graph_id": prev.get("graph_id") or hid, "measured_at": stamp}  # keyword search has no id
                for fk in RECORD_NUM_FIELDS:
                    if fk == "media_count":
                        continue
                    fv = _num(metrics.get(fk))
                    if fv is not None:
                        rec[fk] = fv
                _stamp_or_carry(rec, prev, "current_top_reel_play_max_7d", stamp, with_=("top_reel_sample_n",))
                _stamp_or_carry(rec, prev, "current_top_reel_like_max_7d", stamp)
                vol = _num(media_count)
                if vol is not None:
                    rec["media_count"] = vol
                    rec["media_count_at"] = stamp
                else:
                    pv = _num(prev.get("media_count"))
                    if pv is not None:
                        rec["media_count"] = pv
                        rec["media_count_at"] = prev.get("media_count_at") or prev.get("measured_at") or stamp
                if harvest:
                    frm = attribution.get(tag)
                    if frm:
                        rec["from"] = {k: int(v) for k, v in frm.items()}
                elif isinstance(prev.get("from"), dict) and prev["from"]:
                    rec["from"] = prev["from"]
                cache[tag] = rec
                measured += 1
                if measured % 5 == 0:
                    mid = _records_for_write(
                        cache, anchor_set=_persist_anchors(), cutoff=now - timedelta(days=_MAX_AGE_DAYS)
                    )
                    if prev_complete:
                        mid[_COMPLETE_KEY] = prev_complete
                    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
                    write_json_atomic(cfg.hashtags_path, mid)
                if tried == 1 or tried % 5 == 0 or measured % 5 == 0:
                    log(
                        "hashtags",
                        tag,
                        "measured",
                        tried=tried,
                        measured=measured,
                        queue_left=len(queue) - i,
                        visibility=_metric(rec),
                        rank_field=next((k for k in ("play_count", "like_count") if k in rec), None),
                        media_count=rec.get("media_count"),
                    )
        return user_tried, None

    def _graph_slice() -> str | None:
        """Measure the queue from the cursor through Meta Graph Hashtag Search: the cached node id (Graph's own
        cache, else this record's `graph_id`) or one `ig_hashtag_search`, then ONE `{hid}/top_media`. The record
        keeps every field Graph does not serve (plays, volume) as it was, and takes Meta's `like_count` median and
        the 7-day Reel like max (`top_reel_likes`). Returns None when the queue is done; "handoff" when Meta's
        30-hashtags-per-7-days quota or a refused token stops Graph and the Safari seat takes the rest; or the
        reason word (`graph_throttled` / `graph_unreachable`) that ends the pass with what was measured."""
        nonlocal i, tried, measured
        from fanops.errors import redact
        from fanops.meta_graph import (
            GraphQuotaExhausted,
            GraphRefused,
            GraphThrottled,
            GraphUnreachable,
            resolve_hashtag,
            top_reel_likes,
        )
        from fanops.source_tags_sidecar import _cache_lookup, _note_graph_id

        while i < len(queue):
            tag = queue[i]
            prev = cache.get(tag) or {}
            tried += 1
            try:
                gid = prev.get("graph_id")  # a keyword-search record's id is its own name
                hid = (_cache_lookup(cfg, tag) or {}).get("id") or (gid if gid != tag else None)
                if not hid:
                    hid = resolve_hashtag(cfg, tag)
                    _note_graph_id(cfg, tag, hid)  # the shared 30-per-7-days search tally
                like_n, like_max = top_reel_likes(cfg, hid, now=now) if hid else (None, None)
            except GraphQuotaExhausted:
                log(
                    "hashtags",
                    tag,
                    "graph_quota",
                    level="warning",
                    reason="graph_quota_exhausted",
                    queue_left=len(queue) - i,
                    detail="Meta Hashtag Search allows 30 unique hashtags per 7 days; Safari takes the rest",
                )
                return "handoff"
            except GraphRefused as e:
                msg = redact(e.message, cfg.meta_graph_token, limit=160)
                if e.code == 190:  # token expired or invalid: every call refuses
                    log(
                        "hashtags",
                        "-",
                        "scrape_outage",
                        level="error",
                        reason="graph_token_expired",
                        subcode=e.subcode,
                        message=msg,
                        detail="META_GRAPH_TOKEN expired — paste a new long-lived token into ~/FanOps/.env",
                    )
                    return "handoff"
                i += 1  # Meta refused THIS tag: its answer, next tag
                unresolved.append({"tag": tag, "reason": "refused", "code": e.code, "message": msg})
                log(
                    "hashtags",
                    tag,
                    "unresolved",
                    level="warning",
                    reason="graph_refused",
                    code=e.code,
                    subcode=e.subcode,
                    message=msg,
                )
                continue
            except (GraphThrottled, GraphUnreachable) as e:
                word = "graph_throttled" if isinstance(e, GraphThrottled) else "graph_unreachable"
                log(
                    "hashtags",
                    tag,
                    "graph_stop",
                    level="warning",
                    reason=word,
                    err=redact(str(e), cfg.meta_graph_token, limit=160),
                    queue_left=len(queue) - i,
                )
                return word
            i += 1
            if not hid:
                unresolved.append({"tag": tag, "reason": "no_match"})
                continue
            ids[tag] = hid
            if _metric({"like_count": like_n}) is None:  # no item showed likes: unmeasured, as Safari
                continue
            rec = {**prev, "graph_id": hid, "measured_at": stamp, "like_count": like_n}
            if like_max is not None:
                rec["current_top_reel_like_max_7d"] = like_max
            _stamp_or_carry(rec, prev, "current_top_reel_like_max_7d", stamp)
            cache[tag] = rec
            measured += 1
            log(
                "hashtags",
                tag,
                "measured",
                source="graph",
                tried=tried,
                measured=measured,
                queue_left=len(queue) - i,
                like_count=like_n,
                reel_like_max_7d=like_max,
            )
        return None

    def _charge_user(user: str | None, user_tried: int, stop_exc: BaseException | None) -> dict | None:
        nonlocal platform_stop, stop_reason_word
        n = user_tried if harvest else 0
        cd = _charge_scrape_user(cfg, user, n, now=now, stop_exc=stop_exc)
        if stop_exc is not None:
            platform_stop = True
            reason, _delay_s = _freeze_for(stop_exc)
            stop_reason_word = reason
            log(
                "hashtags",
                "-",
                "scrape_cooldown",
                level=_outage_level((cd or {}).get("streak"), _age_s(prev_complete, now)),
                reason=reason,
                streak=(cd or {}).get("streak"),
                until=(cd or {}).get("until"),
                user=(user or "")[:40],
            )
        return cd

    def _open_pass_client(user=None):
        from fanops.ig_web_scrape import open_web_session

        return open_web_session(cfg) if user is None else open_web_session(cfg, user=user)

    def _open_single_fallback() -> tuple[str, str] | None:
        """Open one client when the walk list is empty, so the abort names why."""
        nonlocal client, scrape_user, cooldown
        scrape_user = None
        try:
            client = _open_pass_client()
            scrape_user = getattr(client, "_fanops_scrape_user", None)
        except ScrapeUnavailable as e:
            return ("no_scrape", str(e))
        except Exception as e:  # noqa: BLE001 — platform errors from the opener
            reason, delay_s = _freeze_for(e)
            cd = _persist_cooldown(cfg, now, reason=reason, delay_s=delay_s, user=scrape_user)
            cooldown = cd
            get_logger(cfg)(
                "hashtags",
                "-",
                "scrape_cooldown",
                level="error",
                reason=reason,
                until=cd.get("until"),
                user=(scrape_user or "")[:40],
                err=str(e),
            )
            return (reason, str(e))
        return None

    graph_end = _graph_slice() if graph else "handoff"
    cool_out = _cooldown_abort() if graph and graph_end == "handoff" and i < len(queue) else None
    if cool_out is not None and measured == 0:
        return cool_out
    if graph_end not in (None, "handoff"):  # Graph throttled / unreachable: end the pass
        platform_stop = True
        stop_reason_word = graph_end
        throttled = True
    elif i >= len(queue) or cool_out is not None:  # Graph finished, or no Safari peer for the rest
        throttled = i < len(queue)
    elif injected:
        client = scrape_client
        scrape_user = getattr(scrape_client, "_fanops_scrape_user", None)
        user_tried, stop_exc = _measure_slice(try_cap)
        cooldown = _charge_user(scrape_user, user_tried, stop_exc)
        throttled = (i < len(queue)) or (stop_exc is not None)
        if stop_exc is None and user_tried >= try_cap and i < len(queue):
            throttled = True
            log("hashtags", "-", "pass_try_cap", tried=tried, queue_left=len(queue) - i, cap=try_cap)
    else:
        walk: list[tuple[str, int]] = []
        # Tick remesure walks FANOPS_IG_SCRAPE_USER and opens each peer's Safari profile (open_web_session).
        if harvest:
            peers = _healthy_scrape_users(cfg, now)
        else:
            peers = [u for u in listed if not scrape_user_blocked(cfg, u, now)]
        for u in peers:
            cap = _user_attempt_room(cfg)
            if not harvest:
                cap = min(cap, 1)
            if cap <= 0:
                continue
            walk.append((u, cap))
        if not walk:
            err = _open_single_fallback()
            if err is not None and measured:  # Graph measured: keep it, the rest waits
                throttled = True
            elif err is not None:
                kind, detail = err
                out = {"written": False, "aborted": kind, "reason": detail, "backend": "scrape"}
                if kind != "no_scrape":
                    raw = _load_cooldown_blob(cfg)
                    rec = _account_rec(raw, scrape_user) if scrape_user else raw
                    out["cooldown_until"] = rec.get("until")
                    out["cooldown_streak"] = rec.get("streak")
                return out
            else:
                user_tried, stop_exc = _measure_slice(try_cap)
                cooldown = _charge_user(scrape_user, user_tried, stop_exc)
                throttled = (i < len(queue)) or (stop_exc is not None)
                if stop_exc is None and user_tried >= try_cap and i < len(queue):
                    throttled = True
                    log("hashtags", "-", "pass_try_cap", tried=tried, queue_left=len(queue) - i, cap=try_cap)
        else:
            opened_any = False
            last_open_abort: tuple[str, str] | None = None
            for u, user_cap in walk:
                if i >= len(queue):
                    break
                try:
                    client = _open_pass_client(u)
                except ScrapeUnavailable as e:
                    last_open_abort = ("no_scrape", str(e))
                    continue
                except Exception as e:  # noqa: BLE001 — platform errors from the opener
                    reason, delay_s = _freeze_for(e)
                    cd = _persist_cooldown(cfg, now, reason=reason, delay_s=delay_s, user=u)
                    cooldown = cd
                    last_open_abort = (reason, str(e))
                    get_logger(cfg)(
                        "hashtags",
                        "-",
                        "scrape_cooldown",
                        level="error",
                        reason=reason,
                        until=cd.get("until"),
                        user=u[:40],
                        err=str(e),
                    )
                    continue
                opened_any = True
                scrape_user = u
                user_tried, stop_exc = _measure_slice(user_cap)
                cd = _charge_user(u, user_tried, stop_exc)
                if cd is not None:
                    cooldown = cd
            if not opened_any and not measured:  # Graph measured: keep it, the rest waits
                if last_open_abort:
                    kind, detail = last_open_abort
                    out = {"written": False, "aborted": kind, "reason": detail, "backend": "scrape"}
                    if cooldown is not None:
                        out["cooldown_until"] = cooldown.get("until")
                        out["cooldown_streak"] = cooldown.get("streak")
                    return out
                if queue:  # due work remained; never opened anyone
                    return {
                        "written": False,
                        "aborted": "no_scrape",
                        "reason": "no scrape session",
                        "backend": "scrape",
                    }
            throttled = (i < len(queue)) or platform_stop
            if throttled and tried > 0 and not platform_stop:
                log("hashtags", "-", "pass_try_cap", tried=tried, queue_left=len(queue) - i, cap=try_cap)

    cutoff = now - timedelta(days=_MAX_AGE_DAYS)
    fresh = _records_for_write(cache, anchor_set=_persist_anchors(), cutoff=cutoff)
    tag_mutated = fresh != pre_write
    # Tick only: names were reached, the platform did not stop us, and none answered with a number. The
    # same names would answer the same way next tick, so the pass closes the cadence: one try per 12h,
    # not one per tick holding the Safari slot. Every other pass keeps MOL-912's no-stamp, no-write rule.
    unanswered = tick and measured == 0 and tried > 0 and not platform_stop
    if measured == 0 and not tag_mutated and tried > 0 and not unanswered:
        # platform_stop → aborted = _freeze_for reason word; else honest zero-measured (MOL-912).
        # tried==0 (empty due queue) falls through so last_complete_pass can advance.
        if platform_stop:
            reason = stop_reason_word or "platform_stop"
            out = {
                "written": False,
                "measured": 0,
                "discovered": discovered,
                "total": len(pre_write),
                "throttled": throttled,
                "tried": tried,
                "unresolved": unresolved,
                "backend": "scrape",
                "reason": reason,
                "aborted": reason,
            }
        else:
            reason = "zero measured"
            out = {
                "written": False,
                "measured": 0,
                "discovered": discovered,
                "total": len(pre_write),
                "throttled": throttled,
                "tried": tried,
                "unresolved": unresolved,
                "backend": "scrape",
                "reason": reason,
            }
        if cooldown is not None:
            out["cooldown_until"] = cooldown.get("until")
            out["cooldown_streak"] = cooldown.get("streak")
        return out
    if not throttled or unanswered:
        fresh[_COMPLETE_KEY] = stamp
    elif prev_complete:
        fresh[_COMPLETE_KEY] = prev_complete
    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(cfg.hashtags_path, fresh)
    out = {
        "written": True,
        "measured": measured,
        "discovered": discovered,
        "total": len([t for t in fresh if t != _COMPLETE_KEY]),
        "throttled": throttled,
        "tried": tried,
        "unresolved": unresolved,
        "backend": "scrape",
    }
    if cooldown is not None:
        out["cooldown_until"] = cooldown.get("until")
        out["cooldown_streak"] = cooldown.get("streak")
    return out


def _remesure_sidecar(cfg: Config, *, scrape_client=None, now=None, names: list[str], tick=False) -> dict:
    """Tick remesure: measure `names` only. Same lease as refresh_store. No Layer A discovery."""
    with _pass_lease(cfg) as held:
        if not held:
            get_logger(cfg)("hashtags", "-", "pass_busy", reason="another measurement pass holds the lease")
            return {
                "written": False,
                "aborted": "busy",
                "reason": "another Layer A measurement pass holds 00_control/hashtags.lock",
            }
        return _refresh_pass(cfg, scrape_client=scrape_client, now=now, known_names=names, tick=tick)


def refresh_store_if_due(cfg: Config, *, max_age_s: int = _REFRESH_CADENCE_S, scrape_client=None, now=None) -> dict:
    """The constant-update hook the run loop calls each tick: remesure the names `_tick_visit` picks —
    the Instagram names unsent posts can ship, most-demanded first and before they go stale, then the
    other sidecar pile∪lock names — at most once per `max_age_s` (default 12h), gated on
    `last_complete_pass` inside the cache — NOT file mtime. Queue is NEVER `niche_terms` (HV1-PR4).
    Empty sidecar is a clean no-op (`refreshed: False`), not `discovery_skip_no_niche`. Exact-name
    quota ≤30 unique / 7 days.

    One Safari use per tick: it runs when the lock walk left the slot free, or when
    `reserve_seat_for_demand` reserved it at tick start; a reserved tick measures only the demanded
    names Instagram has already answered.

    Configured = FANOPS_IG_SCRAPE_USER listed, or Meta Graph credentials set (`_graph_ready`: Graph measures
    first, and a Safari freeze then skips nothing). Safari authority is the opener (`open_web_session`), not
    this gate — probing Safari on every tick would hit Instagram when the cache is still fresh. A torn cooldown file
    refuses the tick (`refreshed: False`, no scrape) and logs `scrape_outage` at error with the
    file, the cause and `_COOLDOWN_UNREADABLE_REMEDY`; it is the first read, so nothing can hide
    it. Any other error -> a reason, NEVER raises.
    Instagram platform-stop cooldown (MOL-695) is checked BEFORE opening scrape — never sleeps.
    MOL-858: the gate is global only when EVERY scrape peer is frozen or day-budget-exhausted.
    A skip under a freeze that has outlived the cadence also emits `scrape_outage` at
    `_outage_level` (MOL-794). Manual `fanops hashtags refresh` still runs Layer A via
    `refresh_store` — this tick does not call that path."""
    from fanops.errors import ControlFileError
    from fanops.ig_hashtag_scrape import scrape_users

    graph = _graph_ready(cfg)
    if scrape_client is None and not scrape_users(cfg) and not graph:
        return {"refreshed": False, "reason": "no scrape session"}
    try:
        now_dt = now or datetime.now(timezone.utc)
        try:
            cool = _read_active_cooldown(cfg, now_dt)
        except ControlFileError as e:  # torn cooldown file: an outage only the operator clears
            get_logger(cfg)(
                "hashtags",
                "-",
                "scrape_outage",
                level="error",
                reason="cooldown_unreadable",
                detail=f"Layer A measurement stalled — {e}; {_COOLDOWN_UNREADABLE_REMEDY}",
            )
            return {
                "refreshed": False,
                "reason": "cooldown",
                "level": "error",
                "cooldown_reason": "cooldown_unreadable",
            }
        if cool is not None and not graph:  # a Safari freeze does not stop Meta Graph
            reason = cool.get("reason") or "throttle"
            stalled = _complete_pass_age_s(cfg, now_dt)
            level = _outage_level(cool.get("streak"), stalled, max_age_s)
            if level != "info":
                # A routine skipped tick stays quiet; a freeze that has outlived the cadence says so ONCE
                # PER TICK at its own severity. The tick's own `store_refresh_skipped` line is a fact about
                # this tick — this is the fact about the OUTAGE, which is what an alert has to see.
                get_logger(cfg)(
                    "hashtags",
                    "-",
                    "scrape_outage",
                    level=level,
                    reason=reason,
                    streak=cool.get("streak"),
                    until=cool.get("until"),
                    stalled_h=("unknown" if stalled is None else round(stalled / 3600.0, 1)),
                    detail="Layer A measurement stalled — "
                    + _OUTAGE_REMEDY.get(reason, "inspect 00_control/" + _COOLDOWN_NAME),
                )
            return {
                "refreshed": False,
                "reason": "cooldown",
                "level": level,
                "cooldown_reason": reason,
                "until": cool.get("until"),
                "streak": cool.get("streak"),
            }
        names = _sidecar_tick_names(cfg)
        if not names:
            return {"refreshed": False}
        age = _complete_pass_age_s(cfg, now_dt)  # None = no readable stamp -> due
        if age is not None and age < max_age_s:
            return {"refreshed": False, "reason": "fresh"}
        visit, seat = _tick_visit(cfg, now_dt, names)
        held = safari_tick_slot_claimed()
        if held == _DEMAND_SEAT:  # the lock walk yielded this tick to demand
            visit = seat
        if not visit:
            return {"refreshed": False, "reason": "quota"}
        if held not in (None, _DEMAND_SEAT):
            return {"refreshed": False, "reason": "safari_tick_slot"}
        mark_safari_tick_slot("remesure")
        r = _remesure_sidecar(cfg, scrape_client=scrape_client, now=now_dt, names=visit, tick=True)
        if not r.get("written"):  # no_scrape/no_progress: preserve, report
            return {"refreshed": False, **r}
        return {"refreshed": True, **r}
    except Exception as exc:  # noqa: BLE001 — the tick must never die here
        get_logger(cfg)("hashtags", "-", "refresh_error", err=str(exc)[:160])
        return {"refreshed": False, "reason": f"error: {str(exc)}"}


def reserve_seat_for_demand(cfg: Config, *, now=None) -> bool:
    """Tick start (`cli_run.cmd_run_pass`, before `advance`): when a demanded Instagram name is due inside
    the quota, reserve this tick's Safari slot for the remesure, so the lock walk yields it — the lock
    walk returns when the slot is taken. A due demanded name is a held post, and `tag_line` reads nothing
    the walk's Safari visits make (the lock and its meters); naming needs no seat and still runs. The
    remesure's own gates come first (scrape users listed, cooldown, the 12h cadence), so the slot is
    reserved only on a tick the remesure will use it; with nothing demanded due, the lock walk goes
    first. Only names Instagram has already answered may reserve (`_tick_visit`). Read-only but for the
    slot; one log line when it reserves. A torn control file returns False: the remesure's own read
    reports it."""
    from fanops.errors import ControlFileError
    from fanops.ig_hashtag_scrape import scrape_users

    now = now or datetime.now(timezone.utc)
    try:
        if not scrape_users(cfg) or _read_active_cooldown(cfg, now) is not None:
            return False
        names = _sidecar_tick_names(cfg)
        age = _complete_pass_age_s(cfg, now)
        if not names or (age is not None and age < _REFRESH_CADENCE_S):
            return False
        seat = _tick_visit(cfg, now, names)[1]
    except ControlFileError:
        return False
    if not seat:
        return False
    mark_safari_tick_slot(_DEMAND_SEAT)
    get_logger(cfg)("hashtags", "-", "seat_to_demand", due=len(seat))
    return True


def cmd_hashtags_refresh(cfg: Config) -> int:
    """`fanops hashtags refresh` — remesure of the names the tick would pick now (`_tick_visit`: Instagram
    demand first, then sidecar pile∪lock names): Meta Graph first when its credentials are set, then Safari.
    No persona harvest.

    Without FANOPS_IG_SCRAPE_USER or Graph credentials, or with no sidecar names / quota exhausted, aborts
    loudly (exit 2)."""
    from fanops.ig_hashtag_scrape import scrape_users

    if not scrape_users(cfg) and not _graph_ready(cfg):
        get_logger(cfg)(
            "hashtags",
            "-",
            "refresh_aborted",
            level="error",
            aborted="no_scrape",
            reason="FANOPS_IG_SCRAPE_USER unset and no Meta Graph credentials",
            detail=(
                "set META_GRAPH_TOKEN and META_IG_USER_ID, or FANOPS_IG_SCRAPE_USER and run "
                "fanops hashtags scrape-login"
            ),
        )
        return 2
    names = _sidecar_tick_names(cfg)
    if not names:
        get_logger(cfg)(
            "hashtags",
            "-",
            "refresh_aborted",
            level="error",
            aborted="no_sidecar",
            reason="no sidecar pile∪lock names to remesure",
            detail=("populate source_tag_locks.json with pile or lock names first"),
        )
        return 2
    now_dt = datetime.now(timezone.utc)
    visit = _tick_visit(cfg, now_dt, names)[0]
    if not visit:
        get_logger(cfg)(
            "hashtags",
            "-",
            "refresh_aborted",
            level="error",
            aborted="quota",
            reason="exact-name quota exhausted for this window",
            detail=("wait for the 7-day quota window or rely on the unattended tick"),
        )
        return 2
    r = _remesure_sidecar(cfg, now=now_dt, names=visit)
    if not r.get("written"):
        get_logger(cfg)(
            "hashtags",
            "-",
            "refresh_aborted",
            level="error",
            aborted=r.get("aborted", "unknown"),
            reason=r.get("reason", ""),
            detail=(
                "00_control/hashtags.json left untouched; log in to Instagram in each "
                "account's Safari profile window, then run fanops hashtags scrape-login"
            ),
        )
        return 2
    unresolved = r.get("unresolved") or []
    codes = sorted({u.get("code") for u in unresolved if u.get("code") is not None})
    get_logger(cfg)(
        "hashtags",
        "-",
        "refreshed",
        measured=r["measured"],
        discovered=r["discovered"],
        total=r["total"],
        throttled=r["throttled"],
        tried=r.get("tried", 0),
        unresolved=len(unresolved),
        refusal_codes=",".join(str(c) for c in codes),
        backend=r.get("backend", "scrape"),
        path=str(cfg.hashtags_path),
    )
    for u in unresolved[:20]:  # cap log blast; full list is in the return
        get_logger(cfg)(
            "hashtags",
            u.get("tag") or "-",
            "unresolved",
            reason=u.get("reason"),
            code=u.get("code"),
            message=(u.get("message") or ""),
        )
    return 0


def cmd_hashtags_scrape_login(cfg: Config) -> int:
    """`fanops hashtags scrape-login` — the Safari seat check, run after the operator logs in.

    For every FANOPS_IG_SCRAPE_USER: seat the account's Safari profile on Instagram (`ensure_scrape_safari`
    reopens a closed profile window) and read whether the tab is a login wall (`safari_logged_in` reads
    the tab's location and DOM — no Instagram API request). Logged in → clear THAT user's cooldown,
    auth hold included (MOL-858: peers keep their own). No instagrapi, no password. Exit 0 when at least
    one user cleared, else 2."""
    from fanops.ig_hashtag_scrape import ScrapeUnavailable, ensure_scrape_safari, safari_profile_name, scrape_users
    from fanops.ig_safari_shell import safari_logged_in

    users = scrape_users(cfg)
    if not users:
        get_logger(cfg)("hashtags", "-", "scrape_login_failed", level="error", reason="FANOPS_IG_SCRAPE_USER unset")
        return 2
    ok_n = 0
    for user in users:
        try:
            ensure_scrape_safari(cfg, user)
        except ScrapeUnavailable as e:
            get_logger(cfg)("hashtags", "-", "scrape_login_failed", level="error", user=user[:40], reason=str(e)[:200])
            continue
        if not safari_logged_in(user):
            get_logger(cfg)(
                "hashtags",
                "-",
                "scrape_login_failed",
                level="error",
                user=user[:40],
                reason=f'log in to Instagram in Safari\'s "{safari_profile_name(user)}" window',
            )
            continue
        _clear_cooldown(cfg, user=user)  # MOL-858: clear THIS user only
        ok_n += 1
        get_logger(cfg)("hashtags", "-", "scrape_login_ok", user=user[:40], cooldown="cleared")
    return 0 if ok_n else 2
