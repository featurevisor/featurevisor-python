from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass
from typing import Any, Callable

from .compare_versions import compare_versions
from .types import AttributeValue, Context

MISSING = object()
PORTABLE_TIMESTAMP = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]{1,9}))?(?:Z|([+-])([0-9]{2}):([0-9]{2}))$")
MIN_PORTABLE_DATE = dt.datetime(1, 1, 1, tzinfo=dt.timezone.utc)
MAX_PORTABLE_DATE = dt.datetime(9999, 12, 31, 23, 59, 59, 999000, tzinfo=dt.timezone.utc)


# White space as JavaScript's trim and \s read it, which no host's own strip does alike: U+FEFF counts, and
# U+0085 and U+001C to U+001F do not.
WHITE_SPACE = ("\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
               "\u2028\u2029\u202f\u205f\u3000\ufeff")


def is_conditions_text(text: str) -> bool:
    """Whether text holds conditions as JSON, rather than a segment key: it starts with an object, a list or a
    string, white space apart."""
    return text.lstrip(WHITE_SPACE)[:1] in ("{", "[", '"')


_PORTABLE_SPACES = "\\t\\n\\x0b\\f\\r \\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff"
_PORTABLE_NOT_SPACES = ("\\x00-\\x08\\x0e-\\x1f\\x21-\\x9f\\xa1-\\u167f\\u1681-\\u1fff\\u200b-\\u2027\\u202a-\\u202e"
                        "\\u2030-\\u205e\\u2060-\\u2fff\\u3001-\\ufefe\\uff00-\\U0010ffff")


def normalize_portable_regex(pattern: str, flags: str = "") -> str:
    """A portable pattern in Python's syntax, meaning what it means in JavaScript with the same flags.

    \\d and \\w are ASCII, \\s is JavaScript's whitespace, a dot refuses only
    JavaScript's line terminators, and without m a $ matches at the very end,
    never before a final line break as Python's does.
    """
    multiline = "m" in flags
    dot_all = "s" in flags
    inside = {
        "d": "0-9", "D": r"\x00-\x2F\x3A-\U0010FFFF",
        "w": "A-Za-z0-9_", "W": r"\x00-\x2F\x3A-\x40\x5B-\x5E\x60\x7B-\U0010FFFF",
        "s": _PORTABLE_SPACES, "S": _PORTABLE_NOT_SPACES,
    }
    outside = {
        "d": "[0-9]", "D": "[^0-9]", "w": "(?-i:[A-Za-z0-9_])", "W": "(?-i:[^A-Za-z0-9_])",
        "s": f"[{_PORTABLE_SPACES}]", "S": f"[^{_PORTABLE_SPACES}]",
    }
    result: list[str] = []
    in_class = False
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\" and index + 1 < len(pattern):
            escaped = pattern[index + 1]
            result.append((inside if in_class else outside).get(escaped, pattern[index:index + 2]))
            index += 2
            continue
        if in_class:
            if char == "]":
                in_class = False
        elif char == "[":
            in_class = True
        elif char == "$" and not multiline:
            result.append("\\Z")
            index += 1
            continue
        elif char == "." and not dot_all:
            result.append("[^\\n\\r\\u2028\\u2029]")
            index += 1
            continue
        result.append(char)
        index += 1
    return "".join(result)


@dataclass(frozen=True, slots=True)
class _PreparedCondition:
    source: dict[str, Any]
    attribute: str | None
    path: tuple[str, ...] | None
    operator: Any
    value: Any
    regex_flags: Any
    # Two attributes compared: the left one and what valueFrom reads, each with its
    # dotted parts, or _ELSEWHERE for anything only the instance reads, such as a
    # variable. Such a comparison leaves attribute None, which matching tests first
    # anyway, so a comparison with a literal pays nothing for valueFrom.
    reads: Any = None


_ELSEWHERE = object()


def _reads_attribute(source: Any) -> bool:
    """Whether a valueFrom reads an attribute, which needs only the context."""
    return isinstance(source, dict) and isinstance(source.get("attribute"), str)


