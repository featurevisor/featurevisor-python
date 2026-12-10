from __future__ import annotations

import copy
import datetime as dt
import math
from collections.abc import Mapping, Sequence, Set as AbstractSet
from contextlib import contextmanager
from typing import Any, Iterator


class RequirementInputError(ValueError):
    """A malformed or circular prerequisite, distinct from an ordinary getter error."""


class DependencySnapshot(dict[str, Any]):
    """Internal evaluation with a lazily normalized ordinary getter value."""

    getter_value: Any


_UNSUPPORTED = object()
# Values a snapshot can share, since nothing can change them.
_IMMUTABLE = (str, int, float, bool, type(None))


def _fingerprint(value: Any, active: set[int] | None = None) -> Any:
    if value is None:
        return _NULL
    if isinstance(value, str):
        return ("string", value)
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, int):
        # Modules can distinguish Python integers from floats even when the
        # comparison operators deliberately treat their numeric values equally.
        return ("integer", value)
    if isinstance(value, float):
        # NaN is the one value not equal to itself, so it and the infinities are keyed
        # by text, and -0.0, which equals 0.0, apart from it, so such a context keeps
        # its memo. -0.0 costs at most one more evaluation, never a wrong answer.
        if not math.isfinite(value):
            return ("number", "nan" if value != value else "infinity" if value > 0 else "-infinity")
        if value == 0 and math.copysign(1.0, value) < 0:
            return ("number", "negative-zero")
        return ("float", value)
    if isinstance(value, (dict, list, tuple)):
        return _collection(value, active)
    if isinstance(value, (dt.datetime, dt.date)):
        # Aware and naive alike: an aware one's text carries its offset, after its fold.
        # A time zone that cannot answer leaves the memo off rather than failing the read.
        try:
            return (type(value).__name__, value.isoformat())
        except (OverflowError, ValueError, TypeError):
            return _UNSUPPORTED
    if isinstance(value, (bytes, bytearray)):
        return (type(value), bytes(value))
    # Any other collection, such as a read only or custom mapping, a deque or a set, which the
    # conditions read as nothing but modules may read, keys the memo by its type and content.
    # One whose walk raises leaves the memo off rather than failing the read.
    if isinstance(value, (Mapping, Sequence, AbstractSet)):
        try:
            return _collection(value, active)
        except RecursionError:
            raise
        except Exception:  # noqa: BLE001
            return _UNSUPPORTED
    return _UNSUPPORTED


_NULL = ("null",)


def _first(pair: tuple[Any, Any]) -> Any:
    return pair[0]


def _first_text(pair: tuple[Any, Any]) -> str:
    return repr(pair[0])


def _collection(value: Any, active: set[int] | None) -> Any:
    active = set() if active is None else active
    identity = id(value)
    if identity in active:
        return _UNSUPPORTED
    active.add(identity)
    try:
        if isinstance(value, (dict, Mapping)):
            items = []
            # Text keys, as JSON has, are kept as they are and sorted as text. Otherwise every
            # key is fingerprinted, a tuple no text equals, and sorted by its text.
            text_keys = True
            for key, item in value.items():
                part = _fingerprint(item, active)
                if part is _UNSUPPORTED:
                    return _UNSUPPORTED
                if type(key) is not str:
                    text_keys = False
                items.append((key, part))
            if text_keys:
                items.sort(key=_first)
            else:
                items = [(_fingerprint(key, active), part) for key, part in items]
                if any(key is _UNSUPPORTED for key, _ in items):
                    return _UNSUPPORTED
                items.sort(key=_first_text)
            entries = tuple(items)
            # The conditions read inside a dict and nothing else, so other mappings stay apart.
            return ("object", entries) if isinstance(value, dict) else ("mapping", type(value), entries)
        parts = tuple([_fingerprint(item, active) for item in value])
        if _UNSUPPORTED in parts:
            return _UNSUPPORTED
        if isinstance(value, list):
            return ("array", parts)
        if isinstance(value, tuple):
            return ("tuple", parts)
        if isinstance(value, AbstractSet):
            return ("set", type(value), frozenset(parts))
        return ("sequence", type(value), parts)
    finally:
        active.remove(identity)


def dependency_of(options: dict[str, Any]) -> dict[str, Any]:
    parent: dict[str, Any] = {"type": options["type"]}
    if options.get("featureKey") is not None:
        parent["featureKey"] = options["featureKey"]
    if options.get("variableKey") is not None:
        parent["variableKey"] = options["variableKey"]
    return parent


def refresh_evaluation_state(options: dict[str, Any]) -> None:
    # Skip only owner state lookups. Module replacements remain in options,
    # and dependency memo keys still fingerprint the effective context.
    version = options.get("__featurevisor_state_version")
    if callable(version):
        generation = version()
        if options.get("__featurevisor_refreshed_state_version", _UNSUPPORTED) == generation:
            return
        options["__featurevisor_refreshed_state_version"] = generation
    source = options.get("__featurevisor_child_sticky_source")
    initial = options.get("__featurevisor_child_initial_sticky")
    if callable(source) and isinstance(initial, tuple):
        current = source()
        baseline = list(initial)
        for index, name in enumerate(("stickyFeatures", "stickyVariables")):
            if options.get(name) is initial[index]:
                options[name] = current[index]
                baseline[index] = current[index]
        options["__featurevisor_child_initial_sticky"] = tuple(baseline)
    datafile = options.get("__featurevisor_datafile_source")
    if callable(datafile) and options.get("datafile") is options.get("__featurevisor_initial_datafile"):
        options["datafile"] = datafile()
        options["__featurevisor_initial_datafile"] = options["datafile"]


