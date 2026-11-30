"""Compiles schema nodes, as the datafile holds them, into validators: the port of the JavaScript package's engine."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Protocol, Sequence

from ..compare_versions import is_valid_version
from ..conditions import get_portable_timestamp
from ..mutations import apply_variable_operations
from ._json import ABSENT, is_finite_number, is_integer, is_number, is_primitive, kind_of, same, stringify, to_double
from ._messages import Lookup, Scope, Sources, choose_message
from ._paths import is_at_or_inside
from ._patterns import compile_pattern
from ._types import SchemaIssue


Matcher = Callable[[Any, Callable[[str], Any]], bool]
"""Answers a schema's conditions in its package evaluation, with input leaves reading the value at the node."""


@dataclass
class Run:
    """One validation: where issues go and how they are worded."""

    schema: str
    sources: Sources
    translate: Callable[[SchemaIssue, Any], str | None] | None
    match: Matcher
    """Answers conditions in the schema's package evaluation, with the context its modules leave."""
    issues: list[SchemaIssue] = field(default_factory=list)
    trial: bool = False
    """Counting oneOf branches only notes whether a branch failed, without wording anything."""
    failed: bool = False
    shapes: list[list[Any]] = field(default_factory=list)
    """The paths of the issues of shape found so far, which hold back the issues entries that read them."""
    depth: int = 0
    """How many references the walk follows at this point, which only a value nested as deep can need."""

    def trial_run(self) -> Run:
        return Run(self.schema, self.sources, self.translate, self.match, trial=True, depth=self.depth)


@dataclass
class Position:
    """Where validation is in a value: its path, its message path and the schema messages around it."""

    path: list[Any]
    lookup: Lookup


Validator = Callable[[Any, Run, Position], None]


class Resolver(Protocol):
    def resolve(self, key: str) -> tuple[dict[str, Any], Validator] | None: ...
    def node(self, key: str) -> dict[str, Any] | None: ...
    def reference_too_deep(self, schema: str) -> None: ...
    def unsupported_pattern(self, pattern: str) -> None: ...
    def mutation_failed(self, schema: str, error: Exception) -> None: ...
    def check_failed(self, schema: str, check: str, path: str, error: BaseException) -> None: ...


# The most references a validation follows inside one another, which limits how deep a value can nest
# through them: a tree whose nodes each reference the tree's schema can be 128 levels deep. A loop of
# references at one value, which lint rejects, reaches the limit too. Past it, the walk fails closed.
MAX_REFERENCE_DEPTH = 128

# Issues after which an object's issues could not trust the values they compare, format among them,
# since the operators that read timestamps and versions cannot compare a value that is neither.
SHAPE_CODES = frozenset({"type", "required", "enum", "const", "additionalProperties", "oneOf", "schemaNotFound",
                         "format"})


def report(run: Run, at: Position, code: str, params: dict[str, Any], own: str | None = None) -> None:
    """Reports an issue at a position, which holds the issue's path and where its message is looked for."""
    run.failed = True
    if code in SHAPE_CODES:
        run.shapes.append(list(at.path))
    if run.trial:
        return
    lookup = at.lookup
    # The field's title, so a message can say {title} is required.
    if lookup.title is not None:
        params = {**params, "title": lookup.title}
    message = choose_message(code, params, at.path, lookup, run.sources, own)
    run.issues.append(SchemaIssue(message, tuple(at.path), code, params, run.schema))


def translate_issues(run: Run, start: int = 0) -> None:
    """Hands each issue from an index on to the instance's translator, the last step of its wording,
    once mutations have named theirs, so a translator sees `mutation` too."""
    translate = run.translate
    if translate is None:
        return
    for index in range(start, len(run.issues)):
        issue = run.issues[index]
        message = translate(issue, run.sources.info)
        if isinstance(message, str):
            run.issues[index] = replace(issue, message=message)


