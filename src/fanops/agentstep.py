"""The questions to claude and their answers, as files in `04_agent_io/requests`. `<kind>__<key>.request.json` gets a
new request_id each time it is written, and an answer counts only while it carries that of the newest question.
`<kind>__<key>.attempts.json` counts the failed tries of a question, with the reason of the last one."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import NotRequired, TypedDict

from pydantic import BaseModel

from fanops.config import Config
from fanops.controlio import read_json, write_text_atomic
from fanops.errors import ControlFileError
from fanops.ids import short_hash
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.shapes import Object
from fanops.timeutil import iso_z


class _Stamp(TypedDict, total=False):
    """What every question and answer carries."""

    request_id: str
    opened_at: str


class _Attempts(TypedDict):
    n: int
    why: NotRequired[str]


ATTEMPT_CEILING = 3  # tries after which a question is given up


def _dir(cfg: Config) -> Path:
    return cfg.agent_io / "requests"


def _ensure_dir(cfg: Config) -> Path:
    """The folder of the questions. Only what writes makes it."""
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
    rid = read_json(p, _Stamp).get("request_id")
    if time.time_ns() - mtime > 2_000_000_000:
        _IDS[p] = (mtime, rid)
    return rid


def latest_request_id(cfg: Config, kind: str, key: str) -> str | None:
    p = request_path(cfg, kind, key)
    if not p.exists():
        return None
    try:
        return _request_id(p)
    except ControlFileError as e:
        get_logger(cfg)("agent_io", key, "corrupt_request", kind=kind, err=str(e)[:120])
        return None


# When a question was asked that does not say so: it counts as old, never as new.
_ANCIENT_OPENED_AT = "1970-01-01T00:00:00Z"


def write_request(cfg: Config, *, kind: str, key: str, payload: Object) -> str:
    _ensure_dir(cfg)
    p = request_path(cfg, kind, key)
    # A question that is written again keeps the time at which it was first asked.
    if p.exists():
        try:
            opened_at = read_json(p, _Stamp).get("opened_at") or _ANCIENT_OPENED_AT
        except ControlFileError:
            opened_at = _ANCIENT_OPENED_AT
    else:
        opened_at = iso_z(cfg.host.now())
    prev = latest_request_id(cfg, kind, key) or "0"
    rid = short_hash(kind, key, prev, json.dumps(payload, sort_keys=True, default=str))
    payload = {**payload, "request_id": rid, "opened_at": opened_at}
    tmp = p.with_suffix(".json.tmp")
    assert tmp.parent == p.parent  # os.replace swaps a file in whole only within one filesystem
    tmp.write_text(json.dumps(payload, indent=2, default=str))
    os.replace(str(tmp), str(p))
    rp = response_path(cfg, kind, key)
    if rp.exists():
        rp.unlink()
    clear_attempts(cfg, kind, key)
    return rid


def read_request[T: BaseModel](cfg: Config, kind: str, key: str, model: type[T]) -> T:
    """The question as it was written."""
    return read_json(request_path(cfg, kind, key), model)


def write_response(cfg: Config, kind: str, key: str, json_text: str) -> None:
    """Write an answer, whole or not at all."""
    write_text_atomic(response_path(cfg, kind, key), json_text)  # owner-only, as every temp file is made


def read_response[T: BaseModel](cfg: Config, kind: str, key: str, model: type[T]) -> T | None:
    rp = response_path(cfg, kind, key)
    if not rp.exists():
        return None
    want = latest_request_id(cfg, kind, key)
    try:
        answers = read_json(rp, _Stamp).get("request_id")
    except ControlFileError as e:
        get_logger(cfg)("agent_io", key, "corrupt_response", kind=kind, err=str(e)[:120])
        return None
    if want is not None and answers != want:
        return None  # the answer to an earlier question
    try:
        return read_json(rp, model)
    except ControlFileError as e:
        get_logger(cfg)("agent_io", key, "invalid_response", kind=kind, err=str(e)[:120])
        rp.unlink(missing_ok=True)
        return None


def discard_gate(cfg: Config, kind: str, key: str) -> None:
    """Remove a question and its answer. A moment that is picked again gets the same key, and must not get the old
    answer."""
    for p in (request_path(cfg, kind, key), response_path(cfg, kind, key)):
        p.unlink(missing_ok=True)
    clear_attempts(cfg, kind, key)


def gate_keys_for(cfg: Config, kind: str, key_prefix: str) -> list[str]:
    """The keys of the questions of a kind that begin with `prefix`, such as those of one video for each account."""
    return [
        req.name[len(kind) + 2 : -len(".request.json")]
        for req in sorted(_dir(cfg).glob(f"{kind}__{key_prefix}*.request.json"))
    ]


def discard_gates_for(cfg: Config, kind: str, key_prefix: str) -> int:
    """Remove all questions of `kind` whose key begins with `key_prefix`, such as the hook questions of a video that is
    picked anew. Returns how many there were."""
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
        return read_json(p, _Attempts)["n"]
    except ControlFileError as exc:
        err = f"{type(exc).__name__}: {exc}"
        get_logger(cfg)("gates", f"{kind}:{key}", "attempts_unreadable", level="warning", err=err[:160])
        return ATTEMPT_CEILING


def bump_attempts(cfg: Config, kind: str, key: str, why: str = "") -> int:
    """One more try of this question failed, and why. The file goes when the question is answered, asked anew or dropped, so
    what stands there is what is wrong now (`failed_questions`)."""
    n = attempts(cfg, kind, key) + 1
    _ensure_dir(cfg)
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
            why = read_json(p, _Attempts).get("why")
        except ControlFileError:
            why = None
        said = "no answer" if attempts(cfg, kind, key) >= ATTEMPT_CEILING else "no answer yet"
        out[video] = f"{kind}: {said}" + (f" ({why})" if why else "")
    return out


def clear_attempts(cfg: Config, kind: str, key: str) -> None:
    _attempts_path(cfg, kind, key).unlink(missing_ok=True)


def pending(cfg: Config, *, kind: str) -> list[str]:
    out: list[str] = []
    for req in sorted(_dir(cfg).glob(f"{kind}__*.request.json")):
        key = req.name[len(kind) + 2 : -len(".request.json")]
        rp = response_path(cfg, kind, key)
        want = latest_request_id(cfg, kind, key)
        ok = False
        if rp.exists():
            try:
                ok = _request_id(rp) == want
            except ControlFileError as e:
                get_logger(cfg)("agent_io", key, "corrupt_response_in_pending", kind=kind, err=str(e)[:120])
                ok = False
        if not ok:
            out.append(key)
    return out
