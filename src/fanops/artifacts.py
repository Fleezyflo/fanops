# src/fanops/artifacts.py
"""Advisory per-source artifact manifest + warm-artifact inference/adoption.

The manifest at ``04_agent_io/manifests/{source_id}.json`` records which pipeline stages
completed and where their artifacts live. It is ADVISORY — existing sidecar adopt paths in
transcribe/signals/framing/clip remain authoritative; the manifest answers "what stages
completed for source X?" and powers auto-resume heuristics."""

from __future__ import annotations

import json
from pathlib import Path

from fanops.config import Config
from fanops.controlio import write_json_atomic
from fanops.errors import reason
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import SourceState
from fanops.speech_trust import _cache_is_quality_complete, _finalize_segments

_MANIFEST_V = 1
_STAGE_ORDER = ("transcribe", "signals", "framing", "keyframes", "clip")
_RESUME_AT = {
    "transcribe": "transcribed",
    "signals": "signalled",
    "framing": "signalled",
    "keyframes": "signalled",
    "clip": "signalled",
}


def manifest_path(cfg: Config, source_id: str) -> Path:
    return cfg.agent_io / "manifests" / f"{source_id}.json"


def _load_manifest(cfg: Config, source_id: str) -> dict:
    p = manifest_path(cfg, source_id)
    if not p.exists():
        return {"v": _MANIFEST_V, "source_id": source_id, "sha256": None, "stages": {}}
    try:
        d = json.loads(p.read_text())
        if not isinstance(d.get("stages"), dict):
            d["stages"] = {}
        return d
    except (OSError, json.JSONDecodeError):
        return {"v": _MANIFEST_V, "source_id": source_id, "sha256": None, "stages": {}}


def stamp_stage(
    cfg: Config,
    source_id: str,
    stage: str,
    *,
    artifact: str,
    schema: int,
    sha256: str | None = None,
    extra: dict | None = None,
) -> None:
    """Record a completed stage in the advisory manifest (atomic tmp + os.replace). `extra` merges
    stage-specific provenance into the record (e.g. transcribe's engine/model/wall_s); the reserved
    keys (at/artifact/schema) always win. The stage is done all the same when its record cannot be written."""
    if stage not in _STAGE_ORDER:
        return
    d = _load_manifest(cfg, source_id)
    if sha256:
        d["sha256"] = sha256
    d["source_id"] = source_id
    d["v"] = _MANIFEST_V
    rec = dict(extra) if extra else {}
    rec.update({"at": cfg.host.now().isoformat(), "artifact": artifact, "schema": schema})
    d.setdefault("stages", {})[stage] = rec
    try:
        write_json_atomic(manifest_path(cfg, source_id), d)
    except OSError as e:
        get_logger(cfg)("artifacts", source_id, "unwritable", level="warning", stage_done=stage, err=reason(e))


def _transcript_cache(cfg: Config, source_path: str) -> Path:
    return cfg.agent_io / "transcripts" / f"{Path(source_path).stem}.json"


def transcript_sidecar_path(cfg: Config, source_path: str) -> Path:
    """Public read alias for the transcript JSON sidecar (_transcript_cache)."""
    return _transcript_cache(cfg, source_path)


def manifest_stage_times(cfg: Config, source_id: str) -> dict[str, str]:
    """{stage: at_iso} from the advisory manifest — timestamps only, never status authority."""
    stages = _load_manifest(cfg, source_id)["stages"]
    return {k: v["at"] for k, v in stages.items() if isinstance(v, dict) and v.get("at")}


def disk_stage_flags(cfg: Config, source_id: str, source_path: str) -> dict[str, bool]:
    """On-disk artifact presence for transcribe/signals/framing/keyframes (authoritative over manifest)."""
    done = set(_disk_stages(cfg, source_id, source_path))
    return {
        "transcribe": "transcribe" in done,
        "signals": "signals" in done,
        "framing": "framing" in done,
        "keyframes": "keyframes" in done,
    }


def _signals_sidecar(cfg: Config, source_id: str) -> Path:
    return cfg.agent_io / "signals" / f"{source_id}.json"


def _valid_transcript_json(path: Path) -> bool:
    """True when the sidecar is adoptable. A segments list without ASR quality keys is not:
    _adopt_cached_transcript refuses it, so it must not count as a finished transcribe stage."""
    if not path.exists():
        return False
    try:
        d = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(d, dict) or not isinstance(d.get("segments"), list):
        return False
    try:
        if not _cache_is_quality_complete(d):
            return False
        _finalize_segments(d.get("segments") or [], d.get("language"))
    except (AttributeError, KeyError, TypeError):
        return False
    return True


