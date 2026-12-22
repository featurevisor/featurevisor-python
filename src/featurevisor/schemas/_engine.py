"""Compiles schema nodes, as the datafile holds them, into validators: the port of the JavaScript package's engine."""

from __future__ import annotations

import json
import math
from copy import deepcopy
from functools import partial
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Protocol, Sequence

from .._json import strict_json_loads
from ..conditions import is_conditions_text
from ..mutations import apply_variable_operations
from ._formats import FORMAT_NAMES, matches_format
from ._json import (ABSENT, is_finite_number, is_integer, is_number, is_primitive, kind_of, same,
                    stringify, text_of, to_double)
from ._keywords import (Reader, read_input, read_keywords, read_source, resolve_keywords, unsupported_read)
from ._messages import Lookup, Scope, Sources, choose_message
from ._nodes import (INLINED, MAX_REFERENCE_DEPTH, OVERRIDES, NodeCache, annotations_of, child_of,
                     own_scopes, own_title, reference_of, title_of)
from ._nodes import Resolver as NodeResolver
from ._paths import PathTree, is_at_or_inside
from ._types import SchemaIssue
from ._variants import resolve_node, variant_for, variants_of

Matcher = Callable[[Any, Callable[[str], Any]], bool]
"""Answers a schema's conditions in its package evaluation, with input leaves reading the value at the node."""


class Reading(Protocol):
    """How a schema whose fields can be excluded, blank or trimmed reads a value, before its rules see it."""

    def read(self, node: Any, value: Any) -> Any:
        """The value as a node's rules see it, sharing what it leaves unchanged."""

    def excludes(self, node: Any, path: Sequence[str], value: Any) -> bool:
        """Whether the field at a path from a node, or one it sits in, is excluded, for a value already read."""

    def took(self, node: Any, value: Any, branch: Any, read: Any) -> None:
        """Notes the branch that took a value under a oneOf its kind could not choose from, and the value as
        that branch read it."""

    def settled(self, node: Any, value: Any) -> Any:
        """What validating answers with: a value already read and judged, with each branch noted reading its part."""


@dataclass
class Run:
    """One validation: where issues go and how they are worded."""

    schema: str
    sources: Sources
    translate: Callable[[SchemaIssue, Any], str | None] | None
    match: Matcher
    """Answers conditions in the schema's package evaluation, with the context its modules leave."""
    read: Reader | None = None
    """Reads what a keyword or an entry's param names, in the same evaluation."""
    reading: Reading | None = None
    """How the value is read, for a schema that does not read every value as given."""
    issues: list[SchemaIssue] = field(default_factory=list)
    trial: bool = False
    """Counting oneOf branches only notes whether a branch failed, without wording anything."""
    failed: bool = False
    shapes: list[list[Any]] = field(default_factory=list)
    """The paths of the issues of shape found so far, which hold back the issues entries that read them."""
    depth: int = 0
    """How many references the walk follows at this point, which only a value nested as deep can need."""
    following: list[Any] = field(default_factory=list)
    """The references being followed, each by its schema and the depth in the value it was followed at."""
    unsupported: Callable[[Any], str | None] | None = None
    """The first construct in conditions the SDK does not know, where the SDK can say, which fails a node closed."""
    entries_above: int | None = None
    """Reports only the issue entries of the objects above this depth, for a field of a view, which judges the
    entries around it on the whole input and its own below it."""
    matched: list[Any] = field(default_factory=list)
    """The mutations that matched each node and value this validation asked about, as node, value and id in
    turn, so reading a value and judging it ask the SDK once."""
    trials: dict[Any, tuple[Any, ...]] | None = None
    """What each branch of a oneOf tried said of an object or a list: whether it failed, and the value as it
    read it, beside what the answer is named by, which keeps those objects and so their identities."""
    entries: PathTree | None = None
    """With it, a validation only notes where an issue entry reports, without wording anything."""

    def trial_run(self) -> Run:
        if self.trials is None:
            self.trials = {}
        return Run(self.schema, self.sources, self.translate, self.match, self.read, self.reading, trial=True,
                   depth=self.depth, following=self.following, matched=self.matched, unsupported=self.unsupported,
                   entries_above=self.entries_above, trials=self.trials)


class Position:
    """Where validation is in a value: its path, its message path and the schema messages around it. A field
    or an item keeps its parent and its own key, and makes its paths the first time one is read, which a value
    that passes never does."""

    __slots__ = ("_parent", "_key", "_mstep", "_path", "_mpath", "scopes", "title", "own", "around", "level", "mlen",
                 "list_title", "value_key")

    def __init__(self, path: list[Any], lookup: Lookup, around: Any = ABSENT) -> None:
        self._parent: Position | None = None
        self._key: Any = None
        self._mstep: str | None = None
        self._path: list[Any] | None = path
        self._mpath: list[str] | None = lookup.mpath
        self.scopes = lookup.scopes
        self.title = lookup.title
        self.own = lookup.own
        self.around = around
        """The object the field sits in, whose fields a lookup's key can read."""
        self.level = len(path)
        self.mlen = len(lookup.mpath)
        self.value_key: str | None = None
        """For a field's handle on an open object's value, its key, which its issues carry."""
        self.list_title: str | None = None
        """For a list's item without a title of its own, the list's, which its issues carry instead."""

    def child(self, key: Any, mstep: str | None, around: Any = ABSENT) -> Position:
        """A field, an item or a key beside this one: its key in the path, and its step in the message path, or
        none for a key no field stands for. It has no title and no message of its own."""
        made = object.__new__(Position)
        made._parent = self
        made._key = key
        made._mstep = mstep
        made._path = None
        made._mpath = None
        made.scopes = self.scopes
        made.title = None
        made.own = None
        made.around = around
        made.level = self.level + 1
        made.mlen = self.mlen if mstep is None else self.mlen + 1
        made.list_title = None
        made.value_key = None
        return made

    def move(self, key: Any, mstep: str | None) -> Position:
        """The next field or item beside this one, which a walk moves one place through instead of making one
        for each. That is safe since nothing keeps a place once the walk below it returns: an issue takes its
        path and its words as it is reported. A step is never None here, so the message depth stays."""
        self._key = key
        self._mstep = mstep
        self._path = None
        self._mpath = None
        return self

    @property
    def key_of_value(self) -> str | None:
        """The key of the open object's value at this place, or None for any other place."""
        if self.value_key is not None:
            return self.value_key
        return str(self._key) if self._mstep == "*" else None

    @property
    def path(self) -> list[Any]:
        if self._path is None:
            keys: list[Any] = []
            at: Position | None = self
            while at is not None and at._path is None:
                keys.append(at._key)
                at = at._parent
            keys.reverse()
            known = at._path if at is not None and at._path is not None else []
            self._path = [*known, *keys]
        return self._path

    @property
    def mpath(self) -> list[str]:
        if self._mpath is None:
            steps: list[str] = []
            at: Position | None = self
            while at is not None and at._mpath is None:
                if at._mstep is not None:
                    steps.append(at._mstep)
                at = at._parent
            steps.reverse()
            known = at._mpath if at is not None and at._mpath is not None else []
            self._mpath = [*known, *steps]
        return self._mpath

    @property
    def lookup(self) -> Lookup:
        return Lookup(self.mpath, self.scopes, self.title, self.own)


Validator = Callable[[Any, Run, Position], None]


