"""Schema patterns, written for JavaScript's RegExp without flags, compiled to mean the same in Python's re.

Patterns compile with re.ASCII, so \\w, \\d and \\b keep to ASCII as in
JavaScript. Without the rewrites, Python's $ matches before a final line break,
its \\s takes U+001C to U+001F and misses the BOM, its . takes \\r, U+2028 and
U+2029, and it refuses unknown letter escapes such as \\p, which JavaScript reads
as the letter.

One difference stays: JavaScript without flags reads a string in UTF-16 units,
so ^.$ refuses an emoji there and accepts it here.
"""

from __future__ import annotations

import re
import threading

_SPACES = "\\t\\n\\x0b\\f\\r \\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff"
_NOT_SPACES = ("\\x00-\\x08\\x0e-\\x1f\\x21-\\x9f\\xa1-\\u167f\\u1681-\\u1fff\\u200b-\\u2027\\u202a-\\u202e"
               "\\u2030-\\u205e\\u2060-\\u2fff\\u3001-\\ufefe\\uff00-\\U0010ffff")
_NOT_DIGITS = "\\x00-\\x2f\\x3a-\\U0010ffff"
_NOT_WORD = "\\x00-\\x2f\\x3a-\\x40\\x5b-\\x5e\\x60\\x7b-\\U0010ffff"

_lock = threading.Lock()
_cache: dict[str, re.Pattern[str] | None] = {}


def compile_pattern(source: str) -> re.Pattern[str] | None:
    """The pattern compiled, or None when Python cannot compile it."""
    with _lock:
        if source in _cache:
            return _cache[source]
    try:
        compiled: re.Pattern[str] | None = re.compile(translate(source), re.ASCII)
    except (re.error, OverflowError, ValueError):
        compiled = None
    with _lock:
        if len(_cache) < 4096:
            _cache[source] = compiled
    return compiled


def _quantifier_end(source: str, start: int) -> int:
    index = start + 1
    digits = 0
    while index < len(source) and source[index].isascii() and source[index].isdigit():
        index += 1
        digits += 1
    if digits == 0 or index >= len(source):
        return -1
    if source[index] == "}":
        return index
    if source[index] != ",":
        return -1
    index += 1
    while index < len(source) and source[index].isascii() and source[index].isdigit():
        index += 1
    return index if index < len(source) and source[index] == "}" else -1


def translate(source: str) -> str:
    """JavaScript's pattern in Python's syntax."""
    out: list[str] = []
    in_class = False
    index = 0
    length = len(source)
    while index < length:
        current = source[index]
        if current == "\\" and index + 1 < length:
            code = source[index + 1]
            index += 2
            if code == "d":
                out.append("0-9" if in_class else "[0-9]")
            elif code == "D":
                out.append(_NOT_DIGITS if in_class else "[^0-9]")
            elif code == "w":
                out.append("A-Za-z0-9_" if in_class else "[A-Za-z0-9_]")
            elif code == "W":
                out.append(_NOT_WORD if in_class else "[^A-Za-z0-9_]")
            elif code == "s":
                out.append(_SPACES if in_class else f"[{_SPACES}]")
            elif code == "S":
                out.append(_NOT_SPACES if in_class else f"[^{_SPACES}]")
            elif code == "v":
                out.append("\\x0b")
            elif code == "b":
                out.append("\\x08" if in_class else "\\b")
            elif code == "B":
                out.append("B" if in_class else "\\B")
            elif code in "nrtf":
                out.append("\\" + code)
            elif code == "u":
                hexadecimal = source[index:index + 4]
                if len(hexadecimal) == 4 and all(c in "0123456789abcdefABCDEF" for c in hexadecimal):
                    out.append("\\u" + hexadecimal)
                    index += 4
                else:
                    out.append("u")
            elif code == "x":
                hexadecimal = source[index:index + 2]
                if len(hexadecimal) == 2 and all(c in "0123456789abcdefABCDEF" for c in hexadecimal):
                    out.append("\\x" + hexadecimal)
                    index += 2
                else:
                    out.append("x")
            elif code == "c":
                letter = source[index] if index < length else ""
                if letter.isascii() and letter.isalpha():
                    out.append(f"\\x{ord(letter) % 32:02x}")
                    index += 1
                else:
                    out.append("\\\\c")
            elif code == "0":
                out.append("\\x00")
            elif code.isdigit():
                # A back reference, which lint refuses in delivered schemas.
                out.append("\\" + code)
            elif code.isalpha():
                # Without flags JavaScript reads an unknown escape, such as \p, as the letter.
                out.append(code)
            else:
                out.append(re.escape(code))
            continue
        if in_class:
            if current == "]":
                in_class = False
                out.append("]")
            elif current in "[&~|" or (current == "-" and index + 1 < length and source[index + 1] == "-"):
                # Python warns of set operations on these, where JavaScript reads the characters.
                out.append("\\" + current)
            else:
                out.append(current)
            index += 1
            continue
        if current == "[":
            if source.startswith("[^]", index):
                # Any character, as JavaScript reads an empty negated class.
                out.append("[\\x00-\\U0010ffff]")
                index += 3
                continue
            if source.startswith("[]", index):
                # Nothing, as JavaScript reads an empty class.
                out.append("(?!)")
                index += 2
                continue
            in_class = True
            out.append("[")
            if index + 1 < length and source[index + 1] == "^":
                out.append("^")
                index += 1
        elif current == ".":
            out.append("[^\\n\\r\\u2028\\u2029]")
        elif current == "$":
            out.append("\\Z")
        elif current == "{":
            end = _quantifier_end(source, index)
            if end == -1:
                out.append("\\{")
            else:
                out.append(source[index:end + 1])
                index = end
        elif current == "}":
            out.append("\\}")
        else:
            out.append(current)
        index += 1
    return "".join(out)
