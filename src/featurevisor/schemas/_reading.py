"""Reads a value once, before any rule sees it: what is excluded or blank is not there, and text is trimmed."""

from __future__ import annotations

from typing import Any, Sequence

from ._derived import is_object_node, non_null_branch
from ._engine import Resolver, required_keys, sole_branch
from ._json import ABSENT, is_same, key_of, trimmed
from ._nodes import MAX_REFERENCE_DEPTH, child_of, reference_of
from ._variants import of_variant, resolve_node, stray_fields, variant_for, variants_of
from ._views import Adjust, some_node, writes_of


_FLAT = frozenset((str, int, float, bool))


def _is_blank(value: Any) -> bool:
    """Whether a value says nothing was entered: None, NaN, or text that is empty or all white space."""
    if value is None:
        return True
    if isinstance(value, str):
        return trimmed(value) == ""
    return isinstance(value, float) and value != value


def _is_excluded(node: Any) -> bool:
    """Whether a node is left out of its object, whatever its value is."""
    return isinstance(node, dict) and node.get("excluded") is True


def _reads_differently(node: dict[str, Any]) -> bool:
    """Whether a node's own keywords change how a value is read."""
    return "excluded" in node or node.get("blank") == "absent" or node.get("trim") is True


def holds_object(field: Any, resolve: Resolver) -> bool:
    """Whether a field holds an object: its own, a schema's it references, one with variants or a nullable one's."""
    node = resolve_node(field, resolve)
    return node is not None and bool(is_object_node(node) or is_object_node(non_null_branch(node, resolve)))


def _has_object_field(node: dict[str, Any], resolve: Resolver) -> bool:
    """Whether a node has a field that holds an object, which is absent when it is left with no values."""
    properties = node.get("properties")
    return isinstance(properties, dict) and any(holds_object(field, resolve) for field in properties.values())


def _not_asked_for(node: dict[str, Any], value: dict[str, Any], empty: list[str]) -> list[str]:
    """Of an object's keys whose own object holds nothing, as a form's untouched group does, those that nothing
    asks for, which are not there. One that is asked for is there, and so can bring others in turn."""
    held = {key: each for key, each in value.items() if key not in empty}
    left = empty
    while left:
        required = required_keys(node, held)
        asked = [key for key in left if key in required]
        if not asked:
            break
        held.update((key, value[key]) for key in asked)
        left = [key for key in left if key not in required]
    return left


def _holds(value: Any) -> bool:
    if isinstance(value, list):
        return any(_holds(item) for item in value)
    return isinstance(value, dict) and (_reads_differently(value) or any(_holds(item) for item in value.values()))


def reads_input(node: Any, resolve: Resolver) -> bool:
    """Whether a value is read otherwise than as given anywhere under a node, or can be once a mutation matches,
    so a schema that never does costs nothing more."""
    return some_node(node, resolve, lambda each: (
        _reads_differently(each) or _has_object_field(each, resolve) or variants_of(each, resolve) is not None
        or any(_holds(written.part) for _mutation, _operation, written in writes_of(each, resolve))))


