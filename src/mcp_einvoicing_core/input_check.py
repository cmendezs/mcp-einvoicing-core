"""Find unknown or misspelled fields in raw input before model validation.

Pydantic models ignore unknown keys by default, so a misspelled field such as
``line_charges`` disappears without an error. ``find_unknown_fields`` walks the
raw input along the model's fields and reports every key no field accepts.
It changes no model configuration.
"""

from __future__ import annotations

import difflib
import types
from typing import Annotated, Any, Union, get_args, get_origin

from pydantic import AliasChoices, AliasPath, BaseModel, RootModel
from pydantic.fields import FieldInfo

__all__ = ["UnknownField", "find_unknown_fields"]


class UnknownField(BaseModel):
    """An input key that the model does not accept."""

    path: str
    suggestion: str | None = None

    def __str__(self) -> str:
        hint = f" (did you mean {self.suggestion!r}?)" if self.suggestion else ""
        return f"{self.path}{hint}"


def find_unknown_fields(model: type[BaseModel], data: Any) -> list[UnknownField]:
    """Return the keys of *data*, at any depth, that *model* does not accept.

    Models configured with ``extra="allow"`` accept any key at their own level.
    Keys that a ``mode="before"`` validator renames are not known here and are
    reported.

    Args:
        model: The model the input will be validated against.
        data: The raw input, usually a dict decoded from JSON.

    Returns:
        One entry per unknown key, with its dotted path such as
        ``line_items[0].line_charges``.
    """
    return _walk(model, data, "")


def _aliases(field: FieldInfo) -> list[str]:
    alias = field.validation_alias or field.alias
    if alias is None:
        return []
    choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
    return [str(c.path[0]) if isinstance(c, AliasPath) else c for c in choices]


def _accepted(model: type[BaseModel]) -> dict[str, Any]:
    """Map every accepted input key of *model* to the annotation of its value."""
    by_name = model.model_config.get("populate_by_name") or model.model_config.get(
        "validate_by_name"
    )
    accepted: dict[str, Any] = {name: Any for name in model.model_computed_fields}
    for name, field in model.model_fields.items():
        aliases = _aliases(field)
        for alias in aliases:
            accepted[alias] = field.annotation
        if not aliases or by_name:
            accepted[name] = field.annotation
    return accepted


def _walk(annotation: Any, value: Any, path: str) -> list[UnknownField]:
    origin = get_origin(annotation)
    if origin is Annotated:
        return _walk(get_args(annotation)[0], value, path)
    if origin in (Union, types.UnionType):
        # Report against the member that fits the input best.
        results = [
            _walk(member, value, path)
            for member in get_args(annotation)
            if member is not type(None) and _fits(member, value)
        ]
        return min(results, key=len, default=[])
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if issubclass(annotation, RootModel):
            return _walk(annotation.model_fields["root"].annotation, value, path)
        return _walk_model(annotation, value, path) if isinstance(value, dict) else []
    args = get_args(annotation)
    if not args:
        return []
    if isinstance(value, dict) and len(args) == 2:
        return [f for k, v in value.items() for f in _walk(args[1], v, f"{path}[{k!r}]")]
    if isinstance(value, list | tuple):
        fixed = origin is tuple and Ellipsis not in args
        return [
            finding
            for index, item in enumerate(value)
            for finding in _walk(
                args[min(index, len(args) - 1)] if fixed else args[0], item, f"{path}[{index}]"
            )
        ]
    return []


def _fits(annotation: Any, value: Any) -> bool:
    """Whether a union member can hold a value of this shape."""
    base = get_origin(annotation) or annotation
    if base is Annotated:
        return _fits(get_args(annotation)[0], value)
    if not isinstance(base, type):
        return True
    if isinstance(value, dict):
        return issubclass(base, BaseModel | dict)
    if isinstance(value, list | tuple):
        return issubclass(base, list | tuple | set | frozenset)
    return True


def _walk_model(model: type[BaseModel], data: dict[Any, Any], path: str) -> list[UnknownField]:
    accepted = _accepted(model)
    allow = model.model_config.get("extra") == "allow"
    findings: list[UnknownField] = []
    for key, value in data.items():
        where = f"{path}.{key}" if path else str(key)
        if key in accepted:
            findings.extend(_walk(accepted[key], value, where))
        elif not allow:
            close = difflib.get_close_matches(str(key), list(accepted), n=1)
            findings.append(UnknownField(path=where, suggestion=close[0] if close else None))
    return findings
