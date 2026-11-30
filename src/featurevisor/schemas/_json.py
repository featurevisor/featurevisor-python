"""Values as JSON has them, the way the JavaScript package reads them."""

from __future__ import annotations

import dataclasses
import json
import math
from decimal import Decimal
from collections.abc import Mapping, Sequence
from typing import Any

from ..conditions import MISSING

ABSENT = MISSING

# How deep `plain` converts, and `_is_plain` looks.
_MAX_DEPTH = 256


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def to_double(value: Any) -> float:
    """A number as a double. An int too big for one is Infinity, as JavaScript reads it."""
    try:
        return float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def is_finite_number(value: Any) -> bool:
    """A number that is not NaN or infinite. An int that does not fit a double reads as Infinity."""
    return is_number(value) and math.isfinite(to_double(value))


def is_integer(value: Any) -> bool:
    """A finite number with no fraction, so 2.0 is an integer, as in JavaScript."""
    if not is_finite_number(value):
        return False
    return isinstance(value, int) or float(value).is_integer()


def is_primitive(value: Any) -> bool:
    return value is None or isinstance(value, (str, bool)) or is_finite_number(value)


def same(first: Any, second: Any) -> bool:
    """Deep equality of JSON values: lists item by item, objects key by key in any order, numbers as doubles."""
    if first is None or second is None:
        return first is None and second is None
    if isinstance(first, bool) or isinstance(second, bool):
        return isinstance(first, bool) and isinstance(second, bool) and first == second
    if is_number(first) and is_number(second):
        return to_double(first) == to_double(second)
    if isinstance(first, str) and isinstance(second, str):
        return first == second
    if isinstance(first, list) and isinstance(second, list):
        return len(first) == len(second) and all(same(a, b) for a, b in zip(first, second))
    if isinstance(first, dict) and isinstance(second, dict):
        return len(first) == len(second) and all(key in second and same(value, second[key]) for key, value in first.items())
    return False


def kind_of(value: Any) -> str:
    """The kind of a value, as an issue names what it received."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, str):
        return "string"
    if is_number(value):
        number = to_double(value)
        if math.isnan(number):
            return "NaN"
        if math.isinf(number):
            return "Infinity" if number > 0 else "-Infinity"
        return "number"
    return type(value).__name__.lower()


def plain(value: Any, depth: int = 0) -> Any:
    """A value as JSON decodes it: dicts with string keys, lists, strings, numbers,
    booleans and None. Tuples, other sequences and mappings, dataclasses and
    pydantic models are converted, and anything else kept, so an issue names its kind."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if depth > _MAX_DEPTH:
        return value
    if isinstance(value, dict):
        if all(isinstance(key, str) for key in value) and all(_is_plain(item) for item in value.values()):
            return value
        return {str(key): plain(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        if all(_is_plain(item) for item in value):
            return value
        return [plain(item, depth + 1) for item in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return plain(dataclasses.asdict(value), depth + 1)
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return plain(dump(mode="json"), depth + 1)
    if isinstance(value, Mapping):
        return {str(key): plain(item, depth + 1) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [plain(item, depth + 1) for item in value]
    return value


def _is_plain(value: Any) -> bool:
    """Whether a value is JSON as decoded all the way down. It walks with its own stack, so a deep value
    cannot raise RecursionError, reads a container once however often it is shared, and stops looking
    past the depth `plain` stops converting at."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    seen: set[int] = set()
    while stack:
        current, depth = stack.pop()
        if current is None or isinstance(current, (str, bool, int, float)):
            continue
        if isinstance(current, dict):
            if not all(isinstance(key, str) for key in current):
                return False
            children: Any = current.values()
        elif isinstance(current, list):
            children = current
        else:
            return False
        if depth > _MAX_DEPTH or id(current) in seen:
            continue
        seen.add(id(current))
        stack.extend((child, depth + 1) for child in children)
    return True


def number_text(value: Any) -> str:
    """A number as JavaScript writes it: 2 for 2.0, 0.0001, 1e+21."""
    number = to_double(value)
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "Infinity" if number > 0 else "-Infinity"
    if number == 0:
        return "0"
    if isinstance(value, int) and abs(value) < 1e21:
        return str(value)
    magnitude = abs(number)
    if magnitude >= 1e21 or magnitude < 1e-6:
        mantissa, exponent = repr(number).split("e") if "e" in repr(number) else (f"{number:e}".split("e"))
        if mantissa.endswith(".0"):
            mantissa = mantissa[:-2]
        sign = "-" if exponent.startswith("-") else "+"
        return f"{mantissa}e{sign}{int(exponent.lstrip('+-') or '0')}"
    if number.is_integer():
        return str(int(number))
    text = repr(number)
    if "e" in text:
        # Positional digits of the shortest round trip text, as JavaScript writes 0.000012345678901234567.
        text = format(Decimal(text), "f")
    return text


def stringify(value: Any) -> str:
    """JSON text as JavaScript's JSON.stringify writes it, for messages."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if is_number(value):
        return number_text(value) if is_finite_number(value) else "null"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(stringify(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(str(key), ensure_ascii=False) + ":" + stringify(item) for key, item in value.items()) + "}"
    return json.dumps(str(value), ensure_ascii=False)