def _valid_signals_sidecar(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        from fanops.signals import _SIDECAR_V

        d = json.loads(path.read_text())
        return d.get("v") == _SIDECAR_V and isinstance(d.get("peaks"), list)
    except (OSError, json.JSONDecodeError, ImportError):
        return False


def _disk_stages(cfg: Config, source_id: str, source_path: str) -> list[str]:
    """Derive completed stages from on-disk artifacts (authoritative over manifest).

    Later stages do not count unless the transcript sidecar is adoptable. A signals or
    framing file beside a legacy transcript would otherwise resume past transcribe while
    the ledger transcript stays empty."""
    done: list[str] = []
    if not _valid_transcript_json(_transcript_cache(cfg, source_path)):
        return done
    done.append("transcribe")
    if _valid_signals_sidecar(_signals_sidecar(cfg, source_id)):
        done.append("signals")
    if (cfg.agent_io / "framing" / f"{source_id}.detect.json").exists():
        done.append("framing")
    kf = cfg.agent_io / "keyframes" / source_id
    if kf.exists() and any(kf.rglob("*.jpg")):
        done.append("keyframes")
    return done


def infer_resume_stage(cfg: Config, led: Ledger, source_id: str) -> str | None:
    """Return the ledger SourceState.value to resume at from warm artifacts, or None."""
    s = led.sources.get(source_id)
    if s is None:
        return None
    done = _disk_stages(cfg, source_id, s.source_path)
    if not done:
        return None
    last = done[-1]
    return _RESUME_AT.get(last, "transcribed")


def adopt_warm_artifacts(led: Ledger, cfg: Config, source_id: str) -> Ledger:
    """Adopt warm transcript JSON when ledger is stale (catalogued/error, empty transcript)."""
    from fanops.speech_trust import _cache_is_quality_complete, _finalize_segments
    from fanops.transcribe_engine import _adopt_cached_transcript

    s = led.sources.get(source_id)
    if s is None or bool(s.transcript):
        return led
    cached = _transcript_cache(cfg, s.source_path)
    if not cached.exists():
        return led
    if s.state in (SourceState.error, SourceState.moments_empty):
        try:
            data = json.loads(cached.read_text())
            if not _cache_is_quality_complete(data):
                return led
            lang = data.get("language")
            s.transcript = _finalize_segments(data.get("segments", []), lang)
            s.language = lang
            s.meta["transcribed"] = True
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            log = get_logger(cfg)
            log("artifacts", source_id, "unreadable", level="warning", file=cached.name, err=reason(e))
        return led
    if _adopt_cached_transcript(led, source_id, cached, cfg=cfg):
        return led
    return led


def artifact_summary(cfg: Config, source_id: str) -> str | None:
    """Compact manifest summary for status rows, e.g. ``transcribe+signals``."""
    stages = sorted(
        _load_manifest(cfg, source_id).get("stages", {}).keys(),
        key=lambda k: _STAGE_ORDER.index(k) if k in _STAGE_ORDER else 99,
    )
    return "+".join(stages) if stages else None


def is_transient_error(reason: str | None) -> bool:
    """Classify Source/artifact *stage* reasons for auto-resume (MOL-813 leave-it).

    Input is ``Source.error_reason`` (via ``pipeline.reconcile_source_progress``), not
    ``Post.error_reason``. A ``Post.error_kind`` field cannot serve this ladder — different
    model, different prose vocabulary (``toolchain missing`` / ``corrupt gate`` /
    ``attempt 3/3`` / ``stagebusyerror`` never appear on posts). MOL-781's Post typing
    work deliberately excludes this function.

    Hybrid policy (unchanged): auto-resume transient stage errors; stay manual for
    toolchain/corrupt/ceiling. Empty and unmatched reasons fall through to ``True``
    (auto-resume) — deliberate, not a silent-recovery bug.

    Branch order is load-bearing. The real reason
    ``"whisper timed out after 5400s (attempt 3/3)"`` matches both ``"timed out"``
    (transient) and ``"attempt 3/3"`` (non-transient); the ceiling check precedes the
    timeout check so the verdict is non-transient. Do not reorder without updating
    ``tests/test_transcribe_timeout.py``.
    """
    if not reason:
        return True
    r = reason.lower()
    if "toolchain missing" in r or "corrupt gate" in r:
        return False
    if "produced no json" in r or "produced no transcript json" in r:
        return False
    if "deterministic ceiling" in r or "attempt 3/3" in r:
        return False
    if "timeoutexpired" in r or "timed out" in r or "stagebusyerror" in r:
        return True
    if "rolled back" in r:
        return True
    return True
