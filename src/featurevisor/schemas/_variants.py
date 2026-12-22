"""A oneOf whose branches are objects told apart by one field, which holds another constant in each."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ._json import ABSENT, same, stringify, truthy
from ._nodes import MAX_REFERENCE_DEPTH, Resolver, annotations_of, child_of, follow_node


@dataclass
class Variants:
    """The field that tells the branches apart, such as method, and each branch with the constant it holds."""

    key: str
    branches: list[tuple[dict[str, Any], Any]]


@dataclass
class Known:
    edition: int
    """The edition of the schemas it was found in, since the branches and their fields can reference any of them."""
    found: Variants | None
    settled: dict[int, dict[str, Any]] = field(default_factory=dict)


def _fields_of(node: dict[str, Any]) -> dict[str, Any]:
    properties = node.get("properties")
    return properties if isinstance(properties, dict) else {}


def _constant_at(branch: dict[str, Any], key: str, resolve: Resolver) -> Any:
    """The constant a branch's field holds, or ABSENT for a field that holds no one text, number or boolean."""
    fields = _fields_of(branch)
    if key not in fields:
        return ABSENT
    resolved = follow_node(fields[key], resolve)
    value = resolved.get("const", ABSENT) if resolved is not None else ABSENT
    return ABSENT if value is None or isinstance(value, (dict, list)) else value


def _find(nodes: list[dict[str, Any] | None], resolve: Resolver) -> Variants | None:
    branches = [node for node in nodes
                if isinstance(node, dict) and isinstance(node.get("properties"), dict)
                and node.get("type", "object") == "object"]
    if len(branches) < 2 or len(branches) != len(nodes):
        return None
    # In name order, so every SDK finds the same one. Lint refuses a second.
    for key in sorted(_fields_of(branches[0])):
        values = [_constant_at(branch, key, resolve) for branch in branches]
        if all(value is not ABSENT and not any(same(value, other) for other in values[:index])
               for index, value in enumerate(values)):
            return Variants(key, list(zip(branches, values)))
    return None


def _known_of(node: dict[str, Any], resolve: Resolver) -> Known | None:
    branches = node.get("oneOf")
    if not isinstance(branches, list):
        return None
    cache = resolve.memo("variants")
    # Read before the schemas are, so what an older one says is never kept as the newer edition's.
    edition = resolve.edition()
    entry = cache.get(node)
    if entry is None or entry.edition != edition:
        nodes = [follow_node(branch, resolve) for branch in branches]
        # A branch that is the node itself would be a variant of itself without end, which lint refuses.
        if any(each is node for each in nodes):
            return None
        entry = Known(edition, _find(nodes, resolve))
        cache.put(node, entry)
    return entry


def variants_of(node: dict[str, Any], resolve: Resolver) -> Variants | None:
    """The variants a node has, or None for one that has none."""
    entry = _known_of(node, resolve)
    return entry.found if entry is not None else None


def _chosen(variants: Variants, value: Any) -> int:
    """The branch a value says it is, or -1 while its field is missing or holds no branch's constant."""
    given = child_of(value, variants.key)
    for index, (_branch, constant) in enumerate(variants.branches):
        if same(constant, given):
            return index
    return -1


def _assign(*sources: Any) -> dict[str, Any]:
    """The keys of each map in turn, over those before."""
    merged: dict[str, Any] = {}
    for source in sources:
        if isinstance(source, dict):
            merged.update(source)
    return merged


def _listed(first: Any, second: Any) -> list[Any]:
    return [*(first if isinstance(first, list) else []), *(second if isinstance(second, list) else [])]


def _choice_of(node: dict[str, Any], variants: Variants, resolve: Resolver) -> Any:
    """The field that tells the variants apart, as a form offers it: a choice of every variant, with what each
    branch's annotations say about it, under what the node itself says of the field beside its oneOf."""
    shared = child_of(node.get("properties"), variants.key)
    if isinstance(shared, dict) and ("schema" in shared or "enum" in shared):
        return shared
    options: dict[str, Any] = {}
    for index, (_branch, constant) in enumerate(variants.branches):
        said = dict(annotations_of(node["oneOf"][index], resolve) or {})
        said.pop("order", None)
        if said:
            options[constant if isinstance(constant, str) else stringify(constant)] = said
    own = shared if isinstance(shared, dict) else {}
    # Followed, since a reference left in would lead to the first branch's constant for every branch.
    first = _fields_of(variants.branches[0][0]).get(variants.key)
    rules = follow_node(first, resolve)
    messages = _assign(child_of(rules, "messages"), child_of(first, "messages"))
    choice = _assign(rules, {"messages": messages}, own, {
        "enum": [constant for _branch, constant in variants.branches],
        "annotations": _assign({"options": options}, own.get("annotations")),
    })
    choice.pop("const", None)
    return choice


