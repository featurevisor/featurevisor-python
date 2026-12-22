"""What a handle derives from its node: constraints, choices, what a field renders as, field order and annotations."""

from __future__ import annotations

import math
from typing import Any, Callable, TypeVar

from ._engine import Resolver, is_const_list, numbers_of, option_entry
from ._json import ABSENT, is_number, same, truthy
from ._paths import join_key
from ._nodes import annotations_of, child_of
from ._types import FieldConstraints, SchemaOption, make_option
from ._variants import resolve_node

T = TypeVar("T")


def non_null_branch(node: dict[str, Any], resolve: Resolver, value: Any = ABSENT) -> dict[str, Any] | None:
    """The branch a nullable field's rules come from: a oneOf whose other branches only allow null."""
    if not isinstance(node.get("oneOf"), list):
        return node
    branches = [branch for branch in (resolve_node(each, resolve, value) for each in node["oneOf"])
                if branch is not None and not ("const" in branch and branch["const"] is None)]
    return branches[0] if len(branches) == 1 else None


def nullable_of(node: dict[str, Any], resolve: Resolver, value: Any = ABSENT) -> dict[str, Any] | None:
    """The branch that holds the rules of a nullable node, or None for a node that is not one."""
    return non_null_branch(node, resolve, value) if isinstance(node.get("oneOf"), list) else None


def _rules_of(node: Any, resolve: Resolver) -> dict[str, Any] | None:
    """The node a field's rules are read from: what it references, and a nullable one's other branch."""
    resolved = resolve_node(node, resolve)
    return non_null_branch(resolved, resolve) if resolved is not None else None


def is_object_node(node: dict[str, Any] | None) -> bool:
    if not node:
        return False
    return node.get("type") == "object" or ("type" not in node and isinstance(node.get("properties"), dict))


def takes_null(node: Any, resolve: Resolver, seen: set[int] | None = None) -> bool:
    """Whether a node takes null: a const null, an enum listing it, or a oneOf branch that does."""
    resolved = resolve_node(node, resolve)
    seen = set() if seen is None else seen
    if resolved is None or id(resolved) in seen:
        return False
    seen.add(id(resolved))
    if "const" in resolved:
        return resolved["const"] is None
    if isinstance(resolved.get("enum"), list):
        return None in resolved["enum"]
    return isinstance(resolved.get("oneOf"), list) and any(
        takes_null(branch, resolve, seen) for branch in resolved["oneOf"])


def _is_boolean_choice(values: list[Any] | None) -> bool:
    """Whether choices are a box to tick: booleans, null aside, with one answer, such as const true for accepting
    terms. Two answers, true and false, are a yes or no question, which no unticked box can answer."""
    return values is not None and any(isinstance(value, bool) for value in values) and all(
        isinstance(value, bool) or value is None for value in values) and (
        not any(value is True for value in values) or not any(value is False for value in values))


def _empty_fails(rules: dict[str, Any], resolve: Resolver) -> bool:
    """Whether an input left empty fails a field's rules, as required tells a browser. An unchecked box reads as
    false and a required list with nothing chosen as [], so each passes unless its rules say otherwise. A
    nullable field, which reads it as None, never reaches here."""
    if rules.get("type") == "array":
        return is_number(rules.get("minItems")) and rules["minItems"] > 0
    values = _values_of(rules, resolve)
    if values is None:
        return rules.get("type") != "boolean"
    return not _is_boolean_choice(values) or not any(value is False for value in values)


def _range_of(rules: dict[str, Any]) -> dict[str, Any]:
    """A number's min, max and step. An integer above an exclusive bound starts at the next one, and a multiple
    at the next multiple, since a browser counts steps from min. A decimal has no next value, so its exclusive
    bound stays."""
    minimum, maximum, exclusive_minimum, exclusive_maximum, multiple_of = numbers_of(rules)
    integer = rules.get("type") == "integer"
    result: dict[str, Any] = {}
    if exclusive_minimum is None and exclusive_maximum is None and not multiple_of and not integer:
        if minimum is not None:
            result["min"] = minimum
        if maximum is not None:
            result["max"] = maximum
        return result
    step = (multiple_of or 1) if integer else None

    def limit(bound: Any, exclusive: Any, round_: Callable[[float], int], towards: int) -> Any:
        limits = [] if bound is None else [bound]
        if exclusive is not None:
            limits.append(exclusive + towards if integer and _is_whole(exclusive) else exclusive)
        if not limits:
            return None
        tightest = max(limits) if towards == 1 else min(limits)
        return tightest if step is None else round_(tightest / step) * step

    low = limit(minimum, exclusive_minimum, math.ceil, 1)
    high = limit(maximum, exclusive_maximum, math.floor, -1)
    if low is not None:
        result["min"] = low
    if high is not None:
        result["max"] = high
    if step is not None:
        result["step"] = step
    return result


def _is_whole(value: Any) -> bool:
    return isinstance(value, int) or (isinstance(value, float) and value.is_integer())