def missing_field(path: Sequence[Any], mpath: Sequence[str], scopes: Sequence[Scope], field_node: Any,
                  resolve: Resolver) -> Position:
    """Where a missing field's issue sits: at the field, worded by the messages for that field, with its title."""
    return Position(list(path), Lookup(list(mpath), own_scopes(field_node, len(mpath), resolve, list(scopes)),
                                       title_of(field_node, resolve)))


def annotations_of(node: Any, resolve: Resolver, seen: set[str] | None = None) -> dict[str, Any] | None:
    """A node's annotations, over those of the schema it references, so the reference's own win."""
    if not isinstance(node, dict):
        return None
    own = node.get("annotations") if isinstance(node.get("annotations"), dict) else None
    schema = node.get("schema")
    seen = set() if seen is None else seen
    if not isinstance(schema, str) or schema in seen:
        return own
    seen.add(schema)
    referenced = annotations_of(resolve.node(schema), resolve, seen)
    if referenced is not None and own is not None:
        return {**referenced, **own}
    return own if own is not None else referenced


def title_of(node: Any, resolve: Resolver) -> str | None:
    title = (annotations_of(node, resolve) or {}).get("title")
    return title if isinstance(title, str) else None


def option_entry(node: dict[str, Any], value: Any) -> dict[str, Any] | None:
    """What an enum's options annotation says about one value, keyed by the value, or its JSON text."""
    annotations = node.get("annotations")
    options = annotations.get("options") if isinstance(annotations, dict) else None
    if not isinstance(options, dict):
        return None
    entry = options.get(value if isinstance(value, str) else stringify(value))
    return entry if isinstance(entry, dict) else None


def _put_titles(params: dict[str, Any], entries: Sequence[Any]) -> None:
    titles = [entry.get("title") if isinstance(entry, dict) else None for entry in entries]
    if titles and all(isinstance(title, str) for title in titles):
        params["titles"] = titles


def own_scopes(node: Any, base: int, resolve: Resolver, scopes: list[Scope], seen: set[str] | None = None) -> list[Scope]:
    """Schema messages around a field: its own node's, and a referenced schema's root's."""
    if not isinstance(node, dict):
        return scopes
    if isinstance(node.get("messages"), dict):
        scopes.append(Scope(node["messages"], base))
    schema = node.get("schema")
    seen = set() if seen is None else seen
    if isinstance(schema, str) and schema not in seen:
        seen.add(schema)
        own_scopes(resolve.node(schema), base, resolve, scopes, seen)
    return scopes


def resolve_node(node: Any, resolve: Resolver) -> dict[str, Any] | None:
    """The node a reference resolves to, through any chain of references."""
    seen: set[str] | None = None
    current = node
    while isinstance(current, dict):
        schema = current.get("schema")
        if not isinstance(schema, str):
            return current
        # The set of references followed is made only for a node that is one.
        if seen is None:
            seen = set()
        elif schema in seen:
            return None
        seen.add(schema)
        current = resolve.node(schema)
    return None


def _branch_kinds(resolved: dict[str, Any]) -> set[str] | None:
    """The kinds of value a branch takes, or None when the branch alone cannot say."""
    if isinstance(resolved.get("oneOf"), list):
        return None
    kind = resolved.get("type")
    if kind:
        return {"number" if kind == "integer" else str(kind)}
    if "const" in resolved:
        return {kind_of(resolved["const"])}
    if isinstance(resolved.get("enum"), list):
        return {kind_of(option) for option in resolved["enum"]}
    return None


def is_const_list(node: dict[str, Any], resolve: Resolver) -> bool:
    """Whether a node is a oneOf whose every branch is a const, a list of choices like an enum."""
    branches = node.get("oneOf")
    return isinstance(branches, list) and bool(branches) and all(
        (resolved := resolve_node(branch, resolve)) is not None and "const" in resolved for branch in branches)