def _beside(operation: Any, node: dict[str, Any], required: list[Any]) -> Any:
    """A branch's operation on the variant it is part of. One that sets or removes a whole list or map of the
    branch's, such as its required, leaves what the node shares in place, and says which keys are its own."""
    if not isinstance(operation, dict):
        return operation
    op, path, value = operation.get("op"), operation.get("path"), operation.get("value")
    if not isinstance(path, list) or len(path) != 1 or op not in ("set", "remove"):
        return operation
    keyword = path[0]
    if keyword == "required":
        return {"op": "set", "path": path, "value": [*required, *(value if isinstance(value, list) else [])],
                "own": value if isinstance(value, list) else []}
    if keyword in ("properties", "dependentRequired"):
        return {"op": "set", "path": path, "value": _assign(node.get(keyword), value),
                "own": list(value) if isinstance(value, dict) else []}
    return operation


def _settle(node: dict[str, Any], variants: Variants, index: int, resolve: Resolver) -> dict[str, Any]:
    """A node with one of its branches, or none, as one object: the shared fields, then the branch's own."""
    branch: dict[str, Any] = {} if index == -1 else variants.branches[index][0]
    order = _listed(child_of(node.get("annotations"), "order"), child_of(branch.get("annotations"), "order"))
    required = _listed([variants.key], _listed(node.get("required"), branch.get("required")))
    settled: dict[str, Any] = {
        "type": "object",
        "properties": _assign(node.get("properties"), branch.get("properties"),
                              {variants.key: _choice_of(node, variants, resolve)}),
        "required": list(dict.fromkeys(required)),
        "annotations": _assign(node.get("annotations"), {"order": order} if order else None),
    }
    # Nobody can say which keys are extra before a variant is chosen.
    if index == -1:
        settled["additionalProperties"] = True
    else:
        additional = branch.get("additionalProperties")
        additional = node.get("additionalProperties", ABSENT) if additional is None else additional
        if additional is not ABSENT:
            settled["additionalProperties"] = additional
    if truthy(node.get("dependentRequired")) or truthy(branch.get("dependentRequired")):
        settled["dependentRequired"] = _assign(node.get("dependentRequired"), branch.get("dependentRequired"))
    # The node's own messages, mutations and issues apply around its variants, and a branch's inside it.
    for keyword in ("oneOf", "messages", "issues"):
        if keyword in branch:
            settled[keyword] = branch[keyword]
    if isinstance(branch.get("mutations"), list):
        shared = _listed([variants.key], node.get("required"))
        settled["mutations"] = [
            {**mutation, "operations": [_beside(each, node, shared) for each in mutation["operations"]]}
            if isinstance(mutation, dict) and isinstance(mutation.get("operations"), list) else mutation
            for mutation in branch["mutations"]]
    return settled


class Unchosen(dict[str, Any]):
    """The node of variants no value has chosen yet, which take any key only until one is chosen: its
    additionalProperties says only that nobody can tell an extra key yet, not that any key is a field."""


def _settled_at(node: dict[str, Any], entry: Known, index: int, resolve: Resolver) -> dict[str, Any]:
    settled = entry.settled.get(index)
    if settled is None:
        made = _settle(node, entry.found, index, resolve)  # type: ignore[arg-type]
        settled = entry.settled[index] = Unchosen(made) if index == -1 else made
    return settled


def variant_for(node: dict[str, Any], value: Any, resolve: Resolver) -> dict[str, Any] | None:
    """A node with variants as one object for a value: its shared fields with those of the variant the value
    says it is, and with none of any variant before it says. None for a node without variants. The same object
    each time, so what is compiled from it is kept."""
    entry = _known_of(node, resolve)
    if entry is None or entry.found is None:
        return None
    return _settled_at(node, entry, _chosen(entry.found, value), resolve)


def variant_with(node: dict[str, Any], key: str, resolve: Resolver) -> dict[str, Any] | None:
    """The first variant that has a field the variants do not share, for a path no value has chosen one for."""
    entry = _known_of(node, resolve)
    if entry is None or entry.found is None:
        return None
    index = next((at for at, (branch, _constant) in enumerate(entry.found.branches) if key in _fields_of(branch)), -1)
    return _settled_at(node, entry, index, resolve)


def of_variant(node: dict[str, Any], key: str, resolve: Resolver) -> bool:
    """Whether a field belongs to one of a node's variants, rather than to them all."""
    variants = variants_of(node, resolve)
    return variants is not None and any(key in _fields_of(branch) for branch, _constant in variants.branches)


def stray_fields(node: dict[str, Any], value: Any, resolve: Resolver) -> list[str]:
    """The fields a value holds that belong only to variants it is not, such as a card's on a bank transfer."""
    variants = variants_of(node, resolve)
    if variants is None or not isinstance(value, dict):
        return []
    own = _fields_of(variant_for(node, value, resolve))  # type: ignore[arg-type]
    return [key for key in value if key not in own and of_variant(node, key, resolve)]


def resolve_node(node: Any, resolve: Resolver, value: Any = ABSENT) -> dict[str, Any] | None:
    """What a node says of a value: the node a reference leads to, and for one with variants, its shared fields
    with those of the variant the value says it is. Without a value, the shared fields alone."""
    resolved = follow_node(node, resolve)
    # A variant can have variants of its own, and a schema that is a variant of itself has them without end.
    for _ in range(MAX_REFERENCE_DEPTH):
        if resolved is None:
            break
        variant = variant_for(resolved, value, resolve)
        if variant is None:
            break
        resolved = variant
    return resolved
