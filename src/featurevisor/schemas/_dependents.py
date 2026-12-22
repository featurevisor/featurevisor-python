"""Which fields to validate again when another changes, worked out from a schema as written."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from ._derived import non_null_branch, takes_null
from ._engine import Resolver, inputs_of
from ._json import ABSENT
from ._keywords import inputs_of_source, read_keywords
from ._nodes import child_of, follow_node, reference_of
from ._paths import ITEMS, Step, format_steps, join_key, parse_path, same_step
from ._variants import variants_of
from ._views import (Written, _child_at, _children, _join_dots, _owner_of, _placed, some_node, writes_of)

# The keywords that list an object's fields, so a change to one changes those fields rather than the object.
_LISTS_FIELDS = ("required", "dependentRequired")


def _reshaped_by(operation: dict[str, Any], written: Written, resolve: Resolver) -> dict[str, Any]:
    """A node with the shapes of its oneOf as an operation that writes some leaves them."""
    node = follow_node(written.before, resolve)
    shapes = child_of(node, "oneOf")
    rest = written.rest
    # The whole list, one shape in the place of another, or one beside the others.
    others = [shape for at, shape in enumerate(shapes if isinstance(shapes, list) else [])
              if operation.get("op") != "set" or (len(rest) > 1 and at != rest[1])]
    value = operation.get("value", ABSENT)
    return {**(node or {}), "oneOf": others + (value if isinstance(value, list) else [value])}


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


def _lists_fields(written: Written) -> bool:
    """Whether an operation writes into one of those lists, so the fields it names are asked for or not, and no
    more."""
    return bool(written.rest) and written.rest[0] in _LISTS_FIELDS


def _changed_fields(operation: dict[str, Any], written: Written, listed: Callable[[str, str], list[Any]],
                    resolve: Resolver) -> list[str]:
    """The fields, relative to a node, that one of its mutation's operations changes: the field it writes into,
    or for a change to what that object requires, every field it names. One that sets or removes a whole list
    changes every field the list can hold too, whether the node, another mutation or a schema it reaches into
    put it there. A change to messages changes no rule."""
    if _lists_fields(written):
        keyword = written.rest[0]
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
        return [join_key(written.at, name) for name in names]
    return [written.at] if written.at else []


def _is_inside(path: str, around: str) -> bool:
    """Whether a path as reads_of writes it leads inside what another does."""
    return len(path) > len(around) and path[len(around)] in ".[" and path.startswith(around)


def _around(path: str) -> list[str]:
    """Every path a path leads inside, as _is_inside has it."""
    return [path[:end] for end, character in enumerate(path) if character in ".["]


def _can_hold_object(node: Any, resolve: Resolver) -> bool:
    """Whether a field's rules can take an object, so it can be there with nothing in it."""
    target = reference_of(node, resolve) if isinstance(node, dict) and isinstance(node.get("schema"), str) else node
    return isinstance(target, dict) and (target.get("type") == "object" or isinstance(target.get("properties"), dict)
                                         or isinstance(target.get("oneOf"), list))


def _own_fields(node: Any, resolve: Resolver, listed: dict[str, None], required: dict[str, None],
                seen: Sequence[str]) -> None:
    """Collects the names of an object's own fields, its variants' too, and of those it requires, since an open
    object can require a key it does not list."""
    if not isinstance(node, dict):
        return
    key = node.get("schema")
    if isinstance(key, str):
        if key not in seen:
            _own_fields(reference_of(node, resolve), resolve, listed, required, [*seen, key])
        return
    if isinstance(node.get("properties"), dict):
        listed.update(dict.fromkeys(node["properties"]))
    if isinstance(node.get("required"), list):
        required.update(dict.fromkeys(str(name) for name in node["required"]))
    if isinstance(node.get("oneOf"), list):
        for branch in node["oneOf"]:
            _own_fields(branch, resolve, listed, required, seen)


