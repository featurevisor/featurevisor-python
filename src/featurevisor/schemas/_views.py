"""What a handle's members describe with an input: rules with every matching mutation applied, at every depth."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Sequence

from ._engine import (Matcher, Resolver, condition_tree, has_mutations, inputs_of, matching_mutations, reads_outside, required_keys,
                      sole_branch)
from ._json import ABSENT, is_held, key_of, same
from ._keywords import (READ_KEYWORDS, Reader, describe_keywords, inputs_of_source, is_default_read, read_keywords)
from ._nodes import INLINED, MAX_REFERENCE_DEPTH, child_of, follow_node, reference_of
from ._paths import MAX_PATH_STEPS, Step, join_key, join_paths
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


@dataclass
class OutsideReads:
    """What a schema reads from outside its value: conditions to answer, and sources to read."""

    conditions: list[Any] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)


def _outside_sources(source: Any, into: list[dict[str, Any]]) -> None:
    """The parts of a source that read outside the value: an attribute or a variable, and a lookup's table and key."""
    if not isinstance(source, dict) or isinstance(source.get("input"), str):
        return
    if isinstance(source.get("lookup"), dict):
        if not isinstance(source["lookup"].get("table"), dict):
            _outside_sources(source["lookup"], into)
        _outside_sources(source.get("key"), into)
        return
    into.append(source)


def _outside_leaves(conditions: Any, reads: OutsideReads) -> None:
    """The leaves of conditions that read outside the value, each alone, and the sources compared with it."""
    tree = condition_tree(conditions)
    if tree is ABSENT:
        return
    if isinstance(tree, list):
        for each in tree:
            _outside_leaves(each, reads)
        return
    if isinstance(tree, str):
        if tree != "*":
            reads.conditions.append(tree)
        return
    if not isinstance(tree, dict):
        return
    groups = [group for group in ("and", "or", "not") if group in tree]
    for group in groups:
        _outside_leaves(tree[group], reads)
    if groups:
        return
    source = tree.get("valueFrom")
    if isinstance(tree.get("input"), str):
        # The value's own side is the input, so only the other side reads outside.
        _outside_sources(source, reads.sources)
        return
    if isinstance(source, dict) and isinstance(source.get("input"), str):
        # Compared with a field, so what the leaf's own side reads is what can change.
        if isinstance(tree.get("attribute"), str):
            reads.sources.append({"attribute": tree["attribute"]})
        elif isinstance(tree.get("variable"), str):
            reads.sources.append({"variable": tree["variable"], "path": tree.get("path")} if tree.get("feature") is None
                                 else {"feature": tree["feature"], "variable": tree["variable"], "path": tree.get("path")})
        return
    reads.conditions.append(tree)


def outside_reads_of(node: Any, resolve: Resolver) -> OutsideReads:
    """What a schema reads from outside its value, at any depth, through references and what its mutations
    write: the leaves of its mutations' and issue entries' conditions, each alone, and every attribute, variable
    or table its keywords, defaults and entries' params read."""
    reads = OutsideReads()
    seen: list[Any] = []

    def collect(each: dict[str, Any]) -> bool:
        if any(each is other for other in seen):
            return False
        seen.append(each)
        for keyword in read_keywords(each):
            _outside_sources(each[keyword], reads.sources)
        if is_default_read(each):
            _outside_sources(child_of(each.get("annotations"), "default"), reads.sources)
        for listed in (each.get("mutations"), each.get("issues")):
            if not isinstance(listed, list):
                continue
            for entry in listed:
                if not isinstance(entry, dict):
                    continue
                _outside_leaves(entry.get("conditions"), reads)
                if isinstance(entry.get("params"), dict):
                    for param in entry["params"].values():
                        _outside_sources(param, reads.sources)
        for _mutation, _operation, written in writes_of(each, resolve):
            if isinstance(written.part, dict):
                some_node(written.part, resolve, collect)
        return False

    some_node(node, resolve, collect)
    return reads


def holds_entries(node: Any, resolve: Resolver) -> bool:
    """Whether a schema has issues entries at any depth, or a mutation that writes them, through references too."""
    return some_node(node, resolve, lambda each: (isinstance(each.get("issues"), list) and bool(each["issues"]))
                     or (isinstance(each.get("mutations"), list) and any(
                         isinstance(mutation, dict) and isinstance(mutation.get("operations"), list) and any(
                             isinstance(operation, dict) and isinstance(operation.get("path"), list)
                             and "issues" in operation["path"] for operation in mutation["operations"])
                         for mutation in each["mutations"])))


def reads_input_condition(conditions: Any) -> bool:
    """Whether conditions read the value at their node, through input or a valueFrom that reads it."""
    found: list[bool] = []
    inputs_of(conditions, lambda _path: found.append(True))
    return bool(found)