class EvaluationSession:
    """Request-local prerequisite stack and completed dependency values."""

    def __init__(self) -> None:
        self.memo: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.sticky_refs: dict[int, Any] = {}
        self.active: list[tuple[Any, ...]] = []
        self.current: list[dict[str, Any]] = []
        self.aliases: list[dict[str, Any]] = []
        self.segments: set[str] = set()

    @staticmethod
    def identity(options: dict[str, Any]) -> tuple[Any, ...]:
        return (options.get("type"), options.get("featureKey"), options.get("variableKey"))

    @contextmanager
    def frame(self, options: dict[str, Any], parent: dict[str, Any] | None = None) -> Iterator[None]:
        identity = self.identity(options)
        if len(self.active) + len(self.segments) > 256:
            raise RequirementInputError("Evaluation dependency depth exceeded")
        if identity in self.active or any(identity == self.identity(current) for current in self.current):
            raise RequirementInputError("Circular evaluation requirement")
        parent = parent if parent is not None else dependency_of(options)
        self.active.append(identity)
        self.current.append(parent)
        try:
            yield
        finally:
            self.active.pop()
            self.current.pop()
            if not self.active:
                self.memo.clear()
                self.sticky_refs.clear()
                for alias in self.aliases:
                    for name in ("_evaluationSession", "__featurevisor_state_version",
                                 "__featurevisor_child_state_version", "__featurevisor_child_sticky_source",
                                 "__featurevisor_child_initial_sticky", "__featurevisor_datafile_source",
                                 "__featurevisor_initial_datafile", "__featurevisor_refreshed_state_version"):
                        alias.pop(name, None)
                self.aliases.clear()

    def retain(self, options: dict[str, Any]) -> None:
        self.aliases.append(options)

    def update(self, options: dict[str, Any]) -> None:
        if self.current:
            self.current[-1] = dependency_of(options)

    def parent(self) -> dict[str, Any]:
        return dict(self.current[-1])

    def key(self, options: dict[str, Any]) -> tuple[Any, ...] | None:
        if "dependencyOf" not in options:
            return None
        # Sticky maps and their nested values are read only inputs. Identity
        # distinguishes module replacements, while owner generations detect
        # setter changes even when a value is restored during the same request.
        # Keep every keyed map alive until the root request ends so an id cannot
        # be recycled while an earlier memo key still exists.
        features = options.get("stickyFeatures")
        variables = options.get("stickyVariables")
        if features is not None:
            self.sticky_refs[id(features)] = features
        if variables is not None:
            self.sticky_refs[id(variables)] = variables
        parts = (_fingerprint(options.get("context")), id(features), id(variables),
                 _fingerprint(options.get("dependencyOf")))
        if any(part is _UNSUPPORTED for part in parts):
            return None
        version = options.get("__featurevisor_state_version")
        generation = version() if callable(version) else None
        return (self.identity(options), parts, generation, id(options.get("datafile")),
                options.get("dependencyPurpose"),
                tuple(map(id, options["modulesManager"].get_all())))

    def get(self, key: tuple[Any, ...] | None) -> dict[str, Any] | None:
        if key is None or key not in self.memo:
            return None
        # Internal reads only. Conditions own snapshots, while composition keeps
        # borrowed values. Neither entry is passed to application callbacks.
        return self.memo[key]

    def put(self, key: tuple[Any, ...] | None, evaluation: dict[str, Any]) -> DependencySnapshot | None:
        if key is None or isinstance(evaluation.get("error"), (RequirementInputError, RecursionError)):
            return None
        fields = {"type", "featureKey", "variableKey", "reason", "enabled", "variationValue", "variableValue"}
        minimal = {name: value for name, value in evaluation.items() if name in fields}
        if "variationValue" not in minimal and isinstance(evaluation.get("variation"), dict):
            minimal["variationValue"] = evaluation["variation"].get("value")
        for name in ("variableSchema", "variable"):
            value = evaluation.get(name)
            if isinstance(value, dict) and "type" in value:
                minimal[name] = {"type": value["type"]}
                if "compose" in value:
                    minimal[name]["compose"] = True
        if key[4] == "composition":
            snapshot = DependencySnapshot(minimal)
            self.memo[key] = snapshot
            return snapshot
        # The snapshot owns what a module could change later. Text, numbers, booleans and
        # None cannot change, so only a value holding something else is copied, the
        # variation's or the variable's value most often, and the shapes above are new.
        for name, value in minimal.items():
            if isinstance(value, _IMMUTABLE) or name in ("variableSchema", "variable"):
                continue
            if _fingerprint(value) is _UNSUPPORTED:
                return None
            try:
                minimal[name] = copy.deepcopy(value)
            except RecursionError as exc:
                raise RequirementInputError("Host recursion limit exceeded during dependency evaluation") from exc
            except Exception:
                return None
        snapshot = DependencySnapshot(minimal)
        self.memo[key] = snapshot
        return snapshot