class Typed(Protocol):
    """A type's rules. The last argument is the node itself, or a copy whose keywords hold what they read."""

    def __call__(self, value: Any, run: Run, at: Position, rules: Any) -> None: ...


class Resolver(NodeResolver, Protocol):
    """What compiling and validating add to reading the datafile: compiled nodes, and what is reported."""

    def compile(self, node: Any) -> Validator:
        """A node's validator, compiled once for the node."""

    def mutated_rules(self, node: dict[str, Any], mutation_id: str) -> dict[str, Any]: ...

    def pattern(self, source: str) -> Any:
        """A pattern compiled once per datafile, or None when it does not compile."""

    def fail(self, code: str, schema: str, *, pattern: str | None = None, check: str | None = None,
             path: str | None = None, error: BaseException | None = None, keyword: str | None = None,
             format: str | None = None, read: str | None = None, construct: str | None = None) -> None:  # noqa: A002
        """Says why a schema fails values closed, once per datafile."""


# Issues after which an object's issues could not trust the values they compare, format among them,
# since the operators that read timestamps and versions cannot compare a value that is neither.
SHAPE_CODES = frozenset({"type", "required", "enum", "const", "additionalProperties", "oneOf", "schemaNotFound",
                         "format"})

# How the issues of a node are numbered in a rule's path where any branch of a oneOf will do.
ANY_BRANCH = -1


def report(run: Run, at: Position, code: str, params: dict[str, Any], own: str | None = None) -> None:
    """Reports an issue at a position, which holds the issue's path and where its message is looked for."""
    run.failed = True
    if code in SHAPE_CODES:
        run.shapes.append(list(at.path))
    if run.trial:
        return
    if run.entries is not None:
        if code == "refine":
            run.entries.add(at.path)
        return
    lookup = at.lookup
    # The field's title, so a message can say {title} is required, or for an item without one its list's.
    # An open object's value's key, so a message can name which, never over a key of the issue's own.
    value_key = at.key_of_value
    if value_key is not None and "key" not in params:
        params = {**params, "key": value_key}
    title = lookup.title if lookup.title is not None else at.list_title
    if title is not None:
        params = {**params, "title": title}
        if lookup.title is None:
            lookup = Lookup(lookup.mpath, lookup.scopes, title, lookup.own)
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


def option_entry(node: dict[str, Any], value: Any) -> dict[str, Any] | None:
    """What an enum's options annotation says about one value, keyed by the value, or its JSON text."""
    annotations = node.get("annotations")
    options = annotations.get("options") if isinstance(annotations, dict) else None
    if not isinstance(options, dict):
        return None
    entry = options.get(value if isinstance(value, str) else stringify(value))
    return entry if isinstance(entry, dict) else None


def _put_titles(params: dict[str, Any], entries: Sequence[Any]) -> None:
    """Each choice's title, when every choice has one, for an enum issue's titles."""
    titles = [entry.get("title") if isinstance(entry, dict) else None for entry in entries]
    if titles and all(isinstance(title, str) for title in titles):
        params["titles"] = titles


def _branch_kinds(node: Any, resolve: Resolver) -> set[str] | None:
    """The kinds of value a branch takes, or None when the branch alone cannot say."""
    resolved = resolve_node(node, resolve)
    if resolved is None or isinstance(resolved.get("oneOf"), list):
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


def sole_branch(node: dict[str, Any], value: Any, resolve: Resolver) -> Any:
    """The one branch of a oneOf that takes a value's kind, or None when several do, none does, or a branch
    cannot say what it takes."""
    kind = kind_of(value)
    sole = None
    for branch in node["oneOf"]:
        kinds = _branch_kinds(branch, resolve)
        if kinds is None:
            return None
        if kind not in kinds:
            continue
        if sole is not None:
            return None
        sole = branch
    return sole


def _compile_const_list(node: dict[str, Any], resolve: Resolver) -> Validator:
    """A oneOf of consts, which reports enum with its values, as an enum does."""
    branches = node["oneOf"]

    def validate(value: Any, run: Run, at: Position) -> None:
        options = [(resolve_node(branch, resolve) or {}).get("const") for branch in branches]
        if not any(same(value, option) for option in options):
            params: dict[str, Any] = {"options": deepcopy(options)}
            _put_titles(params, [annotations_of(branch, resolve) for branch in branches])
            report(run, at, "enum", params)

    return validate


def _too_deep(run: Run, at: Position, resolve: Resolver) -> None:
    resolve.fail("schema_reference_depth", run.schema)
    report(run, at, "refineError", {})


def _compile_one_of(node: dict[str, Any], resolve: Resolver) -> Validator:
    branch_nodes = node["oneOf"]
    fixed = all(not (isinstance(branch, dict) and "schema" in branch) for branch in branch_nodes)
    # What a referenced schema says can change under a node that stays, so a list of constants is decided when
    # compiling only for branches written in place, and for the others at each call.
    if fixed and is_const_list(node, resolve):
        return _compile_const_list(node, resolve)
    listed_consts = None if fixed else _compile_const_list(node, resolve)
    branches = [resolve.compile(branch) for branch in branch_nodes]
    # The edition of the schemas the kinds were last worked out in, and the branch that takes each kind of value
    # when no two branches take the same kind, otherwise None.
    cached: tuple[int, dict[str, int] | None] | None = None

    def kinds_now() -> dict[str, int] | None:
        """Kept while no schema changes, since a branch, or what it holds, can reference any of them."""
        nonlocal cached
        current = cached
        edition = resolve.edition()
        if current is not None and current[0] == edition:
            return current[1]
        # Disjoint when every branch can say what it takes and no kind repeats across them.
        select: dict[str, int] = {}
        disjoint = True
        for index, branch in enumerate(branch_nodes):
            kinds = _branch_kinds(branch, resolve)
            if kinds is None or any(kind in select for kind in kinds):
                disjoint = False
                break
            select.update({kind: index for kind in kinds})
        cached = (edition, select if disjoint else None)
        return cached[1]

    def validate(value: Any, run: Run, at: Position) -> None:
        if listed_consts is not None and is_const_list(node, resolve):
            listed_consts(value, run, at)
            return
        # Objects told apart by a field: the one the value names judges it, with the shared fields.
        variant = variant_for(node, value, resolve)
        if variant is not None:
            # A variant can have variants of its own, and a schema that is a variant of itself has them without end.
            if run.depth >= MAX_REFERENCE_DEPTH:
                _too_deep(run, at, resolve)
                return
            run.depth += 1
            try:
                resolve.compile(variant)(value, run, at)
            finally:
                run.depth -= 1
            return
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
        taken: tuple[Any, Any] | None = None
        reading = run.reading
        # Branches that lead to the same schema again, as a filter's or a tree's do, would try what is inside
        # the value once for each branch around it, twice as often with every level. So a branch tries an
        # object or a list once, and answers the same from then on. Only a oneOf inside a branch can be asked
        # again, so the outermost remembers nothing. The loop takes no frame of its own, which a value nested
        # deep would take for each level.
        nests = run.trial and isinstance(value, (dict, list))
        if nests:
            # A reference followed at this very value is one a branch cannot come back to.
            followed: list[Any] = []
            last = len(run.following) - 2
            while last >= 0 and run.following[last + 1] == at.level:
                followed.append(run.following[last])
                last -= 2
            where = (id(value), at.level, run.depth, tuple(followed))
        for index, branch in enumerate(branches):
            branch_node = branch_nodes[index]
            if nests:
                # What is beside the value counts only where the branch can read it.
                around = at.around if _looks_beside(branch_node, resolve) else None
                named = (id(branch_node), id(around), where)
                kept = run.trials.get(named)  # type: ignore[union-attr]
                if kept is not None:
                    if not kept[0]:
                        matches += 1
                        taken = (branch_node, kept[1])
                    continue
            trial = run.trial_run()
            # Each branch can exclude, trim or leave blank other fields than the next.
            read = reading.read(branch_node, value) if reading is not None else value
            branch(read, trial, at)
            if nests:
                run.trials[named] = (trial.failed, read, value, around, branch_node)  # type: ignore[index]
            if trial.failed:
                continue
            matches += 1
            taken = (branch_node, read)
        if matches != 1:
            report(run, at, "oneOf", {"matches": matches})
        elif reading is not None and taken is not None:
            reading.took(node, value, taken[0], taken[1])

    return validate


