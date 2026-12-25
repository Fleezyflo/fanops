# src/fanops/agentstep.py
"""The questions to claude and their answers, as files in 04_agent_io/requests: <kind>__<key>.request.json gets a new
request_id each time it is written, and an answer counts only while it carries that of the newest question (FIX F21).
<kind>__<key>.attempts.json counts the failed tries of a question, with the reason of the last one."""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, ValidationError

from fanops.config import Config
from fanops.ids import _hash
from fanops.log import get_logger
from fanops.timeutil import iso_z

if TYPE_CHECKING:
    from fanops.ledger import Ledger

# A request or response file that cannot be used: unreadable, torn JSON, or JSON that is not an object.
_UNREADABLE = (OSError, ValueError, AttributeError)

ATTEMPT_CEILING = 3  # tries after which a question is given up


def _dir(cfg: Config) -> Path:
    # PATH ONLY — never mkdir here. This is called on every read (pending/request_path/response_path/
    # latest_request_id), and a status render hits it O(files) times; a mkdir per read is pure syscall
    # waste. Readers tolerate an absent dir by construction: Path.glob on a missing dir yields [] and the
    # per-file readers guard with .exists(). The dir is created at WRITE time via _ensure_dir (below).
    return cfg.agent_io / "requests"


def _ensure_dir(cfg: Config) -> Path:
    """The request dir, created if absent. Called ONLY on write paths (write_request / bump_attempts)."""
    d = _dir(cfg)
    d.mkdir(parents=True, exist_ok=True)
    return d


def gate_source_id(led: Ledger, kind: str, key: str) -> str | None:
    """The video a question is about. The key of a moments or hook question starts with it; that of a caption question is a
    clip."""
    if kind in ("moments", "moment_hooks"):
        return key.split(".", 1)[0]
    clip = led.clips.get(key)
    mom = led.moments.get(clip.parent_id) if clip is not None else None
    return mom.parent_id if mom is not None else None


def request_path(cfg: Config, kind: str, key: str) -> Path:
    return _dir(cfg) / f"{kind}__{key}.request.json"


def response_path(cfg: Config, kind: str, key: str) -> Path:
    return _dir(cfg) / f"{kind}__{key}.response.json"


_IDS: dict[Path, tuple[int, str | None]] = {}  # file -> (its mtime, its request_id)


def _request_id(p: Path) -> str | None:
    """The request_id in a request or response file, parsed once per version of the file: answered gates stay on
    disk, and `pending` asks for every one of them on every scan. A file written in the last two seconds is always
    parsed, because a second write that soon can carry the same mtime."""
    mtime = p.stat().st_mtime_ns
    if (seen := _IDS.get(p)) is not None and seen[0] == mtime:
        return seen[1]
    rid = json.loads(p.read_text()).get("request_id")
    if time.time_ns() - mtime > 2_000_000_000:
        _IDS[p] = (mtime, rid)
    return rid


def latest_request_id(cfg: Config, kind: str, key: str) -> str | None:
    p = request_path(cfg, kind, key)
    if not p.exists():
        return None
    try:
        return _request_id(p)
    except _UNREADABLE as e:
        # Corrupt/torn request.json: fail-closed (None) but leave ONE breadcrumb, else a stuck gate
        # is indistinguishable from "no request yet".
        get_logger(cfg)("agent_io", key, "corrupt_request", kind=kind, err=str(e)[:120])
        return None


# Fail-closed stamp when a prior request exists but opened_at is missing/unreadable — age stays OLD,
# never reminted to "now" (that escape hatch made torn rewrites look fresh forever).
_ANCIENT_OPENED_AT = "1970-01-01T00:00:00Z"