def _paths_inside(node: Any, at: str, resolve: Resolver, found: dict[str, None], seen: Sequence[str] = ()) -> None:
    """Collects the path of everything inside a node at a place, at every depth."""
    if not isinstance(node, dict):
        return
    key = node.get("schema")
    if isinstance(key, str):
        if key not in seen:
            _paths_inside(reference_of(node, resolve), at, resolve, found, [*seen, key])
        return
    for child, name, many in _children(node):
        path = _child_at(at, name, many)
        if name or many:
            found[path] = None
        _paths_inside(child, path, resolve, found, seen)


@dataclass
class Dependents:
    """The fields to validate again when another changes, by what that one is read as."""

    index: dict[str, list[str]]
    reaching: dict[str, list[str]]
    """Those of them whose rules change inside them too, where the others are only asked for or told of."""
    _parsed: dict[str, list[Step]] = field(default_factory=dict)

    def steps(self, path: str) -> list[Step]:
        """A path of the index as steps, parsed once for as long as the index is kept."""
        found = self._parsed.get(path)
        if found is None:
            found = self._parsed[path] = parse_path(path)
        return found


def dependents_of(node: Any, resolve: Resolver) -> Dependents:
    """Which fields, relative to a node, to validate again when another changes: for each field the conditions of
    a mutation or an issue entry read, at any depth and through references, the fields that mutation changes and
    the field that entry reports at, whether its conditions match now or not, as reads_of writes paths. An
    entry's params read too, since its message words what they read. An entry also waits while a field it reads,
    or its own, is malformed, so what can change the rules there changes the entry's answer, and any rule reads
    an excluded field as absent."""
    # Each list is a dict's keys, so it keeps its order and finds a name at once.
    index: dict[str, dict[str, None]] = {}
    reaching: dict[str, dict[str, None]] = {}
    entries: list[tuple[list[str], str]] = []
    # The fields a field excludes or asks for, by that field, and whether it excludes them.
    decides: dict[tuple[str, str, bool], None] = {}
    # The places that hold an object, which is there once it is asked for, even with no value in it, and the
    # fields it then requires.
    objects: dict[str, list[str]] = {}
    # The places whose `required` a mutation writes, and those it writes whole, which can change what an object
    # always requires.
    rewritten: set[str] = set()
    # The fields mutations require in an object, by the object's place.
    brought: dict[str, list[str]] = {}
    # What mutations write, by its place, and the fields they write whole, which the schema need not list.
    parts: list[tuple[str, Any]] = []
    wholes: list[tuple[str, str, bool]] = []
    # The field that tells an object's variants apart, by the object's place.
    telling: dict[str, str] = {}

    def add(read: str, target: str, reaches: bool = False) -> None:
        if not target or target == read:
            return
        index.setdefault(read, {})[target] = None
        if reaches:
            reaching.setdefault(read, {})[target] = None

    # A field told of what is inside it is a dependent of itself, so a change inside finds it.
    def add_self(target: str) -> None:
        if target:
            index.setdefault(target, {})[target] = None

    def reaches(read: str, target: str) -> bool:
        return target in reaching.get(read, ())

    # Choosing another variant takes away the fields of the one before.
    def takes_away(by: str, gone: str) -> None:
        add(by, gone, True)
        decides[(by, gone, True)] = None

    def choose(current: dict[str, Any], at: str) -> None:
        variants = variants_of(current, resolve)
        # Items that repeat, and a value that fits no shape or several, are told at the list and the choice.
        if current.get("uniqueItems") is True or (variants is None and non_null_branch(current, resolve) is None):
            add_self(at)
        if variants is None:
            return
        by = telling[at] = join_key(at, variants.key)
        for branch, _constant in variants.branches:
            for name in branch["properties"]:
                takes_away(by, join_key(at, name))

    def visit(current: Any, at: str, seen: Sequence[str], owner: str | None = None) -> None:
        if not isinstance(current, dict):
            return
        if owner is not None:
            for keyword in read_keywords(current):
                inputs_of_source(current[keyword], lambda path: add(_join_dots(owner, path), at))
        writes = writes_of(current, resolve)

        def listed(field_at: str, keyword: str) -> list[Any]:
            return [operation.get("value") for _mutation, operation, written in writes
                    if written.at == field_at and written.rest and written.rest[0] == keyword]

        for mutation, operation, written in writes:
            part, rest = written.part, written.rest
            place = _placed(at, written.at)
            fields = _changed_fields(operation, written, listed, resolve)
            # A field written whole, or in another variant, is excluded, or not, as what is written says.
            excludes = (not rest or rest[0] == "oneOf"
                        or some_node(part, resolve, lambda each: "excluded" in each))
            required = bool(rest) and rest[0] == "required"
            if not rest or required:
                rewritten.add(place)
            parts.append((place, part))
            if not rest and written.owner is not None:
                wholes.append((place, _placed(at, written.owner), written.in_branch))
            _names_in(child_of(part, "required"), brought.setdefault(place, []))
            inside_too = not _lists_fields(written)

            def changed(path: str, fields: list[str] = fields, excludes: bool = excludes,
                        inside_too: bool = inside_too, required: bool = required) -> None:
                by = _join_dots(at, path)
                for changed_field in fields:
                    target = _placed(at, changed_field)
                    add(by, target, inside_too)
                    if excludes or required:
                        decides[(by, target, excludes)] = None

            inputs_of(mutation.get("conditions"), changed)
            # What it writes reads once the mutation matches, as what the node holds does.
            visit(part, place, seen, _owner_of(at, written, owner))
            if rest and rest[0] == "oneOf" and operation.get("op") != "remove":
                choose(_reshaped_by(operation, written, resolve), place)
        if isinstance(current.get("issues"), list):
            for entry in current["issues"]:
                if not isinstance(entry, dict):
                    continue
                target = _join_dots(at, entry["path"]) if isinstance(entry.get("path"), str) else at
                reads: list[str] = []
                inputs_of(entry.get("conditions"), lambda path: reads.append(_join_dots(at, path)))
                params = entry.get("params")
                if isinstance(params, dict):
                    for param in params.values():
                        inputs_of_source(param, lambda path: reads.append(_join_dots(at, path)))
                entries.append((reads, target))
        choose(current, at)
        if isinstance(current.get("dependentRequired"), dict):
            for trigger, listed_names in current["dependentRequired"].items():
                names: list[str] = []
                _names_in(listed_names, names)
                by = join_key(at, trigger)
                for asked in names:
                    add(by, join_key(at, asked))
                    decides[(by, join_key(at, asked), False)] = None
        key = current.get("schema")
        if isinstance(key, str) and key not in seen:
            visit(reference_of(current, resolve), at, [*seen, key], owner)
        for child, name, many in _children(current):
            visit(child, _child_at(at, name, many), seen, at if name or many == "*" else owner)

    visit(node, "", [])
    for at, owner, in_branch in wholes:
        if in_branch and owner in telling:
            takes_away(telling[owner], at)
    added = dict.fromkeys(at for at, _owner, _in_branch in wholes)
    for at, part in parts:
        _paths_inside(part, at, resolve, added)

    # An optional object left with no values once read is not there, so each field inside one decides whether
    # its own fields are asked for, at every depth, the fields mutations add too. One its parent always requires
    # is there whatever its fields hold, so they decide nothing.
    def optional(child: Any, path: str, always: bool, seen: Sequence[str]) -> None:
        if not _can_hold_object(child, resolve):
            return
        listed: dict[str, None] = {}
        required = dict.fromkeys(brought.get(path, ()))
        _own_fields(child, resolve, listed, required, seen)
        # Two variants can each hold a group of one name.
        objects.setdefault(path, []).extend(join_key(path, name) for name in required)
        if always:
            return
        listed.update(required)
        fields = [join_key(path, name) for name in listed]
        found: dict[str, None] = {}
        _paths_inside(child, path, resolve, found, seen)
        found.update(dict.fromkeys(each for each in added if _is_inside(each, path)))
        for read in found:
            for each in fields:
                add(read, each)

    def optionals(current: Any, at: str, seen: Sequence[str]) -> None:
        if not isinstance(current, dict):
            return
        key = current.get("schema")
        if isinstance(key, str):
            if key not in seen:
                optionals(reference_of(current, resolve), at, [*seen, key])
            return
        for child, name, many in _children(current):
            path = _child_at(at, name, many)
            # Items, open values and branches are never left out for being empty, and a mutation can change what
            # the parent requires.
            always = not name or (isinstance(current.get("required"), list) and name in current["required"]
                                  and at not in rewritten and not takes_null(child, resolve))
            optional(child, path, always, seen)
            optionals(child, path, seen)

    optionals(node, "", [])
    for at, part in parts:
        if at in added:
            optional(part, at, False, [])
        optionals(part, at, [])
    for by, field_, excludes in decides:
        if not excludes:
            for each in objects.get(field_, ()):
                add(by, each)
    # Entries judge no shape themselves, so one pass over what the rest can change is enough.
    shaped = list(index.items())
    for reads, target in entries:
        for read in reads:
            add(read, target)
        add_self(target)
        waits_for = [*reads, target]
        for changed_read, targets in shaped:
            if any(held == each or _is_inside(held, each) or (_is_inside(each, held) and reaches(changed_read, held))
                   for held in targets for each in waits_for):
                add(changed_read, target)
    _follow(index, reaches, add, decides, objects)
    return Dependents({read: list(targets) for read, targets in index.items()},
                      {read: list(targets) for read, targets in reaching.items()})


