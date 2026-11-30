"""What a handle derives from its node: constraints, choices, what a field renders as, field order and annotations."""

from __future__ import annotations

from typing import Any, Callable, TypeVar

from ._engine import Resolver, annotations_of, is_const_list, option_entry, resolve_node
from ._json import is_number, same
from ._types import Constraints, SchemaOption, make_option


T = TypeVar("T")


def non_null_branch(node: dict[str, Any], resolve: Resolver) -> dict[str, Any] | None:
    """The branch a nullable field's rules come from: a oneOf whose other branches only allow null."""
    if not isinstance(node.get("oneOf"), list):
        return node
    branches = [branch for branch in (resolve_node(each, resolve) for each in node["oneOf"])
                if branch is not None and not ("const" in branch and branch["const"] is None)]
    return branches[0] if len(branches) == 1 else None


def is_object_node(node: dict[str, Any] | None) -> bool:
    if not node:
        return False
    return node.get("type") == "object" or ("type" not in node and isinstance(node.get("properties"), dict))


def takes_null(node: Any, resolve: Resolver, depth: int = 0) -> bool:
    """Whether a node takes null: a const null, an enum listing it, or a oneOf branch that does."""
    resolved = resolve_node(node, resolve)
    if resolved is None or depth > 64:
        return False
    if "const" in resolved:
        return resolved["const"] is None
    if isinstance(resolved.get("enum"), list):
        return None in resolved["enum"]
    return isinstance(resolved.get("oneOf"), list) and any(takes_null(branch, resolve, depth + 1) for branch in resolved["oneOf"])


def _is_boolean_choice(values: list[Any] | None) -> bool:
    return values is not None and any(isinstance(value, bool) for value in values) and all(
        isinstance(value, bool) or value is None for value in values)


def _empty_fails(rules: dict[str, Any], resolve: Resolver) -> bool:
    """Whether an input left empty fails a field's rules, as required tells a browser."""
    if rules.get("type") == "boolean":
        return False
    if rules.get("type") == "array":
        return is_number(rules.get("minItems")) and rules["minItems"] > 0
    values = _values_of(rules, resolve)
    return not _is_boolean_choice(values) or not any(value is False for value in values or [])


def constraints_of(node: Any, required: bool, resolve: Resolver) -> Constraints:
    resolved = resolve_node(node, resolve)
    rules = non_null_branch(resolved, resolve) if resolved is not None else None
    is_required = required and not takes_null(resolved, resolve) and (rules is None or _empty_fails(rules, resolve))
    if rules is None:
        return Constraints(required=is_required)
    kind = rules.get("type")
    if kind == "string":
        return Constraints(required=is_required,
                           min_length=int(rules["minLength"]) if is_number(rules.get("minLength")) else None,
                           max_length=int(rules["maxLength"]) if is_number(rules.get("maxLength")) else None)
    if kind in ("integer", "number"):
        return Constraints(required=is_required,
                           min=rules["minimum"] if is_number(rules.get("minimum")) else None,
                           max=rules["maximum"] if is_number(rules.get("maximum")) else None,
                           step=1 if kind == "integer" else None)
    return Constraints(required=is_required, multiple=kind == "array")


def _by_path(node: Any, resolve: Resolver, read: Callable[[Any, bool], T | None]) -> dict[str, T]:
    """What read says of each field of an object by dot path, nested objects included and lists left to their
    rows' handles, for the fields it says something of."""
    result: dict[str, T] = {}
    # The objects on the way to this one, so a schema that comes back to itself stops,
    # while one used by two fields, such as an address, is walked for each.
    chain: list[int] = []

    def collect(current: dict[str, Any], prefix: str, depth: int) -> None:
        properties = current.get("properties")
        if not isinstance(properties, dict) or depth > 64 or id(current) in chain:
            return
        chain.append(id(current))
        listed = current.get("required")
        required: list[Any] = listed if isinstance(listed, list) else []
        for key, child in properties.items():
            path = prefix + key
            found = read(child, key in required)
            if found is not None:
                result[path] = found
            resolved = resolve_node(child, resolve)
            if is_object_node(resolved):
                collect(resolved, path + ".", depth + 1)  # type: ignore[arg-type]
        chain.pop()

    resolved = resolve_node(node, resolve)
    if is_object_node(resolved):
        collect(resolved, "", 0)  # type: ignore[arg-type]
    return result


