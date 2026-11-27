"""Schema patterns, written for JavaScript's RegExp with the u flag, compiled to mean the same in Python's re.

Both read code points, so ^.$ takes an emoji in each. Patterns compile with
re.ASCII, so \\w, \\d and \\b keep to ASCII as in JavaScript. Without the
rewrites, Python's $ matches before a final line break, its \\s takes U+001C to
U+001F and misses the BOM, and its . takes \\r, U+2028 and U+2029. What the u
flag rejects, such as an escaped letter without a meaning or a lone brace, does
not compile here either, so it fails every value as it does in JavaScript.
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
    translated = translate(source)
    try:
        compiled: re.Pattern[str] | None = None if translated is None else re.compile(translated, re.ASCII)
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


_HEX = "0123456789abcdefABCDEF"
# Characters the u flag lets an escape name as themselves, besides - in a class.
_SYNTAX = "^$\\.*+?()[]{}|/"
_NO_ATOM, _CHARACTER, _CLASS_ESCAPE = 0, 1, 2


def translate(source: str) -> str | None:
    """JavaScript's pattern in Python's syntax, or None for one the u flag rejects."""
    out: list[str] = []
    in_class = False
    # The class's last item, which a dash can make the low end of a range, and whether one waits for its high end.
    last_atom = _NO_ATOM
    range_pending = False
    index = 0
    length = len(source)

    def class_item(atom: int) -> bool:
        nonlocal last_atom, range_pending
        if not in_class:
            return True
        if range_pending:
            # The u flag lets no class, such as \\d, bound a range.
            if atom == _CLASS_ESCAPE or last_atom == _CLASS_ESCAPE:
                return False
            last_atom = _NO_ATOM
            range_pending = False
        else:
            last_atom = atom
        return True

    while index < length:
        current = source[index]
        if current == "\\":
            if index + 1 >= length:
                return None
            code = source[index + 1]
            index += 2
            if not class_item(_CLASS_ESCAPE if code in "dDwWsS" else _CHARACTER):
                return None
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
                if in_class:
                    return None
                out.append("\\B")
            elif code in "nrtf":
                out.append("\\" + code)
            elif code == "u":
                hexadecimal = source[index:index + 4]
                if len(hexadecimal) == 4 and all(c in _HEX for c in hexadecimal):
                    out.append("\\u" + hexadecimal)
                    index += 4
                elif index < length and source[index] == "{":
                    end = source.find("}", index + 1)
                    digits = source[index + 1:end] if end != -1 else ""
                    if not digits or not all(c in _HEX for c in digits) or int(digits, 16) > 0x10FFFF:
                        return None
                    out.append(f"\\U{int(digits, 16):08x}")
                    index = end + 1
                else:
                    return None
            elif code == "x":
                hexadecimal = source[index:index + 2]
                if len(hexadecimal) != 2 or not all(c in _HEX for c in hexadecimal):
                    return None
                out.append("\\x" + hexadecimal)
                index += 2
            elif code == "c":
                letter = source[index] if index < length else ""
                if not (letter.isascii() and letter.isalpha()):
                    return None
                out.append(f"\\x{ord(letter) % 32:02x}")
                index += 1
            elif code == "0":
                if index < length and source[index] in "0123456789":
                    return None
                out.append("\\x00")
            elif code in "123456789":
                # A back reference, which lint refuses in delivered schemas.
                out.append("\\" + code)
            elif code in _SYNTAX or (in_class and code == "-"):
                out.append(re.escape(code))
            else:
                # The u flag rejects an escape without a meaning, such as \\a or \\- outside a class.
                return None
            continue
        if in_class:
            if current == "]":
                in_class = False
                out.append("]")
                index += 1
                continue
            if current == "-" and last_atom != _NO_ATOM and not range_pending and index + 1 < length \
                    and source[index + 1] != "]":
                range_pending = True
            elif not class_item(_CHARACTER):
                return None
            if current in "[&~|" or (current == "-" and index + 1 < length and source[index + 1] == "-"):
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
            last_atom = _NO_ATOM
            range_pending = False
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
                return None
            out.append(source[index:end + 1])
            index = end
        elif current in "}]":
            return None
        else:
            out.append(current)
        index += 1
    return "".join(out)