def context_only(match: Matcher) -> Matcher:
    """A matcher for what describes a schema without an input: conditions that read the input do not match, and
    those that read only the context, or nothing, as *, are answered."""
    return lambda conditions, reader: not reads_input_condition(conditions) and match(conditions, reader)


def context_mutates(node: Any, resolve: Resolver) -> bool:
    """Whether a schema has mutations, at any depth and through references, whose conditions read the context
    alone."""
    return some_node(node, resolve, lambda each: isinstance(each.get("mutations"), list) and any(
        isinstance(mutation, dict) and mutation.get("conditions") != "*"
        and not reads_input_condition(mutation.get("conditions")) for mutation in each["mutations"]))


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


def reads_form_again(node: Any, resolve: Resolver) -> bool:
    """Whether a schema has mutations or variants, so how its form data reads depends on what was read."""
    return some_node(node, resolve, lambda each: (isinstance(each.get("mutations"), list) and bool(each["mutations"]))
                     or variants_of(each, resolve) is not None)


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
    """Whether place puts a value at every step of a path: it is not too long, and no index is too far past
    its list."""
    if len(steps) > MAX_PATH_STEPS:
        return False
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
    """Values with a value at a path, so the fields around it read as they will: the values themselves where
    they hold it already, as they do for every field of a form but the one that changes, or a copy. [] and *
    name no one place."""
    if not steps:
        return value
    step, rest = steps[0], steps[1:]
    if step.kind == "key":
        held = values.get(step.key, ABSENT) if isinstance(values, dict) else ABSENT
        placed = place(None if held is ABSENT else held, rest, value)
        # Nothing placed is no key at all, so an object holding no other has no values.
        if is_held(placed, held) and (held is not ABSENT or isinstance(values, dict)):
            return values
        copy = dict(values) if isinstance(values, dict) else {}
        if placed is ABSENT:
            copy.pop(step.key, None)
        else:
            copy[step.key] = placed
        return copy
    if step.kind == "index":
        items = values if isinstance(values, list) else []
        # An index far past the list, which a request can name, places nothing: no list grows to meet it.
        if step.index >= len(items) + PLACE_PAD:
            return values
        within = step.index < len(items)
        placed = place(items[step.index] if within else None, rest, value)
        if within and is_held(placed, items[step.index]):
            return values
        items = [*items, *([None] * (step.index + 1 - len(items)))]
        items[step.index] = placed
        return items
    return values


def _join_dots(at: str, path: str) -> str:
    """A dot path, as conditions and entries write the fields they read, from a node's path, written as field
    takes paths, a key quoted where a path would read it otherwise."""
    if path == "":
        return at
    result = at
    for part in path.split("."):
        result = join_key(result, part)
    return result


def _child_at(at: str, name: str | None, many: str | None) -> str:
    """Where a child of a node sits: a field by its key, the items of a list, or the values of an open object."""
    if name is not None:
        return join_key(at, name)
    if many == "[]":
        return f"{at}[]"
    return join_paths(at, "*") if many else at


def _placed(at: str, path: str) -> str:
    """A path relative to a node, which may be the node's own or start at its items, joined to the node's."""
    if not path:
        return at
    return join_paths(at, path)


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
    in_branch: bool
    """Whether the field is one branch's of the object's oneOf, so choosing another takes it away."""
    past: list[tuple[str, dict[str, Any]]]
    """The schemas its path goes past, each with the field that references it."""


# The operations that write one item into a list, where the others write what their path names.
_ADDS_ITEM = ("append", "prepend", "appendUnique")


def _written_by(operation: dict[str, Any], node: dict[str, Any], resolve: Resolver) -> Written:
    """Follows an operation's path through properties, items and references to the field it writes into."""
    path = operation["path"]
    at = ""
    owner: str | None = None
    before: Any = node
    index = 0
    entered = in_branch = False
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
            at = join_key(at, following)
            before = child_of(child_of(before, "properties"), following)
            in_branch, entered = entered, False
            index += 2
        elif path[index] == "items":
            at = f"{at}[]"
            before = child_of(before, "items")
            in_branch = entered = False
            index += 1
        elif (path[index] == "oneOf" and isinstance(following, int) and not isinstance(following, bool)
                and index + 2 < len(path)):
            # A branch's fields sit where the node's do. A whole branch is a change to the list.
            branches = child_of(before, "oneOf")
            before = branches[following] if isinstance(branches, list) and 0 <= following < len(branches) else ABSENT
            entered = True
            index += 2
        else:
            break
    rest = list(path[index:])
    part = operation.get("value", ABSENT)
    if operation.get("op") in _ADDS_ITEM:
        part = [part]
    for step in range(len(rest) - 1, -1, -1):
        key = rest[step]
        part = {key: part} if isinstance(key, str) else [part]
    return Written(at, owner, before, rest, part, in_branch, past)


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


