"""Public types of featurevisor.schemas."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence, TypeVar, Union

from ._paths import format_path, parse_path

T = TypeVar("T")
_LAST = 9007199254740991

Message = Union[str, Callable[[Mapping[str, Any], "MessageInfo"], str]]
"""A template such as "Use at least {minLength} characters", or a function of the params and info."""


_SURROGATES = re.compile("[\ud800-\udfff]")


def _encodable(value: Any) -> Any:
    """A copy for json.dumps whose text encodes as UTF-8: a request's JSON can hold half a character, which
    reads as U+FFFD."""
    if isinstance(value, str):
        return value if value.isascii() else _SURROGATES.sub("\ufffd", value)
    if isinstance(value, Mapping):
        return {_encodable(key): _encodable(each) for key, each in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encodable(each) for each in value]
    return value


@dataclass(frozen=True)
class SchemaIssue:
    """One problem with a value, with what an application needs to word it."""

    message: str
    """From the form's, the schema's or the application's messages, or the default."""
    path: tuple[str | int, ...]
    """Where the issue is in the value: keys as strings and list indexes as ints. Empty for the value itself."""
    code: str
    """What went wrong, such as "required", "minLength" or "refine"."""
    params: Mapping[str, Any] = field(default_factory=dict)
    """What a message can name, such as minLength and length, and the field's title. Empty for an issue of your own."""
    schema: str = ""
    """The key of the schema validated, such as "signUp". Empty for an issue of your own."""
    mutation: str | None = None
    """The key of the mutation that set or changed the rule, or None when none did."""

    @property
    def field(self) -> str:
        """The path as a field name with dots, such as "items.0.name"."""
        return format_path(self.path)

    @classmethod
    def of(cls, path: Iterable[str | int], code: str, message: str) -> SchemaIssue:
        """An issue of your own, such as "That email is registered" from a unique index, built from a path, a
        code and a message, with an empty schema and no params."""
        return cls(message, tuple(path), code)

    def __str__(self) -> str:
        return (f"{self.field}: " if self.path else "") + f"{self.message} ({self.code})"

    def to_dict(self) -> dict[str, Any]:
        """The issue as JavaScript has it, for json.dumps: message, path, code, params and schema, and mutation
        only when a mutation set the rule."""
        made: dict[str, Any] = {"message": _encodable(self.message), "path": _encodable(list(self.path)),
                                "code": self.code, "params": _encodable(dict(self.params)), "schema": self.schema}
        if self.mutation is not None:
            made["mutation"] = self.mutation
        return made


@dataclass(frozen=True)
class FlattenedIssues:
    """Issues' messages grouped by field, in the shape of Zod's flattenError."""

    form_errors: list[str]
    field_errors: dict[str, list[str]]

    def to_dict(self) -> dict[str, Any]:
        """The shape JavaScript and Zod have, for json.dumps: formErrors and fieldErrors."""
        return _encodable({"formErrors": self.form_errors, "fieldErrors": self.field_errors})


def flatten_issues(issues: Iterable[Any]) -> FlattenedIssues:
    """Groups any issues' messages by field: those of validation, and your own, such as "That email is registered",
    which only need a path and a message."""
    form: list[str] = []
    fields: dict[str, list[str]] = {}
    for issue in issues:
        if issue.path:
            fields.setdefault(format_path(issue.path), []).append(issue.message)
        else:
            form.append(issue.message)
    return FlattenedIssues(form, fields)


def order_issues(issues: Sequence[T], handle: Any) -> list[T]:
    """Issues in the order a person reads the form, for an error summary or for focusing the first field with an
    issue: issues about the whole value first, then by the handle's fields in their order, depth first, rows by
    index, with a key the schema does not describe after those it does. Give it the handle with_input makes for
    the value, when mutations or a choice bring some of the fields. Issues at one place keep the order they came
    in. Validation itself promises no order, since each platform walks a value in its own."""
    # Each handle's fields once, whatever number of issues ask for them.
    listed: dict[int, tuple[Any, list[Any]]] = {}

    def fields_of(at: Any) -> list[Any]:
        known = listed.get(id(at))
        if known is None:
            known = listed[id(at)] = (at, list(at.fields))
        return known[1]

    def rank_of(issue: Any) -> list[int]:
        rank: list[int] = []
        at = handle
        for step in issue.path:
            if isinstance(step, int):
                rank.append(step)
                at = at.field(str(step)) if at is not None else None
                continue
            fields = fields_of(at) if at is not None else []
            position = next((index for index, each in enumerate(fields) if each.name == step), -1)
            if position == -1:
                # Past every field the schema describes, and nothing below it is ordered.
                rank.append(_LAST)
                at = None
            else:
                rank.append(position)
                at = fields[position]
        return rank

    return [issue for _rank, _index, issue in sorted(
        ((rank_of(issue), index, issue) for index, issue in enumerate(issues)), key=lambda item: item[:2])]


