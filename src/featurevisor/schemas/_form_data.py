"""Reads what a browser posts, by the schema's types: names, in the order they came, and their texts."""

from __future__ import annotations

import math
import re
from dataclasses import replace
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

from ._derived import is_object_node, non_null_branch, nullable_of, render_as_of, takes_null
from ._json import ABSENT, trimmed
from ._paths import MAX_PATH_STEPS, ITEMS, Step, parse_path
from ._keywords import describe_keywords, read_keywords
from ._nodes import MAX_REFERENCE_DEPTH, reference_of
from ._store import Walk, locate
from ._variants import resolve_node, variant_for

_NUMBER = re.compile(r"[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?", re.ASCII)
_INTEGER = re.compile(r"[+-]?[0-9]+", re.ASCII)
_MAX_SAFE_INTEGER = 9007199254740991
# A name with more steps than any value is read as deep is left out.

FormData = str | bytes | Mapping[str, Sequence[str]] | Iterable[tuple[str, str]]
"""Names with their texts: a raw body, a mapping of names to lists, as urllib.parse.parse_qs gives, or name and
value pairs in the order a browser posted them, as parse_qsl gives."""

Container = dict[str, Any] | list[Any]


_ESCAPE = re.compile(rb"%([0-9A-Fa-f]{2})")


def _component(raw: bytes) -> str:
    """A name or a text of a raw body, as URLSearchParams decodes it: a plus is a space, an escape that is not
    two hex digits stays as written, and bytes that are not UTF-8 read as U+FFFD."""
    return _ESCAPE.sub(lambda found: bytes([int(found.group(1), 16)]), raw.replace(b"+", b" ")).decode("utf-8", "replace")


def pairs_of_body(body: str | bytes) -> list[tuple[str, str]]:
    """The names and texts of a raw application/x-www-form-urlencoded body, in the order posted. An empty pair
    names no field."""
    raw = body.encode("utf-8", "surrogatepass") if isinstance(body, str) else bytes(body)
    pairs: list[tuple[str, str]] = []
    for piece in raw.split(b"&"):
        if not piece:
            continue
        name, _, text = piece.partition(b"=")
        pairs.append((_component(name), _component(text)))
    return pairs


def entries_of(data: Any) -> list[tuple[str, Any]]:
    """Each name with each of its texts, in the order they came, from a raw body as text or bytes, the multi
    dict a web framework hands over (Django's QueryDict, werkzeug's MultiDict, Starlette's FormData), a mapping
    of names to lists as parse_qs gives, or name and value pairs as parse_qsl gives."""
    if isinstance(data, (str, bytes, bytearray)):
        return list(pairs_of_body(data))
    lists = getattr(data, "lists", None)
    if callable(lists) and isinstance(data, Mapping):
        return [(name, raw) for name, raws in lists() for raw in raws]
    multi = getattr(data, "multi_items", None)
    if callable(multi):
        return [(name, raw) for name, raw in multi()]
    if isinstance(data, Mapping):
        return [(name, raw) for name, raws in data.items()
                for raw in ([raws] if isinstance(raws, str) else raws)]
    try:
        return [(name, raw) for name, raw in data]
    except (TypeError, ValueError):
        raise TypeError("from_form_data takes a raw urlencoded body as text or bytes, a framework's form data, "
                        "a mapping of names to lists, or name and value pairs") from None


def _listed_type(values: list[Any]) -> str | None:
    """The one kind every listed value has, so enum: [1, 2] reads as a number, or None."""
    kinds = {"boolean" if isinstance(value, bool) else "number" if isinstance(value, (int, float)) else "other"
             for value in values if value is not None}
    return next(iter(kinds)) if len(kinds) == 1 and next(iter(kinds)) != "other" else None


def _field_type(node: Any, resolve: Any) -> str | None:
    """The rules a field's text is read by: a nullable field's are its other branch's. Worked out once per node
    and datafile."""
    memo = resolve.memo("types")
    known = memo.get(node)
    if known is None:
        known = (_work_out_type(node, resolve),)
        if isinstance(node, dict):
            memo.put(node, known)
    return known[0]


