"""A schema's handle, or a field's."""

from __future__ import annotations

import asyncio
import inspect
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from ._derived import (allows_other_keys, constraints_of, field_constraints_of, field_keys_of, field_options_of,
                       options_of, render_as_of)
from ._engine import Position, Run, Validator, missing_field, missing_params, report, translate_issues
from ._form_data import read_form_data
from ._json import ABSENT, is_same, plain, same, text_of
from ._messages import Lookup, Sources, form_messages
from ._nodes import MAX_REFERENCE_DEPTH, annotations_of, child_of, title_of
from ._paths import (ITEMS, Step, format_steps, is_at_or_inside, matches_steps, parse_path, reads_as_key, steps_of)
from ._reading import reading_of
from ._store import Scope, Walk, locate
from ._types import (CheckInfo, Constraints, MessageInfo, OptionSource, Progress, SchemaIssue, SchemaOption,
                     SchemaValidationError, ValidationResult, make_option)
from ._views import (Adjust, Adjusted, adjust_once, adjuster, canonical_read, dependents_of, place, place_indexes, places,
                     progress_of, reads_of, references_of, resolve_tree)

if TYPE_CHECKING:
    from . import Schemas

# How often defaults are read again under what they gave. Two that depend on each other never settle.
_MAX_STARTING_ROUNDS = 10
_NO_PROGRESS = Progress()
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


@dataclass(frozen=True)
class _Check:
    key: str
    message: str | None
    kind: str
    path: str
    steps: Sequence[Step]
    reads: Sequence[Sequence[Step]]
    run: Callable[[Any, CheckInfo], Any]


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


@dataclass
class _Described:
    """What a handle describes: its node, in a view resolved, and where its field stands."""

    node: Any
    required: bool = False
    excluded: bool = False
    value: Any = ABSENT
    """The field's value in a view, as the rules read it."""


@dataclass
class _Memo:
    entry: Any
    revision: Any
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


