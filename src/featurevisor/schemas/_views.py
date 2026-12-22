"""What a handle's members describe with an input: rules with every matching mutation applied, at every depth."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Sequence

from ._engine import (Matcher, Resolver, has_mutations, inputs_of, matching_mutations, reads_outside, required_keys,
                      sole_branch)
from ._json import ABSENT, key_of
from ._keywords import (READ_KEYWORDS, Reader, describe_keywords, inputs_of_source, is_default_read, read_keywords)
from ._nodes import INLINED, MAX_REFERENCE_DEPTH, child_of, follow_node, reference_of
from ._paths import Step
from ._types import SchemaProgress
from ._variants import variant_for, variants_of

Adjust = Callable[[Any, Any], Any]
"""Applies a node's mutations whose conditions match the value at it and the context."""


def adjuster(match: Matcher, rules_of: Callable[[Any, str], Any], fail_closed: bool = False,
             memo: list[Any] | None = None) -> Adjust:
    """Applies a node's mutations whose conditions match the value at it, in the schema's package evaluation.
    The rules come from the store, so the same matches give the same node. A node whose mutations cannot be
    applied stays as it is, since a view describes a form and validating reports the failure. In a validation,
    fail_closed, a condition that fails is raised on instead, so the walk stops: the value fails closed, and
    nothing words issues the caller never gets."""

    def adjust(node: Any, value: Any) -> Any:
        if not has_mutations(node):
            return node
        try:
            matched = matching_mutations(node, value, match, memo)
        except Exception:  # noqa: BLE001
            if fail_closed:
                raise
            return node
        try:
            return rules_of(node, matched)
        except Exception:  # noqa: BLE001
            return node

    return adjust