def _agreed_kind(kinds: list[str | None]) -> str | None:
    """The kind several branches' texts are read as: the one they all have, or None where they differ."""
    first = kinds[0]
    if all(kind == first for kind in kinds):
        return None if first in ("object", "array") else first
    return "number" if all(kind in ("integer", "number") for kind in kinds) else None


def _work_out_type(node: Any, resolve: Any, seen: tuple[int, ...] = ()) -> str | None:
    """The kind of value a field's text fills. A nullable field's is its other branch's, and that of a oneOf of
    several, such as choices written as constants, is the kind they all have. `seen` holds the nodes on the way, so a
    schema that comes back to itself stops. Only a walk from the top is kept in the memo, since one cut short by
    `seen` is not that node's own kind."""
    resolved = resolve_node(node, resolve)
    if resolved is None or id(resolved) in seen:
        return None
    if isinstance(resolved.get("type"), str):
        return resolved["type"]
    if isinstance(resolved.get("enum"), list):
        return _listed_type(resolved["enum"])
    if "const" in resolved:
        return _listed_type([resolved["const"]])
    if not isinstance(resolved.get("oneOf"), list):
        return None
    inside = seen + (id(resolved),)
    branches = (resolve_node(each, resolve) for each in resolved["oneOf"])
    kinds = [_work_out_type(branch, resolve, inside) for branch in branches
             if branch is not None and branch.get("const", True) is not None]
    if not kinds:
        return None
    return kinds[0] if len(kinds) == 1 else _agreed_kind(kinds)


def _read_text(raw: Any, kind: str | None) -> Any:
    """Text from a form, read by the type it fills. A file stays as it is."""
    if not isinstance(raw, str):
        return raw
    if kind in ("integer", "number"):
        text = trimmed(raw)
        if not (_INTEGER if kind == "integer" else _NUMBER).fullmatch(text):
            return raw
        if kind == "integer":
            # One a number cannot hold stays the text it was, which its rules refuse, rather than another number.
            # Longer than any safe integer, so it is not even read: Python refuses one of thousands of digits.
            if len(text.lstrip("+-0")) > 16:
                return raw
            number = int(text)
            return number if abs(number) <= _MAX_SAFE_INTEGER else raw
        decimal = float(text)
        if not math.isfinite(decimal):
            return raw
        return int(decimal) if decimal.is_integer() and abs(decimal) <= _MAX_SAFE_INTEGER else decimal
    if kind == "boolean":
        if raw in ("on", "true"):
            return True
        if raw == "false":
            return False
    return raw


class _Rows:
    """A list as it is read: its rows by index, then those [] or a repeated name add, in the order they were
    posted. Its rows are numbered from 0 in that order once everything is read, so a form that removed a row
    reads the rest."""

    __slots__ = ("by_index", "added")

    def __init__(self) -> None:
        self.by_index: dict[int, Any] = {}
        self.added: list[Any] = []


Holder = dict[str, Any] | _Rows

# Keys that lead to an object's prototype in JavaScript, which no name a form posts may reach, here or anywhere.
_UNSAFE_KEYS = ("__proto__", "prototype", "constructor")


def _is_holder(value: Any) -> bool:
    return isinstance(value, (dict, _Rows))


def _set_at(root: dict[str, Any], steps: Sequence[Step], value: Any, keep: bool = False) -> None:
    """Sets a value at a path, making the objects and lists on the way. With keep, an existing value stays. A
    path whose steps do not fit what is there, such as an index into an object, sets nothing."""
    holder: Holder = root
    for position, step in enumerate(steps):
        last = position == len(steps) - 1
        following = steps[position + 1] if not last else None

        def child(existing: Any) -> Holder:
            if _is_holder(existing):
                return existing
            return _Rows() if following is not None and following.kind in ("index", "items") else {}

        if isinstance(holder, _Rows):
            if step.kind == "items":
                made = value if last else child(None)
                holder.added.append(made)
                if last:
                    return
                holder = made
                continue
            if step.kind != "index":
                return
            existing = holder.by_index.get(step.index, ABSENT)
            if last:
                if not keep or existing is ABSENT:
                    holder.by_index[step.index] = value
                return
            made_child = child(None if existing is ABSENT else existing)
            holder.by_index[step.index] = made_child
            holder = made_child
            continue
        if step.kind != "key":
            return
        existing = holder.get(step.key, ABSENT)
        if last:
            if not keep or existing is ABSENT:
                holder[step.key] = value
            return
        made_child = child(None if existing is ABSENT else existing)
        holder[step.key] = made_child
        holder = made_child