def _compile_const_list(node: dict[str, Any], resolve: Resolver) -> Validator:
    branches = node["oneOf"]

    def validate(value: Any, run: Run, at: Position) -> None:
        options = [(resolve_node(branch, resolve) or {}).get("const") for branch in branches]
        if not any(same(value, option) for option in options):
            params: dict[str, Any] = {"options": options}
            _put_titles(params, [annotations_of(branch, resolve) for branch in branches])
            report(run, at, "enum", params)

    return validate


def _compile_one_of(node: dict[str, Any], resolve: Resolver) -> Validator:
    if is_const_list(node, resolve):
        return _compile_const_list(node, resolve)
    branch_nodes = node["oneOf"]
    branches = [compile_node(branch, resolve) for branch in branch_nodes]
    # The nodes the branches resolved to when the kinds were last worked out, and the branch that takes each kind
    # of value when no two branches take the same kind, otherwise None.
    cached: tuple[list[dict[str, Any] | None], dict[str, int] | None] | None = None

    def kinds_now() -> dict[str, int] | None:
        """Read each time, since a branch's reference can resolve to another schema, and kept until it does."""
        nonlocal cached
        nodes = [resolve_node(branch, resolve) for branch in branch_nodes]
        current = cached
        if current is not None and all(a is b for a, b in zip(current[0], nodes)):
            return current[1]
        # Disjoint when every branch can say what it takes and no kind repeats across them.
        select: dict[str, int] = {}
        disjoint = True
        for index, resolved in enumerate(nodes):
            kinds = _branch_kinds(resolved) if resolved is not None else None
            if kinds is None or any(kind in select for kind in kinds):
                disjoint = False
                break
            select.update({kind: index for kind in kinds})
        cached = (nodes, select if disjoint else None)
        return cached[1]

    def validate(value: Any, run: Run, at: Position) -> None:
        select = kinds_now()
        if select is not None:
            # The value's type selects a branch, whose own issues are the ones reported.
            selected = select.get(kind_of(value))
            if selected is None:
                report(run, at, "oneOf", {"matches": 0})
            else:
                branches[selected](value, run, at)
            return
        matches = 0
        for branch in branches:
            trial = run.trial_run()
            branch(value, trial, at)
            if not trial.failed:
                matches += 1
        if matches != 1:
            report(run, at, "oneOf", {"matches": matches})

    return validate


def _number_keyword(node: dict[str, Any], key: str) -> Any:
    value = node.get(key)
    return value if is_number(value) else None


def _compile_string(node: dict[str, Any], resolve: Resolver) -> Validator:
    min_length = _number_keyword(node, "minLength")
    max_length = _number_keyword(node, "maxLength")
    format_ = node.get("format")
    source = node.get("pattern") if isinstance(node.get("pattern"), str) else None
    pattern = compile_pattern(source) if source is not None else None

    def validate(value: Any, run: Run, at: Position) -> None:
        if format_ == "date-time" and get_portable_timestamp(value) is None:
            report(run, at, "format", {"format": format_})
        elif format_ == "semver" and not is_valid_version(value):
            report(run, at, "format", {"format": format_})
        if min_length is not None or max_length is not None:
            length = len(value)
            if min_length is not None and length < min_length:
                report(run, at, "minLength", {"minLength": min_length, "length": length})
            if max_length is not None and length > max_length:
                report(run, at, "maxLength", {"maxLength": max_length, "length": length})
        if source is not None:
            if pattern is None:
                # A pattern Python cannot compile fails closed, since no value can be shown to match it.
                resolve.unsupported_pattern(source)
                report(run, at, "pattern", {"pattern": source})
            elif pattern.search(value) is None:
                report(run, at, "pattern", {"pattern": source})

    return validate


def _compile_number(node: dict[str, Any]) -> Validator:
    minimum = _number_keyword(node, "minimum")
    maximum = _number_keyword(node, "maximum")

    def validate(value: Any, run: Run, at: Position) -> None:
        if minimum is not None and to_double(value) < to_double(minimum):
            report(run, at, "minimum", {"minimum": minimum, "value": value})
        if maximum is not None and to_double(value) > to_double(maximum):
            report(run, at, "maximum", {"maximum": maximum, "value": value})

    return validate


