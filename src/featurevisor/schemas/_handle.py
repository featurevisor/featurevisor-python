"""A schema's handle, or a field's."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import threading
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Sequence

from ._dependents import Dependents, canonical_read, dependents_of, place_dependent
from ._derived import (allows_other_keys, constraints_of, field_constraints_of, field_keys_of, field_options_of,
                       options_of, render_as_of)
from ._engine import Matcher, Position, Run, Validator, missing_field, missing_params, report, translate_issues
from ._form_data import FormReading, FormWalk, entries_of, read_form_data
from ._json import ABSENT, is_held, is_same, plain, same, text_of
from ._messages import Lookup, Sources, form_messages
from ._nodes import MAX_REFERENCE_DEPTH, annotations_of, child_of, title_of
from ._paths import (ITEMS, MAX_PATH_STEPS, PathTree, Step, format_steps, is_at_or_inside, matches_steps, parse_path, reads_as_key, starts_with, steps_of)
from ._reading import reading_of
from ._store import Location, Scope, Store, Walk, locate, with_open_keys
from ._types import (CheckInfo, FieldConstraints, MessageInfo, OptionSource, SchemaProgress, SchemaIssue, SchemaOption,
                     SchemaError, SchemaResult, make_option)
from ._views import (Adjust, Adjusted, adjust_once, adjuster, context_only, place, places, progress_of, reads_of,
                     references_of, resolve_tree)

if TYPE_CHECKING:
    from . import Schemas

# How often defaults are read again under what they gave. Two that depend on each other never settle.
_MAX_STARTING_ROUNDS = 10
_NO_PROGRESS = SchemaProgress()
# How many field handles a handle keeps for the paths asked of it.
_MAX_FIELD_HANDLES = 1024


def _copied(value: Any) -> Any:
    """A copy of a value from the datafile, which every handle shares, for a form to change. It walks with its own
    stack, so a deep default cannot run Python's out."""
    if not isinstance(value, (dict, list)):
        return value
    root: Any = {} if isinstance(value, dict) else []
    stack: list[tuple[Any, Any]] = [(value, root)]
    while stack:
        source, target = stack.pop()
        pairs = source.items() if isinstance(source, dict) else enumerate(source)
        for key, item in pairs:
            if isinstance(item, (dict, list)):
                made: Any = {} if isinstance(item, dict) else []
                stack.append((item, made))
            else:
                made = item
            if isinstance(target, dict):
                target[key] = made
            else:
                target.append(made)
    return root


class _View:
    """A view's input and context, and the depth of the handle with_input was called on, where the input sits."""

    def __init__(self, values: Any, context: dict[str, Any] | None, start: int) -> None:
        self.values = values
        self.context = context
        self.start = start
        self.shared: _ViewShared | None = None
        """What every handle of the view shares, until the datafile or the context changes."""


class _ViewShared:
    def __init__(self, entry: Any, version: tuple[int, Any]) -> None:
        self.entry = entry
        self.version = version
        self.adjusted = Adjusted()
        self.read: tuple[Any] | None = None
        """The values as the rules read them, once a handle has asked."""
        self.judged: _Judged | None = None


class _Judged:
    """What validating the fields of a view needs of its own values, worked out once while each field is
    validated with the value the view holds for it, as a form's are, and kept for the context the rules were
    answered with."""

    def __init__(self, context: dict[str, Any], values: Any) -> None:
        self.context = dict(context)
        self.values = values
        """The values as validating reads them."""
        self.entries: PathTree | None = None
        """Where the issue entries report in them, once a field has asked."""


