"""Validate data against the schemas a Featurevisor datafile carries.

The same rules, messages and conditions as @featurevisor/schemas in JavaScript::

    from featurevisor import create_featurevisor
    from featurevisor.schemas import create_schemas

    f = create_featurevisor({"datafile": datafile})
    s = create_schemas(f)

    result = s.validate("signUp", request)
    if not result.valid:
        return result.flatten()
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Mapping, Sequence

from ._handle import SchemaHandle
from ._store import Store
from ._types import (RENDER_AS, CheckInfo, Constraints, FlattenedIssues, IssueCode, Message, MessageInfo, OptionSource,
                     Progress, Refinement, RenderAs, SchemaIssue, SchemaOption, SchemaValidationError, ValidationResult,
                     flatten_issues, order_issues)

__all__ = [
    "CheckInfo",
    "Constraints",
    "FlattenedIssues",
    "IssueCode",
    "Message",
    "MessageInfo",
    "OptionSource",
    "Progress",
    "RENDER_AS",
    "RenderAs",
    "Refinement",
    "SchemaHandle",
    "SchemaIssue",
    "SchemaOption",
    "SchemaValidationError",
    "Schemas",
    "ValidationResult",
    "create_schemas",
    "flatten_issues",
    "order_issues",
]


class Schemas:
    """Validates against the schemas of a Featurevisor instance's datafile. It holds
    no copy of them: every handle reads the current datafile when it is used, so a
    new datafile takes effect at the next validation."""

    def __init__(self, f: Any, *, messages: Mapping[str, Message] | None = None,
                 translate: Callable[[SchemaIssue, MessageInfo], str | None] | None = None) -> None:
        self._store = Store(f)
        self._messages = dict(messages or {})
        self._translate = translate
        self._handles: dict[str, SchemaHandle] = {}
        self._listeners: dict[int, Callable[[], None]] = {}
        self._next = 0
        self._lock = threading.Lock()

    def get(self, key: str, *, messages: Mapping[str, Mapping[str, Message]] | None = None,
            refine: Sequence[Refinement] = (), option_sources: Sequence[OptionSource] = ()) -> SchemaHandle:
        """A schema's handle, the same one for the same key, or one with a form's
        messages by field path, refinements and option sources."""
        if messages or refine or option_sources:
            return SchemaHandle(self, key, {"messages": messages, "refine": list(refine), "option_sources": list(option_sources)})
        with self._lock:
            handle = self._handles.get(key)
            if handle is None:
                handle = SchemaHandle(self, key)
                # Only for a key the datafile has, so asking for keys it lacks keeps nothing.
                if self._store.entry(key) is not None:
                    self._handles[key] = handle
            return handle

    def validate(self, key: str, value: Any, context: Mapping[str, Any] | None = None) -> ValidationResult:
        return self.get(key).validate(value, context)

    def is_valid(self, key: str, value: Any, context: Mapping[str, Any] | None = None) -> bool:
        return self.get(key).is_valid(value, context)

    def parse(self, key: str, value: Any, context: Mapping[str, Any] | None = None) -> Any:
        """The value, or a SchemaValidationError with the issues found."""
        return self.get(key).parse(value, context)

    def keys(self) -> list[str]:
        """The keys of the schemas the datafile carries, sorted."""
        return self._store.keys()

    def has(self, key: str) -> bool:
        """Whether the datafile carries a schema."""
        return self._store.entry(key) is not None

    def _listen(self, callback: Callable[[], None]) -> Callable[[], None]:
        stop = self._store.f.on("datafile_set", lambda details: callback())
        with self._lock:
            listener_id = self._next
            self._next += 1
            self._listeners[listener_id] = stop

        def unsubscribe() -> None:
            with self._lock:
                current = self._listeners.pop(listener_id, None)
            if current is not None:
                current()

        return unsubscribe

    def close(self) -> None:
        """Stops every subscription and removes the module from the Featurevisor instance."""
        with self._lock:
            stops = list(self._listeners.values())
            self._listeners.clear()
        for stop in stops:
            stop()
        self._store.close()

    def __enter__(self) -> Schemas:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def create_schemas(f: Any, *, messages: Mapping[str, Message] | None = None,
                   translate: Callable[[SchemaIssue, MessageInfo], str | None] | None = None) -> Schemas:
    """Schemas for the instance create_featurevisor returns. Pass a child's context to validate instead of a child."""
    return Schemas(f, messages=messages, translate=translate)
