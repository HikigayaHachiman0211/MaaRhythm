"""Stdlib-only JSON serialization and validation helpers for mobile/desktop portability."""

from __future__ import annotations

import json
from dataclasses import fields, is_dataclass
from enum import Enum
from typing import Any


def _to_json_value(val: Any) -> Any:
    if isinstance(val, Enum):
        return val.value
    if hasattr(val, "to_dict") and callable(val.to_dict):
        return val.to_dict()
    if is_dataclass(val) and not isinstance(val, type):
        return {f.name: _to_json_value(getattr(val, f.name)) for f in fields(val)}
    if isinstance(val, tuple):
        return [_to_json_value(v) for v in val]
    if isinstance(val, list):
        return [_to_json_value(v) for v in val]
    if isinstance(val, dict):
        return {str(k): _to_json_value(v) for k, v in val.items()}
    return val


class JsonModelMixin:
    """Lightweight Pydantic-free JSON serialization mixin for @dataclass models."""

    def to_dict(self) -> dict[str, Any]:
        """Serialize dataclass fields recursively to JSON-compatible dict."""
        if not is_dataclass(self):
            raise TypeError(f"{type(self).__name__} must be a dataclass")
        return {f.name: _to_json_value(getattr(self, f.name)) for f in fields(self)}

    def to_json(self, indent: int = 2) -> str:
        """Serialize dataclass to UTF-8 JSON string."""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def model_dump(self) -> dict[str, Any]:
        """Compatibility alias returning dict representation."""
        return self.to_dict()

    def model_dump_json(self, indent: int = 2) -> str:
        """Compatibility alias returning formatted JSON string."""
        return self.to_json(indent=indent)


def require_non_empty(value: str, name: str) -> str:
    if not value or not value.strip():
        raise ValueError(f"{name} must not be empty")
    return value


def require_ge(value: float, bound: float, name: str) -> float:
    if value < bound:
        raise ValueError(f"{name} must be >= {bound}, got {value}")
    return value


def require_gt(value: float, bound: float, name: str) -> float:
    if value <= bound:
        raise ValueError(f"{name} must be > {bound}, got {value}")
    return value


def require_range(
    value: float,
    low: float,
    high: float,
    name: str,
    *,
    low_inclusive: bool = True,
    high_inclusive: bool = True,
) -> float:
    too_low = value < low if low_inclusive else value <= low
    too_high = value > high if high_inclusive else value >= high
    if too_low or too_high:
        lb = "[" if low_inclusive else "("
        rb = "]" if high_inclusive else ")"
        raise ValueError(f"{name} must be in {lb}{low}, {high}{rb}, got {value}")
    return value