def _same_values(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Whether two contexts hold the same values."""
    return len(one) == len(other) and all(key in other and is_held(value, other[key]) for key, value in one.items())


@dataclass(frozen=True)
class _Check:
    key: str
    message: str | None
    kind: str
    path: str
    steps: Sequence[Step]
    reads: Sequence[Sequence[Step]]
    run: Callable[[Any, CheckInfo], Any]


@dataclass(frozen=True)
class _CheckPaths:
    """The paths of a check in code or an option source, for the reads and dependents of its schema."""

    steps: Sequence[Step]
    reads: Sequence[Sequence[Step]]
    target: str
    """The field it is on, as steps are written."""
    heads: frozenset[str] | None
    """The key each of its paths starts with, or None where one starts with anything else."""


@dataclass
class _Whole:
    """A view's whole input, with a field's value in its place, and where the field sits in it."""

    validate: Validator
    value: Any
    at: Position
    inside: list[Any]
    """The field's path from the view's root."""
    judged: _Judged | None = None
    """What is kept of the input, where the field's value is the one the view holds."""


def _entries_around(whole: _Whole, run: Run) -> None:
    """The issues a field's own node cannot report: those the entries of the objects around it report about the
    field, or a field inside it, judged on the view's whole input. Their paths start at the field."""
    own = replace(run, issues=[], failed=False, shapes=[], depth=0, following=[], trials=None)
    # Every field of a form asks for the same input, so where its entries report is found once, and only the
    # fields they report about word them.
    judged = whole.judged
    if judged is not None:
        entries = judged.entries
        if entries is None:
            entries = PathTree()
            whole.validate(whole.value, replace(own, entries=entries), whole.at)
            judged.entries = entries
        if not entries.reaches(whole.inside):
            return
    around = replace(own, entries_above=len(whole.inside))
    whole.validate(whole.value, around, whole.at)
    for issue in around.issues:
        if issue.code != "refine" or not is_at_or_inside(issue.path, whole.inside):
            continue
        run.issues.append(replace(issue, path=issue.path[len(whole.inside):]))
        run.failed = True


@dataclass
class _Located:
    """Where a field sits, and how its value is read there."""

    validate: Validator
    node: Any
    lookup: Lookup
    required: bool
    dependent_on: str | None
    around: Any
    excluded: bool
    """Whether the field, or one it sits in, is excluded, so nothing about it is judged."""
    value: Any
    """The value as the rules read it."""
    input: Any
    """The whole input as the rules read it, in a view from the schema's root, or the value."""
    list_title: str | None = None
    """For a list's item without a title of its own, the list's."""
    whole: _Whole | None = None
    """For a field of a view, the view's whole input, whose objects' entries about the field it runs."""


@dataclass
class _Described:
    """What a handle describes: its node, in a view resolved, and where its field stands."""

    node: Any
    required: bool = False
    excluded: bool = False
    value: Any = ABSENT
    """The field's value in a view, as the rules read it."""
    read_only: bool = False
    """Whether an object the field sits in is read only, which makes the field read only too."""


@dataclass
class _Memo:
    entry: Any
    edition: int
    context: int | None
    made: dict[str, Any] = field(default_factory=dict)
    described: _Described | None = None
    has_described: bool = False


def _reaches(step: Step, own: Step) -> bool:
    """Whether a source's step reaches a handle's: [] every index, * every key."""
    if step.kind == "items":
        return own.kind in ("items", "index")
    if step.kind == "values":
        return own.kind in ("values", "key")
    if step.kind == "key":
        return own.kind == "key" and own.key == step.key
    return own.kind == "index" and own.index == step.index


def _meets(steps: Sequence[Step], others: Sequence[Step]) -> bool:
    """Whether steps lead to, around or inside what others do, where [] is every index and * every key."""
    return all(_reaches(step, other) or _reaches(other, step) for step, other in zip(steps, others))


def _heads_of(paths: Iterable[Sequence[Step]]) -> frozenset[str] | None:
    """The keys paths start with, or None where one is empty or starts with anything else."""
    heads = set()
    for steps in paths:
        if not steps or steps[0].kind != "key":
            return None
        heads.add(steps[0].part)
    return frozenset(heads)


def _expand(value: Any, steps: Sequence[Step], path: list[Any], found: list[tuple[list[Any], Any]]) -> list[tuple[list[Any], Any]]:
    """The concrete paths a check's steps reach in a value, with the value at each."""
    if value is ABSENT:
        return found
    if not steps:
        found.append((path, value))
        return found
    step, rest = steps[0], steps[1:]
    if step.kind == "items":
        if isinstance(value, list):
            for index, item in enumerate(value):
                _expand(item, rest, [*path, index], found)
    elif step.kind == "values":
        if isinstance(value, dict):
            for key, item in value.items():
                _expand(item, rest, [*path, key], found)
    elif step.kind == "index":
        if isinstance(value, list) and step.index < len(value):
            _expand(value[step.index], rest, [*path, step.index], found)
    elif isinstance(value, dict) and step.key in value:
        _expand(value[step.key], rest, [*path, step.key], found)
    return found


def _read_alone(node: Any, value: Any, steps: Sequence[Step], reading: Any) -> Any:
    """A value read outside a view: as a field, which can be absent, or as a schema's own value or a list's item."""
    if not steps or steps[-1].kind in ("index", "items"):
        return reading.read(node, value)
    return child_of(reading.read({"properties": {"field": node}}, {"field": value}), "field")


# Shared by every valid answer, which has no issues to list, and read only.
_NO_ISSUES: tuple[dict[str, Any], ...] = ()


def _list_title_of(store: Store, node: Any, steps: Sequence[Step], walk: Walk | None) -> str | None:
    """The title an item without one of its own takes: its list's, or the nearest list's with one where lists
    nest."""
    # Each try walks the path again, so a path longer than any form holds, such as a request makes up, takes none.
    if len(steps) > MAX_PATH_STEPS:
        return None
    for end in range(len(steps) - 1, -1, -1):
        if steps[end].kind not in ("index", "items"):
            break
        above = locate(store, node, steps[:end], walk=walk)
        title = title_of(above.node, store) if above is not None else None
        if title is not None:
            return title
    return None


def _open_key_of(steps: Sequence[Step], mpath: Sequence[str]) -> str | None:
    """The key of the open object's value that steps lead to, which its issues carry, and None elsewhere."""
    if steps and steps[-1].kind == "key" and mpath and mpath[-1] == "*":
        return steps[-1].key
    return None


def _validation_answer(run: Run, root: tuple[dict[str, Any], Validator] | None) -> dict[str, Any]:
    """What a validation of the schema's rules answers for modules: its reason, and in its
    details whether it is valid, the schema's hash, and each issue by its path, its code and
    its mutation, never a value or a message, since either can carry what people typed."""
    hash_ = root[0].get("hash") if root is not None else None
    if not run.failed:
        reason = "valid" if root is not None else "schema_not_found"
        details = ({"valid": True, "issues": _NO_ISSUES} if hash_ is None
                   else {"valid": True, "hash": hash_, "issues": _NO_ISSUES})
        return {"reason": reason, "details": details}
    issues = []
    for issue in run.issues:
        item: dict[str, Any] = {"path": issue.path, "code": issue.code}
        # An entry's key tells apart entries that report at one path. It is authored text, never a value.
        if issue.code == "refine" and isinstance(issue.params.get("refine"), str):
            item["refine"] = issue.params["refine"]
        if issue.mutation is not None:
            item["mutation"] = issue.mutation
        issues.append(item)
    reason = "invalid" if root is not None else "schema_not_found"
    return {"reason": reason, "details": ({"valid": False, "issues": tuple(issues)} if hash_ is None
                                          else {"valid": False, "hash": hash_, "issues": tuple(issues)})}


def _is_json(value: Any, depth: int = 0) -> bool:
    """Whether a value is JSON: null, text, a boolean, a finite number, or lists and maps of them."""
    if value is None or isinstance(value, (str, bool)):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(value) if isinstance(value, float) else True
    if depth > 64:
        return False
    if isinstance(value, (list, tuple)):
        return all(_is_json(item, depth + 1) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _is_json(each, depth + 1) for key, each in value.items())
    return False


def _found(answer: Any) -> bool:
    """Whether a lookup found a choice: anything but None and False."""
    return answer is not None and answer is not False


def _named(known: Dependents, index: Mapping[str, Sequence[str]], own: Sequence[Step], general: Sequence[Step],
           read: str) -> dict[str, Sequence[Step]]:
    """The fields one of the two maps names for a change at own, each with its steps: what reads that field,
    what reads around it and what reads inside it. read is general, the path as reads_of writes it."""
    found: dict[str, Sequence[Step]] = {}

    def take(key: str, key_steps: Sequence[Step], itself: str | None) -> None:
        for dependent in index.get(key, ()):
            placed = place_dependent(known.steps(dependent), key_steps, own)
            # The fields at or inside this one are covered by validating it.
            if itself is None and starts_with(placed, own):
                continue
            text = format_steps(placed)
            if text != itself:
                found[text] = placed

    if read in index:
        take(read, known.steps(read), format_steps(own))
    # A change inside what a rule reads changes what it reads, so what reads around this field is a dependent
    # too, the nearest first and never the whole value. Only the prefixes are looked up, not the whole index.
    for length in range(len(own) - 1, 0, -1):
        key = canonical_read(general[:length])
        if key in index:
            take(key, known.steps(key), None)
    # A change here changes everything inside it, so what reads a field inside is a dependent too.
    canonical = parse_path(read)
    for key in index:
        if (len(key) > len(read) and key.startswith(read) and key[len(read)] in ".["
                and starts_with(known.steps(key), canonical)):
            take(key, known.steps(key), None)
    return found


class SchemaHandle:
    """A schema's handle, or a field's. Everything it does reads the current datafile
    when it is used, so one handle stays right for the life of an application."""

    def __init__(self, schemas: Schemas, key: str, options: Mapping[str, Any] | None = None,
                 steps: Sequence[Step] = (), view: _View | None = None) -> None:
        self._schemas = schemas
        self.key = key
        """The schema's key, such as "signUp"."""
        self._steps = list(steps)
        self._path: str | None = None
        self._options = dict(options or {})
        self._form = form_messages(self._options.get("messages"))
        self._view = view
        self._lock = threading.Lock()
        self._handles: dict[str, SchemaHandle] = {}
        self._memo: _Memo | None = None
        self._parsed_checks: list[_Check] | None = None
        self._kept_check_paths: list[_CheckPaths] | None = None

    @property
    def _store(self):
        return self._schemas._store

    @property
    def path(self) -> str:
        """The field's path in its schema, such as "address.city" or "items[].name", or empty for the schema.
        Made when first read, since a view's field handles are made again for every new input."""
        text = self._path
        if text is None:
            text = self._path = format_steps(self._steps) if self._steps else ""
        return text

    @property
    def name(self) -> str:
        """Its own key in the object it sits in, such as "city", or empty for the schema itself."""
        return self._steps[-1].part if self._steps else ""

    # Validation

    def validate(self, value: Any, context: Mapping[str, Any] | None = None) -> SchemaResult:
        """Validates a value with the rules and the checks in code that answer at once. A check that is a
        coroutine function reports refineError here, so await avalidate where the handle has one.

        The result's value is the value as the rules read it: without fields that are excluded or blank, and
        with text trimmed where the schema says, so nothing in it went unchecked. A value they read as it is
        comes back as it was given, and the one given never changes."""
        given = plain(value)
        # The rules run in the schema's evaluation, and checks in code after it.
        run, located, read = self._answered(context, given)
        checks = self._checks() if located is not None else []
        if not checks:
            return self._result(value, given, read, run.issues)
        rule_issues, info, jobs = self._jobs(run, located, checks, context)  # type: ignore[arg-type]
        slots: list[list[SchemaIssue]] = [[] for _ in jobs]
        # The checks that reach one place run in order and stop at the first that fails, so a typo the first
        # finds is never sent to the service the second asks. Places run one after the other here.
        stopped: set[str] = set()
        for index, (check, path, target) in enumerate(jobs):
            place = json.dumps(path)
            if place in stopped:
                continue
            try:
                if inspect.iscoroutinefunction(check.run):
                    raise RuntimeError("A check that answers later cannot be waited for here")
                answer = check.run(target, info)
                if inspect.isawaitable(answer):
                    if hasattr(answer, "close"):
                        answer.close()
                    raise RuntimeError("A check that answers later cannot be waited for here")
            except Exception as broken:  # noqa: BLE001
                self._store.fail("schema_check_error", self.key, check=check.key, path=check.path, error=broken)
                slots[index] += self._report_check(run, located, "refineError", check, path)  # type: ignore[arg-type]
                stopped.add(place)
                continue
            if not self._passes(check, answer):
                try:
                    given_params = self._given(check, answer)
                except Exception as broken:  # noqa: BLE001
                    self._store.fail("schema_check_error", self.key, check=check.key, path=check.path, error=broken)
                    slots[index] += self._report_check(run, located, "refineError", check, path)  # type: ignore[arg-type]
                else:
                    slots[index] += self._report_check(run, located, self._failure(check), check, path,  # type: ignore[arg-type]
                                                       given_params)
                stopped.add(place)
        return self._result(value, given, read, [*rule_issues, *(issue for slot in slots for issue in slot)])

    async def avalidate(self, value: Any, context: Mapping[str, Any] | None = None) -> SchemaResult:
        """Validates a value, awaiting every check in code, which run concurrently. A
        cancelled task cancels them."""
        given = plain(value)
        # The rules run in the schema's evaluation, and checks in code after it.
        run, located, read = self._answered(context, given)
        checks = self._checks() if located is not None else []
        if not checks:
            return self._result(value, given, read, run.issues)
        rule_issues, info, jobs = self._jobs(run, located, checks, context)  # type: ignore[arg-type]

        slots: list[list[SchemaIssue]] = [[] for _ in jobs]

        async def answer(check: _Check, target: Any) -> Any:
            result = check.run(target, info)
            return await result if inspect.isawaitable(result) else result

        async def chain(place: list[tuple[int, _Check, list[Any], Any]]) -> None:
            # The checks that reach one place run in order, each waited for before the next starts, and stop at
            # the first that fails. Places run side by side.
            for index, check, path, target in place:
                try:
                    outcome = await answer(check, target)
                except asyncio.CancelledError:
                    raise
                except Exception as broken:  # noqa: BLE001
                    self._store.fail("schema_check_error", self.key, check=check.key, path=check.path, error=broken)
                    slots[index] += self._report_check(run, located, "refineError", check, path)  # type: ignore[arg-type]
                    return
                if not self._passes(check, outcome):
                    try:
                        given_params = self._given(check, outcome)
                    except Exception as broken:  # noqa: BLE001
                        self._store.fail("schema_check_error", self.key, check=check.key, path=check.path, error=broken)
                        slots[index] += self._report_check(run, located, "refineError", check, path)  # type: ignore[arg-type]
                    else:
                        slots[index] += self._report_check(run, located, self._failure(check), check, path,  # type: ignore[arg-type]
                                                           given_params)
                    return

        places: dict[str, list[tuple[int, _Check, list[Any], Any]]] = {}
        for index, (check, path, target) in enumerate(jobs):
            places.setdefault(json.dumps(path), []).append((index, check, path, target))
        await asyncio.gather(*(chain(place) for place in places.values()))
        return self._result(value, given, read, [*rule_issues, *(issue for slot in slots for issue in slot)])

    async def ais_valid(self, value: Any, context: Mapping[str, Any] | None = None) -> bool:
        """Whether a value is valid, awaiting every check in code, which is_valid cannot wait for."""
        return (await self.avalidate(value, context)).valid

    async def aparse(self, value: Any, context: Mapping[str, Any] | None = None) -> Any:
        """The value as avalidate answers with it, awaiting every check in code, or a SchemaError."""
        result = await self.avalidate(value, context)
        if not result.valid:
            raise SchemaError(self.key, result.issues)
        return result.value

    @staticmethod
    def _result(value: Any, given: Any, read: Any, issues: Sequence[SchemaIssue]) -> SchemaResult:
        """What validating answers with: the value as the rules read it, which is the value given where they read
        all of it as it is. A value that failed is the value given, for a form to show again as it was typed."""
        if issues or is_same(read, given):
            return SchemaResult(value, tuple(issues))
        return SchemaResult(None if read is ABSENT else read, tuple(issues))

    def is_valid(self, value: Any, context: Mapping[str, Any] | None = None) -> bool:
        """Whether validate finds no issue."""
        return self.validate(value, context).valid

    def parse(self, value: Any, context: Mapping[str, Any] | None = None) -> Any:
        """The value as validate answers with it, or a SchemaError with the issues found. A check in
        code that waits fails closed here, as in validate, so await aparse for a handle that has one."""
        result = self.validate(value, context)
        if not result.valid:
            raise SchemaError(self.key, result.issues)
        return result.value

    @staticmethod
    def _given(check: _Check, answer: Any) -> Mapping[str, Any] | None:
        """What a refinement that failed gave for its message: the params of an answer such as
        {"params": {"slug": "ada"}}, which never replace refine or title."""
        params = answer.get("params") if check.kind == "refine" and isinstance(answer, dict) else None
        if params is None:
            return None
        # An issue's params hold JSON values only, so every SDK and a server's response can carry them.
        if not isinstance(params, dict) or not _is_json(params):
            raise TypeError(f'Check "{check.key}" gave params that hold more than JSON values.')
        return params

    @staticmethod
    def _passes(check: _Check, answer: Any) -> bool:
        return answer is True if check.kind == "refine" else _found(answer)

    @staticmethod
    def _failure(check: _Check) -> str:
        return "refine" if check.kind == "refine" else "enum"

    def _context_for(self, given: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """The context a call evaluates with: a view's, with one given to the call merged over it."""
        if self._view is not None and self._view.context:
            return {**self._view.context, **(given or {})}
        return dict(given) if given else None

    def _run(self, scope: Scope) -> Run:
        store = self._store
        schemas = self._schemas
        context = scope.context
        matched: list[Any] = []
        reading = (reading_of(adjuster(scope.match, store.mutated_rules, True, matched), store)
                   if store.reads_input(self.key) else None)
        find = store.api.get("findUnsupportedCondition")
        return Run(self.key, Sources(self._form, schemas._messages, MessageInfo(lambda: context)), schemas._translate,
                   scope.match, scope.read, reading, matched=matched,
                   unsupported=(lambda conditions: find(conditions, {"readers": {"input": None}})) if find else None)

    def _evaluated(self, given: Mapping[str, Any] | None, callback: Callable[[Run], Any]) -> Any:
        """Runs the callback with a run in a read of the schema, so modules' beforeEvaluation
        sees it and its conditions read the context they leave, for what answers nothing on
        its own. Nothing observes it."""
        return self._store.read(self.key, self._context_for(given), lambda scope: callback(self._run(scope)))

    def _answered(self, given: Mapping[str, Any] | None, value: Any) -> tuple[Run, _Located | None, Any]:
        """Validates a value against the schema's rules in the schema's evaluation as an answer, so modules see
        the validation through every phase and observers count it, and answers from what comes back: valid
        drops the rules' issues, and an evaluation that failed, or invalid with no issue to show, fails the value
        closed, since no value can be shown to meet rules that could not be read. The last is the value as the
        rules judged it, which is what a valid one answers with: a field that does not apply is never judged,
        so it is never handed on either."""
        store = self._store
        merged = self._context_for(given)
        found: list[Any] = [None, None, value]

        def answer(scope: Scope) -> dict[str, Any]:
            root = store.resolve(self.key)
            run = found[0] = self._run(scope)
            located = found[1] = self._apply_rules(value, run, root)
            if located is not None and run.reading is not None:
                found[2] = run.reading.settled(located.node, located.value)
            return _validation_answer(run, root)

        evaluation = store.evaluate(self.key, merged, answer)
        run, located, read = found
        if run is None:
            # The evaluation failed before its callback ran, such as in a module's beforeEvaluation.
            run = Run(self.key, Sources(self._form, self._schemas._messages, MessageInfo(lambda: merged or {})),
                      self._schemas._translate, lambda conditions, reader: False)
        reason = evaluation.get("reason")
        if reason == "valid":
            run.issues.clear()
        elif reason == "error" or not run.issues:
            run.issues.clear()
            located = None
            report(run, Position([], Lookup([])), "refineError", {})
            translate_issues(run)
        return run, located, read

    def _plain_walk(self, match: Matcher | None = None, fail_closed: bool = False,
                    matched: list[Any] | None = None) -> Walk | None:
        """How a handle outside a view walks: with the mutations whose conditions read no input, answered by
        match in the schema's evaluation, or with those that always apply where nothing answers. None for a
        schema with neither."""
        store = self._store
        if match is not None and store.context_mutates(self.key):
            return Walk(ABSENT, 0, adjuster(context_only(match), store.mutated_rules, fail_closed, matched), True)
        if not store.always_changes(self.key):
            return None
        return Walk(ABSENT, 0, adjuster(lambda conditions, reader: conditions == "*", store.mutated_rules), True)

    def _shared_of(self, view: _View) -> _ViewShared:
        """What a view's handles share, made again once the datafile or the context has changed."""
        store = self._store
        entry = store.entry(self.key)
        version = (store.context_version(), store.generation)
        shared = view.shared
        if shared is None or shared.entry is not entry or shared.version != version:
            shared = view.shared = _ViewShared(entry, version)
        return shared

    def _read_view(self, root: Any, values: Any, reading: Any) -> Any:
        """A view's values as the rules read them, from the handle with_input was called on."""
        if reading is None:
            return values
        start = self._view.start  # type: ignore[union-attr]
        node: Any = root
        if start:
            found = locate(self._store, root, self._steps[:start])
            if found is None:
                return values
            node = found.node
        return reading.read(node, values)

    def _judged_of(self, view: _View, context: Any, root: Any, reading: Any) -> _Judged | None:
        """What a view keeps of its own values for validating, made again when a module gives another context."""
        if not isinstance(context, dict):
            return None
        shared = self._shared_of(view)
        judged = shared.judged
        if judged is None or not _same_values(judged.context, context):
            judged = shared.judged = _Judged(context, self._read_view(root, view.values, reading))
        return judged

    def _values_of(self, view: _View, root: Any, adjust: Adjust, shared: _ViewShared | None = None) -> Any:
        """A view's values as its rules read them, read once for all its handles. Give the shared state asked
        for before the read began, so what a read keeps is never labelled newer than the context it read."""
        store = self._store
        if not store.reads_input(self.key):
            return view.values
        shared = shared if shared is not None else self._shared_of(view)
        if shared.read is None:
            shared.read = (self._read_view(root, view.values, reading_of(adjust, store)),)
        return shared.read[0]

    def _locate_field(self, value: Any, run: Run, root: tuple[dict[str, Any], Validator] | None) -> _Located | None:
        """Where this handle's field sits in its schema, or None when the datafile lacks it. In a view, the
        fields around it read the view's values, with the value being validated in the field's place, and a
        condition that fails stops the walk."""
        store = self._store
        if root is None:
            return None
        view, steps = self._view, self._steps
        reading = run.reading
        if view is None and not steps and not store.always_changes(self.key) and not store.context_mutates(self.key):
            # The schema's own value, which a reading without a walk can only read as it is.
            read = value if reading is None else reading.read(root[0], value)
            return _Located(root[1], root[0], Lookup([]), False, None, ABSENT, False, read, read)
        inside = steps[view.start:] if view is not None else []
        # A row far past the end of its list, as a request can name, is judged alone rather than placed.
        placeable = view is not None and places(view.values, inside)
        given = place(view.values, inside, value) if view is not None and placeable else (
            view.values if view is not None else None)
        holds_entries = placeable and store.holds_entries(self.key)
        # Reading the input and judging its entries cost as much as the whole form, so the fields that hold the
        # view's values share them. A field's own object is handed on to the caller, which can change it, so it
        # is read for itself.
        judged = (self._judged_of(view, run.sources.info.context, root[0], reading)
                  if view is not None and (reading is not None or holds_entries) and given is view.values
                  and not isinstance(value, (dict, list)) else None)
        values = None if view is None else (
            judged.values if judged is not None else self._read_view(root[0], given, reading))
        walk = (Walk(values, view.start, adjuster(run.match, store.mutated_rules, True, run.matched))
                if view is not None else self._plain_walk(run.match, True, run.matched))
        found = locate(store, root[0], steps, walk=walk)
        if found is None:
            return None
        node = found.node
        # A path that names one place in a view has been read there. Any other is read alone.
        placed = placeable and all(step.kind in ("key", "index") for step in inside)
        read = value if reading is None else (found.value if placed else _read_alone(node, value, steps, reading))
        # The entries of the objects around a field judge the view's whole input, as validating it would.
        whole: _Whole | None = None
        if placed and inside and holds_entries:
            begin = (Location(root[0], [], []) if view.start == 0 else locate(store, root[0], steps[:view.start])) \
                if view is not None else None
            if begin is not None:
                whole = _Whole(store.compile(begin.node), values, Position([], Lookup(list(begin.mpath), list(begin.scopes))),
                               [step.index if step.kind == "index" else step.key for step in inside], judged)
        # An optional object the input does not hold, or that holds no values once read, asks for none of
        # its fields, as validating the whole input does not.
        required = found.required and not (placed and len(inside) > 1 and found.around is ABSENT)
        return _Located(store.compile(node), node, Lookup(found.mpath, found.scopes), required,
                        found.dependent_on, found.around, found.excluded, read,
                        values if self._in_root_view() else read, _list_title_of(store, root[0], steps, walk), whole)

    def _apply_rules(self, value: Any, run: Run, root: tuple[dict[str, Any], Validator] | None) -> _Located | None:
        located = self._locate_field(value, run, root)
        store = self._store
        if located is None:
            # A field the schema lacks is not a schema the datafile lacks.
            if store.entry(self.key) is None:
                store.report_missing(self.key)
            params: dict[str, Any] = {"schema": self.key}
            if self._steps:
                params["field"] = self.path
            report(run, Position([], Lookup([])), "schemaNotFound", params)
        elif located.excluded:
            # Whatever it holds, what does not apply is not judged.
            pass
        elif located.value is ABSENT and self._steps:
            # A field validated alone, as form libraries' field validators do, is absent, and fails only if required.
            if located.required:
                # A key an open object requires is worded by its own key, as validating the whole value words it,
                # while its value's rules are worded by "*".
                mpath = located.lookup.mpath
                open_key = _open_key_of(self._steps, mpath)
                if open_key is not None:
                    where = missing_field([], [*mpath[:-1], open_key], located.lookup.scopes, None, store)
                else:
                    where = missing_field([], mpath, located.lookup.scopes, located.node, store)
                report(run, where, "required", missing_params(self.name, located.dependent_on))
        else:
            position = Position([], located.lookup, located.around)
            position.list_title = located.list_title
            position.value_key = _open_key_of(self._steps, located.lookup.mpath)
            located.validate(located.value, run, position)
        if located is not None and not located.excluded and located.whole is not None:
            _entries_around(located.whole, run)
        # Last, once mutations have named their issues.
        translate_issues(run)
        return located

    def _in_root_view(self) -> bool:
        return bool(self._steps) and self._view is not None and self._view.start == 0

    def _checks(self) -> list[_Check]:
        """The checks in code this handle runs, its sources' lookups first, then its refinements, its own or a
        field's share."""
        checks = self._parsed_checks
        if checks is None:
            checks = self._parsed_checks = self._find_checks()
        return checks

    def _find_checks(self) -> list[_Check]:
        checks: list[_Check] = []

        def add(key: str, message: str | None, kind: str, path: str, reads: Sequence[str], run: Callable[..., Any]) -> None:
            owner_steps = parse_path(path)
            parsed_reads = [parse_path(read) for read in reads]
            if not self._steps:
                checks.append(_Check(key, message, kind, path, owner_steps, parsed_reads, run))
                return
            # A field's handle carries the checks at or inside it. One that reads other fields needs the whole
            # input, which only a view from the schema's root holds, unless it reads only inside the field,
            # where the issues it is matched against are.
            whole = self._in_root_view()
            if len(owner_steps) < len(self._steps):
                return
            if not whole and not all(starts_with(read, self._steps) for read in parsed_reads):
                return
            if all(_reaches(owner_steps[index], own) for index, own in enumerate(self._steps)):
                inside = parsed_reads if whole else [read[len(self._steps):] for read in parsed_reads]
                checks.append(_Check(key, message, kind, path, owner_steps[len(self._steps):], inside, run))

        for source in self._options.get("option_sources") or ():
            if source.lookup is not None:
                add(source.key, source.message, "lookup", source.path, source.reads, source.lookup)
        for refinement in self._options.get("refine") or ():
            add(refinement.key, refinement.message, "refine", refinement.path, refinement.reads, refinement.check)
        return checks

    def _jobs(self, run: Run, located: _Located, checks: list[_Check], given: Mapping[str, Any] | None):
        """The checks to run, each for a place the rules found nothing at or inside, and the issues of the
        rules, which they come after."""
        rule_issues = list(run.issues)
        # In a view from the root, a field's checks see the whole input with the value in its place,
        # as they would validating the schema, and the issues of the fields they read hold them back.
        read_issues: list[SchemaIssue] | None = None
        refused = PathTree()
        for issue in rule_issues:
            refused.add(issue.path)
        info = CheckInfo(located.input, run.sources.info.context)
        jobs: list[tuple[_Check, list[Any], Any]] = []
        # A check runs only for a field the value's rules have now, so none runs in a variant the context does
        # not offer, as none runs behind a rule issue.
        walk = Walk(located.value, 0, adjuster(run.match, self._store.mutated_rules, False, run.matched))

        def applies(path: list[Any]) -> bool:
            if not path:
                return True
            field = locate(self._store, located.node, steps_of(path), located.lookup.mpath, located.lookup.scopes, walk)
            return field is not None and not field.excluded

        for check in checks:
            # An issue in a field the check reads holds back every target, so it is looked for once.
            if check.reads:
                if read_issues is None:
                    read_issues = (self._root_rule_issues(located.input, given) if self._in_root_view()
                                   else rule_issues)
                if any(matches_steps(issue.path, read) for read in check.reads for issue in read_issues):
                    continue
            # A check sees what the rules do, so none runs for a field that is excluded or blank.
            for path, target in ([] if located.excluded else _expand(located.value, check.steps, [], [])):
                if not refused.reaches(path) and applies(path):
                    jobs.append((check, path, target))
        return rule_issues, info, jobs

    def _root_rule_issues(self, input_value: Any, given: Mapping[str, Any] | None) -> list[SchemaIssue]:
        """The schema's own rules on a whole input, untranslated, for knowing which fields have issues."""
        root = self._store.resolve(self.key)
        if root is None:
            return []

        def rules(run: Run) -> list[SchemaIssue]:
            root[1](input_value, run, Position([], Lookup([])))
            return run.issues

        return self._evaluated(given, rules)

    def _report_check(self, run: Run, located: _Located, code: str, check: _Check, path: list[Any],
                      given: Mapping[str, Any] | None = None) -> list[SchemaIssue]:
        # The field as the value's mutations leave it, as the rules' issues name it, so one a mutation adds has
        # its title.
        steps = steps_of(path)
        walk = Walk(located.value, 0, adjuster(run.match, self._store.mutated_rules, False, run.matched))
        found = locate(self._store, located.node, steps, located.lookup.mpath, located.lookup.scopes, walk)
        list_title = _list_title_of(self._store, located.node, steps, walk)
        if list_title is None and all(isinstance(part, int) for part in path):
            list_title = located.list_title
        value_key = None
        if found is not None:
            lookup = Lookup(found.mpath, found.scopes, title_of(found.node, self._store) or list_title)
            value_key = _open_key_of([*self._steps, *steps], found.mpath)
        else:
            lookup = Lookup([*located.lookup.mpath, *(str(part) for part in path)], list(located.lookup.scopes))
        params: dict[str, Any] = {"optionSource": check.key}
        if check.kind == "refine":
            params = {**{name: each for name, each in (given or {}).items() if name not in ("refine", "title")},
                      "refine": check.key}
        reporting = Run(run.schema, run.sources, run.translate, run.match)
        position = Position(path, lookup)
        position.value_key = value_key
        report(reporting, position, code, params, None if code == "refineError" else check.message)
        translate_issues(reporting)
        return reporting.issues

    # Fields

    def field(self, path: str | int) -> SchemaHandle:
        """The handle for a field at a path, such as "address.city", "items[].name" or "labels.*", or a row of
        a list by its index."""
        text = str(path)
        return self._handle(text, lambda: parse_path(text))

    def _child(self, key: str) -> SchemaHandle:
        """The handle for one of an object's fields by its key, the same handle field gives
        when the key reads as itself, and its own for a key such as "a.b", "*" or "2024"."""
        if reads_as_key(key):
            return self.field(key)
        return self._handle("\x00" + key, lambda: [Step("key", key=key)])

    def _handle(self, handle_id: str, more: Callable[[], list[Step]]) -> SchemaHandle:
        with self._lock:
            found = self._handles.get(handle_id)
            if found is None:
                # A long lived handle can be asked for any row a request names, so what it keeps is bounded.
                if len(self._handles) >= _MAX_FIELD_HANDLES:
                    self._handles.clear()
                found = SchemaHandle(self._schemas, self.key, self._options, [*self._steps, *more()], self._view)
                self._handles[handle_id] = found
            return found

    def with_input(self, input_value: Any, context: Mapping[str, Any] | None = None) -> SchemaHandle:
        """The same handle with an input, such as the values a form has so far: its members describe the rules
        with every mutation whose conditions match that input, and the context, applied at every depth. It
        answers for the input as it is now, so make another when a value changes rather than changing the
        input it was given. One made from a view keeps that view's context, under the one given."""
        view = self._view
        merged = self._merged_context(context)
        given = plain(input_value)
        # A field of a view keeps the view's whole input, with this field's value replaced, so the mutations
        # around it still see the rest. One that names no single place starts at itself.
        inside = self._steps[view.start:] if view is not None else []
        if view is not None and all(step.kind in ("key", "index") for step in inside) and places(view.values, inside):
            return SchemaHandle(self._schemas, self.key, self._options, self._steps,
                                _View(place(view.values, inside, given), merged, view.start))
        return SchemaHandle(self._schemas, self.key, self._options, self._steps,
                            _View(given, merged, len(self._steps)))

    # What the rules describe

    def _describe(self, view: _View | None, reads: bool = False, open_: bool = False) -> _Described | None:
        """The node this handle describes, in a view with the matching mutations applied at every depth, and
        whether the object it sits in requires it. With open_, it keeps every variant, whichever one the view's
        values say."""
        store = self._store
        root = store.resolve(self.key)
        if root is None:
            return None
        if view is None:
            def described(scope: Scope | None = None) -> _Described | None:
                walk = self._plain_walk(scope.match if scope is not None else None)
                found = locate(store, root[0], self._steps, walk=walk)
                if found is None:
                    return None
                if not (reads or walk):
                    return _Described(found.node, found.required, found.excluded, read_only=found.read_only)
                adjust = walk.adjust if walk else (lambda node, value: node)
                return _Described(resolve_tree(found.node, ABSENT, adjust, store,
                                               scope.read if scope is not None and reads else None, ABSENT, True),
                                  found.required, found.excluded, read_only=found.read_only)

            # What its keywords read, and the mutations that read the context alone, follow the context around
            # it, with no condition that reads the input matched.
            return store.read(self.key, None, described) if reads or store.context_mutates(self.key) else described()

        # The version is read before the read starts, so a context that changes during it leaves what the read
        # keeps labelled with the older one, and the next read makes it again.
        shared = self._shared_of(view)

        # A view's mutations match in the schema's evaluation, with the view's context.
        def inside(scope: Scope) -> _Described | None:
            adjust = adjust_once(adjuster(scope.match, store.mutated_rules), shared.adjusted)
            walked = locate(store, root[0], self._steps,
                            walk=Walk(self._values_of(view, root[0], adjust, shared), view.start, adjust))
            if walked is None:
                return None
            return _Described(resolve_tree(walked.node, walked.value, adjust, store, scope.read if reads else None,
                                           walked.around, open_ or walked.open),
                              walked.required, walked.excluded, walked.value, walked.read_only)

        return store.read(self.key, view.context, inside)

    def _derive(self, kind: str, make: Callable[[_Described | None], Any], otherwise: Any = None,
                describes: bool = True) -> Any:
        """What a handle says of its schema, kept until the datafile, the context or the scope changes. make gets
        the node as the view describes it, which is worked out once and only for what reads it, so reads,
        dependents and progress, which read the schema as written, never pay for it."""
        store = self._store
        entry = store.entry(self.key)
        if entry is None:
            return otherwise
        edition = store.edition()
        reads = store.reads_values(self.key)
        follows = reads or store.context_mutates(self.key)
        # A view's is kept until the context or sticky values change too, since its mutations' conditions read
        # them, and so is that of a schema whose keywords do.
        context = store.context_version() if self._view is not None or follows else None
        memo = self._memo
        if memo is None or memo.entry is not entry or memo.edition != edition or memo.context != context:
            memo = self._memo = _Memo(entry, edition, context)
        if kind in memo.made:
            return memo.made[kind]
        if describes and not memo.has_described:
            memo.described = self._describe(self._view, reads)
            memo.has_described = True
        made = memo.made[kind] = make(memo.described if describes else None)
        return made

    def _written(self) -> Any:
        """The node as the datafile holds it, whose every mutation and issue says what its rules read."""
        store = self._store
        root = store.resolve(self.key)
        found = locate(store, root[0], self._steps) if root is not None else None
        return found.node if found is not None else None

    @property
    def reads(self) -> list[str]:
        """The fields, relative to this handle, that its mutations' and issues' conditions read, and on the
        schema's handle what its checks in code and option sources say they read."""
        own = list(self._derive("reads", lambda _described: reads_of(self._written(), self._store), [],
                                describes=False))
        for check in self._check_paths():
            for read in map(canonical_read, check.reads):
                if read not in own:
                    own.append(read)
        return own

    def _check_paths(self) -> list[_CheckPaths]:
        """The paths of the checks of the schema's handle, parsed once."""
        if self._steps:
            return []
        found = self._kept_check_paths
        if found is None:
            found = []
            for owner in [*(self._options.get("option_sources") or ()), *(self._options.get("refine") or ())]:
                steps = parse_path(owner.path)
                reads = [parse_path(read) for read in owner.reads]
                found.append(_CheckPaths(steps, reads, format_steps(steps), _heads_of([steps, *reads])))
            self._kept_check_paths = found
        return found

    @property
    def hash(self) -> str | None:
        """The hash the build wrote for the schema, which names the rules that answer, or None when the datafile
        has no such schema. A field's handle gives its schema's."""
        entry = self._store.entry(self.key)
        return entry.get("hash") if entry is not None else None

    @property
    def version(self) -> str:
        """Text that changes whenever the same value could validate otherwise: with a datafile that changes the
        schema, and with the context or the sticky values its rules read. A form that validates again when it
        does refuses an amount typed before its limit arrived."""
        store = self._store
        version = store.contextual_version(self.key, self._view.context if self._view is not None else None)
        return version if isinstance(version, str) else f"{store.api['get_revision']()}"

    def dependents(self, path: str) -> list[str]:
        """The fields, relative to this handle, whose rules read the field at path, so a form validates them
        again when it changes: where a mutation's or an issue entry's conditions read it, the fields that
        mutation changes and the field that entry reports at, matching now or not. A field told of what is
        inside it, such as a list whose items may not repeat, is one of what is inside. A row's path, such as
        items.2.room, gives that row's fields, items.2.price, and a key of an open object that key's."""
        own = parse_path(path)
        # No form holds a field so deep, so a path a request makes up costs nothing.
        if len(own) > MAX_PATH_STEPS:
            return []
        known = self._derive("dependents", lambda _described: dependents_of(self._written(), self._store), None,
                             describes=False)
        general = with_open_keys(own, self._written(), self._store)
        read = canonical_read(general)
        found = _named(known, known.index, own, general, read) if known is not None else {}
        names = list(found)
        # What a check in code or an option source reads makes its field one to validate again, named as the
        # check names it. One that reads its own field across rows or keys, such as a unique email, makes the
        # fields of the others dependents. A check can name any one row or key, which a schema's rules cannot,
        # so its paths are compared by step.
        checks = self._check_paths()
        if checks:
            changed = list(found.values())
            reached = list(_named(known, known.reaching, own, general, read).values()) if known is not None else []

            # A check also waits while a field it reads, or its own, is malformed, so what changes the rules
            # there changes its answer.
            def waits_for(steps: Sequence[Step]) -> bool:
                return (any(len(at) >= len(steps) and _meets(steps, at) for at in changed)
                        or any(_meets(steps, at) for at in reached))

            # Asked for every row or key at once, the field of the others is the field itself.
            others = read if any(step.kind in ("items", "values") for step in own) else None
            seen = set(names)
            heads = _heads_of([own, *changed, *reached])
            for check in checks:
                # Paths that start with other keys never meet, so most checks of a large form are passed over.
                if heads is not None and check.heads is not None and heads.isdisjoint(check.heads):
                    continue
                target = check.target
                if target in seen or not (target == others or not starts_with(check.steps, own)):
                    continue
                if (any(_meets(at, own) or waits_for(at) for at in check.reads)
                        or (len(check.steps) < len(own) and _meets(check.steps, own))
                        or waits_for(check.steps)):
                    seen.add(target)
                    names.append(target)
        return names

    @property
    def progress(self) -> SchemaProgress:
        """Every field required now, relative to this handle, under the mutations that match its input and
        context, inside the objects and rows the input holds, by dots with each row's index, and those of them
        without a value. It describes, and validates nothing. Without an input, the fields the value itself
        requires, all missing."""
        return self._derive("progress", lambda _described: self._progress(), _NO_PROGRESS, describes=False)

    def _progress(self) -> SchemaProgress:
        store = self._store
        root = store.resolve(self.key)
        if root is None:
            return _NO_PROGRESS
        view = self._view
        shared = self._shared_of(view) if view is not None else None

        def inside(scope: Scope) -> SchemaProgress:
            matching = adjuster(scope.match, store.mutated_rules)
            adjust = adjust_once(matching, shared.adjusted) if shared is not None else matching
            walk = (Walk(self._values_of(view, root[0], adjust, shared), view.start, adjust)
                    if view is not None else None)
            found = locate(store, root[0], self._steps, walk=walk)
            if found is None:
                return _NO_PROGRESS
            return progress_of(found.node, found.value if view is not None else {}, adjust, store, scope.read)

        return store.read(self.key, view.context if view is not None else None, inside)

    @property
    def excluded(self) -> bool:
        """Whether the field does not apply now, itself or with one it sits in: not judged, and not sent."""
        return bool(self._derive("excluded", lambda described: bool(described and described.excluded), False))

    @property
    def payload(self) -> Any:
        """In a view, its input as the rules read it, before validating: without what is excluded or blank, with
        text trimmed where rules say. None outside a view, and for a field that is not there."""
        value = self._derive("payload", lambda described: described.value if described else ABSENT, ABSENT)
        return None if value is ABSENT else value

    def starting_values(self, saved: Any = None, context: Mapping[str, Any] | None = None) -> Any:
        """The values a form starts with: what a saved record holds, then each field's default for the keys it
        lacks. A default can follow what another field starts with, as its mutation says, so they are read again
        under the values they gave until they give the same. A key the schema does not have is left out, such as
        the record's id, which would fail the form. A field saved as None starts empty rather than from its
        default, and no record, or None, starts from the defaults. Changes nothing it is given, and checks
        nothing."""
        # Nothing says which of a record's keys are the schema's before a datafile has it.
        if self._store.entry(self.key) is None:
            return {}
        above = [self.key] if self.path == "" else []
        record = ABSENT if saved is None else plain(saved)

        def start(values: Any) -> Any:
            return self.with_input(None if values is ABSENT else values, context)._start(record, above)

        values = start(record)
        # Defaults only follow what other fields start with through mutations and variants.
        for _ in range(1, _MAX_STARTING_ROUNDS if self._store.varies(self.key) else 1):
            following = start(values)
            if following is values or same(following, values):
                break
            values = following
        if values is ABSENT:
            return {} if self.render_as == "object" else None
        return values

    def _reads_as_nothing(self, saved: Any) -> bool:
        """Whether a saved value is an object that holds no value, as an untouched group does: empty, or with
        every value blank as reading reads it. An excluded field's value is a value, since it starts with it for
        when it applies."""
        if not isinstance(saved, dict):
            return False
        if not saved:
            return True
        store = self._store
        if not store.reads_input(self.key):
            return False
        node = self._derive("node", lambda described: described.node if described is not None else None)
        read = reading_of(lambda current, held: current, store, True).read(node, saved)
        return isinstance(read, dict) and not read

    def _start(self, saved: Any, above: Sequence[str], written: bool = False, optional: bool = False) -> Any:
        """What this field starts with, from its saved value or its default, or ABSENT for neither. above holds
        the schemas it sits in, by key. One that comes back to itself, such as a tree, starts one level deep
        where nothing is saved, with what a default written in it holds left as it is, and goes no deeper than
        validating does where it is saved."""
        references = self._derive("references", lambda described: references_of(described.node, self._store)
                                  if described is not None else [], []) or []
        if (written or saved is ABSENT) and any(key in above for key in references):
            return saved
        if len(above) >= MAX_REFERENCE_DEPTH:
            return saved
        above = [*above, *references]
        given = _copied(self.annotations.get("default", ABSENT)) if saved is ABSENT else saved
        written = written or saved is ABSENT
        # Saved as nothing, which a form shows as an empty input, and never as the default.
        if given is None:
            return ABSENT
        render_as = self.render_as
        if render_as == "list" and isinstance(given, list):
            # Every row is described alike unless its own values change what it is, so one handle serves them all.
            alike = None if self._store.varies(self.key) else self.field("[]")
            return [row if row is None else (alike or self.field(str(index)))._start(row, above, written)
                    for index, row in enumerate(given)]
        if render_as != "object" or (given is not ABSENT and not isinstance(given, dict)):
            return given

        values: dict[str, Any] = {}

        # An object nothing was saved for starts only where the object around it requires it.
        constraints = self.field_constraints

        def keep(key: str, value: Any, listed: bool = True) -> None:
            found = constraints.get(key)
            is_optional = listed and not (found is not None and found.required)
            child = self._child(key)
            # An optional object saved with no value once read, as a form keeps an untouched group, starts as
            # one nothing was saved for, as validating reads it as absent.
            saved = ABSENT if is_optional and child._reads_as_nothing(value) else value
            own = ABSENT if saved is None else child._start(saved, above, written, is_optional)
            if own is not ABSENT:
                values[key] = own

        keys = self._field_keys
        for key in keys:
            keep(key, given.get(key, ABSENT) if isinstance(given, dict) else ABSENT)
        # Any other key is one the schema allows, or one it would refuse the whole form for. Somebody added it, so
        # it stays whatever it holds.
        if isinstance(given, dict) and self._derive("open", lambda described: allows_other_keys(
                described.node, self._store) if described is not None else False, False):
            for key, value in given.items():
                if key not in keys:
                    keep(key, value, listed=False)
        return values if isinstance(given, dict) or (not optional and values) else ABSENT

    @property
    def annotations(self) -> dict[str, Any]:
        """Its annotations, over those of a schema its field references."""
        def own_of(described: _Described | None) -> dict[str, Any]:
            if described is None:
                return {}
            own = dict(annotations_of(described.node, self._store) or {})
            # readOnly where an object it sits in is read only.
            if described.read_only and own.get("readOnly") is not True:
                own["readOnly"] = True
            return own

        return self._derive("annotations", own_of, {})

    @property
    def _field_keys(self) -> list[str]:
        """The keys of an object's fields, in its order."""
        return self._derive("field_keys", lambda described: field_keys_of(described.node, self._store)
                            if described is not None else [], [])

    @property
    def fields(self) -> list[SchemaHandle]:
        """An object's fields' handles, in its order, or none for any other value."""
        return [self._child(key) for key in self._field_keys]

    @property
    def constraints(self) -> FieldConstraints:
        """The HTML validation attributes its rules imply, with required from the object it sits in."""
        return self._derive("constraints", lambda described: constraints_of(
            described.node, described.required, self._store) if described is not None else FieldConstraints(),
            FieldConstraints())

    @property
    def field_constraints(self) -> dict[str, FieldConstraints]:
        """An object's fields' constraints by dot path, such as "address.city"."""
        return self._derive("field_constraints", lambda described: field_constraints_of(
            described.node, self._store) if described is not None else {}, {})

    @property
    def options(self) -> list[SchemaOption]:
        """The choices the field allows, in the order its rules list them, empty when it lists none."""
        return self._derive("options", lambda described: options_of(described.node, self._store)
                            if described is not None else [], [])

    @property
    def field_options(self) -> dict[str, list[SchemaOption]]:
        """An object's fields' choices by dot path, for the fields that list some."""
        return self._derive("field_options", lambda described: field_options_of(described.node, self._store)
                            if described is not None else {}, {})

    def option(self, value: Any) -> SchemaOption | None:
        """The schema's own choice for a value, or None."""
        value = plain(value)
        return next((option for option in self.options if same(option.value, value)), None)

    @property
    def render_as(self) -> str | None:
        """What the rules say the field renders as, such as "text", "select" or "date-time", or None for a oneOf of shapes."""
        return self._derive("render_as", lambda described: render_as_of(described.node, self._store)
                            if described is not None else None, None)

    def from_form_data(self, data: Any, context: Mapping[str, Any] | None = None) -> Any:
        """Reads what a browser posts: the native form data of a web framework, a raw urlencoded body as text or
        bytes, a mapping of names to lists as urllib.parse.parse_qs gives, or name and value pairs in the order
        they were posted. Each name is a path as field takes one, and its text is read by the type of the field it
        leads to, found as validating walks to it, under the mutations that match in the context. A name the
        schema has no field for is left out. It starts from no input at its own place, and where the schema has
        mutations or variants, what was read is read again under a view of it, until a reading comes back, so
        the fields a mutation brings, and the variant a value chooses, are read too."""
        entries = entries_of(data)
        reading = self.with_input(ABSENT, context)._read_form(entries)
        if not self._store.reads_form_again(self.key):
            return reading.value
        seen = [text_of(reading.value)]
        for _ in range(1, _MAX_STARTING_ROUNDS):
            reading = self.with_input(reading.value, context)._read_form(entries, reading.rows)
            text = text_of(reading.value)
            if text in seen:
                break
            seen.append(text)
        return reading.value

    def _read_form(self, entries: list[tuple[str, Any]], rows: Any = None) -> FormReading:
        """What a form posted, read in this handle's view, whose input is the last reading."""
        store = self._store
        root = store.resolve(self.key)
        view = self._view
        if root is None or view is None:
            return FormReading({})
        shared = self._shared_of(view)

        def inside(scope: Scope) -> FormReading:
            adjust = adjust_once(adjuster(scope.match, store.mutated_rules), shared.adjusted)
            field = locate(store, root[0], self._steps, walk=Walk(self._values_of(view, root[0], adjust, shared),
                                                                  view.start, adjust))
            if field is None:
                return FormReading({})
            return read_form_data(field.node, entries, store, FormWalk(
                field.value, adjust, rows, scope.read if store.reads_values(self.key) else None))

        return store.read(self.key, view.context, inside)

    def _merged_context(self, context: Mapping[str, Any] | None) -> dict[str, Any] | None:
        own = self._view.context if self._view is not None else None
        return {**own, **(context or {})} if own else (dict(context) if context else None)

    # Option sources

    def _source(self, search: bool) -> OptionSource | None:
        for source in self._options.get("option_sources") or ():
            if (source.search if search else source.lookup) is None:
                continue
            steps = parse_path(source.path)
            exact = len(steps) == len(self._steps)
            holder = len(steps) == len(self._steps) + 1 and steps[len(self._steps)] == ITEMS
            if (exact or holder) and all(_reaches(steps[index], own) for index, own in enumerate(self._steps)):
                return source
        return None

    @property
    def can_search(self) -> bool:
        """Whether an option source suggests choices for this field."""
        return self._source(True) is not None

    async def search(self, query: str, context: Mapping[str, Any] | None = None) -> list[SchemaOption]:
        """Suggestions from the field's option source for a query, empty without a source that searches."""
        source = self._source(True)
        if source is None:
            return []
        answer = source.search(query, self._source_info(context))  # type: ignore[misc]
        if inspect.isawaitable(answer):
            answer = await answer
        if not isinstance(answer, (list, tuple)):
            raise TypeError(f"The search of option source {source.key!r} must return a list.")
        suggestions = []
        for item in answer:
            item = plain(item)
            if isinstance(item, dict):
                if "value" not in item:
                    # A dict without a value, such as {id, name}, would vanish from the list unseen.
                    raise TypeError(f"The search of option source {source.key!r} must return values, or dicts with a value.")
                suggestions.append(make_option(item["value"], item))
            else:
                suggestions.append(make_option(item, None))
        return suggestions

    async def lookup(self, value: Any, context: Mapping[str, Any] | None = None) -> SchemaOption | None:
        """The choice for a value: the schema's own, or else the one the field's option source finds, or None."""
        own = self.option(value)
        if own is not None:
            return own
        source = self._source(False)
        if source is None:
            return None
        value = plain(value)
        answer = source.lookup(value, self._source_info(context))  # type: ignore[misc]
        if inspect.isawaitable(answer):
            answer = await answer
        if not _found(answer):
            return None
        answer = plain(answer)
        return make_option(value, answer if isinstance(answer, dict) else None)

    def _source_info(self, given: Mapping[str, Any] | None) -> CheckInfo:
        """What a source's functions get: the view's input, as the rules read it, and the context."""
        store = self._store
        view = self._view
        root = store.resolve(self.key)

        # A context of this call's own reads the input for this call alone.
        alone = (_View(view.values, view.context, view.start) if given else view) if view is not None else None
        shared = self._shared_of(alone) if alone is not None and root is not None else None

        def info(scope: Scope) -> CheckInfo:
            if view is None or root is None or alone is None:
                return CheckInfo(None, scope.context)
            adjust = adjuster(scope.match, store.mutated_rules)
            return CheckInfo(self._values_of(alone, root[0], adjust, shared), scope.context)

        return store.read(self.key, self._context_for(given), info)

    # Changes

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Calls back when the handle's version changes: with a datafile that changes the schema, and with a change
        of the context or sticky values its rules read, until the returned function is called."""
        state = {"version": self.version}

        def changed() -> None:
            version = self.version
            if version == state["version"]:
                return
            state["version"] = version
            listener()

        return self._schemas._listen(changed)

    def __repr__(self) -> str:
        return f"SchemaHandle({self.key!r}{', ' + repr(self.path) if self.path else ''})"
