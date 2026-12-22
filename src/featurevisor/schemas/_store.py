"""What a Schemas instance reads through its Featurevisor instance."""

from __future__ import annotations

import hashlib
from functools import partial
import json
import threading
import weakref
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from ..modules import FeaturevisorModule
from ._derived import nullable_of
from ._engine import ANY_VALUE, MAX_COMBINATIONS, Matcher, Resolver, Validator, compile_node, mutated_rules, required_keys
from ._json import ABSENT
from ._keywords import Reader
from ._messages import Scope as MessageScope
from ._nodes import MAX_REFERENCE_DEPTH, NodeCache, annotations_of, child_of, reference_of
from ._patterns import compile_pattern
from ._paths import VALUES, Step
from ._reading import reads_input
from ._variants import Unchosen, variant_for, variant_with
from ._views import reads_form_again, outside_reads_of, context_mutates, holds_entries, Adjust, always_changes, follows_context, reads_values, varies

SECTION = "schemas"
NAME = "@featurevisor/schemas"
_MAX_REPORTED = 1024

# Featurevisor instances whose schemas module holds the package's name, which only one module on an instance can.
_named: "weakref.WeakSet[Any]" = weakref.WeakSet()
_named_lock = threading.Lock()


@dataclass
class Scope:
    """What a schema's package evaluation gives: its context, a matcher for its conditions and what a keyword reads."""

    context: dict[str, Any]
    match: Matcher
    read: Reader


