"""Values as JSON has them, the way the JavaScript package reads them."""

from __future__ import annotations

import dataclasses
import json
import math
from decimal import Decimal
from collections.abc import Mapping, Sequence
from typing import Any

from ..conditions import MISSING, WHITE_SPACE

ABSENT = MISSING

# How deep a value is followed where the schema does not say how far it goes.
MAX_VALUE_DEPTH = 1024

_SCALARS = frozenset((str, int, float, bool, type(None)))
_TEXT = frozenset((str,))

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


_SAFE = 9007199254740992


def is_finite_number(value: Any) -> bool:
    """A number that is not NaN or infinite. An int that does not fit a double reads as Infinity."""
    kind = type(value)
    if kind is int:
        if -_SAFE <= value <= _SAFE:
            return True
    elif kind is float:
        return value - value == 0
    return is_number(value) and math.isfinite(to_double(value))


def is_integer(value: Any) -> bool:
    """A finite number with no fraction, so 2.0 is an integer, as in JavaScript."""
    kind = type(value)
    if kind is int:
        if -_SAFE <= value <= _SAFE:
            return True
    elif kind is float:
        return value.is_integer()
    if not is_finite_number(value):
        return False
    return isinstance(value, int) or float(value).is_integer()


def is_primitive(value: Any) -> bool:
    return value is None or isinstance(value, (str, bool)) or is_finite_number(value)


def _same_scalar(first: Any, second: Any) -> bool:
    if first is None or second is None:
        return first is None and second is None
    if isinstance(first, bool) or isinstance(second, bool):
        return isinstance(first, bool) and isinstance(second, bool) and first == second
    if is_number(first) and is_number(second):
        return to_double(first) == to_double(second)
    return isinstance(first, str) and isinstance(second, str) and first == second


