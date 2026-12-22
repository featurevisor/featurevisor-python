"""Reads what a browser posts, by the schema's types: names, in the order they came, and their texts."""

from __future__ import annotations

import math
import re
from typing import Any, Iterable, Mapping, Sequence

from ._derived import is_object_node, non_null_branch, takes_null
from ._json import ABSENT, trimmed
from ._paths import ITEMS, Step, parse_path
from ._store import locate
from ._variants import resolve_node

_NUMBER = re.compile(r"[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?", re.ASCII)
_MAX_SAFE_INTEGER = 9007199254740991
# A name with more steps than any value is read as deep is left out.
_MAX_STEPS = 256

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


def _work_out_type(node: Any, resolve: Any) -> str | None:
    resolved = resolve_node(node, resolve)
    if resolved is None:
        return None
    if isinstance(resolved.get("type"), str):
        return resolved["type"]
    if isinstance(resolved.get("enum"), list):
        return _listed_type(resolved["enum"])
    if "const" in resolved:
        return _listed_type([resolved["const"]])
    if isinstance(resolved.get("oneOf"), list):
        branch = non_null_branch(resolved, resolve)
        if branch is not None and isinstance(branch.get("type"), str):
            return branch["type"]
    return None


def _read_text(raw: Any, kind: str | None) -> Any:
    """Text from a form, read by the type it fills."""
    if not isinstance(raw, str):
        return raw
    if kind in ("integer", "number"):
        text = trimmed(raw)
        if not _NUMBER.fullmatch(text):
            return raw
        number = float(text)
        # One a number cannot hold stays the text it was, which its rules refuse, rather than another number.
        if kind == "integer" and number.is_integer():
            held = abs(number) <= _MAX_SAFE_INTEGER
        else:
            held = math.isfinite(number)
        if not held:
            return raw
        return int(number) if number.is_integer() and abs(number) <= _MAX_SAFE_INTEGER else number
    if kind == "boolean":
        if raw in ("on", "true"):
            return True
        if raw == "false":
            return False
    return raw


def _key_of(step: Step) -> str | int:
    return step.index if step.kind == "index" else step.key if step.kind == "key" else "*"


def _own(container: Any, key: str | int) -> Any:
    """What a container holds at a key, or ABSENT."""
    if isinstance(container, dict) and isinstance(key, str):
        return container.get(key, ABSENT)
    if isinstance(container, list) and isinstance(key, int) and key < len(container):
        return container[key]
    return ABSENT


class _Room:
    """How many gaps the lists of the whole form may still be left, so a few names never fill millions of rows."""

    def __init__(self, gaps: int) -> None:
        self.gaps = gaps


def _set_at(root: dict[str, Any], steps: Sequence[Step], value: Any, room: _Room, keep: bool = False) -> None:
    """Sets a value at a path, making the objects and lists on the way. With keep, an existing value stays. A path
    that would leave more gaps in the lists on its way than room has left sets nothing."""
    # The gaps the path leaves in the lists it passes and those it makes, before anything is set.
    gaps = 0
    at: Any = root
    for step in steps:
        length = len(at) if isinstance(at, list) else 0
        if step.kind == "index" and step.index > length:
            gaps += step.index - length
        at = _own(at, _key_of(step)) if step.kind != "items" else ABSENT
    if gaps > room.gaps:
        return
    room.gaps -= gaps

    container: Container = root
    for index, step in enumerate(steps):
        last = index == len(steps) - 1
        following = steps[index + 1] if not last else None

        def make_child() -> Container:
            return [] if following is not None and following.kind in ("index", "items") else {}

        if step.kind == "items":
            if not isinstance(container, list):
                return
            if last:
                container.append(value)
            else:
                child = make_child()
                container.append(child)
                container = child
            continue
        key = _key_of(step)
        # A list holds indexes and an object keys, whatever an earlier name made of the place.
        if isinstance(container, list) != isinstance(key, int):
            return
        if last:
            if not keep or _own(container, key) is ABSENT:
                _put(container, key, value)
        else:
            existing = _own(container, key)
            child = existing if isinstance(existing, (dict, list)) else make_child()
            _put(container, key, child)
            container = child


def _put(container: Container, key: str | int, value: Any) -> None:
    if isinstance(container, list):
        # What an index leaves between is a gap, which settling closes or fills.
        container.extend([ABSENT] * (key - len(container) + 1))  # type: ignore[operator]
        container[key] = value  # type: ignore[index]
    else:
        container[key] = value  # type: ignore[index]


def _keep_row(root: dict[str, Any], steps: Sequence[Step], node: Any, resolve: Any, room: _Room) -> None:
    """Keeps the row an empty input sits in, so the rows after it keep their indices."""
    for end in range(len(steps) - 1, -1, -1):
        if steps[end].kind != "index":
            continue
        row = steps[:end + 1]
        located = locate(resolve, node, row)
        if located is not None and is_object_node(resolve_node(located.node, resolve)):
            _set_at(root, row, {}, room, True)
            return