class _Reading:
    """Reads a value as a schema's rules see it, which is also what a form sends:

    - a field that is excluded is not there,
    - a field whose node says blank: absent is not there when it holds None, NaN, or text that is empty or all
      white space,
    - text whose node says trim: true has no white space around it,
    - a field of a variant that the value does not say it is is not there.

    Only a field can be absent, so the value itself and a list's items never are. What nothing changes is shared
    with the value given, which is never changed. Under a oneOf, a value is read as the one branch that takes its
    kind says, and is left as given where several take it, until judging it says which one did, for settled.

    A node's mutations match the value as it is read, and can change how it is read, so the two are settled
    together: each round reads the value given under the mutations that matched the round before, until the
    same ones match. Lint refuses a field whose exclusion depends on itself, which is all that could keep them
    from settling, and one round per mutation is then enough."""

    def __init__(self, adjust: Adjust, resolve: Resolver, keep_excluded: bool = False) -> None:
        self._keep_excluded = keep_excluded
        self._adjust = adjust
        self._resolve = resolve
        # A value that nests through references is read once for each schema it meets, however many rounds the
        # nodes around it take. Each entry keeps the value and the node it is named by.
        # Both are made when a reference or a oneOf first needs them, which most validations never do.
        self._known: dict[int, tuple[Any, dict[int, tuple[Any, Any]]]] | None = None
        # By the oneOf and the value, the branch that took it and how that branch read it.
        self._taken: dict[int, tuple[Any, dict[Any, tuple[Any, Any, Any]]]] | None = None
        self._differs = False
        self._settling = False

    def _under(self, node: Any, value: Any, depth: int) -> Any:
        """The value as a node's rules read it, after the mutations that match it are applied to the node. A
        child is read in this frame where it has no mutations of its own to settle, so a value nested as deep
        as validating follows it does not run out of Python's stack."""
        if not isinstance(node, dict):
            return value
        # Text, a number or a boolean under a node with no reference and no oneOf reads as given, or trimmed.
        kind = type(value)
        if kind in _FLAT and "schema" not in node and "oneOf" not in node:
            return trimmed(value) if kind is str and node.get("trim") is True else value
        resolve = self._resolve
        reference = node.get("schema")
        if isinstance(reference, str):
            target = reference_of(node, resolve)
            # Validating fails closed at the same depth, so nothing past it needs reading.
            if target is None or depth >= MAX_REFERENCE_DEPTH:
                return value
            read = self._read if "mutations" in target else self._under
            if not isinstance(value, (dict, list)):
                return read(target, value, depth + 1)
            known = self._known
            if known is None:
                known = self._known = {}
            entry = known.get(id(value))
            if entry is None:
                entry = known[id(value)] = (value, {})
            found = entry[1].get(id(target))
            if found is None:
                found = entry[1][id(target)] = (target, read(target, value, depth + 1))
            return found[1]
        variant = variant_for(node, value, resolve)
        if variant is not None:
            if depth >= MAX_REFERENCE_DEPTH:
                return value
            # Fields of a variant the value is not are left over from another choice, as an excluded one is.
            stray = [] if self._keep_excluded else stray_fields(node, value, resolve)
            own = value
            if stray:
                own = dict(value)
                for key in stray:
                    del own[key]
            return self._read(variant, own, depth + 1)
        if isinstance(node.get("oneOf"), list):
            branch = sole_branch(node, value, resolve)
            if branch is not None:
                return self._read(branch, value, depth)
            if self._settling:
                taken = self._taken.get(id(node)) if self._taken is not None else None
                took = taken[1].get(key_of(value)) if taken is not None and taken[0] is node else None
                if took is not None:
                    return self._read(took[1], took[2], depth)
            return value
        if isinstance(value, str):
            return trimmed(value) if node.get("trim") is True else value
        if isinstance(value, list):
            items = node.get("items")
            if not isinstance(items, dict):
                return value
            read = self._read if "mutations" in items else self._under
            read_items: list[Any] = []
            same_items = True
            for item in value:
                found = read(items, item, depth)
                same_items = same_items and is_same(found, item)
                read_items.append(found)
            return value if same_items else read_items
        if not isinstance(value, dict):
            return value
        properties, additional = node.get("properties"), node.get("additionalProperties")
        copy: dict[str, Any] | None = None
        empty: list[str] | None = None
        for key, given in value.items():
            key_is_own = isinstance(properties, dict) and key in properties
            field = properties[key] if key_is_own and isinstance(properties, dict) else additional
            if not isinstance(field, dict):
                continue
            excluded = "excluded" in field and field["excluded"] is True
            if "schema" not in field and "oneOf" not in field:
                # Nothing to look through, so only a field that says blank: absent can be blank.
                blank = field.get("blank") == "absent" and _is_blank(given)
            else:
                blank = _is_blank(given) and child_of(resolve_node(field, resolve), "blank") == "absent"
            # A saved excluded value is a value, since it starts with it for when it applies.
            absent = (excluded and not self._keep_excluded) or blank
            read_value: Any = None
            if not absent:
                if given is None:
                    continue
                kind = type(given)
                if kind in _FLAT and "mutations" not in field and "schema" not in field and "oneOf" not in field:
                    read_value = trimmed(given) if kind is str and field.get("trim") is True else given
                else:
                    read_value = (self._read if "mutations" in field else self._under)(field, given, depth)
                if key_is_own and type(read_value) is dict and not read_value and holds_object(field, resolve):
                    if empty is None:
                        empty = []
                    empty.append(key)
                if read_value is given or is_same(read_value, given):
                    continue
            if copy is None:
                copy = dict(value)
            if absent:
                del copy[key]
            else:
                copy[key] = read_value
        if empty is not None:
            untouched = _not_asked_for(node, value if copy is None else copy, empty)
            if untouched:
                if copy is None:
                    copy = dict(value)
                for key in untouched:
                    del copy[key]
        return value if copy is None else copy

    def _read(self, node: Any, value: Any, depth: int = 0) -> Any:
        if value is None or value is ABSENT:
            return value
        # It was read before it was judged, so the mutations that match it now are those that did.
        if self._settling:
            return self._under(self._adjust(node, value), value, depth)
        rounds = len(node["mutations"]) if isinstance(node, dict) and isinstance(node.get("mutations"), list) else 0
        rules = self._adjust(node, value)
        for _ in range(rounds):
            found = self._under(rules, value, depth)
            if is_same(found, value):
                return found
            following = self._adjust(node, found)
            if following is rules:
                return found
            rules = following
        return self._under(rules, value, depth)

    def read(self, node: Any, value: Any) -> Any:
        return self._read(node, value)

    def excludes(self, node: Any, path: Sequence[str], value: Any) -> bool:
        resolve = self._resolve
        current, at = node, value
        for part in path:
            rules = self._adjust(current, at)
            depth = 0
            while isinstance(rules, dict) and isinstance(rules.get("schema"), str) and depth < MAX_REFERENCE_DEPTH:
                rules = self._adjust(reference_of(rules, resolve), at)
                depth += 1
            properties = child_of(resolve_node(rules, resolve, at), "properties")
            current = child_of(properties, part)
            # Neither an excluded field applies, nor one of a variant the value does not say it is.
            if _is_excluded(current):
                return True
            if current is ABSENT and isinstance(rules, dict) and of_variant(rules, part, resolve):
                return True
            at = child_of(at, part)
        return False

    def took(self, node: Any, value: Any, branch: Any, read: Any) -> None:
        taken = self._taken
        if taken is None:
            taken = self._taken = {}
        entry = taken.get(id(node))
        if entry is None:
            entry = taken[id(node)] = (node, {})
        entry[1][key_of(value)] = (value, branch, read)
        self._differs = self._differs or not is_same(read, value)

    def settled(self, node: Any, value: Any) -> Any:
        if not self._differs:
            return value
        self._known = None
        self._settling = True
        try:
            return self._read(node, value)
        finally:
            self._settling = False
            self._known = None


def reading_of(adjust: Adjust, resolve: Resolver, keep_excluded: bool = False) -> _Reading:
    """How a validation or a view reads values, with what applies a node's matching mutations."""
    return _Reading(adjust, resolve, keep_excluded)