@dataclass(frozen=True)
class SchemaResult:
    """What validating a value found."""

    value: Any
    """The value as the rules read it when it passed: without the fields that are excluded or blank and with text
    trimmed where the schema says, and the value as it was given where they read all of it as it is. A value that
    failed is the value as it was given."""
    issues: tuple[SchemaIssue, ...] = ()
    """Empty when the value passes."""

    @property
    def valid(self) -> bool:
        """Whether there are no issues, which the result itself also says as a boolean."""
        return not self.issues

    def __bool__(self) -> bool:
        return self.valid

    @property
    def flattened(self) -> FlattenedIssues:
        """The issues by field, for showing them next to inputs or in an error response."""
        return flatten_issues(self.issues)

    def to_dict(self) -> dict[str, Any]:
        """The one shape every SDK writes, Standard Schema's, for json.dumps: {"value": ...} when it passes and
        {"issues": [...]} when it fails, and nothing else."""
        if self.issues:
            return {"issues": [issue.to_dict() for issue in self.issues]}
        from ._json import plain
        return {"value": plain(self.value)}


class SchemaError(ValueError):
    """Raised by parse when a value fails, with the issues found."""

    def __init__(self, schema: str, issues: Sequence[SchemaIssue]) -> None:
        count = "1 issue" if len(issues) == 1 else f"{len(issues)} issues"
        super().__init__(f"{schema}: {count}. {issues[0].message if issues else ''}".strip())
        self.schema = schema
        self.issues = tuple(issues)

    def __reduce__(self) -> tuple[Any, ...]:
        # An exception is rebuilt from the message alone, which is not what this one is made from.
        return type(self), (self.schema, self.issues), self.__dict__

    @property
    def flattened(self) -> FlattenedIssues:
        """The issues by field, as a result's are."""
        return flatten_issues(self.issues)


_CONTEXT_LOCK = threading.RLock()


class MessageInfo:
    """What a message function and a translator get besides the issue: the context validation uses."""

    def __init__(self, make: Callable[[], dict[str, Any]]) -> None:
        self._make = make
        self._context: dict[str, Any] | None = None

    @property
    def context(self) -> dict[str, Any]:
        """The instance's context, with any given to the validation merged over it, merged only when read."""
        known = self._context
        if known is None:
            # One lock for every validation, taken only for the first read of each.
            with _CONTEXT_LOCK:
                if self._context is None:
                    self._context = self._make()
                known = self._context
        return known


@dataclass(frozen=True)
class CheckInfo:
    """What a check in code gets besides the value at its path."""

    input: Any
    """The whole value being validated. For a search or a lookup outside validation, the values with_input gave, or None."""
    context: dict[str, Any]
    """The instance's context, with any given to the call merged over it."""

    def read(self, path: str) -> Any:
        """The value at a path in the input, such as "password" or "items.0.name", or None."""
        current = self.input
        for step in parse_path(path):
            if step.kind == "key" and isinstance(current, dict):
                current = current.get(step.key)
            elif step.kind == "index" and isinstance(current, list) and step.index < len(current):
                current = current[step.index]
            else:
                return None
        return current


@dataclass(frozen=True)
class Refinement:
    """A check in code that rules cannot express, such as whether a username is taken.

    check gets the value at its path and the CheckInfo, and passes with True. It
    can be a coroutine function, which only avalidate awaits. It runs after the
    rules, and only where they found no issue at or inside its path, nor in a
    field it reads. A check that raises reports refineError.
    """

    key: str
    check: Callable[[Any, CheckInfo], bool | Awaitable[bool]]
    path: str = ""
    reads: Sequence[str] = ()
    message: str | None = None


@dataclass(frozen=True)
class OptionSource:
    """Choices for a field that come from the application, such as cities from a service.

    search suggests them as a person types: values, or dicts with a "value" and
    what to show, such as a "title". lookup checks a value when validating: None
    or False for none, a dict for what it says about the choice. A lookup that
    finds nothing reports enum. Either can be a coroutine function.
    """

    key: str
    path: str
    search: Callable[[str, CheckInfo], Sequence[Any] | Awaitable[Sequence[Any]]] | None = None
    lookup: Callable[[Any, CheckInfo], Any] | None = None
    reads: Sequence[str] = ()
    message: str | None = None


