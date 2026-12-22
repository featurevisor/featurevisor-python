from __future__ import annotations

import copy
import datetime as dt
import decimal
import enum
import math
import uuid
from array import array
from collections.abc import Mapping, Sequence, Set as AbstractSet
from operator import itemgetter
from typing import Any


class RequirementInputError(ValueError):
    """A malformed or circular prerequisite, distinct from an ordinary getter error."""


class DependencySnapshot(dict[str, Any]):
    """Internal evaluation with a lazily normalized ordinary getter value."""

    getter_value: Any


_UNSUPPORTED = object()
# Values a snapshot can share, since nothing can change them.
_IMMUTABLE = (str, int, float, bool, type(None))


# The most values a context's memo key walks: past it, the memo is off for that read, so a large
# context costs a length check rather than a walk, and a dependency read twice is evaluated twice.
MEMO_VALUES_LIMIT = 10_000


class _Walk:
    """One fingerprint's walk: the values it may still read, and the containers it is inside."""

    __slots__ = ("remaining", "active")

    def __init__(self) -> None:
        self.remaining = MEMO_VALUES_LIMIT
        self.active: set[int] = set()


def _number(value: float) -> Any:
    # NaN is the one value not equal to itself, so it and the infinities are keyed by text,
    # and -0.0, which equals 0.0, apart from it, so such a context keeps its memo. -0.0
    # costs at most one more evaluation, never a wrong answer.
    if not math.isfinite(value):
        return ("number", "nan" if value != value else "infinity" if value > 0 else "-infinity")
    if value == 0 and math.copysign(1.0, value) < 0:
        return ("number", "negative-zero")
    return ("float", value)


def _fingerprint(value: Any, walk: _Walk | None = None) -> Any:
    # Exact types first, the ones a context mostly holds. A subclass, such as a text enum,
    # equals its base's value yet may read differently, so it is keyed with its class below.
    kind = type(value)
    if kind is str:
        return ("string", value)
    if kind is int:
        # Modules can distinguish Python integers from floats even when the
        # comparison operators deliberately treat their numeric values equally.
        return ("integer", value)
    if kind is bool:
        return ("boolean", value)
    if kind is float:
        return _number(value)
    if value is None:
        return _NULL
    if kind is dict or kind is list or kind is tuple:
        return _collection(value, _Walk() if walk is None else walk)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        # Aware and naive alike: an aware one's text carries its offset, after its fold.
        # A time zone that cannot answer leaves the memo off rather than failing the read.
        try:
            return (kind, value.isoformat())
        except (OverflowError, ValueError, TypeError):
            return _UNSUPPORTED
    # Values a context often holds that never change, keyed by their type and value, a
    # Decimal by its text, since Decimal("NaN") is not equal to itself. An enum is keyed
    # by its class, since a text or number enum equals its value but reads as its name.
    if isinstance(value, (uuid.UUID, enum.Enum, dt.timedelta)):
        return (kind, value)
    if isinstance(value, decimal.Decimal):
        return (decimal.Decimal, str(value))
    # Other subclasses of text and numbers, such as numpy's float64, keyed with their class
    # and their base's value, since what a condition reads of one, such as the text bucketing
    # makes of it, may differ from its base's.
    if isinstance(value, str):
        return (kind, str.__str__(value))
    if isinstance(value, int):
        return (kind, int.__int__(value))
    if isinstance(value, float):
        return (kind, _number(float.__float__(value)))
    if isinstance(value, (bytes, bytearray)):
        return (kind, bytes(value))
    if isinstance(value, (dict, list, tuple)):
        return _collection(value, _Walk() if walk is None else walk)
    # Any other collection, such as a read only or custom mapping, a deque or a set, which the
    # conditions read as nothing but modules may read, keys the memo by its type and content.
    # One whose walk raises leaves the memo off rather than failing the read.
    if isinstance(value, (Mapping, Sequence, AbstractSet)):
        try:
            return _collection(value, _Walk() if walk is None else walk)
        except RecursionError:
            raise
        except Exception:  # noqa: BLE001
            return _UNSUPPORTED
    return _UNSUPPORTED


_NULL = ("null",)
# Values no value of another of these types equals, so a run of them keys as itself.
_SCALARS = frozenset({str, int, bool, type(None)})
_TEXT = frozenset({str})
_FLOATS = frozenset({float})


def _first(pair: tuple[Any, Any]) -> Any:
    return pair[0]


def _first_text(pair: tuple[Any, Any]) -> str:
    return repr(pair[0])


def _packed(values: Any, kinds: set[type]) -> Any:
    """The key of values whose types are a mix of text, whole numbers, booleans and None, or
    floats alone, read in C without a call per value: values of one plain type as they are,
    a mix of them with each one's type, since True equals 1, and floats by their bits, which
    tell -0.0 and each NaN apart. Most of a large context, a list of ids, a map of names or a
    list of small records, keys so."""
    if len(kinds) == 1:
        kind = next(iter(kinds))
        return (float, array("d", values).tobytes()) if kind is float else (kind, tuple(values))
    return (tuple(map(type, values)), tuple(values))