def _looks_beside(branch: Any, resolve: Resolver) -> bool:
    """Whether a branch can read what is beside its value, as a limit looked up by a field there does."""
    node = resolve_node(branch, resolve)
    # What is beside a list is beside its items too, however many lists are in one another.
    for depth in range(MAX_REFERENCE_DEPTH + 1):
        if node is None:
            return False
        if isinstance(node.get("oneOf"), list) or node.get("mutations") or read_keywords(node):
            return True
        if depth < MAX_REFERENCE_DEPTH:
            node = resolve_node(node.get("items"), resolve)
    return True


def _number_keyword(node: dict[str, Any], key: str) -> Any:
    value = node.get(key)
    return value if is_number(value) else None


def _type_issue(kind: Any, value: Any, run: Run, at: Position) -> None:
    report(run, at, "type", {"type": kind, "received": kind_of(value)})


def _compile_string(node: dict[str, Any], resolve: Resolver, strict: bool = False) -> Typed:
    format_ = node.get("format", ABSENT)
    source = node.get("pattern") if isinstance(node.get("pattern"), str) else None
    pattern = resolve.pattern(source) if source is not None else None
    own_lengths = (_number_keyword(node, "minLength"), _number_keyword(node, "maxLength"))
    # What a node whose keywords read their value holds is only known when it validates.
    reads = bool(read_keywords(node))
    plain = not reads and format_ is ABSENT and source is None and own_lengths == (None, None)

    def validate(value: str, run: Run, at: Position, rules: dict[str, Any]) -> None:
        # A string, whose own type check is made here, so a value takes no frame for it.
        if strict and not isinstance(value, str):
            _type_issue("string", value, run, at)
            return
        if plain:
            return
        if format_ is not ABSENT and not matches_format(format_, value):
            report(run, at, "format", {"format": format_})
        min_length, max_length = own_lengths if rules is node else (
            _number_keyword(rules, "minLength"), _number_keyword(rules, "maxLength"))
        if min_length is not None or max_length is not None:
            length = len(value)
            if min_length is not None and length < min_length:
                report(run, at, "minLength", {"minLength": min_length, "length": length})
            if max_length is not None and length > max_length:
                report(run, at, "maxLength", {"maxLength": max_length, "length": length})
        if source is None:
            return
        # A pattern that does not compile fails closed, since no value can be shown to match it.
        if pattern is None:
            resolve.fail("schema_pattern_unsupported", run.schema, pattern=source)
            report(run, at, "pattern", {"pattern": source})
        elif pattern.search(value) is None:
            report(run, at, "pattern", {"pattern": source})

    return validate


_SAFE_INT = 9007199254740992
_NUMBER_KEYWORDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf")


def numbers_of(node: dict[str, Any]) -> tuple[Any, Any, Any, Any, Any]:
    """The keywords a number's rules hold, each only when it is a number, else None."""
    return tuple(_number_keyword(node, keyword) for keyword in _NUMBER_KEYWORDS)


def _remainder(number: Any, divisor: Any) -> float:
    """What JavaScript's % leaves of two doubles, which is NaN for a divisor of 0."""
    try:
        return math.fmod(to_double(number), to_double(divisor))
    except ValueError:
        return math.nan


def _compile_number(node: dict[str, Any], kind: str | None = None) -> Typed:
    own = numbers_of(node)
    reads = bool(read_keywords(node))
    plain = not reads and own == (None, None, None, None, None)
    check = None if kind is None else is_integer if kind == "integer" else is_finite_number

    def validate(value: Any, run: Run, at: Position, rules: dict[str, Any]) -> None:
        # A number, whose own type check is made here, so a value takes no frame for it.
        if check is not None and not check(value):
            _type_issue(kind, value, run, at)
            return
        if plain:
            return
        minimum, maximum, exclusive_minimum, exclusive_maximum, multiple_of = own if rules is node else numbers_of(rules)
        number = to_double(value)
        if minimum is not None and number < to_double(minimum):
            report(run, at, "minimum", {"minimum": minimum, "value": value})
        if maximum is not None and number > to_double(maximum):
            report(run, at, "maximum", {"maximum": maximum, "value": value})
        if exclusive_minimum is not None and number <= to_double(exclusive_minimum):
            report(run, at, "exclusiveMinimum", {"exclusiveMinimum": exclusive_minimum, "value": value})
        if exclusive_maximum is not None and number >= to_double(exclusive_maximum):
            report(run, at, "exclusiveMaximum", {"exclusiveMaximum": exclusive_maximum, "value": value})
        if multiple_of is not None and _remainder(value, multiple_of) != 0:
            report(run, at, "multipleOf", {"multipleOf": multiple_of, "value": value})

    return validate


def _repeated_at(items: list[Any]) -> int:
    """The index of the first item that repeats an earlier one, or -1."""
    seen: set[str] = set()
    for index, item in enumerate(items):
        text = text_of(item)
        if text in seen:
            return index
        seen.add(text)
    return -1


def _compile_array(node: dict[str, Any], resolve: Resolver, strict: bool = False) -> Typed:
    own = (_number_keyword(node, "minItems"), _number_keyword(node, "maxItems"))
    items = resolve.compile(node["items"]) if "items" in node else None
    unique = node.get("uniqueItems") is True

    def validate(value: list[Any], run: Run, at: Position, rules: dict[str, Any]) -> None:
        # An array, whose own type check is made here, so a value nested deep does not take a frame for it.
        if strict and not isinstance(value, list):
            report(run, at, "type", {"type": "array", "received": kind_of(value)})
            return
        min_items, max_items = own if rules is node else (
            _number_keyword(rules, "minItems"), _number_keyword(rules, "maxItems"))
        if min_items is not None and len(value) < min_items:
            report(run, at, "minItems", {"minItems": min_items, "count": len(value)})
        if max_items is not None and len(value) > max_items:
            report(run, at, "maxItems", {"maxItems": max_items, "count": len(value)})
        if unique:
            repeated = _repeated_at(value)
            if repeated != -1:
                report(run, at, "uniqueItems", {"index": repeated})
        position: Position | None = None
        for index, item in enumerate(value):
            if position is None:
                position = at.child(index, "[]", at.around)
                # An item without a title of its own is about the list, so it takes the list's.
                position.list_title = at.title if at.title is not None else at.list_title
            else:
                position.move(index, "[]")
            if items is not None:
                items(item, run, position)
            elif not isinstance(item, str):
                # An array without items holds strings only.
                report(run, position, "type", {"type": "string", "received": kind_of(item)})

    return validate


