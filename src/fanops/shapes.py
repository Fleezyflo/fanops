"""JSON from outside, whose shape nobody promises: a provider's answer. What is not of the asked shape counts as not there."""

from __future__ import annotations

from typing import Any, TypeGuard

type Object = dict[str, Any]


def is_object(v: object) -> TypeGuard[Object]:
    return isinstance(v, dict)


def as_object(v: object) -> Object:
    """This JSON object, or an empty one."""
    return v if is_object(v) else {}


def is_list(v: object) -> TypeGuard[list[Any]]:
    return isinstance(v, list)


def objects(v: object) -> list[Object]:
    """The JSON objects in this list, or none."""
    return [x for x in v if is_object(x)] if is_list(v) else []