def _finish(value: Any) -> Any:
    """A value as it was read, with each list's rows numbered from 0 in index order, then those added."""
    if isinstance(value, _Rows):
        return [*(_finish(value.by_index[index]) for index in sorted(value.by_index)),
                *(_finish(row) for row in value.added)]
    if isinstance(value, dict):
        for key in value:
            value[key] = _finish(value[key])
    return value


def _keep_row(root: dict[str, Any], steps: Sequence[Step], find: Callable[[Sequence[Step]], Any], resolve: Any) -> None:
    """Keeps the row of objects an empty input sits in, so a row whose inputs were all empty is still posted."""
    for end in range(len(steps) - 1, -1, -1):
        if steps[end].kind != "index":
            continue
        row = steps[:end + 1]
        located = find(row)
        rules = resolve_node(located.node, resolve) if located is not None else None
        # A row that can be null is the object of its other branch.
        if rules is not None and is_object_node(non_null_branch(rules, resolve)):
            _set_at(root, row, {}, True)
            return


def _includes(above: list[Any], own: Any) -> bool:
    return any(each == own if isinstance(own, str) else each is own for each in above)


def _rules_for(node: Any, value: Any, resolve: Any, adjust: Callable[[Any, Any], Any]) -> dict[str, Any] | None:
    """The rules a node has for a value: with the mutations that match it applied, through references, the
    variant the value chooses and a nullable one's other branch, as validating walks them."""
    current = adjust(node, value)
    for _ in range(MAX_REFERENCE_DEPTH + 1):
        if not isinstance(current, dict):
            return None
        if isinstance(current.get("schema"), str):
            following = reference_of(current, resolve)
        else:
            following = variant_for(current, value, resolve) or nullable_of(current, resolve, value)
        if not following:
            return current
        current = adjust(following, value)
    return None


def _settle(node: Any, value: Any, resolve: Any, adjust: Callable[[Any, Any], Any], above: list[Any] | None = None,
            absent: bool = False) -> Any:
    """Settles a value read from a form by its schema. An unchecked box reads as false, and a required list with
    nothing chosen as [], since neither sends anything. That holds at every depth, so a required object nothing
    was sent for holds them too, unless it is one of the objects around it, as in a schema that references
    itself. An optional object nothing was sent for stays absent, whatever it requires, as a form that never
    touched it leaves it. above names those objects: a schema by its hash, which a view's copies keep, and any
    other object by itself."""
    above = [] if above is None else above
    rules = _rules_for(node, value, resolve, adjust)
    if isinstance(value, list):
        items = rules.get("items") if rules is not None and rules.get("type") == "array" else None
        return [_settle(items, row, resolve, adjust, above) for row in value]
    if not isinstance(value, dict) or rules is None:
        return value
    own = rules.get("hash") or rules
    if absent and _includes(above, own):
        return value
    inside = [*above, own]
    properties = rules["properties"] if isinstance(rules.get("properties"), dict) else {}
    required = rules["required"] if isinstance(rules.get("required"), list) else []
    for key in list(value):
        child = properties[key] if key in properties else rules.get("additionalProperties")
        value[key] = _settle(child, value[key], resolve, adjust, inside)
    for key, field in properties.items():
        if key in value:
            continue
        kind = _field_type(field, resolve)
        # Only a box reads unticked as false. A yes or no question nobody answered is missing.
        if render_as_of(field, resolve) == "boolean":
            value[key] = False
        elif kind == "array" and key in required:
            value[key] = []
        elif kind == "object" and key in required:
            filled = _settle(field, {}, resolve, adjust, inside, True)
            if isinstance(filled, dict) and filled:
                value[key] = filled
    return value


def _places_of(value: Any) -> Any:
    """Where each row a reading kept sits once its list is numbered from 0, by the index it was posted under, so
    the next reading finds each row's value."""
    if isinstance(value, _Rows):
        order = sorted(value.by_index)
        at = {index: inner for index in order if (inner := _places_of(value.by_index[index])) is not None}
        return {"rows": ({index: place for place, index in enumerate(order)}, at)}
    if not isinstance(value, dict):
        return None
    keys = {key: inner for key, each in value.items() if (inner := _places_of(each)) is not None}
    return {"keys": keys} if keys else None


