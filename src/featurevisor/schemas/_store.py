"""What a Schemas instance reads through its Featurevisor instance."""

from __future__ import annotations

import json
import threading
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from ..modules import FeaturevisorModule
from ._engine import MAX_REFERENCE_DEPTH, Resolver, Validator, compile_node, matched_of, mutated_rules
from ._messages import Scope
from ._paths import Step

SECTION = "schemas"
NAME = "@featurevisor/schemas"

# Featurevisor instances whose schemas module holds the package's name, which only one module on an instance can.
_named: "weakref.WeakSet[Any]" = weakref.WeakSet()
_named_lock = threading.Lock()


class Store(Resolver):
    """The module API, and schemas compiled by the entry the datafile holds, so a
    datafile that changes one compiles it again and references resolve at call time."""

    def __init__(self, f: Any) -> None:
        if not hasattr(f, "add_module"):
            raise TypeError("featurevisor.schemas takes the instance create_featurevisor returns, not a child. "
                            "Pass a child's context to validate instead.")
        self.f = f
        self._lock = threading.Lock()
        # Validators by the identity of their node, one cache for every handle, view and field of this instance,
        # and the rules of a node with the mutations of an id applied, so a view's nodes are the same objects
        # for the same matches. Each entry holds its node, which keeps its identity, and a new datafile starts them again.
        # Two generations of each: a new datafile makes the current maps the previous ones, and a hit in the
        # previous map moves into the current one, so unchanged schemas keep theirs and memory holds two datafiles' worth.
        self._compiled: dict[int, tuple[Any, Validator]] = {}
        self._compiled_before: dict[int, tuple[Any, Validator]] = {}
        self._mutated: dict[tuple[int, str], tuple[Any, dict[str, Any]]] = {}
        self._mutated_before: dict[tuple[int, str], tuple[Any, dict[str, Any]]] = {}
        # What was reported for the datafile of this revision, dropped for a new one.
        self._revision: Any = None
        self._reported: set[str] = set()
        self._context_changes = 0
        self._watching = False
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
        # Validations answer through every module phase since the evaluation contract, which
        # renamed the earlier evaluate to read, so a featurevisor from before has no read.
        if "read" not in api:
            self.close()
            raise RuntimeError("featurevisor.schemas needs a featurevisor whose modules answer package evaluations, "
                               "4.3.0 or later.")
        self.api = api
        # A new datafile starts the compiled maps again, whether or not its revision changed.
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
        """What changes when the schema does, through the schemas it references too, since its hash covers them."""
        node = self.entry(key)
        if node is None:
            return None
        return node.get("hash", id(node))

    def node(self, key: str) -> dict[str, Any] | None:
        """A schema's node, without compiling it, for what reads a node: references, annotations and messages."""
        return self.entry(key)

    def resolve(self, key: str) -> tuple[dict[str, Any], Validator] | None:
        """The schema's node and validator, compiled once per entry. Compiling reads only the nodes of
        the schemas it references, so a schema that references itself compiles."""
        node = self.entry(key)
        if node is None:
            return None
        return node, self.compile(node)

    def _rotate(self) -> None:
        """Makes the current maps the previous ones, on every datafile_set, so repeated sets of one revision
        keep the cache bounded too."""
        with self._lock:
            self._compiled_before, self._compiled = self._compiled, {}
            self._mutated_before, self._mutated = self._mutated, {}

    def context_version(self) -> int:
        """A number that changes when the instance's context or sticky values do, which a view's conditions
        read. It listens from the first call on, so an instance without a view is never watched."""
        with self._lock:
            watching, self._watching = self._watching, True
        if not watching:
            for event in ("context_set", "sticky_features_set", "sticky_variables_set"):
                self._stops.append(self.f.on(event, lambda _details: self._context_changed()))
        return self._context_changes

    def _context_changed(self) -> None:
        with self._lock:
            self._context_changes += 1

    def compile(self, node: dict[str, Any]) -> Validator:
        """A node's validator, compiled once for this instance, however many handles and views reach it."""
        with self._lock:
            cached = self._compiled.get(id(node)) or self._compiled_before.get(id(node))
            if cached is not None and cached[0] is node:
                self._compiled[id(node)] = cached
                return cached[1]
        validate = compile_node(node, self)
        with self._lock:
            self._compiled[id(node)] = (node, validate)
        return validate

    def mutated_rules(self, node: dict[str, Any], mutation_id: str) -> dict[str, Any]:
        """A node's rules with the mutations an id names applied, the same object for the same id."""
        key = (id(node), mutation_id)
        with self._lock:
            cached = self._mutated.get(key) or self._mutated_before.get(key)
            if cached is not None and cached[0] is node:
                self._mutated[key] = cached
                return cached[1]
        rules = mutated_rules(node, mutation_id)
        with self._lock:
            self._mutated[key] = (node, rules)
        return rules

    def read(self, schema: str, context: dict[str, Any] | None, callback: Callable[[dict[str, Any], Any], Any]) -> Any:
        """Runs the callback in a read of the schema, as a getter runs a flag's: modules'
        beforeEvaluation sees {"type": "schema", "key": ..., "context": ...}, and every
        condition reads the context they leave, so a segment means in a schema what it means
        in a flag. Nothing is observed, for what answers nothing on its own, such as a
        field's description."""
        return self.api["read"](
            {"type": "schema", "key": schema, "context": context or {}},
            lambda scope: callback(scope.context, lambda conditions, reader: scope.match_conditions(conditions, {"input": reader})),
        )

    def evaluate(self, schema: str, context: dict[str, Any] | None,
                 callback: Callable[[dict[str, Any], Any], dict[str, Any]]) -> dict[str, Any]:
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

            try:
                return callback(scope.context, match)
            except Exception as error:
                if not condition_failed:
                    thrown = error
                raise

        evaluation = self.api["evaluate"]({"type": "schema", "key": schema, "context": context or {}}, answer)
        if thrown is not None:
            raise thrown
        return evaluation

    def _once(self, key: str) -> bool:
        """Whether a diagnostic is new for the datafile of this revision, which forgets the earlier ones."""
        revision = self.api["get_revision"]()
        with self._lock:
            if revision != self._revision:
                self._revision = revision
                self._reported.clear()
            if key in self._reported:
                return False
            self._reported.add(key)
            return True

    def unsupported_pattern(self, pattern: str) -> None:
        if self._once(json.dumps(["pattern", pattern])):
            self.api["report_diagnostic"]({
                "level": "error", "code": "schema_pattern_unsupported",
                "message": f"Pattern {json.dumps(pattern)} does not compile in Python, so it fails every value.",
                "details": {"pattern": pattern},
            })

    def mutation_failed(self, schema: str, error: Exception) -> None:
        if self._once(json.dumps(["mutation", schema])):
            self.api["report_diagnostic"]({
                "level": "error", "code": "schema_mutation_error",
                "message": f"A mutation of schema {json.dumps(schema)} cannot be applied, so the rules it changes fail every value.",
                "originalError": error, "details": {"schemaKey": schema},
            })

    def reference_too_deep(self, schema: str) -> None:
        if self._once(json.dumps(["depth", schema])):
            self.api["report_diagnostic"]({
                "level": "error", "code": "schema_reference_depth",
                "message": f"Schema {_quote(schema)} fails the value closed, since the value is nested more than "
                           f"{MAX_REFERENCE_DEPTH} references deep.",
                "details": {"schemaKey": schema},
            })

    def check_failed(self, schema: str, check: str, path: str, error: BaseException) -> None:
        """A check in code or an option source's lookup that threw or rejected, once per schema and check."""
        if self._once(json.dumps(["check", schema, check])):
            self.api["report_diagnostic"]({
                "level": "error", "code": "schema_check_error",
                "message": f"Check {_quote(check)} of schema {_quote(schema)} threw or rejected, "
                           "so the value it checks fails closed.",
                "details": {"schemaKey": schema, "check": check, "path": path},
                "originalError": error,
            })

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
    scopes: list[Scope]
    value: Any = None
    """The field's value in a view's values."""
    required: bool = False
    """Whether the object the field sits in requires it, after that object's mutations in a view."""