@dataclass
class Adjusted:
    """What an adjuster gave for a node and the value at it, kept where neither the values nor the context change."""

    known: dict[int, tuple[Any, dict[Any, tuple[Any, Any]]]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


def adjust_once(adjust: Adjust, known: Adjusted) -> Adjust:
    """An adjuster that asks once for each node and value. Every field of a form walks from the schema's root,
    so without it each would match all of the root's mutations again."""

    def once(node: Any, value: Any) -> Any:
        if not (isinstance(node, dict) and isinstance(node.get("mutations"), list)):
            return node
        key = key_of(value)
        with known.lock:
            entry = known.known.get(id(node))
            found = entry[1].get(key) if entry is not None and entry[0] is node else None
        if found is not None:
            return found[1]
        result = adjust(node, value)
        with known.lock:
            entry = known.known.get(id(node))
            if entry is None or entry[0] is not node:
                entry = known.known[id(node)] = (node, {})
            # The value is kept beside the answer, which keeps the identity its key stands for.
            entry[1][key] = (value, result)
        return result

    return once


def always_changes(node: Any, resolve: Resolver) -> bool:
    """Whether a schema has mutations that always apply, at any depth, which the build could not apply itself."""
    return some_node(node, resolve, lambda each: isinstance(each.get("mutations"), list) and any(
        isinstance(mutation, dict) and mutation.get("conditions") == "*" for mutation in each["mutations"]))


def _children(node: dict[str, Any]) -> Iterator[tuple[Any, str | None, str | None]]:
    """The children of a node: a property with its key, the items and an open object's values with [] and *,
    and a oneOf branch with none."""
    properties = node.get("properties")
    if isinstance(properties, dict):
        for key, child in properties.items():
            yield child, key, None
    if isinstance(node.get("items"), dict):
        yield node["items"], None, "[]"
    if isinstance(node.get("additionalProperties"), dict):
        yield node["additionalProperties"], None, "*"
    if isinstance(node.get("oneOf"), list):
        for branch in node["oneOf"]:
            yield branch, None, None


def _map_children(node: dict[str, Any], map_child: Callable[[Any, str | None, str | None], Any]) -> dict[str, Any]:
    """The node with each child mapped. Only what a map changes is copied: a node whose children all map to
    themselves is the node itself, so a view of a schema nothing changes copies nothing."""
    copy: dict[str, Any] | None = None
    properties = node.get("properties")
    if isinstance(properties, dict):
        mapped: dict[str, Any] | None = None
        for index, (key, child) in enumerate(properties.items()):
            found = map_child(child, key, None)
            if mapped is not None:
                mapped[key] = found
            elif found is not child:
                mapped = {before: properties[before] for before in list(properties)[:index]}
                mapped[key] = found
        if mapped is not None:
            copy = dict(node)
            copy["properties"] = mapped
    items = node.get("items")
    if isinstance(items, dict):
        found = map_child(items, None, "[]")
        if found is not items:
            copy = dict(node) if copy is None else copy
            copy["items"] = found
    additional = node.get("additionalProperties")
    if isinstance(additional, dict):
        found = map_child(additional, None, "*")
        if found is not additional:
            copy = dict(node) if copy is None else copy
            copy["additionalProperties"] = found
    branches = node.get("oneOf")
    if isinstance(branches, list):
        found_branches = [map_child(branch, None, None) for branch in branches]
        if any(a is not b for a, b in zip(found_branches, branches)):
            copy = dict(node) if copy is None else copy
            copy["oneOf"] = found_branches
    return node if copy is None else copy


def references_of(node: Any, resolve: Resolver) -> list[str]:
    """The keys of the schemas a node references, one through another and through a nullable one's branch, in a
    view or outside one."""
    if not isinstance(node, dict):
        return []
    if isinstance(node.get("oneOf"), list):
        branches = [branch for branch in node["oneOf"] if child_of(branch, "const") is not None]
        return references_of(branches[0], resolve) if len(branches) == 1 else []
    keys: list[str] = list(node.get(INLINED) or [])
    current: Any = node
    while isinstance(current, dict) and isinstance(current.get("schema"), str) and current["schema"] not in keys:
        keys.append(current["schema"])
        current = reference_of(current, resolve)
    return keys


def resolve_tree(node: Any, value: Any, adjust: Adjust, resolve: Resolver, read: Reader | None = None,
                 around: Any = ABSENT, open_: bool = False, seen: Sequence[str] = (), depth: int = 0) -> Any:
    """A node's subtree for a value, with the matching mutations applied at every node for the value there, and
    what its keywords read in their place. References are inlined, so each use of a schema, such as a billing
    and a shipping address, resolves for its own value. Items and the values of an open object resolve for no
    value, since each is its own, and keep every variant to choose from, as a node does outside a view."""
    adjusted = adjust(node, value)
    if not isinstance(adjusted, dict):
        return adjusted
    current = (describe_keywords(adjusted, read, around)
               if read is not None and (read_keywords(adjusted) or is_default_read(adjusted)) else adjusted)
    key = current.get("schema")
    variant = None if open_ or isinstance(key, str) or depth >= MAX_REFERENCE_DEPTH else variant_for(current, value, resolve)
    if variant is not None:
        return resolve_tree(variant, value, adjust, resolve, read, around, open_, seen, depth + 1)
    if not isinstance(key, str):
        # What the value's own keys bring is required of it as any key is.
        if isinstance(current.get("dependentRequired"), dict):
            current = {**current, "required": list(required_keys(current, value))}

        def map_child(child: Any, name: str | None, many: str | None) -> Any:
            return resolve_tree(
                child, ABSENT if many else (child_of(value, name) if name else value), adjust, resolve, read,
                # A field's and an open value's is this object. An item's is the one around its list.
                value if name is not None or many == "*" else around, open_ or many is not None, seen, depth)

        return _map_children(current, map_child)
    target = reference_of(current, resolve) if key not in seen else None
    if target is None:
        return current
    inner = resolve_tree(target, value, adjust, resolve, read, around, open_, [*seen, key], depth)
    # The reference's own annotations win over the referenced schema's, as they do outside a view.
    found = {**inner, "annotations": {**(inner.get("annotations") or {}), **(current.get("annotations") or {})}}
    found[INLINED] = [key, *(inner.get(INLINED) or [])]
    return found


def _writes_reads(value: Any) -> bool:
    """Whether a value a mutation writes holds a keyword that reads, at any depth."""
    if isinstance(value, list):
        return any(_writes_reads(item) for item in value)
    if not isinstance(value, dict):
        return False
    return bool(read_keywords(value)) or is_default_read(value) or any(_writes_reads(item) for item in value.values())


def _operation_reads(operation: dict[str, Any]) -> bool:
    """Whether a mutation's operation can leave a keyword that reads: one it writes, or one in a node it writes."""
    path, value = operation.get("path"), operation.get("value")
    last = path[-1] if isinstance(path, list) and path else ABSENT
    return (_writes_reads(value)
            or (isinstance(value, dict) and (last in READ_KEYWORDS or last == "default"))
            or (last == "annotations" and is_default_read({"annotations": value})))


def some_node(node: Any, resolve: Resolver, test: Callable[[dict[str, Any]], bool], seen: list[str] | None = None) -> bool:
    """Whether a test holds for a node or any under it, at any depth and through references."""
    if not isinstance(node, dict):
        return False
    if test(node):
        return True
    seen = [] if seen is None else seen
    key = node.get("schema")
    if isinstance(key, str) and key not in seen:
        seen.append(key)
        if some_node(reference_of(node, resolve), resolve, test, seen):
            return True
    return any(some_node(child, resolve, test, seen) for child, _name, _many in _children(node))


def _holds_reads(node: dict[str, Any]) -> bool:
    """Whether a node's own keywords or default are read, or can be once one of its mutations matches."""
    if read_keywords(node) or is_default_read(node):
        return True
    mutations = node.get("mutations")
    return isinstance(mutations, list) and any(
        isinstance(mutation, dict) and isinstance(mutation.get("operations"), list)
        and any(isinstance(operation, dict) and _operation_reads(operation) for operation in mutation["operations"])
        for mutation in mutations)


def reads_values(node: Any, resolve: Resolver) -> bool:
    """Whether any keyword of a node, at any depth and through references, or any default beside them, is read
    rather than written, or can be once a mutation matches, so what describes the node depends on the context."""
    return some_node(node, resolve, _holds_reads)


def varies(node: Any, resolve: Resolver) -> bool:
    """Whether a node's rules can differ by the value at it, at any depth and through references: through a
    mutation, which reads the value, or variants, which one field of it tells apart."""
    return some_node(node, resolve, lambda each: bool(each.get("mutations")) and isinstance(each["mutations"], list)
                     or variants_of(each, resolve) is not None)


def follows_context(node: Any, resolve: Resolver) -> bool:
    """Whether a node's answers follow the context, at any depth and through references: through what its
    keywords read, or through a condition of its mutations or issues that reads more than the value validated."""
    return some_node(node, resolve, lambda each: _holds_reads(each) or any(
        isinstance(listed, list) and any(isinstance(entry, dict) and reads_outside(entry.get("conditions"))
                                         for entry in listed)
        for listed in (each.get("mutations"), each.get("issues"))))


# How far past a list's end a path may place a value.
PLACE_PAD = 1024


def places(values: Any, steps: Sequence[Step]) -> bool:
    """Whether place puts a value at every step of a path, none being an index too far past its list."""
    for step in steps:
        if step.kind == "index":
            length = len(values) if isinstance(values, list) else 0
            if step.index >= length + PLACE_PAD:
                return False
            values = values[step.index] if isinstance(values, list) and step.index < length else None
        elif step.kind == "key":
            values = values.get(step.key) if isinstance(values, dict) else None
    return True


def place(values: Any, steps: Sequence[Step], value: Any) -> Any:
    """A copy of values with a value at a path, so the fields around it read as they will. [] and * name no one place."""
    if not steps:
        return value
    step, rest = steps[0], steps[1:]
    if step.kind == "key":
        copy = dict(values) if isinstance(values, dict) else {}
        copy[step.key] = place(copy.get(step.key), rest, value)
        return copy
    if step.kind == "index":
        items = list(values) if isinstance(values, list) else []
        # An index far past the list, which a request can name, places nothing: no list grows to meet it.
        if step.index >= len(items) + PLACE_PAD:
            return values
        while len(items) <= step.index:
            items.append(None)
        items[step.index] = place(items[step.index], rest, value)
        return items
    return values


def _join(at: str, path: str) -> str:
    """A field path joined as reads_of writes them: dots between keys, and [] after a list."""
    return f"{at}.{path}" if at else path


def _child_at(at: str, name: str | None, many: str | None) -> str:
    """Where a child of a node sits: a field by its key, the items of a list, or the values of an open object."""
    if name:
        return _join(at, name)
    if many == "[]":
        return f"{at}[]"
    return _join(at, many) if many else at


def _placed(at: str, path: str) -> str:
    """A path relative to a node, which may be the node's own or start at its items, joined to the node's."""
    if not path:
        return at
    return at + path if path[0] == "[" else _join(at, path)


@dataclass
class Written:
    """The part of a node that a mutation's operation writes."""

    at: str
    """The field it writes into, relative to the mutation's node, or an empty path for that node."""
    owner: str | None
    """The object that field sits in, when it is not the mutation's node itself."""
    before: Any
    """What the field's node holds where nothing matches."""
    rest: list[Any]
    """The path left inside the field's node: empty when the whole node is written."""
    part: Any
    """The field's node as the operation writes it, with nothing but what it writes."""
    past: list[tuple[str, dict[str, Any]]]
    """The schemas its path goes past, each with the field that references it."""


def _written_by(operation: dict[str, Any], node: dict[str, Any], resolve: Resolver) -> Written:
    """Follows an operation's path through properties, items and references to the field it writes into."""
    path = operation["path"]
    at = ""
    owner: str | None = None
    before: Any = node
    index = 0
    past: list[tuple[str, dict[str, Any]]] = []
    while index < len(path):
        following = path[index + 1] if index + 1 < len(path) else ABSENT
        passed: list[Any] = []
        each = before
        while isinstance(each, dict) and isinstance(each.get("schema"), str):
            each = reference_of(each, resolve)
            if not isinstance(each, dict) or any(each is other for other in passed):
                break
            passed.append(each)
            past.append((at, each))
        before = follow_node(before, resolve)
        if path[index] == "properties" and isinstance(following, str):
            owner = at
            at = _placed(at, following)
            before = child_of(child_of(before, "properties"), following)
            index += 2
        elif path[index] == "items":
            at = f"{at}[]"
            before = child_of(before, "items")
            index += 1
        elif path[index] == "oneOf" and isinstance(following, int) and not isinstance(following, bool):
            # A branch's fields sit where the node's do.
            branches = child_of(before, "oneOf")
            before = branches[following] if isinstance(branches, list) and 0 <= following < len(branches) else ABSENT
            index += 2
        else:
            break
    rest = list(path[index:])
    part = operation.get("value", ABSENT)
    for step in range(len(rest) - 1, -1, -1):
        key = rest[step]
        part = {key: part} if isinstance(key, str) else [part]
    return Written(at, owner, before, rest, part, past)


def writes_of(node: dict[str, Any], resolve: Resolver) -> list[tuple[dict[str, Any], dict[str, Any], Written]]:
    """Every operation of a node's mutations, with its mutation and what it writes."""
    writes: list[tuple[dict[str, Any], dict[str, Any], Written]] = []
    mutations = node.get("mutations")
    if not isinstance(mutations, list):
        return writes
    for mutation in mutations:
        if not isinstance(mutation, dict) or not isinstance(mutation.get("operations"), list):
            continue
        for operation in mutation["operations"]:
            if isinstance(operation, dict) and isinstance(operation.get("path"), list):
                writes.append((mutation, operation, _written_by(operation, node, resolve)))
    return writes


def _owner_of(at: str, written: Written, owner: str | None) -> str | None:
    """The object around the field an operation writes into, whose fields a lookup there reads."""
    return owner if written.owner is None else _placed(at, written.owner)


def _names_in(value: Any, into: list[str]) -> None:
    """The names a value lists, a string, strings, or the lists of a map, for a change to what is required."""
    if isinstance(value, str):
        if value not in into:
            into.append(value)
    elif isinstance(value, list):
        for item in value:
            _names_in(item, into)
    elif isinstance(value, dict):
        for item in value.values():
            _names_in(item, into)


# The keywords that list an object's fields, so a change to one changes those fields rather than the object.
_LISTS_FIELDS = ("required", "dependentRequired")


def reads_of(node: Any, resolve: Resolver) -> list[str]:
    """The fields, relative to a node, that its rules read beside the one they judge: those the conditions of its
    mutations and issues name, those that bring others through dependentRequired, and those a keyword looks up
    its value by, at any depth and through references, as field takes paths: accountType, address.country or
    items[].room."""
    reads: list[str] = []

    def add(path: str) -> None:
        if path not in reads:
            reads.append(path)

    def visit(current: Any, at: str, seen: Sequence[str], owner: str | None = None) -> None:
        if not isinstance(current, dict):
            return
        # A lookup's key is a field beside this one, which nothing names from the field itself.
        if owner is not None:
            for keyword in read_keywords(current):
                inputs_of_source(current[keyword], lambda path: add(_join(owner, path)))
        for keyword in ("mutations", "issues"):
            listed = current.get(keyword)
            if not isinstance(listed, list):
                continue
            for entry in listed:
                inputs_of(entry.get("conditions") if isinstance(entry, dict) else None,
                          lambda path: add(_join(at, path)))
        # What a mutation writes reads once it matches, as what the node holds does.
        for _mutation, _operation, written in writes_of(current, resolve):
            visit(written.part, _placed(at, written.at), seen, _owner_of(at, written, owner))
        # What tells variants apart is read, to know which fields there are.
        variants = variants_of(current, resolve)
        if variants is not None:
            add(_join(at, variants.key))
        # A key that brings others is read, to know whether they are required.
        if isinstance(current.get("dependentRequired"), dict):
            for trigger in current["dependentRequired"]:
                add(_join(at, trigger))
        key = current.get("schema")
        if isinstance(key, str) and key not in seen:
            visit(reference_of(current, resolve), at, [*seen, key], owner)
        for child, name, many in _children(current):
            visit(child, _child_at(at, name, many), seen, at if name or many == "*" else owner)

    visit(node, "", [])
    return reads


def _changed_fields(operation: dict[str, Any], written: Written, listed: Callable[[str, str], list[Any]],
                    resolve: Resolver) -> list[str]:
    """The fields, relative to a node, that one of its mutation's operations changes: the field it writes into,
    or for a change to what that object requires, every field it names. One that sets or removes a whole list
    changes every field the list can hold too, whether the node, another mutation or a schema it reaches into
    put it there. A change to messages changes no rule."""
    keyword = written.rest[0] if written.rest else ABSENT
    if keyword in _LISTS_FIELDS:
        names: list[str] = []
        _names_in(operation.get("value"), names)
        if operation.get("op") in ("set", "remove"):
            _names_in(child_of(written.before, keyword), names)
            for other in listed(written.at, keyword):
                _names_in(other, names)
            # A change to one use of a schema comes after the schema's own, so it undoes those too.
            for from_, node in written.past:
                for _mutation, other, other_written in writes_of(node, resolve):
                    if (_placed(from_, other_written.at) == written.at and other_written.rest
                            and other_written.rest[0] == keyword):
                        _names_in(other.get("value"), names)
        return [_placed(written.at, name) for name in names]
    return [written.at] if written.at else []


def dependents_of(node: Any, resolve: Resolver) -> dict[str, list[str]]:
    """Which fields, relative to a node, to validate again when another changes: for each field the conditions of
    a mutation or an issue entry read, at any depth and through references, the fields that mutation changes and
    the field that entry reports at, whether its conditions match now or not, as reads_of writes paths. An
    entry's params read too, since its message words what they read. An entry also waits while a field it reads
    is malformed, so what can change that field's rules changes the entry's answer, and any rule reads an
    excluded field as absent."""
    index: dict[str, list[str]] = {}
    entries: list[tuple[list[str], str]] = []
    # The fields whose exclusion a field decides, by that field.
    hides: list[tuple[str, str]] = []

    def add(read: str, target: str) -> None:
        if not target or target == read:
            return
        listed = index.setdefault(read, [])
        if target not in listed:
            listed.append(target)

    def visit(current: Any, at: str, seen: Sequence[str], owner: str | None = None) -> None:
        if not isinstance(current, dict):
            return
        if owner is not None:
            for keyword in read_keywords(current):
                inputs_of_source(current[keyword], lambda path: add(_join(owner, path), at))
        writes = writes_of(current, resolve)

        def listed(field_at: str, keyword: str) -> list[Any]:
            return [operation.get("value") for _mutation, operation, written in writes
                    if written.at == field_at and written.rest and written.rest[0] == keyword]

        for mutation, operation, written in writes:
            fields = _changed_fields(operation, written, listed, resolve)
            # A field written whole is excluded, or not, as what is written says.
            excludes = not written.rest or child_of(written.part, "excluded") is not ABSENT

            def changed(path: str, fields: list[str] = fields, excludes: bool = excludes) -> None:
                for changed_field in fields:
                    add(_join(at, path), _placed(at, changed_field))
                    if excludes:
                        hides.append((_join(at, path), _placed(at, changed_field)))

            inputs_of(mutation.get("conditions"), changed)
            # What it writes reads once the mutation matches, as what the node holds does.
            visit(written.part, _placed(at, written.at), seen, _owner_of(at, written, owner))
        if isinstance(current.get("issues"), list):
            for entry in current["issues"]:
                if not isinstance(entry, dict):
                    continue
                target = _join(at, entry["path"]) if isinstance(entry.get("path"), str) else at
                reads: list[str] = []
                inputs_of(entry.get("conditions"), lambda path: reads.append(_join(at, path)))
                params = entry.get("params")
                if isinstance(params, dict):
                    for param in params.values():
                        inputs_of_source(param, lambda path: reads.append(_join(at, path)))
                entries.append((reads, target))
        # Choosing another variant takes away the fields of the one before.
        variants = variants_of(current, resolve)
        if variants is not None:
            by = _join(at, variants.key)
            for branch, _constant in variants.branches:
                for name in branch["properties"]:
                    add(by, _join(at, name))
                    if name != variants.key:
                        hides.append((by, _join(at, name)))
        if isinstance(current.get("dependentRequired"), dict):
            for trigger, brought in current["dependentRequired"].items():
                names: list[str] = []
                _names_in(brought, names)
                for name in names:
                    add(_join(at, trigger), _join(at, name))
        key = current.get("schema")
        if isinstance(key, str) and key not in seen:
            visit(reference_of(current, resolve), at, [*seen, key], owner)
        for child, name, many in _children(current):
            visit(child, _child_at(at, name, many), seen, at if name or many == "*" else owner)

    visit(node, "", [])
    # Entries judge no shape themselves, so one pass over what the rest can change is enough.
    shaped = [(changed, list(fields)) for changed, fields in index.items()]
    for reads, target in entries:
        for read in reads:
            add(read, target)
        for changed, fields in shaped:
            if any(field_ in reads for field_ in fields):
                add(changed, target)
    # Rules read an excluded field as absent, so what decides that decides what they answer too, through as many
    # fields as exclude one another in turn.
    def size() -> int:
        return sum(len(fields) for fields in index.values())

    before = -1
    while hides and before != size():
        before = size()
        for by, field_ in hides:
            for read, fields in list(index.items()):
                if read == field_ or read.startswith(f"{field_}.") or read.startswith(f"{field_}[]"):
                    for target in list(fields):
                        add(by, target)
    return index


def canonical_read(steps: Sequence[Step]) -> tuple[str, list[int]]:
    """A path as reads_of writes it, with [] for every index, and the indexes it held in order."""
    path = ""
    indexes: list[int] = []
    for step in steps:
        if step.kind == "key":
            path = _join(path, step.key)
        elif step.kind == "values":
            path = _join(path, "*")
        else:
            path = f"{path}[]"
            if step.kind == "index":
                indexes.append(step.index)
    return path, indexes


def place_indexes(dependent: str, changed: str, indexes: Sequence[int]) -> str:
    """A dependent's path for a form library, with the indexes of the field that changed where the two share a
    list, so a row's dependents are that row's: items[].price for items.2.room is items.2.price. A list they do
    not share keeps []."""
    parts = dependent.split("[]")
    changed_parts = changed.split("[]")
    out = parts[0]
    for each in range(1, len(parts)):
        # The same list in both, reached by the same fields, and an index the change names.
        shared = each - 1 < len(indexes) and "[]".join(parts[:each]) == "[]".join(changed_parts[:each])
        if not shared:
            return f"{out}[]{'[]'.join(parts[each:])}"
        out = f"{out + '.' if out else ''}{indexes[each - 1]}{parts[each]}"
    return out


def progress_of(node: Any, value: Any, adjust: Adjust, resolve: Resolver) -> SchemaProgress:
    """The fields required now in a value, by dots with each row's index, with each node's matching mutations
    applied for the value at it, inside the objects and rows the value holds, and those of them without a value.
    A field that is not there is absent, as validation reads it."""
    required: list[str] = []
    missing: list[str] = []

    def visit(current: Any, at: str, held: Any, seen: Sequence[str], depth: int) -> None:
        # A variant that has variants without end is left as it is.
        if depth > MAX_REFERENCE_DEPTH:
            return
        resolved = adjust(current, held)
        followed = list(seen)
        while isinstance(resolved, dict) and isinstance(resolved.get("schema"), str):
            key = resolved["schema"]
            if key in followed:
                return
            followed.append(key)
            resolved = adjust(reference_of(resolved, resolve), held)
        if not isinstance(resolved, dict):
            return
        # The variant the value says it is, or the branch that takes it, such as a nullable object's.
        branch = variant_for(resolved, held, resolve)
        if branch is None and isinstance(resolved.get("oneOf"), list):
            branch = sole_branch(resolved, held, resolve)
        if branch is not None:
            visit(branch, at, held, followed, depth + 1)
            return
        if isinstance(held, list):
            if "items" not in resolved:
                return
            for index, item in enumerate(held):
                visit(resolved["items"], _join(at, str(index)), item, followed, depth)
            return
        if not isinstance(held, dict):
            return
        properties = resolved["properties"] if isinstance(resolved.get("properties"), dict) else None
        for name in required_keys(resolved, held):
            if child_of(child_of(properties, name), "excluded") is True:
                continue
            path = _join(at, name)
            required.append(path)
            if name not in held:
                missing.append(path)
        if properties:
            # In name order, which every SDK can follow whatever its maps keep.
            for name in sorted(properties):
                if name in held:
                    visit(properties[name], _join(at, name), held[name], followed, depth)

    visit(node, "", value, [], 0)
    return SchemaProgress(tuple(required), tuple(missing))