def _collection(value: Any, walk: _Walk) -> Any:
    # Counted before reading any of it, so a context past the bound is given up at once.
    walk.remaining -= len(value)
    if walk.remaining < 0:
        return _UNSUPPORTED
    # The conditions read inside a dict and nothing else, so other mappings, sets and
    # sequences stay apart by their type. A collection of plain values is keyed first, in C,
    # and holds nothing that could lead back to itself.
    mapping = isinstance(value, (dict, Mapping))
    if mapping:
        if value and _TEXT.issuperset(map(type, value)):
            kinds = set(map(type, value.values()))
            if kinds <= _SCALARS or kinds == _FLOATS:
                # Text keys are unique, so sorting them alone orders the entries, and equal
                # dicts key alike whatever order they were built in.
                keys = sorted(value)
                values = itemgetter(*keys)(value) if len(keys) > 1 else (value[keys[0]],)
                packed = (tuple(keys), _packed(values, kinds))
                return ("dict", packed) if isinstance(value, dict) else ("mapping*", type(value), packed)
        kinds = set()
    else:
        kinds = set(map(type, value)) if value else set()
        if isinstance(value, AbstractSet):
            # A set of one plain type compares as itself. Mixed, True and 1 would be one element.
            kind = next(iter(kinds)) if len(kinds) == 1 else None
            if kind in _SCALARS:
                return ("set*", type(value), kind, frozenset(value))
        elif kinds and (kinds <= _SCALARS or kinds == _FLOATS):
            packed = _packed(value, kinds)
            if isinstance(value, list):
                return ("list", packed)
            if isinstance(value, tuple):
                return ("tuple*", packed)
            return ("sequence*", type(value), packed)
    active = walk.active
    identity = id(value)
    if identity in active:
        return _UNSUPPORTED
    active.add(identity)
    try:
        if mapping:
            items = []
            # Text keys, as JSON has, are kept as they are and sorted as text. Otherwise every
            # key is fingerprinted, a tuple no text equals, and sorted by its text.
            text_keys = True
            for key, item in value.items():
                part = _fingerprint(item, walk)
                if part is _UNSUPPORTED:
                    return _UNSUPPORTED
                if type(key) is not str:
                    text_keys = False
                items.append((key, part))
            if text_keys:
                items.sort(key=_first)
            else:
                items = [(_fingerprint(key, walk), part) for key, part in items]
                if any(key is _UNSUPPORTED for key, _ in items):
                    return _UNSUPPORTED
                items.sort(key=_first_text)
            entries = tuple(items)
            return ("object", entries) if isinstance(value, dict) else ("mapping", type(value), entries)
        if isinstance(value, AbstractSet):
            parts = tuple([_fingerprint(item, walk) for item in value])
            if _UNSUPPORTED in parts:
                return _UNSUPPORTED
            return ("set", type(value), frozenset(parts))
        parts = tuple([_fingerprint(item, walk) for item in value])
        if _UNSUPPORTED in parts:
            return _UNSUPPORTED
        if isinstance(value, list):
            return ("array", parts)
        if isinstance(value, tuple):
            return ("tuple", parts)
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


class _Frame:
    """A frame of an evaluation session, entered with `with`. A class rather than a generator, since every
    evaluation of every package makes one."""

    __slots__ = ("session", "options", "parent")

    def __init__(self, session: "EvaluationSession", options: dict[str, Any], parent: dict[str, Any] | None) -> None:
        self.session = session
        self.options = options
        self.parent = parent

    def __enter__(self) -> None:
        session = self.session
        options = self.options
        identity = (options.get("type"), options.get("featureKey"), options.get("variableKey"))
        active = session.active
        if len(active) + len(session.segments) > 256:
            raise RequirementInputError("Evaluation dependency depth exceeded")
        if identity in active or any(identity == session.identity(current) for current in session.current):
            raise RequirementInputError("Circular evaluation requirement")
        parent = self.parent if self.parent is not None else dependency_of(options)
        active.append(identity)
        session.current.append(parent)

    def __exit__(self, *exc: Any) -> None:
        session = self.session
        session.active.pop()
        session.current.pop()
        if not session.active:
            session.memo.clear()
            session.sticky_refs.clear()
            for alias in session.aliases:
                for name in ("_evaluationSession", "__featurevisor_state_version",
                             "__featurevisor_child_state_version", "__featurevisor_child_sticky_source",
                             "__featurevisor_child_initial_sticky", "__featurevisor_datafile_source",
                             "__featurevisor_initial_datafile", "__featurevisor_refreshed_state_version"):
                    alias.pop(name, None)
            session.aliases.clear()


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

    def frame(self, options: dict[str, Any], parent: dict[str, Any] | None = None) -> "_Frame":
        return _Frame(self, options, parent)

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
        context = _fingerprint(options.get("context"))
        if context is _UNSUPPORTED:
            return None
        requester = _fingerprint(options.get("dependencyOf"))
        if requester is _UNSUPPORTED:
            return None
        version = options.get("__featurevisor_state_version")
        generation = version() if callable(version) else None
        return (self.identity(options), (context, id(features), id(variables), requester), generation,
                id(options.get("datafile")), options.get("dependencyPurpose"),
                tuple(map(id, options["modulesManager"].modules)))

    @staticmethod
    def unchanged(key: tuple[Any, ...] | None, options: dict[str, Any]) -> bool:
        """Whether a key taken before a dependency's evaluation still holds after it, so its
        result may be kept: what callbacks can change is checked again, the instance's state
        version, the datafile, the sticky maps and the modules, without walking the context a
        second time, since a module returns a new context rather than writing into the one it
        gets, and a new one is a new evaluation's."""
        if key is None:
            return False
        version = options.get("__featurevisor_state_version")
        parts = key[1]
        return (key[2] == (version() if callable(version) else None)
                and key[3] == id(options.get("datafile"))
                and parts[1] == id(options.get("stickyFeatures"))
                and parts[2] == id(options.get("stickyVariables"))
                and key[5] == tuple(map(id, options["modulesManager"].modules)))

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