def _compile_array(node: dict[str, Any], resolve: Resolver) -> Validator:
    min_items = _number_keyword(node, "minItems")
    max_items = _number_keyword(node, "maxItems")
    items = compile_node(node["items"], resolve) if "items" in node else None
    unique = node.get("uniqueItems") is True

    def validate(value: Any, run: Run, at: Position) -> None:
        if min_items is not None and len(value) < min_items:
            report(run, at, "minItems", {"minItems": min_items, "count": len(value)})
        if max_items is not None and len(value) > max_items:
            report(run, at, "maxItems", {"maxItems": max_items, "count": len(value)})
        if unique:
            for index in range(1, len(value)):
                if any(same(value[earlier], value[index]) for earlier in range(index)):
                    report(run, at, "uniqueItems", {"index": index})
                    break
        mpath = [*at.lookup.mpath, "[]"]
        for index, item in enumerate(value):
            position = Position([*at.path, index], Lookup(mpath, at.lookup.scopes))
            if items is not None:
                items(item, run, position)
            elif not isinstance(item, str):
                # An array without items holds strings only.
                report(run, position, "type", {"type": "string", "received": kind_of(item)})

    return validate


def _compile_object(node: dict[str, Any], resolve: Resolver) -> Validator:
    properties = node["properties"] if isinstance(node.get("properties"), dict) else None
    compiled = {key: compile_node(property_, resolve) for key, property_ in (properties or {}).items()}
    required = [key for key in node.get("required", []) if isinstance(key, str)] if isinstance(node.get("required"), list) else []
    has_additional = "additionalProperties" in node
    additional = node.get("additionalProperties")
    compiled_additional = compile_node(additional, resolve) if isinstance(additional, dict) else None
    # Anything but true or a schema, false included, takes no key beyond properties.
    closed = has_additional and additional is not True and compiled_additional is None

    def validate(value: Any, run: Run, at: Position) -> None:
        # Each key `required` lists must be there, whatever `properties` holds.
        for key in required:
            if key in value:
                continue
            # A missing key's issue is at the key, worded by the messages for that field, with its title.
            report(run, missing_field([*at.path, key], [*at.lookup.mpath, key], at.lookup.scopes,
                                      (properties or {}).get(key), resolve), "required", {"key": key})
        for key, child in value.items():
            if key in compiled:
                compiled[key](child, run, Position([*at.path, key], Lookup([*at.lookup.mpath, key], at.lookup.scopes)))
            elif additional is True:
                continue
            elif compiled_additional is not None:
                compiled_additional(child, run, Position([*at.path, key], Lookup([*at.lookup.mpath, "*"], at.lookup.scopes)))
            elif properties is not None or closed:
                # An extra key has no field of its own, so the object that rejects it words its issue, without a title.
                report(run, Position([*at.path, key], Lookup(at.lookup.mpath, at.lookup.scopes)),
                       "additionalProperties", {"key": key})
            elif not is_primitive(child):
                # Without properties or additionalProperties, an object is flat.
                report(run, Position([*at.path, key], Lookup(at.lookup.mpath, at.lookup.scopes)),
                       "type", {"type": "primitive", "received": kind_of(child)})

    return validate


def _no_value(_value: Any) -> bool:
    return False


_TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "string": lambda value: isinstance(value, str),
    "integer": is_integer,
    "number": is_finite_number,
    "boolean": lambda value: isinstance(value, bool),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
}


