"""A schema's handle, or a field's."""

from __future__ import annotations

import asyncio
import inspect
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from ._derived import (constraints_of, field_constraints_of, field_keys_of, field_options_of, render_as_of,
                       options_of)
from ._engine import Position, Run, Validator, annotations_of, report, title_of, translate_issues
from ._json import plain, same
from ._messages import Lookup, Sources, form_messages
from ._paths import ITEMS, Step, format_steps, is_at_or_inside, matches_steps, parse_path, reads_as_key, steps_of
from ._store import Walk, locate
from ._types import (CheckInfo, Constraints, Message, MessageInfo, OptionSource, Refinement, SchemaIssue,
                     SchemaOption, SchemaValidationError, ValidationResult, make_option)
from ._views import adjuster, place, reads_of, resolve_tree

if TYPE_CHECKING:
    from . import Schemas


@dataclass(frozen=True)
class _View:
    values: Any
    context: dict[str, Any] | None
    start: int


@dataclass(frozen=True)
class _Check:
    key: str
    message: str | None
    kind: str
    path: str
    steps: Sequence[Step]
    reads: Sequence[Sequence[Step]]
    run: Callable[[Any, CheckInfo], Any]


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


# Shared by every valid answer, which has no issues to list, and read only.
_NO_ISSUES: tuple[dict[str, Any], ...] = ()