@dataclass
class Walk:
    """How a view walks: its values, from which step they apply, and what applies a node's matching mutations."""

    value: Any
    start: int
    adjust: Callable[[Any, Any], Any]


def locate(resolve: Resolver, root: Any, steps: Sequence[Step], mpath: Sequence[str] = (),
           scopes: Sequence[Scope] = (), walk: Walk | None = None) -> Location | None:
    """Follows a path from a node, through references, properties, array items and
    the values an open object allows. It stops at oneOf, and gives None for a path
    the schema does not describe. In a view, each node on the way, and each schema
    it references, has its matching mutations applied for the value there."""
    node = root
    value = walk.value if walk else None
    required = False
    mpath = list(mpath)
    scopes = list(scopes)
    for index, step in enumerate(steps):
        adjust = walk.adjust if walk and index >= walk.start else None
        # The node's messages, then those of each schema it references, at the same depth.
        seen: set[str] = set()
        resolved = adjust(node, value) if adjust else node
        while True:
            if not isinstance(resolved, dict):
                return None
            if isinstance(resolved.get("messages"), dict):
                scopes.append(Scope(resolved["messages"], len(mpath)))
            key = resolved.get("schema")
            if not isinstance(key, str):
                break
            if key in seen:
                return None
            seen.add(key)
            target_node = resolve.node(key)
            resolved = adjust(target_node, value) if adjust else target_node
        if isinstance(resolved.get("oneOf"), list):
            return None
        in_view = walk is not None and index >= walk.start
        required = False
        if step.kind == "key":
            properties = resolved.get("properties")
            # A key `required` lists is required whatever `properties` holds.
            required = isinstance(resolved.get("required"), list) and step.key in resolved["required"]
            if isinstance(properties, dict) and step.key in properties:
                node = properties[step.key]
                mpath.append(step.key)
            elif isinstance(resolved.get("additionalProperties"), dict):
                node = resolved["additionalProperties"]
                mpath.append("*")
            else:
                return None
            if in_view:
                value = value.get(step.key) if isinstance(value, dict) else None
            continue
        if step.kind == "values":
            if not isinstance(resolved.get("additionalProperties"), dict):
                return None
            node = resolved["additionalProperties"]
            mpath.append("*")
            # * names no one value.
            if in_view:
                value = None
            continue
        # An index or []: every item of an array is described alike.
        if resolved.get("type") != "array":
            return None
        node = resolved["items"] if "items" in resolved else STRING_ITEMS
        mpath.append("[]")
        if in_view:
            value = value[step.index] if step.kind == "index" and isinstance(value, list) and step.index < len(value) else None
    return Location(node, mpath, scopes, value, required)