@dataclass(frozen=True)
class FieldConstraints:
    """The HTML validation attributes a field's rules imply, such as required and maxlength. None where the rules set none."""

    required: bool = False
    min_length: int | None = None
    max_length: int | None = None
    min: float | None = None
    max: float | None = None
    step: float | None = None
    """1 for an integer."""
    multiple: bool = False
    min_items: int | None = None
    """A list's minItems, so a form can count its rows."""
    max_items: int | None = None
    """A list's maxItems, so a form can stop adding rows at the limit."""

    def attributes(self) -> dict[str, Any]:
        """The constraints as HTML attributes, only those set."""
        attributes: dict[str, Any] = {}
        if self.required:
            attributes["required"] = True
        for name, value in (("minlength", self.min_length), ("maxlength", self.max_length),
                            ("min", self.min), ("max", self.max), ("step", self.step)):
            if value is not None:
                attributes[name] = value
        if self.multiple:
            attributes["multiple"] = True
        return attributes

    def to_dict(self) -> dict[str, Any]:
        """The constraints as JavaScript names them, for json.dumps: required, minLength, maxLength, min, max, step
        and multiple, leaving out what is unset."""
        made: dict[str, Any] = {}
        if self.required:
            made["required"] = True
        for name, value in (("minLength", self.min_length), ("maxLength", self.max_length),
                            ("min", self.min), ("max", self.max), ("step", self.step)):
            if value is not None:
                made[name] = value
        if self.multiple:
            made["multiple"] = True
        if self.min_items is not None:
            made["minItems"] = self.min_items
        if self.max_items is not None:
            made["maxItems"] = self.max_items
        return made


@dataclass(frozen=True)
class SchemaOption:
    """A choice a field allows, as its value with what the schema says about it, such as its title."""

    value: Any
    fields: Mapping[str, Any] = field(default_factory=dict)
    """What the schema or the source says about the choice, "value" included."""

    @property
    def title(self) -> str | None:
        """What the choice is called, when the schema or the source says."""
        title = self.fields.get("title")
        return title if isinstance(title, str) else None

    def __getitem__(self, name: str) -> Any:
        return self.fields[name]

    def to_dict(self) -> dict[str, Any]:
        """The option as JavaScript has it, for json.dumps: its value first, then what the schema says of it."""
        return dict(self.fields)


def make_option(value: Any, entry: Mapping[str, Any] | None) -> SchemaOption:
    """An option for a value with what is said about it. The value comes first, as a console shows it, and again
    last, so an entry never replaces it."""
    fields: dict[str, Any] = {"value": value}
    fields.update(entry or {})
    fields["value"] = value
    return SchemaOption(value, fields)


@dataclass(frozen=True)
class SchemaProgress:
    """What a form has yet to fill: every field required now, by dots with each row's index, such as
    "guests.1.email", and those of them without a value."""

    required: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """The progress as JavaScript has it, for json.dumps: required and missing as lists."""
        return {"required": list(self.required), "missing": list(self.missing)}


class RenderAs:
    """What a field renders as, as the constants a switch on render_as names. The values are the strings."""

    TEXT = "text"
    DATE = "date"
    DATE_TIME = "date-time"
    VERSION = "version"
    NUMBER = "number"
    BOOLEAN = "boolean"
    SELECT = "select"
    MULTISELECT = "multiselect"
    OBJECT = "object"
    LIST = "list"


class IssueCode:
    """The code of an issue, as the constants a branch on issue.code names. The values are the strings on the wire."""

    TYPE = "type"
    CONST = "const"
    ENUM = "enum"
    MINIMUM = "minimum"
    MAXIMUM = "maximum"
    EXCLUSIVE_MINIMUM = "exclusiveMinimum"
    EXCLUSIVE_MAXIMUM = "exclusiveMaximum"
    MULTIPLE_OF = "multipleOf"
    MIN_LENGTH = "minLength"
    MAX_LENGTH = "maxLength"
    PATTERN = "pattern"
    FORMAT = "format"
    MIN_ITEMS = "minItems"
    MAX_ITEMS = "maxItems"
    UNIQUE_ITEMS = "uniqueItems"
    REQUIRED = "required"
    ADDITIONAL_PROPERTIES = "additionalProperties"
    ONE_OF = "oneOf"
    REFINE = "refine"
    REFINE_ERROR = "refineError"
    SCHEMA_NOT_FOUND = "schemaNotFound"