def constraints_of(node: Any, required: bool, resolve: Resolver) -> FieldConstraints:
    """The HTML validation attributes a node's rules imply, with required from the object it sits in."""
    resolved = resolve_node(node, resolve)
    rules = non_null_branch(resolved, resolve) if resolved is not None else None
    is_required = required and not takes_null(resolved, resolve) and (rules is None or _empty_fails(rules, resolve))
    if rules is None:
        return FieldConstraints(required=is_required)
    kind = rules.get("type")
    if kind == "string":
        return FieldConstraints(required=is_required,
                           min_length=rules["minLength"] if is_number(rules.get("minLength")) else None,
                           max_length=rules["maxLength"] if is_number(rules.get("maxLength")) else None)
    if kind in ("integer", "number"):
        found = _range_of(rules)
        return FieldConstraints(required=is_required, min=found.get("min"), max=found.get("max"), step=found.get("step"))
    if kind == "array":
        return FieldConstraints(required=is_required, multiple=True,
                                min_items=rules["minItems"] if is_number(rules.get("minItems")) else None,
                                max_items=rules["maxItems"] if is_number(rules.get("maxItems")) else None)
    return FieldConstraints(required=is_required)


def _by_path(node: Any, resolve: Resolver, read: Callable[[Any, bool], T | None]) -> dict[str, T]:
    """What read says of each field of an object by dot path, nested objects included and lists left to their
    rows' handles, for the fields it says something of."""
    result: dict[str, T] = {}
    # The objects on the way to this one, so a schema that comes back to itself stops,
    # while one used by two fields, such as an address, is walked for each.
    chain: list[int] = []

    def collect(current: dict[str, Any], prefix: str) -> None:
        if id(current) in chain:
            return
        chain.append(id(current))
        properties = current.get("properties") if isinstance(current.get("properties"), dict) else {}
        listed = current.get("required")
        required: list[Any] = listed if isinstance(listed, list) else []
        for key, child in properties.items():  # type: ignore[union-attr]
            # A key a path would read otherwise is quoted, as a handle's path writes it.
            path = join_key(prefix, key)
            found = read(child, key in required)
            if found is not None:
                result[path] = found
            rules = _rules_of(child, resolve)
            if rules is not None and is_object_node(rules):
                collect(rules, path)
        chain.pop()

    rules = _rules_of(node, resolve)
    if rules is not None and is_object_node(rules):
        collect(rules, "")
    return result


def field_constraints_of(node: Any, resolve: Resolver) -> dict[str, FieldConstraints]:
    """An object's fields' constraints by dot path, nested objects included and lists left to their rows' handles."""
    return _by_path(node, resolve, lambda child, required: constraints_of(child, required, resolve))


def _choices_of(node: Any, resolve: Resolver, branch: bool = False,
                chain: tuple[int, ...] = ()) -> list[SchemaOption] | None:
    """A node's choices in the order its rules list them, each as its value with what the schema says about it.
    chain holds the nodes on the way, so a loop stops while two branches naming one schema both count."""
    resolved = resolve_node(node, resolve)
    if resolved is None or id(resolved) in chain:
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
            found = _choices_of(each, resolve, listed, chain)
            if found is None:
                return None
            for option in found:
                if not any(same(other.value, option.value) for other in choices):
                    choices.append(option)
        return choices
    if resolved.get("type") == "array" and "items" in resolved:
        return _choices_of(resolved["items"], resolve, False, chain)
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
    resolved = _rules_of(node, resolve)
    properties = resolved.get("properties") if resolved else None
    if not isinstance(properties, dict):
        return []
    order = (annotations_of(node, resolve) or {}).get("order")
    if order is None:
        order = child_of(resolved.get("annotations"), "order")  # type: ignore[union-attr]
    first: list[str] = []
    for key in order if isinstance(order, list) else []:
        if isinstance(key, str) and key in properties and key not in first:
            first.append(key)
    return first + sorted(key for key in properties if key not in first)


def allows_other_keys(node: Any, resolve: Resolver) -> bool:
    """Whether an object takes keys its properties do not list: any, for one without properties."""
    resolved = _rules_of(node, resolve)
    if resolved is None:
        return False
    return truthy(resolved.get("additionalProperties")) or not isinstance(resolved.get("properties"), dict)


def render_as_of(node: Any, resolve: Resolver, chain: tuple[int, ...] = ()) -> str | None:
    """What a node's rules make a field, or None for a oneOf of shapes. chain holds the nodes on the way, so a
    schema that comes back to itself, such as a list of such lists, stops."""
    resolved = resolve_node(node, resolve)
    if resolved is None or id(resolved) in chain:
        return None
    chain = (*chain, id(resolved))
    if isinstance(resolved.get("enum"), list) or "const" in resolved or is_const_list(resolved, resolve):
        return "boolean" if _is_boolean_choice(_values_of(resolved, resolve)) else "select"
    if isinstance(resolved.get("oneOf"), list):
        # A nullable field is what its other branch is.
        rules = non_null_branch(resolved, resolve)
        return render_as_of(rules, resolve, chain) if rules is not None else None
    kind = resolved.get("type")
    if kind == "string":
        return {"date": "date", "date-time": "date-time", "semver": "version"}.get(resolved.get("format"), "text")  # type: ignore[arg-type]
    if kind == "array":
        return "multiselect" if render_as_of(resolved.get("items"), resolve, chain) == "select" else "list"
    if kind in ("integer", "number"):
        return "number"
    if kind == "boolean":
        return "boolean"
    return "object" if is_object_node(resolved) else None
