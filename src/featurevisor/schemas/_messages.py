"""How issues are worded: the form's messages, then the schema's, then the application's, then the default."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, NamedTuple, Sequence, TypeGuard

from ._json import is_number, number_text, stringify
from ._paths import message_path
from ._types import Message, MessageInfo


@dataclass(frozen=True)
class Scope:
    """A schema's messages, for issues below base, the depth of the node carrying them."""

    messages: Mapping[str, Any]
    base: int


@dataclass
class Lookup:
    """Where an issue's message is looked for: the field's message path, with [] for
    items and * for an open object's values, the schema messages around it, the
    field's title and an issue entry's own message."""

    mpath: list[str]
    scopes: list[Scope] = field(default_factory=list)
    title: str | None = None
    own: str | None = None


class Sources(NamedTuple):
    """What wording an instance and a form bring, for one validation."""

    form: Mapping[str, Mapping[str, Message]]
    app: Mapping[str, Message]
    info: MessageInfo


SEPARATOR = "\x1f"


def form_messages(messages: Mapping[str, Any] | None) -> dict[str, dict[str, Message]]:
    """A form's messages as they are looked up, by the message path of the field. They take the shape of a
    schema's messages: a key that holds a message is an issue code, and one that holds a map is a field path,
    read as field reads one, so "address.city" written out and {"address": {"city": ...}} nested word the
    same field, and an item is [] at any index."""
    by_path: dict[str, dict[str, Message]] = {}

    def walk(prefix: list[str], level: Mapping[str, Any], depth: int) -> None:
        for key, value in level.items():
            if isinstance(value, Mapping):
                if depth < _MAX_FORM_DEPTH:
                    walk([*prefix, *message_path(key)], value, depth + 1)
            elif _is_message(value):
                by_path.setdefault(SEPARATOR.join(prefix), {})[key] = value

    walk([], messages or {}, 0)
    return by_path


# How deep a form's messages nest, so one that holds itself ends.
_MAX_FORM_DEPTH = 64


def _navigate(messages: Mapping[str, Any], steps: Sequence[str], start: int) -> Mapping[str, Any] | None:
    node: Any = messages
    for step in steps[start:]:
        if not isinstance(node, dict):
            return None
        node = node.get(step)
    return node if isinstance(node, dict) else None


