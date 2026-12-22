"""Field paths as form libraries write them: address.city, items.0.name, items[].name, labels.*."""

from __future__ import annotations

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


def format_steps(steps: Sequence[Step]) -> str:
    """A handle's path, such as items[].name."""
    return ".".join(step.part for step in steps).replace(".[]", "[]")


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
