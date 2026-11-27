"""What a handle's members describe with an input: rules with every matching mutation applied, at every depth."""

from __future__ import annotations

import json
from typing import Any, Callable, Sequence

from ._engine import Resolver, has_mutations, matching_mutations, mutated_rules
from ._paths import Step


def adjuster(resolve: Resolver, context: dict[str, Any], schema: str) -> Callable[[Any, Any], Any]:
    """Applies a node's mutations whose conditions match the value at it and the context."""

    def adjust(node: Any, value: Any) -> Any:
        if not has_mutations(node):
            return node
        try:
            return mutated_rules(node, matching_mutations(node, value, context, resolve, schema))
        except Exception:  # noqa: BLE001
            return node

    return adjust


def _map_children(node: dict[str, Any], map_child: Callable[[Any, str | None, str | None], Any]) -> dict[str, Any]:
    """A copy of a node with each child mapped: a property with its key, items and an open object's values with [] or *."""
    copy = dict(node)
    if isinstance(node.get("properties"), dict):
        copy["properties"] = {key: map_child(child, key, None) for key, child in node["properties"].items()}
    if isinstance(node.get("items"), dict):
        copy["items"] = map_child(node["items"], None, "[]")
    if isinstance(node.get("additionalProperties"), dict):
        copy["additionalProperties"] = map_child(node["additionalProperties"], None, "*")
    if isinstance(node.get("oneOf"), list):
        copy["oneOf"] = [map_child(branch, None, None) for branch in node["oneOf"]]
    return copy


def resolve_tree(node: Any, value: Any, adjust: Callable[[Any, Any], Any], resolve: Resolver, seen: Sequence[str] = ()) -> Any:
    """A node's subtree for a value, with the matching mutations applied at every node
    for the value there. References are inlined, so each use of a schema, such as a
    billing and a shipping address, resolves for its own value. Items and the
    values of an open object resolve for no value, since each is its own."""
    current = adjust(node, value)
    if not isinstance(current, dict):
        return current
    key = current.get("schema")
    if not isinstance(key, str):
        return _map_children(current, lambda child, name, many: resolve_tree(
            child, None if many else (value.get(name) if isinstance(value, dict) else None) if name else value,
            adjust, resolve, seen))
    target = resolve.node(key) if key not in seen else None
    if target is None:
        return current
    inner = resolve_tree(target, value, adjust, resolve, [*seen, key])
    # The reference's own annotations win over the referenced schema's, as they do outside a view.
    return {**inner, "annotations": {**(inner.get("annotations") or {}), **(current.get("annotations") or {})}}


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
        while len(items) <= step.index:
            items.append(None)
        items[step.index] = place(items[step.index], rest, value)
        return items
    return values


def _inputs_of(conditions: Any, found: Callable[[Any], None]) -> None:
    """Calls back with the input paths conditions read, in input and valueFrom, through every group."""
    # Datafiles can carry conditions as JSON text, as features' are.
    if isinstance(conditions, str):
        text = conditions.strip()
        if not text[:1] in ("{", "[", '"'):
            return
        try:
            conditions = json.loads(text)
        except ValueError:
            return
    if isinstance(conditions, list):
        for item in conditions:
            _inputs_of(item, found)
        return
    if not isinstance(conditions, dict):
        return
    found(conditions.get("input"))
    if isinstance(conditions.get("valueFrom"), dict):
        found(conditions["valueFrom"].get("input"))
    for group in ("and", "or", "not"):
        _inputs_of(conditions.get(group), found)


def reads_of(node: Any, resolve: Resolver) -> list[str]:
    """The fields, relative to a node, that the conditions of its mutations and issues
    read, at any depth and through references, as at takes paths: accountType,
    address.country or items[].room."""
    reads: list[str] = []

    def join(at: str, path: str) -> str:
        return f"{at}.{path}" if at else path

    def visit(current: Any, at: str, seen: Sequence[str]) -> None:
        if not isinstance(current, dict):
            return
        for name in ("mutations", "issues"):
            for entry in current.get(name) or []:
                def add(path: Any) -> None:
                    if isinstance(path, str) and join(at, path) not in reads:
                        reads.append(join(at, path))
                _inputs_of(entry.get("conditions") if isinstance(entry, dict) else None, add)
        key = current.get("schema")
        if isinstance(key, str) and key not in seen:
            visit(resolve.node(key), at, [*seen, key])
        if isinstance(current.get("properties"), dict):
            for name, child in current["properties"].items():
                visit(child, join(at, name), seen)
        if "items" in current:
            visit(current["items"], at + "[]", seen)
        if "additionalProperties" in current:
            visit(current["additionalProperties"], join(at, "*"), seen)
        for branch in current.get("oneOf") or []:
            visit(branch, at, seen)

    visit(node, "", [])
    return reads