def _untitled(at: Position, key: str) -> Position:
    """Where a key an object has no field for sits, worded by the object's messages, without a title of its own."""
    return at.child(key, None)


def required_keys(node: dict[str, Any], value: Any) -> dict[str, str | None]:
    """The keys an object requires for a value, in order, each with the key that asks for it, or None for one
    required lists: those, then for each key of dependentRequired the value has, the ones it brings. Each comes
    once, and a key that is not there is not asked for by itself."""
    keys: dict[str, str | None] = {}
    listed = node.get("required")
    if isinstance(listed, list):
        for key in listed:
            if isinstance(key, str):
                keys.setdefault(key, None)
    dependent = node.get("dependentRequired")
    if isinstance(dependent, dict):
        # In name order, so a key two others bring names the same one in every SDK.
        for trigger in sorted(dependent):
            brings = dependent[trigger]
            if not isinstance(brings, list) or child_of(value, trigger) is ABSENT:
                continue
            for key in brings:
                if isinstance(key, str) and key not in keys:
                    keys[key] = trigger
    return keys


def missing_params(key: str, depends_on: str | None = None) -> dict[str, Any]:
    """The params of a missing key's issue, naming the key that asks for it when another does."""
    return {"key": key} if depends_on is None else {"key": key, "dependentOn": depends_on}


def _compile_object(node: dict[str, Any], resolve: Resolver, strict: bool = False) -> Typed:
    properties = node["properties"] if isinstance(node.get("properties"), dict) else None
    compiled = {key: resolve.compile(property_) for key, property_ in (properties or {}).items()}
    # Without dependentRequired, what an object requires is the same for every value.
    fixed = None if isinstance(node.get("dependentRequired"), dict) else [
        (key, depends_on) for key, depends_on in required_keys(node, {}).items()
        # What does not apply is never asked for.
        if child_of((properties or {}).get(key), "excluded") is not True]
    required_set = frozenset(key for key, _ in fixed) if fixed is not None else frozenset()
    has_additional = "additionalProperties" in node
    additional = node.get("additionalProperties")
    compiled_additional = resolve.compile(additional) if isinstance(additional, dict) else None
    # Anything but true or a schema, false included, takes no key beyond properties.
    closed = has_additional and additional is not True and compiled_additional is None

    def validate(value: dict[str, Any], run: Run, at: Position, rules: dict[str, Any] | None = None) -> None:
        # An object, whose own type check is made here, so a value nested deep does not take a frame for it.
        if strict and not isinstance(value, dict):
            report(run, at, "type", {"type": "object", "received": kind_of(value)})
            return
        # Each key the object requires must be there, whatever properties holds.
        if fixed is None or not value.keys() >= required_set:
            for key, depends_on in (fixed if fixed is not None else required_keys(node, value).items()):
                if key in value:
                    continue
                field_node = (properties or {}).get(key)
                # What does not apply is never asked for.
                if child_of(field_node, "excluded") is True:
                    continue
                # A missing key's issue is at the key, worded by the messages for that field, with its title.
                report(run, missing_field([*at.path, key], [*at.mpath, key], at.scopes, field_node, resolve),
                       "required", missing_params(key, depends_on))
        place: Position | None = None
        for key, child in value.items():
            property_ = compiled.get(key)
            if property_ is not None:
                if place is None:
                    place = at.child(key, key, value)
                else:
                    place._key = place._mstep = key
                    place._path = place._mpath = None
                property_(child, run, place)
            elif additional is True:
                continue
            elif compiled_additional is not None:
                place = at.child(key, "*", value) if place is None else place.move(key, "*")
                compiled_additional(child, run, place)
            elif properties is not None or closed:
                # An extra key has no field of its own, so the object that rejects it words its issue, without a title.
                report(run, _untitled(at, key), "additionalProperties", {"key": key})
            elif not is_primitive(child):
                # Without properties or additionalProperties, an object is flat.
                report(run, _untitled(at, key), "type", {"type": "primitive", "received": kind_of(child)})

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


def _compile_reference(node: dict[str, Any], resolve: Resolver) -> Validator:
    key = node["schema"]

    def validate(value: Any, run: Run, at: Position) -> None:
        depth = run.depth
        following = run.following
        level = at.level
        loops = depth >= MAX_REFERENCE_DEPTH
        # A walk only goes deeper into the value, so the same key at the same depth is the same value, and a
        # reference that comes back to it there never ends.
        for index in range(len(following) - 2, -1, -2):
            if loops:
                break
            loops = following[index] == key and following[index + 1] == level
        if loops:
            _too_deep(run, at, resolve)
            return
        target = reference_of(node, resolve)
        if target is None:
            report(run, at, "schemaNotFound", {"schema": key})
            return
        run.depth = depth + 1
        following.extend((key, level))
        try:
            resolve.compile(target)(value, run, at)
        finally:
            run.depth = depth
            del following[-2:]

    return validate


_NULL_TAG = ("null",)
_BOOL_TAG = "b"
_NUMBER_TAG = "n"
_NEVER = object()


def _tag(value: Any) -> Any:
    """A plain value as a key that tells a boolean from a number and a number from text, or a list marker for
    one that is not plain or has no equal, such as NaN."""
    if value is None:
        return _NULL_TAG
    kind = type(value)
    if kind is str:
        return value
    if kind is bool:
        return (_BOOL_TAG, value)
    if kind is int or kind is float:
        number = to_double(value)
        return (_NUMBER_TAG, number) if number == number else _NEVER
    return _NEVER


def _plain_set(options: list[Any]) -> tuple[frozenset[str], frozenset[Any]] | None:
    """The options of an enum as sets, texts apart from the rest, when every one is plain: text, a number, a
    boolean or null. Anything else, an object or a list, compares deeply."""
    tagged = []
    for option in options:
        if option is not None and type(option) not in (str, bool, int, float):
            return None
        tag = _tag(option)
        if tag is _NEVER:
            return None
        tagged.append(tag)
    return (frozenset(tag for tag in tagged if type(tag) is str),
            frozenset(tag for tag in tagged if type(tag) is not str))