def _placed_steps(steps: Sequence[Step], places: Any) -> list[Step]:
    """A name's steps with each index as the place its row has in the last reading, whose rows are numbered from
    0, so the row's value is found. A row the last reading did not keep has no value, and reads as any row does."""
    at = places
    placed: list[Step] = []
    for step in steps:
        if step.kind == "key":
            at = at.get("keys", {}).get(step.key) if isinstance(at, dict) else None
            placed.append(step)
            continue
        if step.kind != "index":
            at = None
            placed.append(step)
            continue
        rows = at.get("rows") if isinstance(at, dict) else None
        place, positions = rows if rows is not None else ({}, {})
        position = place.get(step.index, -1)
        at = positions.get(step.index) if rows is not None else None
        if position == -1:
            placed.append(ITEMS)
        else:
            placed.append(step if position == step.index else Step("index", index=position))
    return placed


class FormWalk(NamedTuple):
    """How a reading finds each name's field: by the last reading's value, the mutations it matches and what
    keywords read."""

    value: Any
    """The last reading, as the rules read it, or ABSENT for the first."""
    adjust: Callable[[Any, Any], Any]
    rows: Any = None
    """Where the last reading's rows sit."""
    read: Any = None


class FormReading(NamedTuple):
    """What a reading gives: the value, and where its rows sit, for reading again."""

    value: Any
    rows: Any = None


def _is_empty_file(raw: Any) -> bool:
    """Whether a form entry is what a browser posts for a file input nobody used: a file with no name and nothing
    in it, which reads as an empty text does."""
    return (not isinstance(raw, (str, bytes)) and getattr(raw, "filename", None) in ("", None)
            and getattr(raw, "size", None) == 0)


def read_form_data(node: Any, entries: Any, resolve: Any, walk: FormWalk) -> FormReading:
    """Reads names and texts by a schema's types: names such as address.city or items[0].name nest, a name given
    several times fills a list field, an empty text is absent, or None for a nullable field, numbers and
    booleans are read from their text, and names the schema does not describe are left out, as is any that would
    reach an object's prototype. A list's rows come in index order, numbered from 0, and every row posted stays.
    Each name is found as validating walks to it: every row and open value under the mutations its own value
    brings, and a variant's field by the variant the value chooses."""
    result: dict[str, Any] = {}
    adjust = walk.adjust
    last = Walk(walk.value, 0, adjust)

    def find(steps: Sequence[Step]) -> Any:
        found = locate(resolve, node, _placed_steps(steps, walk.rows), walk=last)
        if found is None:
            return None
        if walk.read is not None and isinstance(found.node, dict) and read_keywords(found.node):
            return replace(found, node=describe_keywords(found.node, walk.read, found.around))
        return found

    for name, entry in entries_of(entries):
        raw = "" if _is_empty_file(entry) else entry
        steps = parse_path(name)
        if not steps or len(steps) > MAX_PATH_STEPS or any(step.kind == "key" and step.key in _UNSAFE_KEYS for step in steps):
            continue
        field = find(steps)
        if field is None:
            continue
        if raw == "":
            # Clearing a nullable field is how a form sets it to None.
            if takes_null(field.node, resolve) and _field_type(field.node, resolve) != "array":
                _set_at(result, steps, None)
            # A list's item is a value, so an empty one keeps its place.
            elif steps[-1].kind == "index" and not is_object_node(resolve_node(field.node, resolve)):
                _set_at(result, steps, "")
            else:
                _keep_row(result, steps, find, resolve)
            continue
        kind = _field_type(field.node, resolve)
        # A name given several times, or written tags[], fills a list field.
        if kind == "array" and steps[-1].kind != "items":
            steps = [*steps, ITEMS]
            field = find(steps)
            if field is None:
                continue
            kind = _field_type(field.node, resolve)
        _set_at(result, steps, _read_text(raw, kind))
    places = _places_of(result)
    return FormReading(_settle(node, _finish(result), resolve, adjust), places)