class Store:
    """The module API, and schemas compiled by the entry the datafile holds, so a
    datafile that changes one compiles it again and references resolve at call time."""

    def __init__(self, f: Any) -> None:
        if not hasattr(f, "add_module"):
            raise TypeError("featurevisor.schemas takes the instance create_featurevisor returns, not a child. "
                            "Pass a child's context to validate instead.")
        self.f = f
        self._lock = threading.Lock()
        # What is kept by the identity of a node, one cache for every handle, view and field of this instance:
        # validators, the rules of a node with the mutations of an id applied, so a view's nodes are the same
        # objects for the same matches, each reference's schema with its overrides, and each node's variants.
        self._memos = {name: NodeCache() for name in ("compiled", "mutated", "uses", "variants", "types")}
        # What reading form data works out per name, kept for a few nodes so a view's copies cannot fill it.
        self._memos["forms"] = NodeCache(256)
        # What a schema's rules say of it, worked out once per edition, by what it is and the schema's key.
        # Asked on every validation, so it makes no text to look one up.
        # Each is kept with the entry and the edition it was worked out from, so it is never older than either.
        self._facts: dict[str, dict[str, tuple[Any, int, bool, int]]] = {}
        # The schema entries of the edition, and the SDK's count when they were last compared.
        self._edition = 0
        self._entries: list[Any] = []
        self._revision: str | None = None
        self._seen: int | None = None
        self._editions = threading.Lock()
        # Moves on every datafile set, whatever its revision says, since two can share one.
        self.generation = 0
        # What each schema reads from outside its value, and the version each last made of it.
        self._outside: dict[str, tuple[Any, int, Any]] = {}
        self._fingerprints: dict[str, tuple[str, Any, str]] = {}
        # What was reported for the current datafile, so each is told once.
        self._reported: set[str] = set()
        self._stops: list[Callable[[], None]] = []
        api: dict[str, Any] = {}
        with _named_lock:
            takes_name = f not in _named
            if takes_name:
                _named.add(f)
        # A module without evaluation hooks costs evaluations nothing.
        remove = f.add_module(FeaturevisorModule({"name": NAME if takes_name else None, "setup": api.update}))
        if remove is None and takes_name:
            # A module of the same name was added by hand.
            with _named_lock:
                _named.discard(f)
            takes_name = False
            remove = f.add_module(FeaturevisorModule({"setup": api.update}))
        self._holds_name = takes_name
        self._remove = remove
        if "get_entry" not in api:
            self.close()
            raise RuntimeError("featurevisor.schemas needs a featurevisor whose modules can read datafile sections, "
                               "4.1.0 or later.")
        # Validations answer through every module phase, which a featurevisor has when it has read.
        if "read" not in api:
            self.close()
            raise RuntimeError("featurevisor.schemas needs a featurevisor whose modules answer package evaluations, "
                               "4.3.0 or later.")
        self.api = api
        # A new datafile starts what is kept again, whether or not its revision changed.
        self._stops.append(f.on("datafile_set", lambda _details: self._rotate()))

    def close(self) -> None:
        for stop in self._stops:
            stop()
        self._stops.clear()
        if self._remove is not None:
            self._remove()
            self._remove = None
        if self._holds_name:
            with _named_lock:
                _named.discard(self.f)
            self._holds_name = False

    def entry(self, key: str) -> dict[str, Any] | None:
        value = self.api["get_entry"](SECTION, key)
        return value if isinstance(value, dict) else None

    def keys(self) -> list[str]:
        return sorted(self.api["get_entry_keys"](SECTION))

    def version(self, key: str) -> Any:
        """What changes when the schema does, through the schemas it references too, since its hash covers them:
        the hash, or the entry itself for one without."""
        node = self.entry(key)
        return None if node is None else node.get("hash", node)

    def contextual_version(self, key: str, context: dict[str, Any] | None = None) -> Any:
        """The same, and for a schema whose rules read the context, a digest of what they read answers, in a
        context merged over the instance's, so a change to an attribute nothing reads changes nothing, and no
        context is held in clear."""
        version = self.version(key)
        if not isinstance(version, str) or not self.follows_context(key):
            return version
        # Worked out again only once the context, a sticky value or the datafile has changed.
        stamp = (self.context_version(), self.generation, json.dumps(context, default=str, sort_keys=True))
        kept = self._fingerprints.get(key)
        if kept is not None and kept[0] == version and kept[1] == stamp:
            return kept[2]
        node = self.entry(key)
        fact = self._outside.get(key)
        edition = self.edition()
        if fact is None or fact[0] is not node or fact[1] != edition:
            fact = self._outside[key] = (node, edition, outside_reads_of(node, self))
        reads = fact[2]

        def answers(scope: Scope) -> list[Any]:
            def answer(work: Callable[[], Any]) -> Any:
                try:
                    return work()
                except Exception:  # noqa: BLE001
                    return "error"

            found: list[Any] = []
            for conditions in reads.conditions:
                found.append(answer(partial(scope.match, conditions, lambda _path: ABSENT)))
            for source in reads.sources:
                found.append(answer(partial(scope.read, source)))
            return found

        found = self.read(key, context, answers)
        made = f"{version} {hashlib.sha256(json.dumps(found, default=str, sort_keys=True).encode()).hexdigest()[:10]}"
        if len(self._fingerprints) >= _MAX_REPORTED:
            self._fingerprints.clear()
        self._fingerprints[key] = (version, stamp, made)
        return made

    def node(self, key: str) -> dict[str, Any] | None:
        """A schema's node, without compiling it, for what reads a node: references, annotations and messages."""
        return self.entry(key)

    def memo(self, name: str) -> NodeCache:
        return self._memos[name]

    def resolve(self, key: str) -> tuple[dict[str, Any], Validator] | None:
        """The schema's node and validator, compiled once per entry. Compiling reads only the nodes of
        the schemas it references, so a schema that references itself compiles."""
        node = self.entry(key)
        if node is None:
            return None
        return node, self.compile(node)

    def _rotate(self) -> None:
        """Makes what is kept by node the previous generation on every datafile_set, so repeated sets of one
        revision keep the cache bounded too, and forgets what was worked out of the schemas."""
        for cache in self._memos.values():
            cache.rotate()
        with self._lock:
            self._facts = {}
            self.generation += 1
            self._reported.clear()

    def edition(self) -> int:
        """A number that changes when any schema does, whatever revision the datafile gives, since what is kept
        of one schema can rest on those it references. Nothing is compared while the SDK counts no change."""
        now = self.api["get_generation"]()
        if now != self._seen:
            with self._editions:
                entries = [self.api["get_entry"](SECTION, key) for key in self.api["get_entry_keys"](SECTION)]
                revision = self.api["get_revision"]()
                if (revision != self._revision or len(entries) != len(self._entries)
                        or any(one is not other for one, other in zip(entries, self._entries))):
                    self._entries, self._revision = entries, revision
                    # The kind each node reads a text as rests on what it references.
                    self._memos["types"] = NodeCache()
                    self._edition += 1
                # Marked last, so another thread that finds it marked finds the new edition.
                self._seen = now
        return self._edition

    def _fact(self, name: str, key: str, work: Callable[[Any, Resolver], bool]) -> bool:
        # Read before the entry, so an older entry is never kept as the newer count's.
        now = self.api["get_generation"]()
        facts = self._facts
        by_key = facts.get(name)
        if by_key is None:
            by_key = facts.setdefault(name, {})
        kept = by_key.get(key)
        if kept is not None and kept[1] == now:
            return kept[2]
        edition = self.edition()
        entry = self.entry(key)
        found = kept[2] if kept is not None and kept[0] is entry and kept[3] == edition else work(entry, self)
        # A key the datafile lacks leaves nothing behind, whatever a request names.
        if entry is not None:
            by_key[key] = (entry, now, found, edition)
        return found

    def reads_values(self, key: str) -> bool:
        """Whether a schema's keywords read values, at any node and through references, so its description
        follows the context."""
        return self._fact("values", key, reads_values)

    def reads_input(self, key: str) -> bool:
        """Whether a schema can read a value otherwise than as given: an excluded field, a blank one or trimmed text."""
        return self._fact("input", key, reads_input)

    def always_changes(self, key: str) -> bool:
        """Whether a schema has mutations that always apply, which a handle outside a view describes it with."""
        return self._fact("always", key, always_changes)

    def holds_entries(self, key: str) -> bool:
        """Whether a schema has issues entries, which a view's field judges on the whole input."""
        return self._fact("entries", key, holds_entries)

    def context_mutates(self, key: str) -> bool:
        """Whether a schema has mutations that read the context alone, which a handle outside a view applies."""
        return self._fact("contextMutates", key, context_mutates)

    def reads_form_again(self, key: str) -> bool:
        """Whether a schema has mutations or variants, so its form data is read again under what it read."""
        return self._fact("formAgain", key, reads_form_again)

    def varies(self, key: str) -> bool:
        """Whether what a schema says of a value can differ from one value to the next, such as one row of a list
        and another, through its mutations or its variants."""
        return self._fact("varies", key, varies)

    def follows_context(self, key: str) -> bool:
        """Whether what a schema says or accepts follows the context, through what its rules read."""
        return self._fact("context", key, follows_context)

    def context_version(self) -> int:
        """A number that changes whenever what evaluations read can have: the context, sticky values, the
        datafile or the modules. The SDK counts a change before any listener hears of it."""
        return self.api["get_generation"]()

    def compile(self, node: Any) -> Validator:
        """A node's validator, compiled once for this instance, however many handles and views reach it."""
        cache = self._memos["compiled"]
        validate = cache.get(node)
        if validate is None:
            validate = compile_node(node, self)
            if isinstance(node, dict):
                cache.put(node, validate)
        return validate

    def mutated_rules(self, node: dict[str, Any], mutation_id: str) -> dict[str, Any]:
        """A node's rules with the mutations an id names applied, the same object for the same id while
        the node keeps it."""
        cache = self._memos["mutated"]
        by_id = cache.get(node)
        if by_id is None:
            by_id = {}
            cache.put(node, by_id)
        rules = by_id.get(mutation_id)
        if rules is None:
            rules = mutated_rules(node, mutation_id)
            if len(by_id) >= MAX_COMBINATIONS:
                by_id.clear()
            by_id[mutation_id] = rules
        return rules

    def pattern(self, source: str) -> Any:
        """A pattern compiled once, or None when it does not compile."""
        return compile_pattern(source)

    def read(self, schema: str, context: dict[str, Any] | None, callback: Callable[[Scope], Any]) -> Any:
        """Runs the callback in a read of the schema, as a getter runs a flag's: modules'
        beforeEvaluation sees {"type": "schema", "key": ..., "context": ...}, and every
        condition reads the context they leave, so a segment means in a schema what it means
        in a flag. Nothing is observed, for what answers nothing on its own, such as a
        field's description."""
        return self.api["read"](
            {"type": "schema", "key": schema, "context": context or {}},
            lambda scope: callback(Scope(
                scope.context, lambda conditions, reader: scope.match_conditions(conditions, {"input": reader}),
                scope.read)))

    def evaluate(self, schema: str, context: dict[str, Any] | None,
                 callback: Callable[[Scope], dict[str, Any]]) -> dict[str, Any]:
        """Runs the callback in the schema's evaluation, through every module phase, as read
        does and then afterEvaluation and observeEvaluation, so modules see the validation.
        The callback answers the reason and details. A condition that fails, such as one
        reading a dependency cycle, makes the answer error, while an error of the
        application's own that the callback raises, such as a translator's, is raised again
        once modules have seen the evaluation fail."""
        condition_failed = False
        thrown: Exception | None = None

        def answer(scope: Any) -> dict[str, Any]:
            nonlocal thrown

            def match(conditions: Any, reader: Any) -> bool:
                nonlocal condition_failed
                try:
                    return scope.match_conditions(conditions, {"input": reader})
                except Exception:
                    condition_failed = True
                    raise

            def read(source: dict[str, Any]) -> Any:
                nonlocal condition_failed
                try:
                    return scope.read(source)
                except Exception:
                    condition_failed = True
                    raise

            try:
                return callback(Scope(scope.context, match, read))
            except Exception as error:
                if not condition_failed:
                    thrown = error
                raise

        evaluation = self.api["evaluate"]({"type": "schema", "key": schema, "context": context or {}}, answer)
        if thrown is not None:
            raise thrown
        return evaluation

    def _once(self, key: str) -> bool:
        """Whether a diagnostic is new since the last datafile was set, which forgets the earlier ones."""
        with self._lock:
            if key in self._reported:
                return False
            # Keys a request names can be anything, so what is remembered is bounded, and told again past it.
            if len(self._reported) >= _MAX_REPORTED:
                self._reported.clear()
            self._reported.add(key)
            return True

    def fail(self, code: str, schema: str, *, pattern: str | None = None, check: str | None = None,
             path: str | None = None, error: BaseException | None = None, keyword: str | None = None,
             format: str | None = None, read: str | None = None, construct: str | None = None) -> None:  # noqa: A002
        """Says why a schema fails values closed, once per datafile revision, as an error. A pattern fails alike
        in every schema, so it is reported once whichever carries it."""
        name = _quote(schema)
        # Every validation that runs without a limit says so, for telemetry that counts them.
        if code == "schema_read_skipped":
            self.api["report_diagnostic"]({
                "level": "debug", "code": code,
                "message": f"Schema {name} validated without {keyword}, since {read} has no value.",
                "details": {"schemaKey": schema, "keyword": keyword, "read": read},
            })
            return
        if not self._once(json.dumps([code, None if pattern is not None else schema, pattern, check, keyword, format, read, construct])):
            return
        if code == "schema_pattern_unsupported":
            message = f"Pattern {json.dumps(pattern)} does not compile in Python, so it fails every value."
        elif code == "schema_mutation_error":
            message = f"A mutation of schema {name} cannot be applied, so the rules it changes fail every value."
        elif code == "schema_check_error":
            message = f"Check {_quote(check or '')} of schema {name} threw or rejected, so the value it checks fails closed."
        elif code == "schema_keyword_unsupported":
            what = (f"format {_quote(format)}" if format is not None
                    else f"conditions with {construct}" if construct is not None else f"keyword {_quote(keyword or '')}")
            message = (f"Schema {name} uses {what}, which this release of featurevisor.schemas does not read, so the "
                       "values it applies to fail closed. Upgrade the package, or keep the keyword out of what this "
                       "application's target delivers.")
        elif code == "schema_read_missing":
            message = (f"Keyword {keyword} of schema {name} reads {read}, which has no value, so the values it applies "
                       "to fail closed. Give it one, or say what the keyword does without it with ifMissing.")
        elif code == "schema_read_invalid":
            message = (f"Keyword {keyword} of schema {name} reads {read}, whose value it cannot use, so the values it "
                       "applies to fail closed.")
        else:
            message = (f"Schema {name} fails the value closed, since its references nest more than "
                       f"{MAX_REFERENCE_DEPTH} deep in the value, or come back to it at the same value.")
        if pattern is not None:
            details: dict[str, Any] = {"pattern": pattern}
        elif check is not None:
            details = {"schemaKey": schema, "check": check, "path": path}
        elif keyword is not None:
            details = {"schemaKey": schema, "keyword": keyword}
            if format is not None:
                details["format"] = format
            if construct is not None:
                details["construct"] = construct
            if read is not None:
                details["read"] = read
        else:
            details = {"schemaKey": schema}
        diagnostic: dict[str, Any] = {"level": "error", "code": code, "message": message, "details": details}
        if error is not None:
            diagnostic["originalError"] = error
        self.api["report_diagnostic"](diagnostic)

    def report_missing(self, key: str) -> None:
        """Reports schema_not_found once per key and datafile revision."""
        if self._once(json.dumps(["missing", key])):
            self.api["report_diagnostic"]({
                "level": "warn", "code": "schema_not_found",
                "message": f'Schema "{key}" is not in the datafile. Check that a target delivers it.',
                "details": {"schemaKey": key},
            })