def _direct(node: dict[str, Any], own: Validator) -> Validator:
    """A node of a type that checks nothing but its kind, as a validator of its own: no keyword reads, no
    keyword written, nothing to run after the check."""
    kind = node.get("type")
    if kind == "string" and not any(key in node for key in ("format", "pattern")) and (
            "minLength" in node or "maxLength" in node):
        minimum, maximum = _number_keyword(node, "minLength"), _number_keyword(node, "maxLength")
        low = -1 if minimum is None else minimum
        high = math.inf if maximum is None else maximum

        # Python counts code points already, so the length is the length.
        def validate_bounded_text(value: Any, run: Run, at: Position) -> None:
            if not isinstance(value, str):
                report(run, at, "type", {"type": "string", "received": kind_of(value)})
                return
            length = len(value)
            if length < low:
                report(run, at, "minLength", {"minLength": minimum, "length": length})
            if length > high:
                report(run, at, "maxLength", {"maxLength": maximum, "length": length})
        return validate_bounded_text
    if kind in ("integer", "number") and ("minimum" in node or "maximum" in node) and not any(
            key in node for key in _NUMBER_KEYWORDS[2:]):
        floor, ceiling = _number_keyword(node, "minimum"), _number_keyword(node, "maximum")
        least = -math.inf if floor is None else to_double(floor)
        most = math.inf if ceiling is None else to_double(ceiling)
        number_check = is_integer if kind == "integer" else is_finite_number

        def validate_bounded_number(value: Any, run: Run, at: Position) -> None:
            if not number_check(value):
                report(run, at, "type", {"type": kind, "received": kind_of(value)})
                return
            # An int within a double is exactly its double, and any other is read as the double it rounds to.
            number = value if type(value) is float or -_SAFE_INT <= value <= _SAFE_INT else to_double(value)
            if number < least:
                report(run, at, "minimum", {"minimum": floor, "value": value})
            if number > most:
                report(run, at, "maximum", {"maximum": ceiling, "value": value})
        return validate_bounded_number
    if kind == "string" and not any(key in node for key in ("minLength", "maxLength", "format", "pattern")):
        def validate_text(value: Any, run: Run, at: Position) -> None:
            if not isinstance(value, str):
                report(run, at, "type", {"type": "string", "received": kind_of(value)})
        return validate_text
    if kind in ("integer", "number") and not any(key in node for key in _NUMBER_KEYWORDS):
        check = is_integer if kind == "integer" else is_finite_number

        def validate_number(value: Any, run: Run, at: Position) -> None:
            if not check(value):
                report(run, at, "type", {"type": kind, "received": kind_of(value)})
        return validate_number
    if kind == "boolean":
        def validate_boolean(value: Any, run: Run, at: Position) -> None:
            if not isinstance(value, bool):
                report(run, at, "type", {"type": "boolean", "received": kind_of(value)})
        return validate_boolean
    return own


def _compile_rules(node: dict[str, Any], resolve: Resolver) -> Validator:
    if isinstance(node.get("schema"), str):
        return _compile_reference(node, resolve)
    if isinstance(node.get("oneOf"), list):
        return _compile_one_of(node, resolve)
    of_type = _compile_typed(node, resolve)
    # Without a frame of its own, so a value nested deep does not take one for each node.
    own: Validator = partial(of_type, rules=node)
    # A listed date, timestamp or version must still be one, so its typed rules run after the value matches.
    typed = own if "format" in node else None
    if "const" in node:
        constant = node["const"]

        def validate_const(value: Any, run: Run, at: Position) -> None:
            if not same(value, constant):
                report(run, at, "const", {"const": deepcopy(constant)})
            elif typed is not None:
                typed(value, run, at)
        return validate_const

    def listed(options: list[Any], value: Any, run: Run, at: Position) -> None:
        if any(same(value, option) for option in options):
            if typed is not None:
                typed(value, run, at)
            return
        params: dict[str, Any] = {"options": deepcopy(options)}
        _put_titles(params, [option_entry(node, option) for option in options])
        report(run, at, "enum", params)

    names = read_keywords(node)
    if names:
        def validate_read(value: Any, run: Run, at: Position) -> None:
            # An SDK whose evaluations read nothing for a package cannot say what a source holds,
            # while a table written in place, with a key from a field beside it, needs none of it.
            unread = False

            def nothing(_source: dict[str, Any]) -> Any:
                nonlocal unread
                unread = True
                return ABSENT

            found = resolve_keywords(node, names, run.read or nothing, at.around)
            if unread or found.problem:
                if found.problem and not unread:
                    resolve.fail(found.problem.code, run.schema, keyword=found.problem.keyword, read=found.problem.read)
                else:
                    resolve.fail("schema_keyword_unsupported", run.schema, keyword=names[0])
                report(run, at, "refineError", {})
                return
            for keyword, read in found.skipped:
                resolve.fail("schema_read_skipped", run.schema, keyword=keyword, read=read)
            rules = found.rules
            if isinstance(rules.get("enum"), list):
                listed(rules["enum"], value, run, at)
            else:
                of_type(value, run, at, rules)
        return validate_read
    if isinstance(node.get("enum"), list):
        options = node["enum"]
        known = _plain_set(options)
        if known is not None:
            texts, tagged = known

            # Plain values are found in a set, and only a value not found is compared deeply, to word the issue.
            def validate_known(value: Any, run: Run, at: Position) -> None:
                if (value in texts) if type(value) is str else (_tag(value) in tagged):
                    if typed is not None:
                        typed(value, run, at)
                    return
                listed(options, value, run, at)
            return validate_known

        def validate_enum(value: Any, run: Run, at: Position) -> None:
            listed(options, value, run, at)
        return validate_enum
    return _direct(node, own)


def _compile_typed(node: dict[str, Any], resolve: Resolver) -> Typed:
    """A node's rules by its type: the type itself, then the keywords that type takes."""
    kind = node.get("type")
    if kind == "object":
        return _compile_object(node, resolve, True)
    if kind == "array":
        return _compile_array(node, resolve, True)
    if kind == "string":
        return _compile_string(node, resolve, True)
    if kind in ("integer", "number"):
        return _compile_number(node, kind)
    check = _TYPE_CHECKS.get(kind) if isinstance(kind, str) else None
    if "type" in node and check is None:
        # A type it does not know, such as `null` or an inherited name, fails every value.
        check = _no_value
    # With a type, only its own keywords can apply, so only they are compiled.
    string = _compile_string(node, resolve) if kind in (None, "string") else None
    number = _compile_number(node) if kind in (None, "integer", "number") else None
    array = _compile_array(node, resolve) if kind in (None, "array") else None
    object_ = _compile_object(node, resolve) if kind in (None, "object") else None

    def validate(value: Any, run: Run, at: Position, rules: dict[str, Any]) -> None:
        if check is not None and not check(value):
            report(run, at, "type", {"type": kind, "received": kind_of(value)})
            return
        if isinstance(value, str):
            if string is not None:
                string(value, run, at, rules)
        elif is_number(value):
            if number is not None:
                number(value, run, at, rules)
        elif isinstance(value, list):
            if array is not None:
                array(value, run, at, rules)
        elif isinstance(value, dict):
            if object_ is not None:
                object_(value, run, at, rules)

    return validate


def _branch_with(node: dict[str, Any], test: Callable[[Any], bool]) -> dict[str, Any] | None:
    """The first branch of a node's oneOf written in place that passes a test."""
    branches = node.get("oneOf")
    if not isinstance(branches, list):
        return None
    return next((branch for branch in branches if test(branch)), None)


def _rule_of(rules: Any, path: Sequence[Any], code: str, params: Mapping[str, Any],
             resolve: Resolver) -> tuple[list[Any], bool]:
    """Where the rule an issue reports sits in a node's rules, such as properties.taxId.pattern, and whether
    the walk reached it, which it does not through a reference or a oneOf."""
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
            branch = _branch_with(node, lambda each: child_of(child_of(each, "properties"), str(step)) is not ABSENT)
            if branch is None:
                return at, False
            at += ["oneOf", ANY_BRANCH, "properties", step]
            current = branch["properties"][str(step)]
    # A reference's rules are the schema's it leads to, where a change to this use names itself.
    if isinstance(current, dict) and isinstance(current.get("schema"), str):
        return at, False
    if code == "required":
        key = params["key"]
        trigger = params.get("dependentOn")
        listed = ["required"] if trigger is None else ["dependentRequired", trigger]

        def asks(candidate: Any) -> bool:
            keys = candidate
            for name in listed:
                keys = child_of(keys, name)
            return isinstance(keys, list) and key in keys

        node = current if isinstance(current, dict) else {}
        variants = variants_of(node, resolve) if node else None
        # Which variant it is, is always asked for while there are variants, so only a change to which branches
        # there are is about it, never one inside a branch. A variant can ask for its own fields.
        if variants is not None and variants.key == key:
            return [*at, "oneOf", ANY_BRANCH], False
        elif not asks(node) and _branch_with(node, asks) is not None:
            at += ["oneOf", ANY_BRANCH, *listed]
        else:
            at += listed
    elif code == "additionalProperties":
        at += ["properties", path[-1]]
    elif code == "enum" and isinstance(current, dict) and is_const_list(current, resolve):
        # A list of consts reports enum for itself, so its rule is its oneOf, branches and all.
        at.append("oneOf")
    else:
        at.append(code)
    return at, True