def format_param(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(format_param(item) for item in value)
    if isinstance(value, str):
        return value
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if is_number(value):
        return number_text(value)
    return stringify(value)


_PLACEHOLDER = re.compile(r"\{\{|\}\}|\{([^{}]*)\}")


def fill_template(template: str, params: Mapping[str, Any]) -> str:
    """Fills {name} from params. Lists are joined with commas, and {{ and }} write braces."""

    def replace(match: re.Match[str]) -> str:
        text = match.group(0)
        if text == "{{":
            return "{"
        if text == "}}":
            return "}"
        name = match.group(1)
        # A name the params lack fills nothing, as undefined does in JavaScript.
        return format_param(params[name]) if name in params else ""

    return _PLACEHOLDER.sub(replace, template)


def _is_message(message: Any) -> TypeGuard[Message]:
    """Whether a message is text or a function, anything else being passed over."""
    return isinstance(message, str) or callable(message)


def _apply(message: Message, params: Mapping[str, Any], info: MessageInfo) -> str | None:
    """What a message says, or None for a function that answers no text, which the next message then words."""
    if isinstance(message, str):
        return fill_template(message, params)
    said = message(params, info)
    return said if isinstance(said, str) else None


_TYPE_NAMES = {
    "string": "a string", "integer": "an integer", "number": "a number", "boolean": "a boolean",
    "object": "an object", "array": "an array", "primitive": "a string, number, boolean or null",
}

_FORMATS = {
    "date": "a date such as 2026-01-31",
    "date-time": "a timestamp such as 2026-01-31T09:00:00Z",
    "semver": "a version such as 1.2.3",
}

# What a value of each type is to someone filling in a form.
_KINDS = {"string": "text", "integer": "a whole number", "number": "a number", "boolean": "yes or no"}


def _subject(path: Sequence[Any]) -> str:
    return "Value" if not path else "Value at " + json.dumps(".".join(str(part) for part in path), ensure_ascii=False)


def _param(params: Mapping[str, Any], name: str) -> str:
    return format_param(params[name]) if name in params else "undefined"


def _characters(count: Any) -> str:
    return "character" if is_number(count) and count == 1 else "characters"


def _items(count: Any) -> str:
    return "item" if is_number(count) and count == 1 else "items"


def _choices(params: Mapping[str, Any]) -> str | None:
    """The choices an enum names, or None for none, as for an option source or a list read from a table with no
    entry: their titles when every one has one, since those are what a person picks from."""
    listed = params["titles"] if params.get("titles") is not None else params.get("options")
    if not isinstance(listed, list) or not listed:
        return None
    return ", ".join(option if isinstance(option, str) else stringify(option) for option in listed)


def _titled_message(title: str, code: str, params: Mapping[str, Any]) -> str | None:
    """The default wording for a field that has a title: what is wrong, in the words of the form it is in.
    What was found stays in the issue's params, since whoever typed it can see it."""
    if code == "type":
        kind = _KINDS.get(params["type"]) if isinstance(params.get("type"), str) else None
        return f"{title} must be {kind}." if kind else f"{title} is not valid."
    if code == "const":
        # A box that has to be ticked.
        return f"{title} is required." if params.get("const") is True else f"{title} must be {_param(params, 'const')}."
    if code == "enum":
        choices = _choices(params)
        return f"{title} must be one of {choices}." if choices else f"{title} is not one of its choices."
    if code == "minimum":
        return f"{title} must be at least {_param(params, 'minimum')}."
    if code == "maximum":
        return f"{title} must be at most {_param(params, 'maximum')}."
    if code == "exclusiveMinimum":
        return f"{title} must be more than {_param(params, 'exclusiveMinimum')}."
    if code == "exclusiveMaximum":
        return f"{title} must be less than {_param(params, 'exclusiveMaximum')}."
    if code == "multipleOf":
        return f"{title} must be a multiple of {_param(params, 'multipleOf')}."
    if code == "minLength":
        return f"{title} must be at least {_param(params, 'minLength')} {_characters(params.get('minLength'))} long."
    if code == "maxLength":
        return f"{title} must be at most {_param(params, 'maxLength')} {_characters(params.get('maxLength'))} long."
    if code == "pattern":
        return f"{title} is not in the expected format."
    if code == "format":
        return f"{title} must be {_FORMATS.get(params.get('format'), 'undefined')}."  # type: ignore[arg-type]
    if code == "minItems":
        return f"{title} must have at least {_param(params, 'minItems')} {_items(params.get('minItems'))}."
    if code == "maxItems":
        return f"{title} must have at most {_param(params, 'maxItems')} {_items(params.get('maxItems'))}."
    if code == "uniqueItems":
        return f"{title} must not have the same item twice."
    if code == "required":
        return f"{title} is required."
    if code in ("oneOf", "refine"):
        return f"{title} is not valid."
    if code == "refineError":
        return f"{title} could not be checked."
    return None


def default_message(code: str, params: Mapping[str, Any], path: Sequence[Any], mpath: Sequence[str] = ()) -> str:
    """The default wording of each issue: a titled field's own, or else lint's English, which names the path and
    what was found for whoever wrote the code."""
    # A schema's own title names the whole form, not a field in it.
    title = params.get("title")
    if mpath and isinstance(title, str):
        titled = _titled_message(title, code, params)
        if titled is not None:
            return titled
    at = _subject(path)
    if code == "type":
        kind = params.get("type")
        name = _TYPE_NAMES.get(kind, format_param(kind)) if isinstance(kind, str) else format_param(kind)
        return f"{at} must be {name} (got {_param(params, 'received')})."
    if code == "const":
        return f"{at} must equal {stringify(params.get('const'))}."
    if code == "enum":
        choices = _choices(params)
        return f"{at} must be one of {choices}." if choices else f"{at} is not one of its choices."
    if code == "minimum":
        return f"{at} must be at least {_param(params, 'minimum')} (got {_param(params, 'value')})."
    if code == "maximum":
        return f"{at} must be at most {_param(params, 'maximum')} (got {_param(params, 'value')})."
    if code == "exclusiveMinimum":
        return f"{at} must be more than {_param(params, 'exclusiveMinimum')} (got {_param(params, 'value')})."
    if code == "exclusiveMaximum":
        return f"{at} must be less than {_param(params, 'exclusiveMaximum')} (got {_param(params, 'value')})."
    if code == "multipleOf":
        return f"{at} must be a multiple of {_param(params, 'multipleOf')} (got {_param(params, 'value')})."
    if code == "minLength":
        return (f"{at} must be at least {_param(params, 'minLength')} {_characters(params.get('minLength'))} long "
                f"(got {_param(params, 'length')}).")
    if code == "maxLength":
        return (f"{at} must be at most {_param(params, 'maxLength')} {_characters(params.get('maxLength'))} long "
                f"(got {_param(params, 'length')}).")
    if code == "pattern":
        return f"{at} does not match the expected pattern."
    if code == "format":
        return f"{at} must be {_FORMATS.get(params.get('format'), 'undefined')}."  # type: ignore[arg-type]
    if code == "minItems":
        return f"{at} must have at least {_param(params, 'minItems')} {_items(params.get('minItems'))} (got {_param(params, 'count')})."
    if code == "maxItems":
        return f"{at} must have at most {_param(params, 'maxItems')} {_items(params.get('maxItems'))} (got {_param(params, 'count')})."
    if code == "uniqueItems":
        return f"{at} must not repeat items (item {_param(params, 'index')} repeats an earlier one)."
    if code == "required":
        return f"{at} is required."
    if code == "additionalProperties":
        return f"{at} is not allowed."
    if code == "oneOf":
        if params.get("matches") == 0:
            return f"{at} does not match any of the allowed shapes."
        return f"{at} must match exactly one of the allowed shapes (matched {_param(params, 'matches')})."
    if code == "refine":
        return f"{at} is not valid."
    if code == "refineError":
        return f"{at} could not be checked."
    if code == "schemaNotFound":
        if params.get("field"):
            return f"Field {stringify(params['field'])} was not found in schema {stringify(params.get('schema'))}."
        return f"Schema {stringify(params.get('schema'))} was not found."
    return f"{at} is not valid."


_LIST_PLACEHOLDER = re.compile(r"\{(options|titles)\}")


def _fits(message: Any, listless: bool) -> bool:
    return not listless or not isinstance(message, str) or not _LIST_PLACEHOLDER.search(message)


def choose_message(code: str, params: Mapping[str, Any], path: Sequence[Any], lookup: Lookup,
                   sources: Sources, own_message: str | None = None) -> str:
    """The message an issue carries, the first of: a check's own message, the form's
    for the field, the schema's from the outside in, an issue entry's own, the
    application's for the code, and the default. A message is for the field it
    names, never for fields inside it."""
    if own_message is not None:
        return fill_template(own_message, params)
    # An option source's enum names no list, so a wording that fills one in is passed over.
    listless = code == "enum" and "options" not in params and "titles" not in params
    # Joined only for a form that has messages.
    form = sources.form.get(SEPARATOR.join(lookup.mpath), {}).get(code) if sources.form else None
    if _is_message(form) and _fits(form, listless):
        said = _apply(form, params, sources.info)
        if said is not None:
            return said
    for scope in lookup.scopes:
        if scope.base > len(lookup.mpath):
            continue
        messages = _navigate(scope.messages, lookup.mpath, scope.base)
        template = messages.get(code) if messages else None
        if isinstance(template, str) and _fits(template, listless):
            return fill_template(template, params)
    if lookup.own is not None and _fits(lookup.own, listless):
        return fill_template(lookup.own, params)
    app = sources.app.get(code)
    if _is_message(app) and _fits(app, listless):
        said = _apply(app, params, sources.info)
        if said is not None:
            return said
    return default_message(code, params, path, lookup.mpath)
