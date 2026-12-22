"""Limits and choices read from an attribute, a variable or a table, when a schema validates, rather than held."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from ._json import ABSENT, is_finite_number, is_integer, is_number, number_text, stringify

Reader = Callable[[dict[str, Any]], Any]
"""Reads an attribute, a global variable or a feature's variable in the schema's evaluation, as a condition's
valueFrom does. It answers ABSENT for one with no value."""

# The keywords whose value a schema can read when it validates, rather than hold.
READ_KEYWORDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength",
                 "minItems", "maxItems", "enum")
# Those that hold a number and cannot read one, or text, in this release.
_FIXED_KEYWORDS = ("multipleOf", "pattern", "uniqueItems", "type")
_SOURCE_KEYS = ("attribute", "variable", "feature", "path", "lookup", "key", "ifMissing")
# What a source outside the schema is named by.
_SOURCE_FIELDS = ("attribute", "variable", "feature", "path")


@dataclass
class Problem:
    """Why a read gave no value a keyword can use."""

    code: str
    keyword: str
    read: str


@dataclass
class ResolvedKeywords:
    """A node's keywords with every read replaced by its value."""

    rules: dict[str, Any]
    problem: Problem | None = None
    skipped: list[tuple[str, str]] = field(default_factory=list)
    """What ifMissing skip left out, each by its keyword and what it read."""


def read_keywords(node: dict[str, Any]) -> list[str]:
    """The keywords of a node that read their value, since no keyword that can be one holds a map otherwise."""
    return [keyword for keyword in READ_KEYWORDS if isinstance(node.get(keyword), dict)]


def is_default_read(node: dict[str, Any]) -> bool:
    """Whether an annotation's default is a read: a map that names one, on a field that is no object."""
    annotations = node.get("annotations")
    value = annotations.get("default") if isinstance(annotations, dict) else None
    return (isinstance(value, dict) and node.get("type") != "object"
            and all(key in _SOURCE_KEYS for key in value)
            and any(key in value for key in ("attribute", "variable", "lookup")))


def _unsupported_part(part: Any, own: str) -> str | None:
    """What a lookup's table or key holds that this release does not know, or None: a source, or the one
    thing only it can be, a table or an input."""
    if not isinstance(part, dict):
        return ""
    unknown = [key for key in part if key != own and key not in _SOURCE_FIELDS]
    if unknown:
        return f".{unknown[0]}"
    return None if any(key in part for key in ("attribute", "variable", own)) else ""


def unsupported_read(node: dict[str, Any]) -> str | None:
    """The part of a node's reads this release does not know, as a keyword's path, such as maximum.sum, or
    None. A source, or a way to treat a missing one, from a newer release fails closed, as a newer keyword does."""
    for keyword in _FIXED_KEYWORDS:
        if isinstance(node.get(keyword), dict):
            return keyword
    for keyword in read_keywords(node):
        source = node[keyword]
        unknown = [key for key in source if key not in _SOURCE_KEYS]
        if unknown:
            return f"{keyword}.{unknown[0]}"
        if "lookup" in source:
            table = _unsupported_part(source["lookup"], "table")
            if table is not None:
                return f"{keyword}.lookup{table}"
            key = _unsupported_part(source.get("key"), "input")
            if key is not None:
                return f"{keyword}.key{key}"
        elif "attribute" not in source and "variable" not in source:
            return keyword
        if_missing = source.get("ifMissing", ABSENT)
        if (if_missing is not ABSENT and if_missing != "fail" and if_missing != "skip"
                and not (isinstance(if_missing, dict) and "value" in if_missing)):
            return f"{keyword}.ifMissing"
    return None


def read_input(value: Any, path: str) -> Any:
    """The value at a dot path inside a value, through own keys only, for input leaves, or ABSENT."""
    current = value
    for part in path.split("."):
        if isinstance(current, dict):
            if part not in current:
                return ABSENT
            current = current[part]
        elif isinstance(current, list):
            # A list's own keys are its indexes and its length, as JavaScript reads items.0.name.
            if part == "length":
                current = len(current)
            elif part.isdigit() and (part == "0" or not part.startswith("0")) and int(part) < len(current):
                current = current[int(part)]
            else:
                return ABSENT
        else:
            return ABSENT
    return current


def _key_text(key: Any) -> str:
    if isinstance(key, bool):
        return "true" if key else "false"
    return key if isinstance(key, str) else number_text(key)