def _compile_rules(node: dict[str, Any], resolve: Resolver) -> Validator:
    reference = node.get("schema")
    if isinstance(reference, str):
        def validate_reference(value: Any, run: Run, at: Position) -> None:
            if run.depth >= MAX_REFERENCE_DEPTH:
                resolve.reference_too_deep(run.schema)
                report(run, at, "refineError", {})
                return
            target = resolve.resolve(reference)
            if target is None:
                report(run, at, "schemaNotFound", {"schema": reference})
                return
            run.depth += 1
            try:
                target[1](value, run, at)
            finally:
                run.depth -= 1
        return validate_reference
    if isinstance(node.get("oneOf"), list):
        return _compile_one_of(node, resolve)
    # A listed timestamp must still be one, so its typed rules run after the value matches.
    typed = _compile_typed(node, resolve) if node.get("format") == "date-time" else None
    if "const" in node:
        constant = node["const"]

        def validate_const(value: Any, run: Run, at: Position) -> None:
            if not same(value, constant):
                report(run, at, "const", {"const": constant})
            elif typed is not None:
                typed(value, run, at)
        return validate_const
    if isinstance(node.get("enum"), list):
        options = node["enum"]

        def validate_enum(value: Any, run: Run, at: Position) -> None:
            if any(same(value, option) for option in options):
                if typed is not None:
                    typed(value, run, at)
                return
            params: dict[str, Any] = {"options": list(options)}
            _put_titles(params, [option_entry(node, option) for option in options])
            report(run, at, "enum", params)
        return validate_enum
    return _compile_typed(node, resolve)


def _compile_typed(node: dict[str, Any], resolve: Resolver) -> Validator:
    """A node's rules by its type: the type itself, then the keywords that type takes."""
    kind = node.get("type")
    check = _TYPE_CHECKS.get(kind) if isinstance(kind, str) else None
    if "type" in node and check is None:
        # A type it does not know, such as `null`, fails every value.
        check = _no_value
    # With a type, only its own keywords can apply, so only they are compiled.
    string = _compile_string(node, resolve) if kind in (None, "string") else None
    number = _compile_number(node) if kind in (None, "integer", "number") else None
    array = _compile_array(node, resolve) if kind in (None, "array") else None
    object_ = _compile_object(node, resolve) if kind in (None, "object") else None

    def validate(value: Any, run: Run, at: Position) -> None:
        if check is not None and not check(value):
            report(run, at, "type", {"type": kind, "received": kind_of(value)})
            return
        if isinstance(value, str):
            if string is not None:
                string(value, run, at)
        elif is_number(value):
            if number is not None:
                number(value, run, at)
        elif isinstance(value, list):
            if array is not None:
                array(value, run, at)
        elif isinstance(value, dict):
            if object_ is not None:
                object_(value, run, at)

    return validate


def read_input(value: Any, path: str) -> Any:
    """The value at a dot path inside a value, through own keys only, for input leaves, or ABSENT."""
    current = value
    for part in path.split("."):
        if isinstance(current, dict):
            if part not in current:
                return ABSENT
            current = current[part]
        elif isinstance(current, list):
            # A list's own keys are its indexes and its length, as JavaScript reads items.0.name.
            if part == "length":
                current = len(current)
            elif part.isdigit() and (part == "0" or not part.startswith("0")) and int(part) < len(current):
                current = current[int(part)]
            else:
                return ABSENT
        else:
            return ABSENT
    return current


def _rule_of(rules: Any, path: Sequence[Any], code: str) -> tuple[list[Any], bool]:
    """Where the rule an issue reports sits in a node's rules, such as
    properties.taxId.pattern, and whether the walk reached it, which it does not
    through a reference or a oneOf."""
    # A missing or an extra key is a rule of the object around it.
    parent = code in ("required", "additionalProperties")
    steps = path[:-1] if parent else path
    at: list[Any] = []
    current = rules
    for step in steps:
        node = current if isinstance(current, dict) else {}
        properties = node.get("properties")
        if isinstance(step, str) and isinstance(properties, dict) and step in properties:
            at += ["properties", step]
            current = properties[step]
        elif isinstance(step, int) and isinstance(node.get("items"), dict):
            at.append("items")
            current = node["items"]
        elif isinstance(node.get("additionalProperties"), dict):
            at.append("additionalProperties")
            current = node["additionalProperties"]
        else:
            return at, False
    if code == "required":
        at.append("required")
    elif code == "additionalProperties":
        at += ["properties", path[-1]]
    else:
        at.append(code)
    return at, True


