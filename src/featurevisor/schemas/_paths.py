"""Field paths as form libraries write them: address.city, items.0.name, items[].name, labels.*."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Sequence

_INDEX = re.compile(r"(0|[1-9][0-9]{0,8})")


@dataclass(frozen=True)
class Step:
    """One step of a field path: an object key, an array index, every item ([]), or every value of an open object (*)."""

    kind: str
    key: str = ""
    index: int = -1

    @property
    def part(self) -> str:
        if self.kind == "key":
            return self.key
        if self.kind == "index":
            return str(self.index)
        return "[]" if self.kind == "items" else "*"


ITEMS = Step("items")
VALUES = Step("values")


def _step(text: str, key: str | None = None) -> Step:
    """What a piece of a path is: every value, an index or a key, which is the text unless given."""
    if text == "*":
        return VALUES
    if _INDEX.fullmatch(text):
        return Step("index", index=int(text))
    return Step("key", key=text if key is None else key)


def _unquoted(text: str) -> str:
    """Text without one quote at each end, and no more, as JavaScript's replace of /^["']|["']$/ does."""
    if text[:1] in ('"', "'"):
        text = text[1:]
    if text[-1:] in ('"', "'"):
        text = text[:-1]
    return text


def reads_as_key(key: str) -> bool:
    """Whether parse_path reads a key as itself, so field(key) and an object's own field are the same handle."""
    return key != "" and not any(character in key for character in ".[]") and _step(key).kind == "key"


def _read_quoted(path: str, start: int) -> tuple[str, int] | None:
    """The text of a key quoted in brackets, from the quote at start, and where the bracket after it closes, or
    None where no bracket follows the closing quote. A backslash escapes the next character, and double quotes
    read as JSON reads them."""
    quote = path[start]
    index = start + 1
    while index < len(path):
        character = path[index]
        if character == "\\":
            index += 2
            continue
        if character != quote:
            index += 1
            continue
        if path[index + 1:index + 2] != "]":
            return None
        inside = path[start + 1:index]
        key = re.sub(r"\\(.)", r"\1", inside)
        if quote == '"':
            try:
                key = json.loads(f'"{inside}"')
            except ValueError:
                pass
        return key, index + 1
    return None


def parse_path(path: str) -> list[Step]:
    """A number after a dot or in brackets is an index, so items.0 and items[0] are the same."""
    steps: list[Step] = []
    key = ""
    index = 0
    while index < len(path):
        character = path[index]
        if character == ".":
            if key:
                steps.append(_step(key))
            key = ""
            index += 1
        elif character == "[":
            if key:
                steps.append(_step(key))
            key = ""
            quoted = _read_quoted(path, index + 1) if path[index + 1:index + 2] in ('"', "'") else None
            if quoted is not None:
                steps.append(Step("key", key=quoted[0]))
                index = quoted[1] + 1
                continue
            end = path.find("]", index)
            inside = path[index + 1:] if end == -1 else path[index + 1:end]
            # Classified before the quotes come off, so ["0"] stays the key 0.
            steps.append(ITEMS if inside == "" else _step(inside, _unquoted(inside)))
            index = len(path) if end == -1 else end + 1
        else:
            key += character
            index += 1
    if key:
        steps.append(_step(key))
    return steps


def quoted_key(key: str) -> str:
    """A key in brackets, quoted as JSON quotes text, for a key parse_path would read otherwise: one with a dot,
    a bracket or nothing in it, *, or digits that read as an index."""
    return f"[{json.dumps(key, ensure_ascii=False)}]"


def join_key(at: str, key: str) -> str:
    """A path with a key after it: by a dot, or quoted in brackets where a path would read the key otherwise."""
    if not reads_as_key(key):
        return at + quoted_key(key)
    return key if at == "" else f"{at}.{key}"


def join_paths(at: str, path: str) -> str:
    """Two paths as one, the second written from where the first ends, which may start with a bracket."""
    if at == "" or path == "":
        return at + path
    return at + path if path[0] == "[" else f"{at}.{path}"


def format_steps(steps: Sequence[Step]) -> str:
    """A path as a handle writes it, the one writer of paths: keys by dots, each quoted in brackets where a path
    would read it otherwise, such as labels["member.joined"], indexes by dots, [] for every item and * for every
    value."""
    text = ""
    for step in steps:
        if step.kind == "key":
            text = join_key(text, step.key)
        elif step.kind == "index":
            text = str(step.index) if text == "" else f"{text}.{step.index}"
        elif step.kind == "items":
            text += "[]"
        else:
            text = "*" if text == "" else f"{text}.*"
    return text


def format_path(path: Sequence[Any]) -> str:
    """A path as a field name with dots, such as items.0.name, the names forms give their inputs: indexes by dots,
    and keys as format_steps writes them, quoted where a path would read them otherwise."""
    if len(path) == 1 and isinstance(path[0], str) and reads_as_key(path[0]):
        return path[0]
    text = ""
    for part in path:
        if isinstance(part, int) and not isinstance(part, bool):
            text = str(part) if text == "" else f"{text}.{part}"
        else:
            text = join_key(text, str(part))
    return text


def message_path(field: str) -> list[str]:
    """A field's message path: keys, [] for items and * for an open object's values."""
    return [step.key if step.kind == "key" else "*" if step.kind == "values" else "[]" for step in parse_path(field)]


def is_at_or_inside(inner: Sequence[Any], outer: Sequence[Any]) -> bool:
    return len(inner) >= len(outer) and all(str(a) == str(b) for a, b in zip(inner, outer))


def matches_steps(path: Sequence[Any], steps: Sequence[Step]) -> bool:
    """Whether a concrete path matches a path with [] and * steps, at or inside it."""
    if len(path) < len(steps):
        return False
    for part, step in zip(path, steps):
        if step.kind == "index" and str(part) != str(step.index):
            return False
        if step.kind == "key" and str(part) != step.key:
            return False
    return True


def steps_of(path: Sequence[Any]) -> list[Step]:
    return [Step("index", index=part) if isinstance(part, int) else Step("key", key=str(part)) for part in path]


def same_step(step: Step, other: Step | None) -> bool:
    """Whether two steps are the same: the same key, the same index, or [] with [] (or * with *)."""
    return (other is not None and step.kind == other.kind and (step.kind != "key" or step.key == other.key)
            and (step.kind != "index" or step.index == other.index))


def starts_with(steps: Sequence[Step], start: Sequence[Step]) -> bool:
    """Whether steps start with the given ones, each the same."""
    return all(same_step(step, steps[at] if at < len(steps) else None) for at, step in enumerate(start))


# The most steps of a path a form name or a field can place a value by, twice what a value can nest through
# references, so a name a request makes up costs nothing and never runs the stack out.
MAX_PATH_STEPS = 256


class PathTree:
    """Concrete paths, for asking whether any is at or inside a place without comparing each with each."""

    __slots__ = ("_root", "_any")

    def __init__(self) -> None:
        self._root: dict[str, Any] = {}
        self._any = False

    def add(self, path: Sequence[Any]) -> None:
        part = self._root
        self._any = True
        for step in path:
            part = part.setdefault(str(step), {})

    def reaches(self, path: Sequence[Any]) -> bool:
        """Whether a path added is path, or one inside it."""
        part: dict[str, Any] | None = self._root
        for step in path:
            part = part.get(str(step))  # type: ignore[union-attr]
            if part is None:
                return False
        return self._any
