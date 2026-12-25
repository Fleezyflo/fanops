# src/fanops/config_introspect.py — MOL-294: generated config surface from Settings.model_fields
from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from fanops.config import Config
from fanops.secret_provider import SECRET_KEYS
from fanops.settings import STUDIO_SETTABLE, EnvVar, Settings

# Studio-settable via the Go-Live tab (_dual_write) — mirrors docs/CONFIG.md §Set=S. This used to be a
# hand-kept frozenset of fourteen names beside the fourteen Settings fields it named; STUDIO_SETTABLE is
# the same set PROJECTED from those fields' `EnvVar(studio=True)` markers, so the column cannot claim a
# var is operator-settable that the registration never marked (or miss one that it did).
_SECRET_SUFFIX = ("_API_KEY", "_SECRET", "_TOKEN", "_ACCESS_KEY", "_SECRET_ACCESS_KEY", "_PASSWORD")


def _is_secret(name: str) -> bool:
    return any(name.endswith(s) or s in name for s in _SECRET_SUFFIX)


def _display_value(name: str, value: Any) -> str:
    if value is None:
        return "(none)"
    if _is_secret(name) and str(value).strip():
        return "(set)"
    s = str(value)
    return s if s else "(empty)"


def _field_type_name(field) -> str:
    ann = getattr(field, "annotation", None)
    if ann is None:
        return "unknown"
    if getattr(ann, "__origin__", None) is not None:
        args = getattr(ann, "__args__", ())
        if args:
            parts = [getattr(a, "__name__", str(a)) for a in args]
            return f"{getattr(ann.__origin__, '__name__', str(ann.__origin__))}[{' | '.join(parts)}]"
    return getattr(ann, "__name__", str(ann))


def _source(cfg: Config, name: str, kind: str) -> str:
    """Who set the value. What the process started with comes from the shell, or from the plist when launchd started it."""
    if name in SECRET_KEYS and cfg.host.secret(name) is not None:
        return "keychain"
    if name in cfg.env_file:
        return ".env"
    if name in cfg.env:
        return "plist" if kind == "process" else "shell"
    return "default"


def config_rows(cfg: Config) -> list[dict]:
    """One row per setting: name, type, default, value, who set it, and whether the Studio can. A value that does not parse
    comes first, with what is wrong with it."""
    bad: dict[str, str] = {}
    try:
        read = Settings.strict_validate(cfg.env, cfg.host.secret)
    except ValidationError as e:
        bad = {str(err["loc"][0]): err["msg"] for err in e.errors()}
        read = Settings.strict_validate({k: v for k, v in cfg.env.items() if k not in bad}, cfg.host.secret)
    rows: list[dict] = []
    for name, field in Settings.model_fields.items():
        kind = next((m.kind for m in field.metadata if isinstance(m, EnvVar)), "env")
        rows.append(
            {
                "name": name,
                "type": _field_type_name(field),
                "default": _display_value(name, field.get_default(call_default_factory=True)),
                "effective": f"invalid: {bad[name]}" if name in bad else _display_value(name, getattr(read, name)),
                "source": _source(cfg, name, kind),
                "studio": name in STUDIO_SETTABLE,
                "kind": kind,
                "valid": name not in bad,
            }
        )
    return sorted(rows, key=lambda r: r["valid"])


def config_has_validation_errors(cfg: Config) -> bool:
    return not all(r["valid"] for r in config_rows(cfg))


def format_config_report(cfg: Config) -> str:
    rows = config_rows(cfg)
    lines = ["fanops config", f"{'NAME':<36} {'TYPE':<12} {'DEFAULT':<14} {'EFFECTIVE':<14} {'SOURCE':<12} STUDIO"]
    for r in rows:
        studio = "yes" if r["studio"] else "no"
        lines.append(
            f"{r['name']:<36} {r['type']:<12} {r['default']:<14} {r['effective']:<14} {r['source']:<12} {studio}"
        )
    return "\n".join(lines)
