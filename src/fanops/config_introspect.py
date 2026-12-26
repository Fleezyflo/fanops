"""The settings as a table: `fanops config` shows what each one is and who set it, docs/CONFIG.md what each one does."""

from __future__ import annotations

from typing import NamedTuple, cast

from annotated_types import Ge
from pydantic import ValidationError

from fanops.config import Config
from fanops.settings import KEYCHAIN, SECRETS, Settings


class ConfigRow(NamedTuple):
    name: str
    value: str
    source: str  # who set it: keychain, .env, the environment the process was started with, or nobody (default)
    default: str
    refused: bool


def _shown(name: str, value: object) -> str:
    """A value as it is written in `.env`; of a secret only whether there is one."""
    if value in ("", ()):
        return "(none)"
    if name in SECRETS:
        return "(set)"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, tuple):
        parts = cast("tuple[object, ...]", value)
        return ",".join(f"{part:g}" if isinstance(part, float) else str(part) for part in parts)
    return str(value)


def _source(cfg: Config, name: str) -> str:
    if name in KEYCHAIN and cfg.host.secret(name) is not None:
        return "keychain"
    if name in cfg.env_file:
        return ".env"
    return "environment" if name in cfg.env else "default"


def config_rows(cfg: Config) -> list[ConfigRow]:
    """One row per setting. A value that is refused comes first, with what is wrong with it."""
    given, wrong = cfg.given(), {}
    try:
        read = Settings.model_validate(given)
    except ValidationError as e:
        wrong = {str(err["loc"][0]): err["msg"] for err in e.errors()}
        read = Settings.model_validate({name: said for name, said in given.items() if name not in wrong})
    rows = [
        ConfigRow(
            name,
            f"refused: {wrong[name]}" if name in wrong else _shown(name, getattr(read, name)),
            _source(cfg, name),
            _shown(name, field.default),
            name in wrong,
        )
        for name, field in Settings.model_fields.items()
    ]
    return sorted(rows, key=lambda row: not row.refused)


def format_config_report(rows: list[ConfigRow]) -> str:
    lines = [f"{'NAME':<38} {'VALUE':<32} {'FROM':<12} DEFAULT"]
    lines += [f"{row.name:<38} {row.value:<32} {row.source:<12} {row.default}" for row in rows]
    return "\n".join(lines)


def settings_table() -> str:
    """The table in docs/CONFIG.md, as `fanops config --table` prints it."""
    lines = ["| Name | Type | Default | What it does |", "|---|---|---|---|"]
    for name, field in Settings.model_fields.items():
        kind = field.annotation.__name__ if isinstance(field.annotation, type) else str(field.annotation)
        least = "".join(f" ≥ {limit.ge}" for limit in field.metadata if isinstance(limit, Ge))
        does = " ".join((field.description or "").split())
        lines.append(f"| `{name}` | {kind}{least} | {_shown(name, field.default)} | {does} |")
    return "\n".join(lines)