def _prepare_reads(attribute: Any, source: Any) -> Any:
    """What a comparison of two reads prepares: both attributes with their dotted parts,
    _ELSEWHERE when valueFrom reads more than the context, or None when the left side
    is not named by text, which never matches."""
    if not isinstance(attribute, str):
        return None
    if not _reads_attribute(source):
        return _ELSEWHERE
    read = source["attribute"]
    return (attribute, tuple(attribute.split(".")) if "." in attribute else None,
            read, tuple(read.split(".")) if "." in read else None)


@dataclass(frozen=True, slots=True)
class _PreparedConditionGroup:
    operator: str
    items: tuple[Any, ...]


def prepare_conditions(conditions: Any) -> Any:
    """Prepare private parsed syntax without caching a context decision."""
    if isinstance(conditions, list):
        return _PreparedConditionGroup("and", tuple(prepare_conditions(item) for item in conditions))
    if not isinstance(conditions, dict):
        return conditions
    if "attribute" in conditions:
        attribute = conditions.get("attribute")
        if "valueFrom" in conditions:
            return _PreparedCondition(
                conditions, None, None, conditions.get("operator"), None, "",
                _prepare_reads(attribute, conditions["valueFrom"]),
            )
        return _PreparedCondition(
            conditions,
            attribute if isinstance(attribute, str) else None,
            tuple(attribute.split(".")) if isinstance(attribute, str) and "." in attribute else None,
            conditions.get("operator"),
            conditions.get("value"),
            conditions.get("regexFlags", ""),
        )
    for operator in ("and", "or", "not"):
        items = conditions.get(operator)
        if isinstance(items, list):
            return _PreparedConditionGroup(operator, tuple(prepare_conditions(item) for item in items))
    return conditions


def _binary64(number: int | float) -> float:
    """A number as JavaScript reads it, a double, so integers above 2^53 compare as JavaScript compares them."""
    try:
        return float(number)
    except OverflowError:
        return math.inf if number > 0 else -math.inf


def _strict_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return _binary64(left) == _binary64(right)
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    return False


def get_value_from_context(obj: Context, path: str) -> AttributeValue:
    if "." not in path:
        return obj.get(path, MISSING)
    current: Any = obj
    for part in path.split("."):
        if not isinstance(current, dict):
            return MISSING
        current = current.get(part, MISSING)
        if current is MISSING:
            return MISSING
    return current