def _quote(text: str) -> str:
    """Text in double quotes as JavaScript's JSON.stringify writes it."""
    return json.dumps(text, ensure_ascii=False)


# The node of an array without items, which holds strings, shared so that caches by node hit for its items.
# Nothing writes to a located node.
STRING_ITEMS: dict[str, Any] = {"type": "string"}


@dataclass
class Location:
    """A field inside a schema: its node, and the message path and messages around it."""

    node: Any
    mpath: list[str]
    scopes: list[MessageScope]
    value: Any = ABSENT
    """The field's value in a view's values."""
    required: bool = False
    """Whether the object the field sits in requires it, after that object's mutations in a view."""
    dependent_on: str | None = None
    """The key beside the field, in a view's values, that brings it along through dependentRequired."""
    around: Any = ABSENT
    """The object the field sits in, in a view's values."""
    excluded: bool = False
    """Whether the field, or one it sits in, is excluded."""
    open: bool = True
    """Whether the path names no one value, outside a view or past [] or *, so any variant can be there."""
    read_only: bool = False
    """Whether an object the field sits in is read only, which makes the field read only too."""


@dataclass
class Walk:
    """How a view walks: its values, from which step they apply, and what applies a node's matching mutations."""

    value: Any
    start: int
    adjust: Adjust
    open: bool = False
    """Whether it has no values, and only applies the mutations that always do."""