def write_request(cfg: Config, *, kind: str, key: str, payload: dict) -> str:
    _ensure_dir(cfg)  # create the request dir at WRITE time (readers never mkdir)
    p = request_path(cfg, kind, key)
    # Preserve opened_at across rewrites — request mtime is NOT gate age (a re-seed must not reset staleness).
    # Mint now ONLY when no prior file. Prior exists but stamp unreadable/missing → ancient (fail-closed).
    if p.exists():
        opened_at = None
        try:
            opened_at = json.loads(p.read_text()).get("opened_at")
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            opened_at = None
        if not opened_at:
            opened_at = _ANCIENT_OPENED_AT
    else:
        opened_at = iso_z(cfg.host.now())
    # New id whenever the request is (re)written — old responses become stale.
    prev = latest_request_id(cfg, kind, key) or "0"
    rid = _hash(kind, key, prev, json.dumps(payload, sort_keys=True, default=str))
    payload = {**payload, "request_id": rid, "opened_at": opened_at}
    # ATOMIC write (temp + os.replace, the ledger._save_unlocked pattern): the old plain write_text
    # left a concurrent reader exposed to a torn request — safe ONLY by the implicit "all writers
    # hold the ledger flock" invariant. os.replace makes the swap-in atomic regardless, so a reader
    # always sees either the prior request or the complete new one, never a partial. os.replace is
    # atomic ONLY when tmp and target share a filesystem (audit c2-f3); tmp = p.with_suffix(".json.tmp")
    # keeps it in the SAME directory as the target, so the same-fs precondition holds by construction.
    tmp = p.with_suffix(".json.tmp")
    assert tmp.parent == p.parent  # same-fs precondition for an atomic os.replace (audit c2-f3)
    tmp.write_text(json.dumps(payload, indent=2, default=str))
    os.replace(str(tmp), str(p))
    # a freshly (re)written request invalidates any prior response on disk. The request_id check in
    # read_response/pending remains the real safety net (a torn or stale response can never be
    # *applied*); the atomic write just removes the torn-read window on the request itself.
    rp = response_path(cfg, kind, key)
    if rp.exists():
        rp.unlink()
    clear_attempts(cfg, kind, key)
    return rid


def write_response(cfg: Config, kind: str, key: str, json_text: str) -> None:
    """Persist a gate ANSWER ATOMICALLY (temp + os.replace — the same write_request/ledger pattern), so a
    concurrent reader (pending()/read_response) never sees a TORN response. The request_id match in
    read_response stays the real safety net (a stale answer is never applied); this removes the torn-READ
    window on the answer file itself, which the old plain write_text left open under overlapping passes."""
    rp = response_path(cfg, kind, key)
    tmp = rp.with_suffix(".json.tmp")
    assert tmp.parent == rp.parent  # same-fs precondition for an atomic os.replace (audit c2-f3)
    tmp.write_text(json_text)
    with contextlib.suppress(OSError):  # best-effort — never break the gate on a perms quirk
        os.chmod(tmp, 0o600)  # owner-only at rest (audit): the answer carries hook/caption/casting content
    os.replace(str(tmp), str(rp))


def read_response[T: BaseModel](cfg: Config, kind: str, key: str, model: type[T]) -> T | None:
    rp = response_path(cfg, kind, key)
    if not rp.exists():
        return None
    want = latest_request_id(cfg, kind, key)
    try:
        data = json.loads(rp.read_text())
    except _UNREADABLE as e:
        # Corrupt/torn response.json: fail-closed (None — a corrupt answer must never be applied)
        # but log it, else it looks IDENTICAL to "still pending" and the gate silently stalls.
        get_logger(cfg)("agent_io", key, "corrupt_response", kind=kind, err=str(e)[:120])
        return None
    if want is not None and data.get("request_id") != want:
        return None  # stale — ignore
    try:
        return model(**data)
    except ValidationError as e:
        get_logger(cfg)("agent_io", key, "invalid_response", kind=kind, err=str(e)[:120])
        with contextlib.suppress(FileNotFoundError):
            rp.unlink()
        return None


def discard_gate(cfg: Config, kind: str, key: str) -> None:
    """Remove a gate's request+response files so a SUPERSEDED decision's stale answer can never be
    re-applied to a unit re-created under the same content-addressed key (the two-pass amplify hazard:
    a same-token re-pick would otherwise reuse the prior pick's hook). Idempotent — missing files are fine."""
    for p in (request_path(cfg, kind, key), response_path(cfg, kind, key)):
        p.unlink(missing_ok=True)
    clear_attempts(cfg, kind, key)