def _reaches(operation: Sequence[Any], rule: Sequence[Any], whole: bool) -> bool:
    """Whether an operation's path reaches a rule, as a prefix of it or, when the rule was reached, beyond it."""
    for part, step in zip(operation, rule):
        # A selector picks an item by its fields, as any item can.
        if isinstance(part, dict):
            continue
        if type(part) is not type(step) or part != step:
            return False
    return len(operation) <= len(rule) or whole


def has_mutations(node: Any) -> bool:
    return isinstance(node, dict) and isinstance(node.get("mutations"), list) and bool(node["mutations"])


def input_reader(value: Any) -> Callable[[str], Any]:
    """The reader for input leaves, which read the value at the node whose conditions they answer."""
    return lambda path: read_input(value, path)


def matched_of(mutation_id: str) -> list[int]:
    """The indexes of the mutations an id such as "0,2," names, in order."""
    return [int(index) for index in mutation_id.split(",") if index]


def matching_mutations(node: dict[str, Any], value: Any, match: Matcher) -> str:
    """Which of a node's mutations match the value at it, as an id such as "0,2,"."""
    # input reads the value at this node, so a mutation in address reads the address's own fields.
    reader = input_reader(value)
    return "".join(
        f"{index},"
        for index, mutation in enumerate(node["mutations"])
        if match(mutation.get("conditions") if isinstance(mutation, dict) else None, reader)
    )


def mutated_rules(node: dict[str, Any], mutation_id: str) -> dict[str, Any]:
    """A node's rules with the mutations an id names applied in order, without mutations."""
    rules: Any = {key: value for key, value in node.items() if key != "mutations"}
    for index in matched_of(mutation_id):
        rules = apply_variable_operations(rules, node["mutations"][index].get("operations"))
    if not isinstance(rules, dict):
        raise ValueError("Mutations of a schema node must keep it an object")
    return rules


def _compile_mutations(node: dict[str, Any], resolve: Resolver) -> Validator:
    """A node whose rules change under conditions: each value is validated against
    the node with every mutation whose conditions match applied, in order. Each
    combination of matches compiles once and is kept for the node. An issue whose
    rule a matching mutation set or changed names the last such mutation."""
    mutations = node["mutations"]
    # The paths of each mutation's operations, read once.
    operation_paths = [[operation.get("path", []) for operation in mutation.get("operations", [])
                        if isinstance(operation, dict)] for mutation in mutations]
    variants: dict[str, tuple[Validator | None, dict[str, Any], list[int], Exception | None]] = {}
    lock = threading.Lock()

    def validate(value: Any, run: Run, at: Position) -> None:
        mutation_id = matching_mutations(node, value, run.match)
        with lock:
            variant = variants.get(mutation_id)
        if variant is None:
            matched = matched_of(mutation_id)
            try:
                rules = mutated_rules(node, mutation_id)
                variant = (compile_node(rules, resolve), rules, matched, None)
            except Exception as refused:  # noqa: BLE001
                variant = (None, {}, [], refused)
            with lock:
                variants[mutation_id] = variant
        compiled, rules, matched, failure = variant
        if compiled is None:
            # Operations the interpreter refuses fail closed: no value can be shown to meet rules nobody can read.
            if failure is not None:
                resolve.mutation_failed(run.schema, failure)
            report(run, at, "refineError", {})
            return
        start = len(run.issues)
        compiled(value, run, at)
        if not matched:
            return
        for position in range(start, len(run.issues)):
            issue = run.issues[position]
            # A mutation inside the node applies last, so its claim stands.
            if issue.mutation is not None:
                continue
            if issue.code == "refine":
                # An issue entry's issue sits at its own path, so the mutation is one that changed issues.
                sets: Callable[[Any], bool] = lambda path: "issues" in path  # noqa: E731
            else:
                rule, whole = _rule_of(rules, issue.path[len(at.path):], issue.code)
                sets = lambda path, rule=rule, whole=whole: _reaches(path, rule, whole)  # type: ignore[misc]  # noqa: E731
            for index in reversed(matched):
                if any(sets(path) for path in operation_paths[index]):
                    run.issues[position] = replace(issue, mutation=mutations[index].get("key"))
                    break

    return validate