def _validation_answer(run: Run, root: tuple[dict[str, Any], Validator] | None) -> dict[str, Any]:
    """What a validation of the schema's rules answers for modules: its reason, and in its
    details whether it is valid, the schema's hash, and each issue by its path, its code
    and its mutation, never a value or a message, since either can carry what people typed."""
    if root is None:
        reason, hash_ = "schema_not_found", None
    else:
        hash_ = root[0].get("hash")
        reason = "invalid" if run.failed else "valid"
    if not run.failed:
        details = ({"valid": True, "issues": _NO_ISSUES} if hash_ is None
                   else {"valid": True, "hash": hash_, "issues": _NO_ISSUES})
        return {"reason": reason, "details": details}
    issues = tuple([{"path": issue.path, "code": issue.code} if issue.mutation is None
                    else {"path": issue.path, "code": issue.code, "mutation": issue.mutation}
                    for issue in run.issues])
    details = ({"valid": False, "issues": issues} if hash_ is None
               else {"valid": False, "hash": hash_, "issues": issues})
    return {"reason": reason, "details": details}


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
        self.path = format_steps(self._steps)
        """The field's path in its schema, such as "address.city" or "items[].name", or empty for the schema."""
        self._options = dict(options or {})
        self._form = form_messages(self._options.get("messages"))
        self._view = view
        self._lock = threading.Lock()
        self._handles: dict[str, SchemaHandle] = {}
        self._located: tuple[Any, Any, Lookup] | None = None
        self._memo: tuple[Any, str, int | None, dict[str, Any]] | None = None

    @property
    def _store(self):
        return self._schemas._store

    @property
    def name(self) -> str:
        """Its own key in the object it sits in, such as "city", or empty for the schema itself."""
        return self._steps[-1].part if self._steps else ""

    # Validation

    def validate(self, value: Any, context: Mapping[str, Any] | None = None) -> ValidationResult:
        """Validates a value with the rules and the checks in code that answer at
        once. A check that is a coroutine function reports refineError here, so
        await avalidate where the handle has one."""
        input_ = plain(value)
        # The rules run in the schema's evaluation, and checks in code after it.
        run, located = self._answered(context, input_)
        checks = self._checks() if located else []
        if not checks:
            return ValidationResult(value, tuple(run.issues))
        rule_issues, input_value, info, read_issues = self._check_input(input_, context, run)
        issues = list(rule_issues)
        for check in checks:
            for path, target in _expand(input_, check.steps, [], []):
                if self._blocked(path, check, rule_issues, read_issues):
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
                    self._store.check_failed(self.key, check.key, check.path, broken)
                    issues += self._report_check(run, located, "refineError", check, path)
                    continue
                if not self._passes(check, answer):
                    issues += self._report_check(run, located, "refine" if check.kind == "refine" else "enum", check, path)
        return ValidationResult(value, tuple(issues))

    async def avalidate(self, value: Any, context: Mapping[str, Any] | None = None) -> ValidationResult:
        """Validates a value, awaiting every check in code, which run concurrently. A
        cancelled task cancels them."""
        input_ = plain(value)
        # The rules run in the schema's evaluation, and checks in code after it.
        run, located = self._answered(context, input_)
        checks = self._checks() if located else []
        if not checks:
            return ValidationResult(value, tuple(run.issues))
        rule_issues, input_value, info, read_issues = self._check_input(input_, context, run)
        jobs: list[tuple[_Check, list[Any], Any]] = []
        for check in checks:
            for path, target in _expand(input_, check.steps, [], []):
                if not self._blocked(path, check, rule_issues, read_issues):
                    jobs.append((check, path, target))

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
                    self._store.check_failed(self.key, check.key, check.path, outcome)
                issues += self._report_check(run, located, "refineError", check, path)
            elif not self._passes(check, outcome):
                issues += self._report_check(run, located, "refine" if check.kind == "refine" else "enum", check, path)
        return ValidationResult(value, tuple(issues))

    def is_valid(self, value: Any, context: Mapping[str, Any] | None = None) -> bool:
        return self.validate(value, context).valid

    def parse(self, value: Any, context: Mapping[str, Any] | None = None) -> Any:
        """The value, or a SchemaValidationError with the issues found."""
        result = self.validate(value, context)
        if not result.valid:
            raise SchemaValidationError(self.key, result.issues)
        return value

    @staticmethod
    def _passes(check: _Check, answer: Any) -> bool:
        return answer is True if check.kind == "refine" else _found(answer)

    def _context_for(self, given: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """The context a call evaluates with: a view's, with one given to the call merged over it."""
        if self._view is not None and self._view.context:
            return {**self._view.context, **(given or {})}
        return dict(given) if given else None

    def _run(self, context: dict[str, Any], match: Any) -> Run:
        info = MessageInfo(lambda: context)
        return Run(self.key, Sources(self._form, self._schemas._messages, info), self._schemas._translate, match)

    def _evaluated(self, given: Mapping[str, Any] | None, callback: Callable[[Run], Any]) -> Any:
        """Runs the callback with a run in a read of the schema, so modules' beforeEvaluation
        sees it and its conditions read the context they leave, for what answers nothing on
        its own. Nothing observes it."""
        return self._store.read(self.key, self._context_for(given), lambda context, match: callback(self._run(context, match)))

    def _answered(self, given: Mapping[str, Any] | None, value: Any) -> tuple[Run, tuple[Validator, Any, Lookup] | None]:
        """Validates a value against the schema's rules in the schema's evaluation as an
        answer, so modules see the validation through every phase and observers count it,
        and answers from what comes back: valid drops the rules' issues, and an evaluation
        that failed, or invalid with no issue to show, fails the value closed, since no
        value can be shown to meet rules that could not be read."""
        store = self._store
        view = self._view
        merged = self._context_for(given) if given or (view is not None and view.context) else None
        found: list[Any] = [None, None]
        key = self.key
        schemas = self._schemas

        def answer(context: dict[str, Any], match: Any) -> dict[str, Any]:
            root = store.resolve(key)
            run = found[0] = Run(key, Sources(self._form, schemas._messages, MessageInfo(lambda: context)),
                                 schemas._translate, match)
            found[1] = self._apply_rules(value, run, root)
            return _validation_answer(run, root)

        evaluation = store.evaluate(self.key, merged, answer)
        run, located = found
        if run is None:
            # The evaluation failed before its callback ran, such as in a module's beforeEvaluation.
            run = self._run(merged or {}, lambda conditions, reader: False)
        reason = evaluation.get("reason")
        if reason == "valid":
            run.issues.clear()
        elif reason == "error" or not run.issues:
            run.issues.clear()
            located = None
            report(run, Position([], Lookup([])), "refineError", {})
            translate_issues(run)
        return run, located

    def _locate(self, value: Any, run: Run, root: tuple[dict[str, Any], Validator] | None) -> tuple[Validator, Any, Lookup] | None:
        """Where this handle's field sits in its schema, or None when the datafile lacks
        it. In a view, the fields around it read the view's values, with the value
        being validated in the field's place, and a condition that fails stops the walk."""
        store = self._store
        if root is None:
            return None
        node, validate = root
        if not self._steps and self._view is None:
            return validate, node, Lookup([])
        if self._view is None:
            # Where a field sits is kept until its schema changes, and its validator comes from the store.
            version = store.version(self.key)
            with self._lock:
                known = self._located
            if known is not None and known[0] == version:
                return store.compile(known[1]), known[1], known[2]
            field = locate(store, node, self._steps)
            if field is None:
                return None
            entry = (version, field.node, Lookup(field.mpath, field.scopes))
            with self._lock:
                self._located = entry
            return store.compile(entry[1]), entry[1], entry[2]
        view = self._view
        walk = Walk(place(view.values, self._steps[view.start:], value), view.start,
                    adjuster(run.match, store.mutated_rules, True))
        field = locate(store, node, self._steps, walk=walk)
        if field is None:
            return None
        return store.compile(field.node), field.node, Lookup(field.mpath, field.scopes)

    def _apply_rules(self, value: Any, run: Run, root: tuple[dict[str, Any], Validator] | None) -> tuple[Validator, Any, Lookup] | None:
        located = self._locate(value, run, root)
        if located is None:
            # A field the schema lacks is not a schema the datafile lacks.
            if root is None:
                self._store.report_missing(self.key)
            params: dict[str, Any] = {"schema": self.key}
            if self._steps:
                params["field"] = self.path
            report(run, Position([], Lookup([])), "schemaNotFound", params)
            translate_issues(run)
            return None
        located[0](value, run, Position([], located[2]))
        # Last, once mutations have named their issues.
        translate_issues(run)
        return located

    def _in_root_view(self) -> bool:
        return bool(self._steps) and self._view is not None and self._view.start == 0

    def _checks(self) -> list[_Check]:
        """The checks in code this handle runs, its sources' lookups first, then its refinements, its own or a field's share."""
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

    def _check_input(self, value: Any, given: Mapping[str, Any] | None, run: Run):
        rule_issues = list(run.issues)
        # In a view from the root, a field's checks see the whole input with the value in its place,
        # as they would validating the schema, and the issues of the fields they read hold them back.
        if self._in_root_view():
            input_value = place(self._view.values, self._steps, value)  # type: ignore[union-attr]
            read_issues = self._root_rule_issues(input_value, given)
        else:
            input_value = value
            read_issues = rule_issues
        return rule_issues, input_value, CheckInfo(input_value, run.sources.info.context), read_issues

    @staticmethod
    def _blocked(path: list[Any], check: _Check, rule_issues: Sequence[SchemaIssue], read_issues: Sequence[SchemaIssue]) -> bool:
        if any(is_at_or_inside(issue.path, path) for issue in rule_issues):
            return True
        return any(matches_steps(issue.path, read) for read in check.reads for issue in read_issues)

    def _root_rule_issues(self, input_value: Any, given: Mapping[str, Any] | None) -> list[SchemaIssue]:
        root = self._store.resolve(self.key)
        if root is None:
            return []
        def rules(run: Run) -> list[SchemaIssue]:
            run.translate = None
            root[1](input_value, run, Position([], Lookup([])))
            return run.issues

        return self._evaluated(given, rules)

    def _report_check(self, run: Run, located, code: str, check: _Check, path: list[Any]) -> list[SchemaIssue]:
        _, node, lookup = located
        field = locate(self._store, node, steps_of(path), lookup.mpath, lookup.scopes)
        if field is not None:
            found = Lookup(field.mpath, field.scopes, title_of(field.node, self._store))
        else:
            found = Lookup([*lookup.mpath, *(str(part) for part in path)], list(lookup.scopes))
        params = {"refine": check.key} if check.kind == "refine" else {"optionSource": check.key}
        reporting = Run(run.schema, run.sources, run.translate, run.match)
        report(reporting, Position(path, found), code, params, None if code == "refineError" else check.message)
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
            field = self._handles.get(handle_id)
            if field is None:
                field = SchemaHandle(self._schemas, self.key, self._options, [*self._steps, *more()], self._view)
                self._handles[handle_id] = field
            return field

    def with_input(self, input_value: Any, context: Mapping[str, Any] | None = None) -> SchemaHandle:
        """The same handle with an input, such as the values a form has so far: its
        members describe the rules with every mutation whose conditions match that
        input, and the context, applied at every depth."""
        return SchemaHandle(self._schemas, self.key, self._options, self._steps,
                            _View(plain(input_value), dict(context) if context else None, len(self._steps)))

    # What the rules describe

    def _describe(self, view: _View | None) -> tuple[Any, bool] | None:
        store = self._store
        root = store.resolve(self.key)
        if root is None:
            return None
        if view is None:
            field = locate(store, root[0], self._steps)
            return (field.node, field.required) if field is not None else None
        # A view's mutations match in the schema's evaluation, with the view's context.
        def described(_context: dict[str, Any], match: Any) -> tuple[Any, bool] | None:
            adjust = adjuster(match, store.mutated_rules)
            field = locate(store, root[0], self._steps, walk=Walk(view.values, view.start, adjust))
            if field is None:
                return None
            return resolve_tree(field.node, field.value, adjust, store), field.required

        return store.read(self.key, view.context, described)

    def _derive(self, kind: str, make: Callable[[Any, bool], Any], otherwise: Any) -> Any:
        store = self._store
        if store.entry(self.key) is None:
            return otherwise
        version = store.version(self.key)
        revision = store.api["get_revision"]()
        # A view's is kept until the context or sticky values change too, since its mutations' conditions read them.
        context = store.context_version() if self._view is not None else None
        with self._lock:
            memo = self._memo
            if memo is not None and memo[:3] == (version, revision, context) and kind in memo[3]:
                return memo[3][kind]
        described = self._describe(self._view)
        made = make(described[0] if described else None, described[1] if described else False)
        with self._lock:
            if self._memo is None or self._memo[:3] != (version, revision, context):
                self._memo = (version, revision, context, {})
            self._memo[3][kind] = made
        return made

    @property
    def reads(self) -> list[str]:
        """The fields, relative to this handle, that its mutations' and issues' conditions read."""
        return self._derive("reads", lambda node, required: reads_of((self._describe(None) or (None,))[0], self._store), [])

    @property
    def annotations(self) -> dict[str, Any]:
        """Its annotations, over those of a schema its field references."""
        return self._derive("annotations", lambda node, required: dict(annotations_of(node, self._store) or {}), {})

    @property
    def _field_keys(self) -> list[str]:
        """The keys of an object's fields, in its order."""
        return self._derive("field_keys", lambda node, required: field_keys_of(node, self._store), [])

    @property
    def fields(self) -> list[SchemaHandle]:
        """An object's fields' handles, in its order, or none for any other value."""
        return [self._child(key) for key in self._field_keys]

    @property
    def constraints(self) -> Constraints:
        """The HTML validation attributes its rules imply, with required from the object it sits in."""
        return self._derive("constraints", lambda node, required: constraints_of(node, required, self._store), Constraints())

    @property
    def field_constraints(self) -> dict[str, Constraints]:
        """An object's fields' constraints by dot path, such as "address.city"."""
        return self._derive("field_constraints", lambda node, required: field_constraints_of(node, self._store), {})

    @property
    def options(self) -> list[SchemaOption]:
        """The choices the field allows, in the order its rules list them, empty when it lists none."""
        return self._derive("options", lambda node, required: options_of(node, self._store), [])

    @property
    def field_options(self) -> dict[str, list[SchemaOption]]:
        """An object's fields' choices by dot path, for the fields that list some."""
        return self._derive("field_options", lambda node, required: field_options_of(node, self._store), {})

    def option(self, value: Any) -> SchemaOption | None:
        """The schema's own choice for a value, or None."""
        value = plain(value)
        return next((option for option in self.options if same(option.value, value)), None)

    @property
    def render_as(self) -> str | None:
        """What the rules say the field renders as, such as "text", "select" or "date-time", or None for a oneOf of shapes."""
        return self._derive("render_as", lambda node, required: render_as_of(node, self._store), None)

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
        return CheckInfo(self._view.values if self._view else None, self._evaluated(given, lambda run: run.sources.info.context))

    # Changes

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Calls back when the datafile changes this handle's schema, until the returned function is called."""
        store = self._store
        state = {"version": store.version(self.key)}

        def changed() -> None:
            version = store.version(self.key)
            if version == state["version"]:
                return
            state["version"] = version
            listener()

        return self._schemas._listen(changed)

    def __repr__(self) -> str:
        return f"SchemaHandle({self.key!r}{', ' + repr(self.path) if self.path else ''})"