def _to_datetime(value: Any, dates: bool = False) -> dt.datetime | None:
    """A portable timestamp. With dates, as before and after read both sides, a date alone
    such as 2026-12-24 is midnight UTC of that day."""
    if isinstance(value, dt.datetime):
        try:
            native_offset = value.utcoffset()
        except (OverflowError, ValueError, TypeError):
            return None
        if native_offset is None or abs(native_offset) > dt.timedelta(hours=14):
            return None
        parsed = value
    elif isinstance(value, str) and (
        parts := PORTABLE_TIMESTAMP.fullmatch(f"{value}T00:00:00Z" if dates and len(value) == 10 else value)
    ):
        year, month, day, hour, minute, second, fraction, sign, offset_hours, offset_minutes = parts.groups()
        offset = dt.timedelta()
        if sign is not None:
            if int(offset_hours) > 14 or int(offset_minutes) > 59 or (offset_hours == "14" and offset_minutes != "00"):
                return None
            offset = dt.timedelta(hours=int(offset_hours), minutes=int(offset_minutes)) * (-1 if sign == "-" else 1)
        # The constructor rejects hour 24, leap seconds and impossible dates on every Python
        # version. fromisoformat does not: 3.10 rejects most fractions and 3.14 accepts 24:00.
        try:
            parsed = dt.datetime(int(year), int(month), int(day), int(hour), int(minute), int(second),
                                 int((fraction or "")[:6].ljust(6, "0")), tzinfo=dt.timezone(offset))
        except ValueError:
            return None
    else:
        return None
    try:
        utc = parsed.astimezone(dt.timezone.utc)
        utc = utc.replace(microsecond=(utc.microsecond // 1000) * 1000)
    except (OverflowError, ValueError):
        return None
    return utc if MIN_PORTABLE_DATE <= utc <= MAX_PORTABLE_DATE else None


def condition_is_matched(condition: dict[str, Any], context: Context, get_regex: Callable[[str, str], re.Pattern[str]]) -> bool:
    attribute = condition.get("attribute")
    if not isinstance(attribute, str):
        return False
    value = get_value_from_context(context, attribute)
    if "valueFrom" not in condition:
        return value_is_matched(value, condition, get_regex)
    # Two attributes compared. Only an attribute is read from the context alone.
    source = condition["valueFrom"]
    if not _reads_attribute(source):
        return False
    return _reads_are_matched(value, get_value_from_context(context, source["attribute"]), condition.get("operator"))


def _read_context(context: Context, attribute: str, path: tuple[str, ...] | None) -> Any:
    """An attribute from the context, one walk telling missing from null."""
    if path is None:
        return context.get(attribute, MISSING)
    value: Any = context
    for part in path:
        if not isinstance(value, dict):
            return MISSING
        value = value.get(part, MISSING)
        if value is MISSING:
            return MISSING
    return value


def prepared_condition_is_matched(
    condition: _PreparedCondition,
    context: Context,
    get_regex: Callable[[str, str], re.Pattern[str]],
) -> bool:
    if condition.attribute is None:
        # Two attributes compared, or an attribute not named by text, which never matches.
        reads = condition.reads
        if reads is None or reads is _ELSEWHERE:
            return False
        return _reads_are_matched(
            _read_context(context, reads[0], reads[1]), _read_context(context, reads[2], reads[3]), condition.operator,
        )
    # Read inline, as this runs for every attribute comparison of a cached evaluation.
    context_value: Any
    if condition.path is None:
        context_value = context.get(condition.attribute, MISSING)
    else:
        context_value = context
        for part in condition.path:
            if not isinstance(context_value, dict):
                context_value = MISSING
                break
            context_value = context_value.get(part, MISSING)
            if context_value is MISSING:
                break
    return _value_is_matched(
        context_value,
        condition.operator,
        condition.value,
        condition.regex_flags,
        get_regex,
    )


# Operators that match when only the other side of a comparison is missing.
_NEGATIVES = frozenset(("notEquals", "notIn", "notIncludes", "notIncludesAny", "notContains", "semverNotEquals"))
# Patterns, which never read their pattern, and operators that take no value, which never compare with a read.
_NO_READ = frozenset(("matches", "notMatches", "exists", "notExists", "isNull", "notNull", "empty", "notEmpty"))


def _no_pattern(pattern: str, flags: str) -> re.Pattern[str]:
    """What _value_is_matched takes to compile a pattern, for two reads, which never read one."""
    raise ValueError("a pattern is never read")


def _reads_are_matched(value: Any, other: Any, operator: Any) -> bool:
    """Compares two reads, the left side and what valueFrom reads. A missing side
    follows one safe rule: no operator matches a missing left side, and with only
    the other side missing, each negative operator matches as the complement of its
    positive one. Patterns are never read, and operators that take no value never
    compare with a read."""
    if value is MISSING or not isinstance(operator, str) or operator in _NO_READ:
        return False
    if other is MISSING:
        return operator in _NEGATIVES
    return _value_is_matched(value, operator, other, "", _no_pattern)


def value_is_matched(
    context_value: Any,
    condition: dict[str, Any],
    get_regex: Callable[[str, str], re.Pattern[str]],
) -> bool:
    return _value_is_matched(
        context_value,
        condition.get("operator"),
        condition.get("value"),
        condition.get("regexFlags", ""),
        get_regex,
    )


def _value_or_nothing_is_matched(
    actual: Any,
    operator: Any,
    value: Any,
    regex_flags: Any,
    get_regex: Callable[[str, str], re.Pattern[str]],
) -> bool:
    """A package's read compared with a value that may be MISSING, as JavaScript compares
    with undefined: equals matches only an absent read, notEquals only a present one, null
    included, and every other operator finds nothing to compare with."""
    if value is MISSING:
        if operator == "equals":
            return actual is MISSING
        if operator == "notEquals":
            return actual is not MISSING
    return _value_is_matched(actual, operator, value, regex_flags, get_regex)


def _value_is_matched(
    context_value: Any,
    operator: Any,
    value: Any,
    regex_flags: Any,
    get_regex: Callable[[str, str], re.Pattern[str]],
) -> bool:

    if operator == "isNull":
        return context_value is None
    if operator == "notNull":
        return context_value is not MISSING and context_value is not None
    if operator in {"empty", "notEmpty"}:
        if context_value is MISSING or context_value is None:
            return False
        if not isinstance(context_value, (str, list, dict)):
            return False
        return len(context_value) == 0 if operator == "empty" else len(context_value) > 0

    if operator == "equals":
        return _strict_equal(context_value, value)
    if operator == "notEquals":
        return not _strict_equal(context_value, value)
    if operator in {"before", "after"}:
        date_in_context = _to_datetime(context_value, True)
        date_in_condition = _to_datetime(value, True)
        if date_in_context is None or date_in_condition is None:
            return False
        return date_in_context < date_in_condition if operator == "before" else date_in_context > date_in_condition
    if isinstance(value, list) and (
        isinstance(context_value, str)
        or (isinstance(context_value, (int, float)) and not isinstance(context_value, bool))
        or context_value is None
    ):
        if operator == "in":
            return any(_strict_equal(context_value, candidate) for candidate in value)
        if operator == "notIn":
            return not any(_strict_equal(context_value, candidate) for candidate in value)
    if isinstance(context_value, str) and isinstance(value, str):
        if operator == "contains":
            return value in context_value
        if operator == "notContains":
            return value not in context_value
        if operator == "startsWith":
            return context_value.startswith(value)
        if operator == "endsWith":
            return context_value.endswith(value)
        if operator == "semverEquals":
            return compare_versions(context_value, value) == 0
        if operator == "semverNotEquals":
            return compare_versions(context_value, value) != 0
        if operator == "semverGreaterThan":
            return compare_versions(context_value, value) == 1
        if operator == "semverGreaterThanOrEquals":
            return compare_versions(context_value, value) >= 0
        if operator == "semverLessThan":
            return compare_versions(context_value, value) == -1
        if operator == "semverLessThanOrEquals":
            return compare_versions(context_value, value) <= 0
        if operator == "matches":
            return bool(get_regex(value, regex_flags).search(context_value))
        if operator == "notMatches":
            return not get_regex(value, regex_flags).search(context_value)
    if not isinstance(context_value, bool) and not isinstance(value, bool) and isinstance(context_value, (int, float)) and isinstance(value, (int, float)):
        left, right = _binary64(context_value), _binary64(value)
        if operator == "greaterThan":
            return left > right
        if operator == "greaterThanOrEquals":
            return left >= right
        if operator == "lessThan":
            return left < right
        if operator == "lessThanOrEquals":
            return left <= right
    if operator == "exists":
        return context_value is not MISSING
    if operator == "notExists":
        return context_value is MISSING
    if operator in {"includesAny", "notIncludesAny"}:
        if not isinstance(context_value, list) or not isinstance(value, list):
            return False
        if not all(candidate is None or isinstance(candidate, (str, int, float, bool)) for candidate in value):
            return False
        matched = any(_strict_equal(candidate, actual) for candidate in value for actual in context_value)
        return matched if operator == "includesAny" else not matched
    if isinstance(context_value, list) and (isinstance(value, (str, int, float, bool)) or value is None):
        if operator == "includes":
            return any(_strict_equal(value, candidate) for candidate in context_value)
        if operator == "notIncludes":
            return not any(_strict_equal(value, candidate) for candidate in context_value)
    return False


def get_portable_timestamp(value: Any) -> dt.datetime | None:
    """A portable timestamp, as before, after and a schema's format "date-time" read
    it, to the millisecond, or None: years 0001 to 9999, offsets up to 14 hours,
    and fractions up to nine digits."""
    return _to_datetime(value)