def _asks_for(operation: dict[str, Any], rule: Sequence[Any], code: str, params: Mapping[str, Any]) -> bool:
    """Whether an operation that reaches what an object requires has to do with the key an issue is about: one
    that adds a key to the list, or takes one out, is about that key alone, while one that sets the list is
    about all of it."""
    if code != "required":
        return True
    # A change to which branches there are is about the field that tells them apart, whatever it does.
    if rule and type(rule[-1]) is int and rule[-1] == ANY_BRANCH:
        return True
    own = operation.get("own")
    if own is not None:
        return params.get("dependentOn", params["key"]) in own
    path = operation.get("path", [])
    return len(path) < len(rule) or operation.get("op") == "set" or operation.get("value") == params["key"]


def _reaches(operation: Sequence[Any], rule: Sequence[Any], whole: bool) -> bool:
    """Whether an operation's path reaches a rule, as a prefix of it or, when the rule was reached, beyond it."""
    for part, step in zip(operation, rule):
        # A selector picks an item by its fields, as any item can.
        if isinstance(part, dict) or (type(step) is int and step == ANY_BRANCH):
            continue
        if type(part) is not type(step) or part != step:
            return False
    return len(operation) <= len(rule) or whole


def _sets(operation: dict[str, Any], issue: SchemaIssue, rule: Sequence[Any], whole: bool) -> bool:
    """Whether an operation set or changed the rule an issue reports."""
    path = operation.get("path", [])
    # An issue entry's issue sits at its own path, so the mutation is one that changed issues.
    reaches = "issues" in path if issue.code == "refine" else _reaches(path, rule, whole)
    return reaches and _asks_for(operation, rule, issue.code, issue.params)


def has_mutations(node: Any) -> bool:
    return isinstance(node, dict) and isinstance(node.get("mutations"), list) and bool(node["mutations"])


def input_reader(value: Any) -> Callable[[str], Any]:
    """The reader for input leaves, which read the value at the node whose conditions they answer."""
    return lambda path: read_input(value, path)


def matched_of(mutation_id: str) -> list[int]:
    """The indexes of the mutations an id such as "0,2," names, in order."""
    return [int(index) for index in mutation_id.split(",") if index]


MATCHED_LIMIT = 32


def matching_mutations(node: dict[str, Any], value: Any, match: Matcher, memo: list[Any] | None = None) -> str:
    """Which of a node's mutations match the value at it, as an id such as "0,2,". With a memo, the list a
    validation keeps of what it asked, the same node and value are asked once."""
    if memo is not None:
        for index in range(0, len(memo), 3):
            if memo[index] is node and memo[index + 1] is value:
                return memo[index + 2]
    # input reads the value at this node, so a mutation in address reads the address's own fields.
    reader = input_reader(value)
    found = "".join(
        f"{index},"
        for index, mutation in enumerate(node["mutations"])
        if match(mutation.get("conditions") if isinstance(mutation, dict) else None, reader)
    )
    if memo is not None:
        if len(memo) >= MATCHED_LIMIT * 3:
            del memo[:3]
        memo += (node, value, found)
    return found


# What sits beside a reference and belongs to the use, so a path to it stays there.
_BESIDE_REFERENCE = ("schema", "messages", "annotations", "excluded")


def past_reference(rules: Any, path: Sequence[Any]) -> list[Any] | None:
    """How much of an operation's path leads to a reference that the rest goes on past, or None."""
    node = rules
    index = 0
    while index < len(path):
        part = path[index]
        following = path[index + 1] if index + 1 < len(path) else ABSENT
        if isinstance(node, dict) and isinstance(node.get("schema"), str) and part not in _BESIDE_REFERENCE:
            return list(path[:index])
        if part == "properties":
            node = child_of(child_of(node, part), following) if isinstance(following, str) else ABSENT
        elif part in ("items", "additionalProperties"):
            node = child_of(node, part)
        elif part == "oneOf":
            branches = child_of(node, part)
            node = (branches[following] if isinstance(branches, list) and isinstance(following, int)
                    and not isinstance(following, bool) and 0 <= following < len(branches) else ABSENT)
        else:
            return None
        index += 2 if part in ("properties", "oneOf") else 1
    return None


def _value_at(rules: Any, path: Sequence[Any]) -> Any:
    """The value a path of keys and indexes leads to in a node's rules, or ABSENT."""
    current = rules
    for part in path:
        if isinstance(current, list) and isinstance(part, int) and not isinstance(part, bool):
            current = current[part] if 0 <= part < len(current) else ABSENT
        elif isinstance(part, str):
            current = child_of(current, part)
        else:
            return ABSENT
    return current


def _without_own(operations: list[Any]) -> list[Any]:
    """Operations as the SDK reads them: the interpreter knows no own."""
    return [{key: value for key, value in each.items() if key != "own"} if isinstance(each, dict) and "own" in each
            else each for each in operations]


_OPERATIONS = ("set", "append", "appendUnique", "removeValue", "prepend", "before", "after", "remove")


def _reached_by(current: Any, part: Any) -> Any:
    """What one part of an operation's path reaches in a node's rules, or ABSENT when it reaches nothing."""
    if isinstance(current, list):
        if isinstance(part, int) and not isinstance(part, bool):
            return current[part] if 0 <= part < len(current) else ABSENT
        select = part.get("select") if isinstance(part, dict) else None
        if not isinstance(select, dict):
            return ABSENT
        prop, values = select.get("property"), select.get("values")
        if not isinstance(prop, str) or not isinstance(values, list):
            return ABSENT
        # An item a selector picks, as the SDK picks it.
        for item in current:
            if isinstance(item, dict) and prop in item and any(item[prop] == each for each in values):
                return item
        return ABSENT
    return current.get(part, ABSENT) if isinstance(current, dict) and isinstance(part, str) else ABSENT


def _operation_reaches(rules: Any, operation: dict[str, Any]) -> bool:
    """Whether an operation's path reaches what it changes, as lint requires: every part must be there, but for a
    set that adds a key to an object, or an item at a list's end. The SDK applies variables' operations that reach
    nothing as if they did, and a schema's mutation that does is from a datafile lint never checked."""
    path = operation["path"]
    current = rules
    for index, part in enumerate(path):
        following = _reached_by(current, part)
        if following is ABSENT:
            if index != len(path) - 1 or operation.get("op") != "set":
                return False
            if isinstance(current, list):
                return isinstance(part, int) and not isinstance(part, bool) and part == len(current)
            return isinstance(current, dict) and isinstance(part, str)
        current = following
    return True