def read_source(source: dict[str, Any], read: Reader, around: Any) -> Any:
    """What a source gives: an input of the object around the field, an entry of a table by a key of any
    kind, or what the SDK reads. ABSENT without a value."""
    if isinstance(source.get("input"), str):
        return read_input(around, source["input"])
    lookup = source.get("lookup")
    if not isinstance(lookup, dict):
        return read(source)
    part = source.get("key")
    key = read_source(part, read, around) if isinstance(part, dict) else ABSENT
    if not (isinstance(key, (str, bool)) or is_number(key)):
        return ABSENT
    table = lookup["table"] if isinstance(lookup.get("table"), dict) else read(lookup)
    return table.get(_key_text(key), ABSENT) if isinstance(table, dict) else ABSENT


def inputs_of_source(source: Any, found: Callable[[str], None]) -> None:
    """The fields of the object around a field that a source reads, through a lookup's key."""
    if not isinstance(source, dict):
        return
    if isinstance(source.get("input"), str):
        found(source["input"])
    inputs_of_source(source.get("key"), found)


def _describe_source(source: dict[str, Any]) -> str:
    """A source in words, for a diagnostic."""
    if isinstance(source.get("lookup"), dict):
        lookup = source["lookup"]
        table = "a table" if isinstance(lookup.get("table"), dict) else _describe_source(lookup)
        key = _describe_source(source["key"]) if isinstance(source.get("key"), dict) else "no key"
        return f"the entry of {table} for {key}"
    if "input" in source:
        return f"input {stringify(source['input'])}"
    if "attribute" in source:
        return f"attribute {stringify(source['attribute'])}"
    if "feature" not in source:
        return f"variable {stringify(source.get('variable'))}"
    return f"variable {stringify(source.get('variable'))} of feature {stringify(source['feature'])}"


def _fits(keyword: str, value: Any) -> bool:
    """Whether a value that was read can be a keyword's: a finite bound, a whole length or count, or a list."""
    if keyword == "enum":
        return isinstance(value, list)
    if not is_finite_number(value):
        return False
    return keyword.endswith("imum") or (is_integer(value) and value >= 0)


def _waits_for_key(source: dict[str, Any], around: Any) -> bool:
    """Whether a source is a lookup keyed by a field of the object around, which has no value yet."""
    key = source.get("key")
    if not isinstance(source.get("lookup"), dict) or not isinstance(key, dict) or not isinstance(key.get("input"), str):
        return False
    found = read_input(around, key["input"])
    return found is ABSENT or found is None


def resolve_keywords(node: dict[str, Any], names: Sequence[str], read: Reader, around: Any) -> ResolvedKeywords:
    """A node's keywords with each read answered. It stops at the first read with no value the keyword can
    use, unless the read says to skip the keyword or what to use instead. None counts as no value, since no
    keyword takes it."""
    rules = dict(node)
    resolved = ResolvedKeywords(rules)
    for keyword in names:
        source = node[keyword]
        # A form not filled in yet has no value for a field a lookup is keyed by, which is no fault of the
        # schema's, so the limit waits for it, as an entry waits, and says nothing. A value ifMissing gives is
        # what the author said to use without one.
        if not isinstance(source.get("ifMissing"), dict) and _waits_for_key(source, around):
            del rules[keyword]
            continue
        value = read_source(source, read, around)
        if value is ABSENT or value is None:
            if_missing = source.get("ifMissing")
            if if_missing == "skip":
                resolved.skipped.append((keyword, _describe_source(source)))
                del rules[keyword]
                continue
            if not isinstance(if_missing, dict):
                resolved.problem = Problem("schema_read_missing", keyword, _describe_source(source))
                return resolved
            value = if_missing.get("value", ABSENT)
        if not _fits(keyword, value):
            resolved.problem = Problem("schema_read_invalid", keyword, _describe_source(source))
            return resolved
        rules[keyword] = value
    return resolved


def describe_keywords(node: dict[str, Any], read: Reader, around: Any) -> dict[str, Any]:
    """A node as a form reads it: each keyword with its value, and without the ones whose value is missing or
    does not fit, which validating reports. An annotation's default that is read is answered too, or left out."""
    described = node
    for keyword in read_keywords(node):
        resolved = resolve_keywords(node, [keyword], read, around)
        if described is node:
            described = dict(node)
        if resolved.problem or keyword not in resolved.rules:
            described.pop(keyword, None)
        else:
            described[keyword] = resolved.rules[keyword]
    if is_default_read(node):
        annotations = dict(node["annotations"])
        source = annotations["default"]
        value = read_source(source, read, around)
        if (value is ABSENT or value is None) and isinstance(source.get("ifMissing"), dict):
            value = source["ifMissing"].get("value", ABSENT)
        if value is ABSENT or value is None:
            del annotations["default"]
        else:
            annotations["default"] = value
        described = {**described, "annotations": annotations}
    return described