def _includes(above: list[Any], own: Any) -> bool:
    return any(each == own if isinstance(own, str) else each is own for each in above)


def _settle(node: Any, value: Any, resolve: Any, above: list[Any] | None = None, absent: bool = False) -> Any:
    """Settles a value read from a form by its schema. A row of objects no input named reads as {}, so every row
    keeps its index, while other lists close their gaps. An unchecked box reads as false, and a required list
    with nothing chosen as [], since neither sends anything. That holds at every depth, so an object nothing was
    sent for holds them too, unless it is one of the objects around it, as in a schema that references itself.
    An optional one is filled only when that is all it requires, so one that needs a text field stays absent.
    above names those objects: a schema by its hash, which a view's copies keep, and any other object by itself."""
    above = [] if above is None else above
    resolved = resolve_node(node, resolve, value)
    rules = non_null_branch(resolved, resolve, value) if resolved is not None else None
    if isinstance(value, list):
        items = rules.get("items") if rules is not None and rules.get("type") == "array" else None
        rows = is_object_node(resolve_node(items, resolve))
        settled: list[Any] = []
        for item in value:
            if item is not ABSENT or rows:
                settled.append(_settle(items, {} if item is ABSENT else item, resolve, above))
        return settled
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
        value[key] = _settle(child, value[key], resolve, inside)
    for key, field in properties.items():
        if key in value:
            continue
        kind = _field_type(field, resolve)
        if kind == "boolean":
            value[key] = False
        elif kind == "array" and key in required:
            value[key] = []
        elif kind == "object":
            filled = _settle(field, {}, resolve, inside, True)
            # An optional object is filled only when what it fills in is all it needs, so one with a required
            # text field nobody sent stays absent rather than failing.
            resolved_field = resolve_node(field, resolve)
            branch = non_null_branch(resolved_field, resolve) if resolved_field is not None else None
            needs = branch.get("required") if branch is not None else None
            if isinstance(filled, dict) and filled and (
                    key in required or not isinstance(needs, list)
                    or all(isinstance(name, str) and name in filled for name in needs)):
                value[key] = filled
    return value


_UNSET = object()
_MAX_PLANS = 1024


def _plan(name: str, node: Any, resolve: Any) -> Any:
    """What a name means for a schema, which no text changes: its steps and the most it indexes, whether an
    empty text clears the field, and where a text goes and by what type it is read, or None for a name the
    schema does not describe."""
    steps = parse_path(name)
    if not steps or len(steps) > _MAX_STEPS:
        return None
    field = locate(resolve, node, steps)
    if field is None:
        return None
    top = max((step.index for step in steps if step.kind == "index"), default=-1)
    clears = takes_null(field.node, resolve) and _field_type(field.node, resolve) != "array"
    final_steps: list[Step] | None = steps
    resolved = resolve_node(field.node, resolve)
    # A name given several times, or written tags[], fills a list field.
    if resolved is not None and resolved.get("type") == "array" and steps[-1].kind != "items":
        final_steps = [*steps, ITEMS]
        field = locate(resolve, node, final_steps)
        if field is None:
            final_steps = None
    kind = _field_type(field.node, resolve) if field is not None else None
    return steps, top, clears, final_steps, kind


def read_form_data(node: Any, data: Any, resolve: Any) -> Any:
    """Reads names and texts by a schema's types: names such as address.city or items[0].name nest, a name given
    several times fills a list field, an empty text is absent, or None for a nullable field, numbers and booleans
    are read from their text, and names the schema does not describe are left out. So is a name with an index no
    smaller than the number of entries, and one that would leave the lists more gaps than that number, since no
    form sends either."""
    result: dict[str, Any] = {}
    entries = entries_of(data)
    room = _Room(len(entries))
    forms = resolve.memo("forms")
    plans = forms.get(node)
    if plans is None:
        plans = {}
        if isinstance(node, dict):
            forms.put(node, plans)
    for name, raw in entries:
        plan = plans.get(name, _UNSET)
        if plan is _UNSET:
            plan = _plan(name, node, resolve)
            # Names are a request's, so only so many are remembered.
            if len(plans) < _MAX_PLANS:
                plans[name] = plan
        if plan is None:
            continue
        steps, top, clears, final_steps, final_kind = plan
        # An index no smaller than the number of entries is one no form sends.
        if top >= len(entries):
            continue
        if raw == "":
            # Clearing a nullable field is how a form sets it to None.
            if clears:
                _set_at(result, steps, None, room)
            else:
                _keep_row(result, steps, node, resolve, room)
            continue
        if final_steps is None:
            continue
        _set_at(result, final_steps, _read_text(raw, final_kind), room)
    return _settle(node, result, resolve)