def inputs_of(conditions: Any, found: Callable[[str], None]) -> None:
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
            inputs_of(item, found)
        return
    if not isinstance(conditions, dict):
        return
    if isinstance(conditions.get("input"), str):
        found(conditions["input"])
    value_from = conditions.get("valueFrom")
    if isinstance(value_from, dict) and isinstance(value_from.get("input"), str):
        found(value_from["input"])
    for group in ("and", "or", "not"):
        inputs_of(conditions.get(group), found)


def _compile_issues(node: dict[str, Any], rules: Validator, resolve: Resolver) -> Validator:
    """An object's issues: after its own rules, each entry whose conditions match
    reports its issue at its path, with that field's title and the messages around
    it. An entry waits while an issue of shape sits at or inside its path, or
    anywhere in the object for an entry without one, as a check in code does, or
    at or inside a field its conditions read."""
    entries = node["issues"]
    waits: list[list[list[str]]] = []
    for entry in entries:
        own: list[list[str]] = [entry["path"].split(".") if isinstance(entry, dict) and entry.get("path") else []]
        if isinstance(entry, dict):
            inputs_of(entry.get("conditions"), lambda path: own.append(path.split(".")))
        waits.append(own)

    def validate(value: Any, run: Run, at: Position) -> None:
        before = len(run.shapes)
        rules(value, run, at)
        if not isinstance(value, dict):
            return
        found = [path[len(at.path):] for path in run.shapes[before:]]
        reader = input_reader(value)
        for index, entry in enumerate(entries):
            if any(is_at_or_inside(path, wait) for path in found for wait in waits[index]):
                continue
            if not isinstance(entry, dict) or not run.match(entry.get("conditions"), reader):
                continue
            # The entry's own path, read once with the fields it waits for.
            parts = waits[index][0]
            scopes = list(at.lookup.scopes)
            field_node: Any = node
            for depth, part in enumerate(parts):
                properties = (resolve_node(field_node, resolve) or {}).get("properties")
                field_node = properties.get(part) if isinstance(properties, dict) else None
                own_scopes(field_node, len(at.lookup.mpath) + depth + 1, resolve, scopes)
            title = title_of(field_node, resolve) if parts else at.lookup.title
            report(run, Position([*at.path, *parts], Lookup([*at.lookup.mpath, *parts], scopes, title, entry.get("message"))),
                   "refine", {"refine": entry.get("key")})

    return validate


def compile_node(node: Any, resolve: Resolver) -> Validator:
    """Compiles a schema node into a validator, with its messages and title in scope."""
    if not isinstance(node, dict):
        return lambda value, run, at: None
    if has_mutations(node):
        return _compile_mutations(node, resolve)
    own = _compile_rules(node, resolve)
    rules = _compile_issues(node, own, resolve) if isinstance(node.get("issues"), list) and node["issues"] else own
    messages = node.get("messages") if isinstance(node.get("messages"), dict) else None
    annotations = node.get("annotations")
    title = annotations.get("title") if isinstance(annotations, dict) and isinstance(annotations.get("title"), str) else None
    if messages is None and title is None:
        return rules

    def validate(value: Any, run: Run, at: Position) -> None:
        scopes = [*at.lookup.scopes, Scope(messages, len(at.lookup.mpath))] if messages is not None else at.lookup.scopes
        # A reference's own title wins over the title of the schema it references.
        lookup = Lookup(at.lookup.mpath, scopes, at.lookup.title if at.lookup.title is not None else title, at.lookup.own)
        rules(value, run, Position(at.path, lookup))

    return validate