def _apply_mutation(rules: dict[str, Any], mutation: dict[str, Any]) -> dict[str, Any]:
    """Applies one mutation's operations in order, as the SDK does, each of which must reach what it changes. A
    change past a reference stays with the reference instead, since the schema it leads to belongs to every other
    use too, and can change on its own. There it must reach what it changes too."""
    operations = mutation.get("operations")
    if not isinstance(operations, list):
        raise ValueError("Invalid variable mutation operations")
    for operation in operations:
        applied = operation
        has_path = isinstance(operation, dict) and isinstance(operation.get("path"), list)
        owner = past_reference(rules, operation["path"]) if has_path else None
        if owner is None and has_path and operation.get("op") in _OPERATIONS and not _operation_reaches(rules, operation):
            raise ValueError(f'Mutation "{mutation.get("key")}" cannot apply {operation["op"]} at '
                             f'{json.dumps(operation["path"])}, which reaches nothing')
        if owner is not None:
            reference = _value_at(rules, owner)
            change = {**operation, "path": operation["path"][len(owner):]}
            before = reference.get(OVERRIDES)
            value = {**reference, OVERRIDES: [*(before if isinstance(before, list) else []),
                                              {"key": mutation.get("key"), "conditions": "*", "operations": [change]}]}
            if not owner:
                rules = value
                continue
            applied = {"op": "set", "path": owner, "value": value}
        rules = apply_variable_operations(rules, _without_own([applied]))
    return rules


def mutated_rules(node: dict[str, Any], mutation_id: str) -> dict[str, Any]:
    """A node's rules with the mutations an id names applied in order, without mutations."""
    rules: Any = {key: value for key, value in node.items() if key != "mutations"}
    for index in matched_of(mutation_id):
        rules = _apply_mutation(rules, node["mutations"][index])
    if not isinstance(rules, dict):
        raise ValueError("Mutations of a schema node must keep it an object")
    return rules


# How many combinations of matching mutations a node keeps, since values choose them and their number doubles
# with each mutation. Another one starts again, and shares the validators of every field its mutations leave
# alone.
MAX_COMBINATIONS = 256


def _parts_of(node: Any, known: dict[int, Any]) -> dict[int, Any]:
    """The maps and lists of a node that known lacks, by identity, without looking inside one it holds."""
    found: dict[int, Any] = {}
    stack = [node]
    while stack:
        each = stack.pop()
        if not isinstance(each, (dict, list)) or id(each) in known or id(each) in found:
            continue
        found[id(each)] = each
        stack.extend(each.values() if isinstance(each, dict) else each)
    return found


class _Combination:
    """What compiles one combination of a node's mutations. The nodes the mutations made are compiled here, so
    they go when the combination does, and every other one by the store, which all of them share."""

    def __init__(self, resolve: Resolver, made: dict[int, Any]) -> None:
        self._resolve = resolve
        self._made = made
        self._compiled: dict[int, Validator] = {}

    def compile(self, node: Any) -> Validator:
        if id(node) not in self._made:
            return self._resolve.compile(node)
        validate = self._compiled.get(id(node))
        if validate is None:
            validate = self._compiled[id(node)] = compile_node(node, self)
        return validate

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resolve, name)


def _compile_mutations(node: dict[str, Any], resolve: Resolver) -> Validator:
    """A node whose rules change under conditions: each value is validated against
    the node with every mutation whose conditions match applied, in order. Each
    combination of matches compiles once while the node keeps it. An issue whose
    rule a matching mutation set or changed names the last such mutation."""
    mutations = node["mutations"]
    # The operations of each mutation, read once.
    operations_of = [[operation for operation in mutation.get("operations", []) if isinstance(operation, dict)]
                     if isinstance(mutation, dict) and isinstance(mutation.get("operations"), list) else []
                     for mutation in mutations]
    # By the matches' id. Two threads that find one first both make it, and either serves, so reading and
    # writing a key needs no lock.
    variants: dict[str, tuple[Validator | None, dict[str, Any], list[int], Exception | None]] = {}
    # The maps and lists of the node as written, found when a combination first compiles.
    written: dict[int, Any] = {}

    def validate(value: Any, run: Run, at: Position) -> None:
        mutation_id = matching_mutations(node, value, run.match, run.matched)
        variant = variants.get(mutation_id)
        if variant is None:
            matched = matched_of(mutation_id)
            try:
                rules = resolve.mutated_rules(node, mutation_id)
                if not written:
                    written.update(_parts_of(node, {}))
                variant = (compile_node(rules, _Combination(resolve, _parts_of(rules, written))), rules, matched, None)
            except Exception as refused:  # noqa: BLE001
                variant = (None, {}, [], refused)
            if len(variants) >= MAX_COMBINATIONS:
                variants.clear()
            variants[mutation_id] = variant
        compiled, rules, matched, failure = variant
        if compiled is None:
            # Operations the interpreter refuses fail closed: no value can be shown to meet rules nobody can read.
            resolve.fail("schema_mutation_error", run.schema, error=failure)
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
            rule, whole = _rule_of(rules, issue.path[at.level:], issue.code, issue.params, resolve)
            for index in reversed(matched):
                if any(_sets(operation, issue, rule, whole) for operation in operations_of[index]):
                    run.issues[position] = replace(issue, mutation=mutations[index].get("key"))
                    break

    return validate


def condition_tree(conditions: Any) -> Any:
    """Conditions as a tree, since datafiles can carry them as JSON text, as features' are. ABSENT for text that is
    no JSON."""
    # As the SDK reads it, white space may come first.
    if not isinstance(conditions, str) or not is_conditions_text(conditions):
        return conditions
    try:
        return strict_json_loads(conditions)
    except ValueError:
        return ABSENT


_GROUPS = ("and", "or", "not")


def reads_outside(conditions: Any) -> bool:
    """Whether conditions read anything but the value validated: a segment, an attribute, a variable or a feature."""
    tree = condition_tree(conditions)
    if isinstance(tree, list):
        return any(reads_outside(item) for item in tree)
    if not isinstance(tree, dict):
        return isinstance(tree, str) and tree != "*"
    groups = [group for group in _GROUPS if group in tree]
    if groups:
        return any(reads_outside(tree[group]) for group in groups)
    value_from = tree.get("valueFrom")
    return "input" not in tree or (isinstance(value_from, dict) and "input" not in value_from)


def inputs_of(conditions: Any, found: Callable[[str], None]) -> None:
    """Calls back with the input paths conditions read, in input and valueFrom, through every group."""
    conditions = condition_tree(conditions)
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
    for group in _GROUPS:
        inputs_of(conditions.get(group), found)


def _no_read(_source: dict[str, Any]) -> Any:
    return ABSENT


def _entry_params(params: dict[str, Any], value: Any, read: Reader | None) -> dict[str, Any]:
    """An entry's params for its message: each literal as written, and each read answered, an input from the
    value at the entry's node. One with no value is left out, so the message fills it with nothing."""
    resolved: dict[str, Any] = {}
    for name, param in params.items():
        if name in ("refine", "title"):
            continue
        found = read_source(param, read or _no_read, value) if isinstance(param, dict) else deepcopy(param)
        if found is not ABSENT:
            resolved[name] = found
    return resolved