def _has_field(node: dict[str, Any], key: str) -> bool:
    return isinstance(node.get("properties"), dict) and key in node["properties"]


def _values_node(node: dict[str, Any]) -> Any:
    """The node of an open object's values: its additionalProperties schema, or any value where it is true."""
    additional = node.get("additionalProperties")
    if isinstance(additional, dict):
        return additional
    return ANY_VALUE if additional is True and not isinstance(node, Unchosen) else None


def locate(resolve: Any, root: Any, steps: Sequence[Step], mpath: Sequence[str] = (),
           scopes: Sequence[MessageScope] = (), walk: Walk | None = None) -> Location | None:
    """Follows a path from a node, through references, properties, array items and the values an open object
    allows. It stops at oneOf, and gives None for a path the schema does not describe. In a view, each node on
    the way, and each schema it references, has its matching mutations applied for the value there."""
    node = root
    value = walk.value if walk else ABSENT
    required = False
    dependent_on: str | None = None
    around: Any = ABSENT
    excluded = False
    read_only = False
    open_ = walk is None or walk.open
    mpath = list(mpath)
    scopes = list(scopes)
    for index, step in enumerate(steps):
        in_view = walk is not None and index >= walk.start
        adjust = walk.adjust if walk is not None and in_view else None
        required = False
        dependent_on = None
        # The node's messages, then those of each schema it references, at the same depth.
        seen: list[str] = []
        # A nullable branch can lead back to the node it is in, which no path goes through, and a variant that
        # has variants without end leads nowhere.
        passed: list[Any] = []
        resolved = adjust(node, value) if adjust else node
        # An object that is read only makes every field inside it read only, as excluded reaches them.
        read_only = (read_only or child_of(annotations_of(node, resolve), "readOnly") is True
                     or child_of(child_of(resolved, "annotations"), "readOnly") is True)
        while True:
            if not isinstance(resolved, dict) or len(passed) > MAX_REFERENCE_DEPTH or any(resolved is each for each in passed):
                return None
            passed.append(resolved)
            if isinstance(resolved.get("messages"), dict):
                scopes.append(MessageScope(resolved["messages"], len(mpath)))
            key = resolved.get("schema")
            variant = None if isinstance(key, str) else variant_for(resolved, value, resolve)
            if variant is not None and step.kind == "key" and not _has_field(variant, step.key):
                other = variant_with(resolved, step.key, resolve)
                # In a view, a field of a variant the value does not say it is does not apply.
                if other is not None and _has_field(other, step.key):
                    variant = other
                    excluded = excluded or bool(in_view and not open_)
            # An object that can be null has the fields of its other branch.
            inner = variant or (None if isinstance(key, str) else nullable_of(resolved, resolve))
            if inner is not None:
                resolved = adjust(inner, value) if adjust else inner
                continue
            if isinstance(resolved.get("oneOf"), list):
                return None
            if not isinstance(key, str):
                break
            if key in seen:
                return None
            seen.append(key)
            target = reference_of(resolved, resolve)
            resolved = adjust(target, value) if adjust else target

        if step.kind == "key":
            properties = resolved.get("properties")
            # A key the object requires is required whatever properties holds.
            required = isinstance(resolved.get("required"), list) and step.key in resolved["required"]
            if not required and isinstance(resolved.get("dependentRequired"), dict):
                keys = required_keys(resolved, value)
                required = step.key in keys
                dependent_on = keys.get(step.key)
            if isinstance(properties, dict) and step.key in properties:
                node = properties[step.key]
                # A view that starts at a field has no input for what is around it, so only what is inside it
                # can say the field does not apply, and it is judged rather than let through.
                excluded = excluded or (child_of(node, "excluded") is True and (walk is None or index >= walk.start))
                mpath.append(step.key)
            elif (values := _values_node(resolved)) is not None:
                node = values
                mpath.append("*")
            else:
                return None
            if in_view:
                around = value
                value = child_of(value, step.key)
            continue

        if step.kind == "values":
            values = _values_node(resolved)
            if values is None:
                return None
            node = values
            mpath.append("*")
            # * names no one value.
            open_ = True
            if in_view:
                around = value
                value = ABSENT
            continue

        # An index or []: every item of an array is described alike.
        if resolved.get("type") != "array":
            return None
        node = resolved["items"] if "items" in resolved else STRING_ITEMS
        mpath.append("[]")
        open_ = open_ or step.kind == "items"
        if in_view:
            value = (value[step.index] if step.kind == "index" and isinstance(value, list) and step.index < len(value)
                     else ABSENT)
    return Location(node, mpath, scopes, value, required, dependent_on, around, excluded, open_, read_only)


def with_open_keys(steps: Sequence[Step], root: Any, resolve: Any) -> Sequence[Step]:
    """A path's steps with * for each key an open object does not list, as the paths of what rules read name
    one. A path the schema does not describe is as it was."""
    found = locate(resolve, root, steps)
    if found is None or "*" not in found.mpath:
        return steps
    return [VALUES if at == "*" and step.kind == "key" and step.key != "*" else step
            for step, at in zip(steps, found.mpath)]