def field_constraints_of(node: Any, resolve: Resolver) -> dict[str, Constraints]:
    """An object's fields' constraints by dot path, nested objects included and lists left to their rows' handles."""
    return _by_path(node, resolve, lambda child, required: constraints_of(child, required, resolve))


def _choices_of(node: Any, resolve: Resolver, branch: bool = False, depth: int = 0,
                chain: tuple[int, ...] = ()) -> list[SchemaOption] | None:
    """A node's choices in the order its rules list them, each as its value with what the schema says about it.
    `chain` holds the nodes on the way, so a loop stops while two branches naming one schema both count."""
    resolved = resolve_node(node, resolve)
    if resolved is None or depth > 64 or id(resolved) in chain:
        return None
    chain = (*chain, id(resolved))
    if isinstance(resolved.get("enum"), list):
        return [make_option(value, option_entry(resolved, value)) for value in resolved["enum"]]
    if "const" in resolved:
        return [make_option(resolved["const"], annotations_of(node, resolve) if branch else None)]
    if isinstance(resolved.get("oneOf"), list):
        # Only a list of choices gives its branches' annotations to the choices. Any other branch's are a field's.
        listed = is_const_list(resolved, resolve)
        choices: list[SchemaOption] = []
        for each in resolved["oneOf"]:
            found = _choices_of(each, resolve, listed, depth + 1, chain)
            if found is None:
                return None
            for option in found:
                if not any(same(other.value, option.value) for other in choices):
                    choices.append(option)
        return choices
    if resolved.get("type") == "array" and "items" in resolved:
        return _choices_of(resolved["items"], resolve, False, depth + 1, chain)
    return None


def _values_of(node: Any, resolve: Resolver) -> list[Any] | None:
    choices = _choices_of(node, resolve)
    return None if choices is None else [choice.value for choice in choices]


def options_of(node: Any, resolve: Resolver) -> list[SchemaOption]:
    return _choices_of(node, resolve) or []


def field_options_of(node: Any, resolve: Resolver) -> dict[str, list[SchemaOption]]:
    """An object's fields' choices by dot path, only for fields that list some."""
    return _by_path(node, resolve, lambda child, required: _choices_of(child, resolve))


def field_keys_of(node: Any, resolve: Resolver) -> list[str]:
    """The keys of an object's fields, the ones its order lists first, then the rest in name order,
    by code point, as every SDK orders them."""
    resolved = resolve_node(node, resolve)
    properties = resolved.get("properties") if resolved else None
    if not isinstance(properties, dict):
        return []
    keys = list(properties)
    order = (annotations_of(node, resolve) or {}).get("order")
    first: list[str] = []
    for key in order if isinstance(order, list) else []:
        if key in properties and key not in first:
            first.append(key)
    return first + sorted(key for key in keys if key not in first)


def render_as_of(node: Any, resolve: Resolver, depth: int = 0, chain: tuple[int, ...] = ()) -> str | None:
    """What a node's rules make a field, or None for a oneOf of shapes. `chain` holds the nodes on the way,
    so a schema that comes back to itself, such as a list of such lists, stops."""
    resolved = resolve_node(node, resolve)
    if resolved is None or depth > 64 or id(resolved) in chain:
        return None
    chain = (*chain, id(resolved))
    if isinstance(resolved.get("enum"), list) or "const" in resolved or is_const_list(resolved, resolve):
        return "boolean" if _is_boolean_choice(_values_of(resolved, resolve)) else "select"
    if isinstance(resolved.get("oneOf"), list):
        # A nullable field is what its other branch is.
        rules = non_null_branch(resolved, resolve)
        return render_as_of(rules, resolve, depth + 1, chain) if rules is not None else None
    kind = resolved.get("type")
    if kind == "string":
        return {"date-time": "date-time", "semver": "version"}.get(resolved.get("format"), "text")  # type: ignore[arg-type]
    if kind == "array":
        return "multiselect" if render_as_of(resolved.get("items"), resolve, depth + 1, chain) == "select" else "list"
    if kind in ("integer", "number"):
        return "number"
    if kind == "boolean":
        return "boolean"
    return "object" if is_object_node(resolved) else None