def same(first: Any, second: Any) -> bool:
    """Deep equality of JSON values: lists item by item, objects key by key in any order, numbers as doubles.
    Two values nested deeper than MAX_VALUE_DEPTH are the same, so a hostile one cannot run the stack out."""
    # Two strings, the common case, are decided at once.
    if type(first) is str and type(second) is str:
        return first == second
    first_container = isinstance(first, (list, dict))
    if not first_container and not isinstance(second, (list, dict)):
        return _same_scalar(first, second)
    if not first_container:
        return False
    stack = [(first, second, 0)]
    while stack:
        one, other, depth = stack.pop()
        if isinstance(one, list):
            if not isinstance(other, list) or len(one) != len(other):
                return False
            pairs: Any = zip(one, other)
        elif isinstance(one, dict):
            if not isinstance(other, dict) or len(one) != len(other):
                return False
            if any(key not in other for key in one):
                return False
            pairs = ((value, other[key]) for key, value in one.items())
        else:
            if isinstance(other, (list, dict)) or not _same_scalar(one, other):
                return False
            continue
        if depth < MAX_VALUE_DEPTH:
            stack.extend((a, b, depth + 1) for a, b in pairs)
    return True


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
    kind = type(value)
    if kind in _SCALARS:
        return value
    if kind is dict and _TEXT.issuperset(map(type, value)) and _SCALARS.issuperset(map(type, value.values())):
        # The common value, a map of text keys to text, numbers, booleans and nulls, is judged in C.
        return value
    if kind is list and _SCALARS.issuperset(map(type, value)):
        return value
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
        # Its fields one by one, since asdict walks as deep as the value goes.
        return {field.name: plain(getattr(value, field.name), depth + 1) for field in dataclasses.fields(value)}
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return plain(dump(mode="json"), depth + 1)
    if isinstance(value, Mapping):
        return {str(key): plain(item, depth + 1) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [plain(item, depth + 1) for item in value]
    return value


def _is_plain(value: Any) -> bool:
    """Whether a value is JSON as decoded all the way down. It walks a level at a time with no stack of its
    own to run out, reads a container once however often it is shared, and stops looking past the depth
    `plain` stops converting at."""
    kind = type(value)
    if kind in _SCALARS:
        return True
    if kind is dict and _TEXT.issuperset(map(type, value)) and _SCALARS.issuperset(map(type, value.values())):
        return True
    seen: set[int] = set()
    level: list[Any] = [value]
    depth = 0
    while level:
        following: list[Any] = []
        for current in level:
            kind = type(current)
            if kind in _SCALARS:
                continue
            if kind is dict:
                for key in current:
                    if type(key) is not str:
                        return False
                children: Any = current.values()
            elif kind is list:
                children = current
            elif isinstance(current, (str, bool, int, float)):
                continue
            elif isinstance(current, dict):
                if not all(isinstance(key, str) for key in current):
                    return False
                children = current.values()
            elif isinstance(current, list):
                children = current
            else:
                return False
            if depth > _MAX_DEPTH or id(current) in seen:
                continue
            seen.add(id(current))
            following.extend(children)
        level = following
        depth += 1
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
    magnitude = abs(number)
    if magnitude >= 1e21 or magnitude < 1e-6:
        mantissa, exponent = repr(number).split("e") if "e" in repr(number) else (f"{number:e}".split("e"))
        if mantissa.endswith(".0"):
            mantissa = mantissa[:-2]
        sign = "-" if exponent.startswith("-") else "+"
        return f"{mantissa}e{sign}{int(exponent.lstrip('+-') or '0')}"
    if number.is_integer():
        # Past 2^53 the shortest digits that name the double, then zeros, as JavaScript writes it.
        return str(int(number)) if magnitude < 2.0**53 else format(Decimal(repr(number)), "f").removesuffix(".0")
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


def trimmed(text: str) -> str:
    return text.strip(WHITE_SPACE)


def truthy(value: Any) -> bool:
    """JavaScript's truth of a value: an empty map or list is true, as an absent one is not."""
    if value is ABSENT or value is None:
        return False
    return True if isinstance(value, (dict, list)) else bool(value)


def is_same(first: Any, second: Any) -> bool:
    """Whether a value read is the value given: the same container, or an equal scalar of the same type."""
    if first is second:
        return True
    if isinstance(first, (dict, list)) or type(first) is not type(second):
        return False
    return first == second or (first != first and second != second)


def is_held(given: Any, held: Any) -> bool:
    """Whether what is held is what was given, as JavaScript's Object.is tells: the same object, or the same
    text or number, so one can stand in for the other."""
    if given is held:
        return True
    kind = type(given)
    if kind is not type(held) or kind not in (str, int, float):
        return False
    if kind is float:
        return math.copysign(1, given) == math.copysign(1, held) and (given == held or (given != given and held != held))
    return given == held


def key_of(value: Any) -> Any:
    """What names a value in a cache: a container by where it lives, any other value by itself."""
    return id(value) if isinstance(value, (dict, list)) else (type(value), value)


def text_of(value: Any) -> str:
    """A value as text that two values share when `same` calls them the same, so a repeat in a long list is
    found in one pass over it. A value nested deeper than MAX_VALUE_DEPTH reads alike, so a hostile one cannot
    run the stack out, and the walk keeps its own."""
    parts: list[str] = []
    stack: list[Any] = [(value, 0)]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            parts.append(item)
            continue
        current, depth = item
        if depth > MAX_VALUE_DEPTH:
            parts.append("\u2026")
        elif isinstance(current, list):
            parts.append("[")
            stack.append("]")
            for index in range(len(current) - 1, -1, -1):
                stack.append((current[index], depth + 1))
                if index:
                    stack.append(",")
        elif isinstance(current, dict):
            parts.append("{")
            stack.append("}")
            keys = sorted(current)
            for index in range(len(keys) - 1, -1, -1):
                stack.append((current[keys[index]], depth + 1))
                stack.append(json.dumps(keys[index], ensure_ascii=False) + ":")
                if index:
                    stack.append(",")
        elif isinstance(current, str):
            parts.append(json.dumps(current, ensure_ascii=False))
        elif isinstance(current, bool):
            parts.append("true" if current else "false")
        elif current is None:
            parts.append("null")
        elif is_number(current):
            parts.append(number_text(to_double(current)))
        else:
            parts.append(repr(current))
    return "".join(parts)