def gate_keys_for(cfg: Config, kind: str, key_prefix: str) -> list[str]:
    """Sorted gate keys from the same glob as discard_gates_for — e.g. every per-account
    `moments__{source_id}.{handle}` request on disk."""
    return [
        req.name[len(kind) + 2 : -len(".request.json")]
        for req in sorted(_dir(cfg).glob(f"{kind}__{key_prefix}*.request.json"))
    ]


def discard_gates_for(cfg: Config, kind: str, key_prefix: str) -> int:
    """Discard every gate of `kind` whose key starts with `key_prefix` — e.g. all of a source's per-pick
    `moment_hooks__{source_id}.{token}` gates when its pick decision is superseded. The trailing '.' in a
    `{source_id}.` prefix is a literal in the glob, so `source_1.` never matches `source_12.*`. Returns
    the count cleared."""
    n = 0
    for key in gate_keys_for(cfg, kind, key_prefix):
        discard_gate(cfg, kind, key)
        n += 1
    return n


def _attempts_path(cfg: Config, kind: str, key: str) -> Path:
    return _dir(cfg) / f"{kind}__{key}.attempts.json"


def attempts(cfg: Config, kind: str, key: str) -> int:
    """How many tries of this question failed. A count that cannot be read is used up."""
    p = _attempts_path(cfg, kind, key)
    if not p.exists():
        return 0
    try:
        return int(json.loads(p.read_text())["n"])
    except (OSError, ValueError, TypeError, KeyError) as exc:
        err = f"{type(exc).__name__}: {exc}"
        get_logger(cfg)("gates", f"{kind}:{key}", "attempts_unreadable", level="warning", err=err[:160])
        return ATTEMPT_CEILING


def bump_attempts(cfg: Config, kind: str, key: str, why: str = "") -> int:
    """One more try of this question failed, and why. The file goes when the question is answered, asked anew or dropped, so
    what stands there is what is wrong now (`failed_questions`)."""
    n = attempts(cfg, kind, key) + 1
    _ensure_dir(cfg)  # create the request dir at WRITE time (readers never mkdir)
    _attempts_path(cfg, kind, key).write_text(json.dumps({"n": n, "why": why}))
    return n


def failed_questions(led: Ledger, cfg: Config) -> dict[str, str]:
    """What each video lacks an answer to, and why: a question whose last try failed, or one that was given up."""
    out: dict[str, str] = {}
    for p in sorted(_dir(cfg).glob("*.attempts.json")):
        kind, key = p.name.removesuffix(".attempts.json").split("__", 1)
        video = gate_source_id(led, kind, key)
        if video is None:
            continue
        try:
            why = json.loads(p.read_text()).get("why")
        except _UNREADABLE:
            why = None
        said = "no answer" if attempts(cfg, kind, key) >= ATTEMPT_CEILING else "no answer yet"
        out[video] = f"{kind}: {said}" + (f" ({why})" if why else "")
    return out


def clear_attempts(cfg: Config, kind: str, key: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        _attempts_path(cfg, kind, key).unlink()


def pending(cfg: Config, *, kind: str) -> list[str]:
    out = []
    for req in sorted(_dir(cfg).glob(f"{kind}__*.request.json")):
        key = req.name[len(kind) + 2 : -len(".request.json")]
        rp = response_path(cfg, kind, key)
        want = latest_request_id(cfg, kind, key)
        ok = False
        if rp.exists():
            try:
                ok = _request_id(rp) == want
            except _UNREADABLE as e:
                # Torn/corrupt response.json: keep fail-closed (still pending) but leave ONE
                # breadcrumb — read_response/latest_request_id both log corruption; pending was the
                # silent gap, so a stuck gate here is now distinguishable from "no response yet".
                get_logger(cfg)("agent_io", key, "corrupt_response_in_pending", kind=kind, err=str(e)[:120])
                ok = False
        if not ok:
            out.append(key)
    return out