def _follow(index: dict[str, dict[str, None]], reaches: Callable[[str, str], bool],
            add: Callable[[str, str, bool], None], decides: dict[tuple[str, str, bool], None],
            objects: dict[str, list[str]]) -> None:
    """Rules read an excluded field as absent, which changes what holds it too, and an empty object as there only
    once it is asked for. So what decides either decides what they answer too, through as many fields as decide
    about one another in turn."""
    # Every read, with its place in order, and those inside each path.
    known = {read: at for at, read in enumerate(dict.fromkeys([*index, *(by for by, _field, _excludes in decides)]))}
    within: dict[str, list[str]] = {}
    for read in known:
        for around in _around(read):
            within.setdefault(around, []).append(read)
    leads: dict[str, dict[str, None]] = {}
    for by, field_, excludes in decides:
        found = [field_] if field_ in known and (excludes or field_ in objects) else []
        if excludes:
            found += within.get(field_, [])
            found += [around for around in _around(field_) if around in known]
            found.sort(key=known.__getitem__)
        if found:
            leads.setdefault(by, {}).update(dict.fromkeys(found))
    # What each field names before any of this is added, since a walk reaches every step itself.
    own = {read: list(targets) for read, targets in index.items()}
    for by in leads:
        # A list beside the set, which grows while it is walked.
        walked = [by]
        seen = {by}
        for read in walked:
            for following in leads.get(read, ()):
                if following not in seen:
                    seen.add(following)
                    walked.append(following)
        for read in walked:
            for target in own.get(read, ()):
                add(by, target, reaches(read, target))


def canonical_read(steps: Sequence[Step]) -> str:
    """A path as reads_of writes it, with [] for every index."""
    return format_steps([ITEMS if step.kind == "index" else step for step in steps])


def place_dependent(dependent: Sequence[Step], read: Sequence[Step], changed: Sequence[Step]) -> list[Step]:
    """A dependent's path for a form library, by the row and the key of the field that changed where the two
    share a list or an open object, so a row's dependents are that row's: items[].price for items.2.room is
    items.2.price, and labels.*.note for labels.nl.text is labels.nl.note. What they do not share keeps [] and *.
    read is what the change was found by, as reads_of writes it."""
    placed: list[Step] = []
    shared = True
    for at, step in enumerate(dependent):
        shared = shared and at < len(changed) and at < len(read) and same_step(step, read[at])
        placed.append(changed[at] if shared else step)
    return placed