def reads_of(node: Any, resolve: Resolver) -> list[str]:
    """The fields, relative to a node, that its rules read beside the one they judge: those the conditions of its
    mutations and issues name, those that bring others through dependentRequired, and those a keyword looks up
    its value by, at any depth and through references, as field takes paths: accountType, address.country or
    items[].room."""
    reads: dict[str, None] = {}

    def add(path: str) -> None:
        reads[path] = None

    def visit(current: Any, at: str, seen: Sequence[str], owner: str | None = None) -> None:
        if not isinstance(current, dict):
            return
        # A lookup's key is a field beside this one, which nothing names from the field itself.
        if owner is not None:
            for keyword in read_keywords(current):
                inputs_of_source(current[keyword], lambda path: add(_join_dots(owner, path)))
        for keyword in ("mutations", "issues"):
            listed = current.get(keyword)
            if not isinstance(listed, list):
                continue
            for entry in listed:
                inputs_of(entry.get("conditions") if isinstance(entry, dict) else None,
                          lambda path: add(_join_dots(at, path)))
        # What a mutation writes reads once it matches, as what the node holds does.
        for _mutation, _operation, written in writes_of(current, resolve):
            visit(written.part, _placed(at, written.at), seen, _owner_of(at, written, owner))
        # What tells variants apart is read, to know which fields there are.
        variants = variants_of(current, resolve)
        if variants is not None:
            add(join_key(at, variants.key))
        # A key that brings others is read, to know whether they are required.
        if isinstance(current.get("dependentRequired"), dict):
            for trigger in current["dependentRequired"]:
                add(join_key(at, trigger))
        key = current.get("schema")
        if isinstance(key, str) and key not in seen:
            visit(reference_of(current, resolve), at, [*seen, key], owner)
        for child, name, many in _children(current):
            visit(child, _child_at(at, name, many), seen, at if name or many == "*" else owner)

    visit(node, "", [])
    return list(reads)


def _is_choice(field: Any, value: Any, resolve: Resolver) -> bool:
    """Whether a value is one of a field's choices now, or the field has none. A list of choices is, while one of
    its items still is."""
    from ._derived import options_of
    options = options_of(field, resolve)
    if not options:
        return True

    def offered(item: Any) -> bool:
        return any(same(option.value, item) for option in options)

    return any(offered(item) for item in value) if isinstance(value, list) else offered(value)


def progress_of(node: Any, value: Any, adjust: Adjust, resolve: Resolver, read: Reader | None = None) -> SchemaProgress:
    """The fields required now in a value, by dots with each row's index, with each node's matching mutations
    applied for the value at it, inside the objects, open keys and rows the value holds, and those of them
    without a value. A field that is not there is absent, as validation reads it."""
    required: list[str] = []
    missing: list[str] = []

    # seen is the schemas followed at this place in the value, which going deeper into it starts again, so a
    # schema that holds itself counts at every depth, as far as validating follows one.
    def visit(current: Any, at: str, held: Any, depth: int = 0, seen: Sequence[str] = ()) -> None:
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
            visit(branch, at, held, depth, followed)
            return
        if isinstance(held, list):
            if "items" not in resolved:
                return
            for index, item in enumerate(held):
                visit(resolved["items"], join_paths(at, str(index)), item, depth + 1)
            return
        if not isinstance(held, dict):
            return
        properties = resolved["properties"] if isinstance(resolved.get("properties"), dict) else None
        from ._reading import holds_object
        keys = required_keys(resolved, held)
        for name in keys:
            field = child_of(properties, name)
            # An object is no field to fill: its own required fields are, below.
            if child_of(field, "excluded") is True or holds_object(field, resolve):
                continue
            path = join_key(at, name)
            given = held.get(name, ABSENT)
            required.append(path)
            # The choices it has now, such as those a lookup by another field gives.
            choices = (describe_keywords(field, read, held) if read is not None and isinstance(field, dict)
                       and read_keywords(field) else field)
            if given is ABSENT or given == [] and isinstance(given, list) or not _is_choice(choices, given, resolve):
                missing.append(path)
        if properties:
            # In name order, which every SDK can follow whatever its maps keep. A required object nothing was
            # entered for counts what it asks for.
            for name in sorted(properties):
                if name in held:
                    visit(properties[name], join_key(at, name), held[name], depth + 1)
                elif (name in keys and child_of(properties[name], "excluded") is not True
                      and holds_object(properties[name], resolve)):
                    visit(properties[name], join_key(at, name), {}, depth + 1, followed)
        additional = resolved.get("additionalProperties")
        if isinstance(additional, dict):
            # A key that is not text is no JSON, and no path names it.
            for name in sorted(key for key in held if isinstance(key, str) and key not in (properties or ())):
                visit(additional, join_key(at, name), held[name], depth + 1)

    visit(node, "", value)
    return SchemaProgress(tuple(required), tuple(missing))
