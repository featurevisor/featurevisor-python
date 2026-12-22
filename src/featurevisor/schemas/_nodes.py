"""Reading a schema's nodes as the datafile holds them: references, annotations, titles and messages."""

from __future__ import annotations

import threading
from typing import Any, Protocol

from ._json import ABSENT, trimmed
from ._messages import Scope

# The most references a validation follows inside one another, which limits how deep a value can nest through
# them: a tree whose nodes each reference the tree's schema can be 128 levels deep. A loop of references at one
# value, which lint rejects, reaches the limit too. Past it, the walk fails closed.
MAX_REFERENCE_DEPTH = 128

# Where a reference keeps what mutations of the nodes around it change for this use of the schema. A mutated
# node alone has it, never a datafile.
OVERRIDES = "\x00overrides"
# The schemas a node of a view came through, whose references a resolved tree put it in place of.
INLINED = "\x00inlined"


class NodeCache:
    """Values by the identity of a node, for caches that Python cannot key by a node's weak reference. Each entry
    holds its node, which keeps its identity, and a new datafile starts them again. They come in two
    generations: a new datafile makes the current map the previous one, and a hit in the previous map moves into
    the current one, so unchanged schemas keep theirs and memory holds two datafiles' worth. A full current map
    does the same, so what a view makes cannot grow without bound."""

    def __init__(self, limit: int = 65536) -> None:
        self._now: dict[Any, tuple[Any, Any]] = {}
        self._before: dict[Any, tuple[Any, Any]] = {}
        self._limit = limit
        self._lock = threading.Lock()

    def get(self, node: Any, extra: Any = None) -> Any:
        """The value kept for a node, or None."""
        key = id(node) if extra is None else (id(node), extra)
        entry = self._now.get(key)
        if entry is None:
            entry = self._before.get(key)
            if entry is not None and entry[0] is node:
                self._now[key] = entry
        return entry[1] if entry is not None and entry[0] is node else None

    def put(self, node: Any, value: Any, extra: Any = None) -> None:
        key = id(node) if extra is None else (id(node), extra)
        with self._lock:
            if len(self._now) >= self._limit:
                self._before, self._now = self._now, {}
            self._now[key] = (node, value)

    def rotate(self) -> None:
        with self._lock:
            self._before, self._now = self._now, {}


class Resolver(Protocol):
    """What the engine reads of the datafile and its compiled schemas."""

    def node(self, key: str) -> dict[str, Any] | None: ...
    def memo(self, name: str) -> NodeCache: ...

    def edition(self) -> int: ...


def child_of(value: Any, key: str) -> Any:
    """A map's own value for a key, or ABSENT for anything else."""
    return value.get(key, ABSENT) if isinstance(value, dict) else ABSENT


def reference_of(node: dict[str, Any], resolve: Resolver) -> dict[str, Any] | None:
    """The schema a reference leads to, as this use of it has it: after the schema's own mutations come the
    changes that mutations around the reference make, so the use has the last word, and every other use stays
    as it is."""
    target = resolve.node(node["schema"])
    overrides = node.get(OVERRIDES)
    if target is None or not isinstance(overrides, list):
        return target
    uses = resolve.memo("uses")
    use = uses.get(node)
    if use is None or use[0] is not target:
        mutations = [*(target.get("mutations") or []), *overrides]
        use = (target, {**target, "mutations": mutations})
        uses.put(node, use)
    return use[1]


def follow_node(node: Any, resolve: Resolver) -> dict[str, Any] | None:
    """The node a reference leads to, through any chain of references."""
    seen: set[str] | None = None
    while isinstance(node, dict):
        key = node.get("schema")
        if not isinstance(key, str):
            return node
        # The set of references followed, made only for a node that is one.
        if seen is None:
            seen = {key}
        elif key in seen:
            return None
        else:
            seen.add(key)
        node = reference_of(node, resolve)
    return None


def annotations_of(node: Any, resolve: Resolver, seen: set[str] | None = None) -> dict[str, Any] | None:
    """A node's annotations, over those of the schema it references, so the reference's own win."""
    if not isinstance(node, dict):
        return None
    annotations = node.get("annotations")
    own = annotations if isinstance(annotations, dict) else None
    schema = node.get("schema")
    seen = set() if seen is None else seen
    if not isinstance(schema, str) or schema in seen:
        return own
    seen.add(schema)
    referenced = annotations_of(reference_of(node, resolve), resolve, seen)
    if referenced is not None and own is not None:
        return {**referenced, **own}
    return own if own is not None else referenced


def own_title(annotations: Any) -> str | None:
    """A title, which text that is empty or all white space is not."""
    title = child_of(annotations, "title")
    return title if isinstance(title, str) and trimmed(title) != "" else None


def title_of(node: Any, resolve: Resolver) -> str | None:
    """A node's title annotation, through the schema it references."""
    return own_title(annotations_of(node, resolve))


def own_scopes(node: Any, base: int, resolve: Resolver, scopes: list[Scope],
               seen: set[str] | None = None) -> list[Scope]:
    """Schema messages around a field: its own node's, and a referenced schema's root's."""
    if not isinstance(node, dict):
        return scopes
    if isinstance(node.get("messages"), dict):
        scopes.append(Scope(node["messages"], base))
    schema = node.get("schema")
    seen = set() if seen is None else seen
    if isinstance(schema, str) and schema not in seen:
        seen.add(schema)
        own_scopes(reference_of(node, resolve), base, resolve, scopes, seen)
    return scopes