def _compile_issues(node: dict[str, Any], rules: Validator, resolve: Resolver) -> Validator:
    """An object's issues: after its own rules, each entry whose conditions match
    reports its issue at its path, with that field's title and the messages around
    it. An entry waits while an issue of shape sits at or inside its path, or
    anywhere in the object for an entry without one, as a check in code does, or
    at or inside a field its conditions read, whose value it could not trust."""
    entries = node["issues"]
    waits: list[list[list[str]]] = []
    for entry in entries:
        path = entry.get("path") if isinstance(entry, dict) else None
        own: list[list[str]] = [path.split(".") if isinstance(path, str) and path else []]
        if isinstance(entry, dict):
            inputs_of(entry.get("conditions"), lambda text: own.append(text.split(".")))
        waits.append(own)

    def validate(value: Any, run: Run, at: Position) -> None:
        before = len(run.shapes)
        rules(value, run, at)
        if not isinstance(value, dict):
            return
        if run.entries_above is not None and at.level >= run.entries_above:
            return
        found = [path[at.level:] for path in run.shapes[before:]]
        reader = input_reader(value)
        for index, entry in enumerate(entries):
            if any(is_at_or_inside(path, wait) for path in found for wait in waits[index]):
                continue
            if not isinstance(entry, dict) or not run.match(entry.get("conditions"), reader):
                continue
            # The entry's own path, read once with the fields it waits for.
            parts = waits[index][0]
            if run.reading is not None and run.reading.excludes(node, parts, value):
                continue
            scopes = list(at.scopes)
            field_node: Any = node
            held: Any = value
            for depth, part in enumerate(parts):
                field_node = child_of((resolve_node(field_node, resolve, held) or {}).get("properties"), part)
                held = child_of(held, part)
                own_scopes(field_node, at.mlen + depth + 1, resolve, scopes)
            title = title_of(field_node, resolve) if parts else at.title
            # The entry's own params, read only now that it reports, never over refine or title.
            entry_params = entry.get("params")
            params = _entry_params(entry_params, value, run.read) if isinstance(entry_params, dict) else {}
            target = Position([*at.path, *parts], Lookup([*at.mpath, *parts], scopes, title, entry.get("message")))
            if not parts:
                # An entry about the node itself is titled, and names its key, as the node's rules are.
                target.list_title = at.list_title
                target.value_key = at.key_of_value
            report(run, target, "refine", {**params, "refine": entry.get("key")})

    return validate


# The keys a delivered node may hold in this release: the keywords this package reads, and what sits beside them.
# Datafiles carry no authoring keys, so any other key is a keyword from a newer release.
_KNOWN_KEYS = frozenset((
    "type", "schema", "oneOf", "format", "enum", "const", "minimum", "maximum", "exclusiveMinimum",
    "exclusiveMaximum", "multipleOf", "minLength", "maxLength", "pattern", "items", "minItems", "maxItems",
    "uniqueItems", "properties", "required", "dependentRequired", "additionalProperties", "excluded", "blank",
    "trim", "messages", "annotations", "mutations", "issues", "hash", OVERRIDES, INLINED))

# The keywords that hold a list, so anything else in one is from a newer release, such as a read.
_LIST_KEYWORDS = ("required", "oneOf", "mutations", "issues")


def _unknown_shape(node: dict[str, Any]) -> str | None:
    """A keyword that holds a list, dependentRequired, whose fields each do, or one that says how a field is
    read, when it holds anything else."""
    for keyword in _LIST_KEYWORDS:
        if keyword in node and not isinstance(node[keyword], list):
            return keyword
    for keyword in ("excluded", "trim"):
        if keyword in node and node[keyword] is not True and node[keyword] is not False:
            return keyword
    if "blank" in node and node["blank"] not in ("absent", "value"):
        return "blank"
    dependent = node.get("dependentRequired", ABSENT)
    if dependent is ABSENT:
        return None
    if not isinstance(dependent, dict):
        return "dependentRequired"
    other = [key for key, keys in dependent.items() if not isinstance(keys, list)]
    return f"dependentRequired.{other[0]}" if other else None


def _unsupported_keyword(node: dict[str, Any]) -> dict[str, Any] | None:
    """What a node holds that this release cannot read, a key or a format, or None. Keys under annotations
    and messages are not keywords, so a newer annotation never fails a schema."""
    for key in node:
        if key not in _KNOWN_KEYS:
            return {"keyword": key}
    read = _unknown_shape(node) or unsupported_read(node)
    if read is not None:
        return {"keyword": read}
    if "format" in node and node["format"] not in FORMAT_NAMES:
        return {"keyword": "format", "format": str(node["format"])}
    return None


def _unsupported_conditions(node: dict[str, Any], run: Run, resolve: Resolver) -> str | None:
    """The first construct in a node's mutations' and issue entries' conditions that the SDK does not know, or
    None. Such conditions would not match, so a rule that tightens what the node accepts would let through what
    it refuses: the node fails closed instead."""
    unsupported = run.unsupported
    if unsupported is None:
        return None
    for listed in (node.get("mutations"), node.get("issues")):
        if not isinstance(listed, list):
            continue
        for entry in listed:
            construct = unsupported(entry.get("conditions")) if isinstance(entry, dict) else None
            if construct is not None:
                return construct
    return None


# The value of an open object that allows any value, additionalProperties: true, which no rule judges.
ANY_VALUE: dict[str, Any] = {}


def _any_value(_value: Any, _run: Run, _at: Position) -> None:
    return None


def compile_node(node: Any, resolve: Resolver) -> Validator:
    """Compiles a schema node into a validator, with its messages and title in scope."""
    if node is ANY_VALUE:
        return _any_value
    validate = _compile_known_node(node, resolve)
    if not isinstance(node, dict) or not ((isinstance(node.get("mutations"), list) and node["mutations"])
                                          or (isinstance(node.get("issues"), list) and node["issues"])):
        return validate

    def guarded(value: Any, run: Run, at: Position) -> None:
        construct = _unsupported_conditions(node, run, resolve)
        if construct is None:
            validate(value, run, at)
            return
        resolve.fail("schema_keyword_unsupported", run.schema, keyword="conditions", construct=construct)
        report(run, at, "refineError", {})

    return guarded


def _compile_known_node(node: Any, resolve: Resolver) -> Validator:
    if not isinstance(node, dict):
        return lambda value, run, at: None
    # A keyword from a newer release fails the node closed, rather than letting through what its rule would refuse.
    unsupported = _unsupported_keyword(node)
    if unsupported is not None:
        def fail_closed(value: Any, run: Run, at: Position) -> None:
            resolve.fail("schema_keyword_unsupported", run.schema, **unsupported)
            report(run, at, "refineError", {})
        return fail_closed
    if has_mutations(node):
        return _compile_mutations(node, resolve)
    own = _compile_rules(node, resolve)
    rules = _compile_issues(node, own, resolve) if isinstance(node.get("issues"), list) and node["issues"] else own
    messages = node.get("messages") if isinstance(node.get("messages"), dict) else None
    title = own_title(node.get("annotations"))
    if messages is None and title is None:
        return rules
    # The scopes list of the call before, while the scopes above and the depth are the same.
    last: tuple[Any, int, list[Scope]] | None = None

    def validate(value: Any, run: Run, at: Position) -> None:
        nonlocal last
        above = at.scopes
        if messages is None:
            scopes = above
        else:
            known = last
            if known is not None and known[0] is above and known[1] == at.mlen:
                scopes = known[2]
            else:
                scopes = [*above, Scope(messages, at.mlen)]
                last = (above, at.mlen, scopes)
        before_title = at.title
        at.scopes = scopes
        # A reference's own title wins over the title of the schema it references.
        if before_title is None:
            at.title = title
        try:
            rules(value, run, at)
        finally:
            at.scopes = above
            at.title = before_title

    return validate