def _found(answer: Any) -> bool:
    """Whether a lookup found a choice: anything but None and False."""
    return answer is not None and answer is not False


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
        self._located: tuple[Any, _Located] | None = None
        self._memo: _Memo | None = None
        self._parsed_checks: list[_Check] | None = None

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

    def validate(self, value: Any, context: Mapping[str, Any] | None = None) -> ValidationResult:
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
        issues = list(rule_issues)
        for check, path, target in jobs:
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
                issues += self._report_check(run, located, "refineError", check, path)  # type: ignore[arg-type]
                continue
            if not self._passes(check, answer):
                issues += self._report_check(run, located, self._failure(check), check, path)  # type: ignore[arg-type]
        return self._result(value, given, read, issues)

    async def avalidate(self, value: Any, context: Mapping[str, Any] | None = None) -> ValidationResult:
        """Validates a value, awaiting every check in code, which run concurrently. A
        cancelled task cancels them."""
        given = plain(value)
        # The rules run in the schema's evaluation, and checks in code after it.
        run, located, read = self._answered(context, given)
        checks = self._checks() if located is not None else []
        if not checks:
            return self._result(value, given, read, run.issues)
        rule_issues, info, jobs = self._jobs(run, located, checks, context)  # type: ignore[arg-type]

        async def answer(check: _Check, target: Any) -> Any:
            result = check.run(target, info)
            return await result if inspect.isawaitable(result) else result

        outcomes = await asyncio.gather(*(answer(check, target) for check, _, target in jobs), return_exceptions=True)
        issues = list(rule_issues)
        for (check, path, _), outcome in zip(jobs, outcomes):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            if isinstance(outcome, BaseException):
                if isinstance(outcome, Exception):
                    self._store.fail("schema_check_error", self.key, check=check.key, path=check.path, error=outcome)
                issues += self._report_check(run, located, "refineError", check, path)  # type: ignore[arg-type]
            elif not self._passes(check, outcome):
                issues += self._report_check(run, located, self._failure(check), check, path)  # type: ignore[arg-type]
        return self._result(value, given, read, issues)

    async def ais_valid(self, value: Any, context: Mapping[str, Any] | None = None) -> bool:
        """Whether a value is valid, awaiting every check in code, which is_valid cannot wait for."""
        return (await self.avalidate(value, context)).valid

    async def aparse(self, value: Any, context: Mapping[str, Any] | None = None) -> Any:
        """The value as avalidate answers with it, awaiting every check in code, or a SchemaValidationError."""
        result = await self.avalidate(value, context)
        if not result.valid:
            raise SchemaValidationError(self.key, result.issues)
        return result.value

    @staticmethod
    def _result(value: Any, given: Any, read: Any, issues: Sequence[SchemaIssue]) -> ValidationResult:
        """What validating answers with: the value as the rules read it, which is the value given where they read
        all of it as it is. A value that failed is the value given, for a form to show again as it was typed."""
        if issues or is_same(read, given):
            return ValidationResult(value, tuple(issues))
        return ValidationResult(None if read is ABSENT else read, tuple(issues))

    def is_valid(self, value: Any, context: Mapping[str, Any] | None = None) -> bool:
        return self.validate(value, context).valid

    def parse(self, value: Any, context: Mapping[str, Any] | None = None) -> Any:
        """The value as validate answers with it, or a SchemaValidationError with the issues found. A check in
        code that waits fails closed here, as in validate, so await aparse for a handle that has one."""
        result = self.validate(value, context)
        if not result.valid:
            raise SchemaValidationError(self.key, result.issues)
        return result.value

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
        return Run(self.key, Sources(self._form, schemas._messages, MessageInfo(lambda: context)), schemas._translate,
                   scope.match, scope.read, reading, matched=matched)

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

    def _plain_walk(self) -> Walk | None:
        """How a handle outside a view walks: with the mutations that always apply, for a schema that has any."""
        store = self._store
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
        if view is None and not steps and not store.always_changes(self.key):
            # The schema's own value, which a reading without a walk can only read as it is.
            read = value if reading is None else reading.read(root[0], value)
            return _Located(root[1], root[0], Lookup([]), False, None, ABSENT, False, read, read)
        inside = steps[view.start:] if view is not None else []
        values = self._read_view(root[0], place(view.values, inside, value), reading) if view is not None else None
        walk = (Walk(values, view.start, adjuster(run.match, store.mutated_rules, True, run.matched))
                if view is not None else self._plain_walk())
        found = locate(store, root[0], steps, walk=walk)
        if found is None:
            return None
        node = found.node
        # A path that names one place in a view has been read there. Any other is read alone.
        placed = view is not None and all(step.kind in ("key", "index") for step in inside) and places(view.values, inside)
        read = value if reading is None else (found.value if placed else _read_alone(node, value, steps, reading))
        return _Located(store.compile(node), node, Lookup(found.mpath, found.scopes), found.required,
                        found.dependent_on, found.around, found.excluded, read,
                        values if self._in_root_view() else read)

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
                report(run, missing_field([], located.lookup.mpath, located.lookup.scopes, located.node, store),
                       "required", missing_params(self.name, located.dependent_on))
        else:
            located.validate(located.value, run, Position([], located.lookup, located.around))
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
            # A field's handle carries the checks at or inside it. One that reads other
            # fields needs the whole input, which only a view from the schema's root holds.
            if (parsed_reads and not self._in_root_view()) or len(owner_steps) < len(self._steps):
                return
            if all(_reaches(owner_steps[index], own) for index, own in enumerate(self._steps)):
                checks.append(_Check(key, message, kind, path, owner_steps[len(self._steps):], parsed_reads, run))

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
        read_issues = self._root_rule_issues(located.input, given) if self._in_root_view() else rule_issues
        info = CheckInfo(located.input, run.sources.info.context)
        jobs: list[tuple[_Check, list[Any], Any]] = []
        for check in checks:
            # An issue in a field the check reads holds back every target, so it is looked for once.
            if any(matches_steps(issue.path, read) for read in check.reads for issue in read_issues):
                continue
            # A check sees what the rules do, so none runs for a field that is excluded or blank.
            for path, target in ([] if located.excluded else _expand(located.value, check.steps, [], [])):
                if not any(is_at_or_inside(issue.path, path) for issue in rule_issues):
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

    def _report_check(self, run: Run, located: _Located, code: str, check: _Check, path: list[Any]) -> list[SchemaIssue]:
        found = locate(self._store, located.node, steps_of(path), located.lookup.mpath, located.lookup.scopes)
        if found is not None:
            lookup = Lookup(found.mpath, found.scopes, title_of(found.node, self._store))
        else:
            lookup = Lookup([*located.lookup.mpath, *(str(part) for part in path)], list(located.lookup.scopes))
        params = {"refine": check.key} if check.kind == "refine" else {"optionSource": check.key}
        reporting = Run(run.schema, run.sources, run.translate, run.match)
        report(reporting, Position(path, lookup), code, params, None if code == "refineError" else check.message)
        translate_issues(reporting)
        return reporting.issues

    # Fields

    def field(self, path: str) -> SchemaHandle:
        """The handle for a field at a path, such as "address.city", "items[].name" or "labels.*"."""
        return self._handle(path, lambda: parse_path(path))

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
        own = self._view.context if self._view is not None else None
        merged = {**own, **(context or {})} if own else (dict(context) if context else None)
        return SchemaHandle(self._schemas, self.key, self._options, self._steps,
                            _View(plain(input_value), merged, len(self._steps)))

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
            walk = self._plain_walk()
            found = locate(store, root[0], self._steps, walk=walk)
            if found is None:
                return None
            if not (reads or walk):
                return _Described(found.node, found.required, found.excluded)

            def described(read: Any) -> _Described:
                adjust = walk.adjust if walk else (lambda node, value: node)
                return _Described(resolve_tree(found.node, ABSENT, adjust, store, read, ABSENT, True),
                                  found.required, found.excluded)

            # What its keywords read follows the context around it, with no condition matched.
            return store.read(self.key, None, lambda scope: described(scope.read)) if reads else described(None)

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
                              walked.required, walked.excluded, walked.value)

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
        revision = store.generation
        reads = store.reads_values(self.key)
        # A view's is kept until the context or sticky values change too, since its mutations' conditions read
        # them, and so is that of a schema whose keywords do.
        context = store.context_version() if self._view is not None or reads else None
        memo = self._memo
        if memo is None or memo.entry is not entry or memo.revision != revision or memo.context != context:
            memo = self._memo = _Memo(entry, revision, context)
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
        """The fields, relative to this handle, that its mutations' and issues' conditions read."""
        return list(self._derive("reads", lambda _described: reads_of(self._written(), self._store), [],
                                 describes=False))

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
        version = store.contextual_version(self.key)
        if not isinstance(version, str):
            return f"{store.api['get_revision']()}"
        context = self._view.context if self._view is not None else None
        return f"{version} {text_of(context)}" if context and store.follows_context(self.key) else version

    def dependents(self, path: str) -> list[str]:
        """The fields, relative to this handle, whose rules read the field at path, so a form validates them
        again when it changes: where a mutation's or an issue entry's conditions read it, the fields that
        mutation changes and the field that entry reports at, matching now or not. A row's path, such as
        items.2.room, gives that row's fields, items.2.price."""
        index = self._derive("dependents", lambda _described: dependents_of(self._written(), self._store), None,
                             describes=False)
        read, indexes = canonical_read(parse_path(path))
        found = index.get(read) if index is not None else None
        return [place_indexes(dependent, read, indexes) for dependent in found] if found else []

    @property
    def progress(self) -> Progress:
        """Every field required now, relative to this handle, under the mutations that match its input and
        context, inside the objects and rows the input holds, by dots with each row's index, and those of them
        without a value. It describes, and validates nothing. Without an input, the fields the value itself
        requires, all missing."""
        return self._derive("progress", lambda _described: self._progress(), _NO_PROGRESS, describes=False)

    def _progress(self) -> Progress:
        store = self._store
        root = store.resolve(self.key)
        if root is None:
            return _NO_PROGRESS
        view = self._view
        shared = self._shared_of(view) if view is not None else None

        def inside(scope: Scope) -> Progress:
            matching = adjuster(scope.match, store.mutated_rules)
            adjust = adjust_once(matching, shared.adjusted) if shared is not None else matching
            walk = (Walk(self._values_of(view, root[0], adjust, shared), view.start, adjust)
                    if view is not None else None)
            found = locate(store, root[0], self._steps, walk=walk)
            if found is None:
                return _NO_PROGRESS
            return progress_of(found.node, found.value if view is not None else {}, adjust, store)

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

    def _start(self, saved: Any, above: Sequence[str], written: bool = False) -> Any:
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

        def keep(key: str, value: Any) -> None:
            own = ABSENT if value is None else self._child(key)._start(value, above, written)
            if own is not ABSENT:
                values[key] = own

        keys = self._field_keys
        for key in keys:
            keep(key, given.get(key, ABSENT) if isinstance(given, dict) else ABSENT)
        # Any other key is one the schema allows, or one it would refuse the whole form for.
        if isinstance(given, dict) and self._derive("open", lambda described: allows_other_keys(
                described.node, self._store) if described is not None else False, False):
            for key, value in given.items():
                if key not in keys:
                    keep(key, value)
        return values if isinstance(given, dict) or values else ABSENT

    @property
    def annotations(self) -> dict[str, Any]:
        """Its annotations, over those of a schema its field references."""
        return self._derive("annotations", lambda described: dict(
            annotations_of(described.node, self._store) or {}) if described is not None else {}, {})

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
    def constraints(self) -> Constraints:
        """The HTML validation attributes its rules imply, with required from the object it sits in."""
        return self._derive("constraints", lambda described: constraints_of(
            described.node, described.required, self._store) if described is not None else Constraints(),
            Constraints())

    @property
    def field_constraints(self) -> dict[str, Constraints]:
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

    def from_form_data(self, data: Any) -> Any:
        """Reads what a browser posts: a mapping of names to lists of texts, as urllib.parse.parse_qs gives, or a
        list of name and value pairs, as parse_qsl gives, which keeps the order a browser posted. Each name is a
        path as field takes one, and its text is read by the type of the field it leads to, under the mutations
        that match in a view. A name the schema has no field for is left out."""
        # The data says which variant it is, whatever a view's values do.
        node = self._derive("form", lambda _described: self._form_node(), None, describes=False)
        return read_form_data(node, data, self._store) if node is not None else {}

    def _form_node(self) -> Any:
        described = self._describe(self._view, self._store.reads_values(self.key), True)
        return described.node if described is not None else None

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
        """Calls back when the datafile changes this handle's schema, until the returned function is called."""
        store = self._store
        state = {"version": store.version(self.key)}

        def changed() -> None:
            version = store.version(self.key)
            if version is state["version"] or (isinstance(version, str) and version == state["version"]):
                return
            state["version"] = version
            listener()

        return self._schemas._listen(changed)

    def __repr__(self) -> str:
        return f"SchemaHandle({self.key!r}{', ' + repr(self.path) if self.path else ''})"
