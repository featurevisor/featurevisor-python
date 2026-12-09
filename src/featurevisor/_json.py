from __future__ import annotations

import json
from typing import Any


def _reject_non_finite_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON numeric constant: {value}")


# One decoder for every call, as json.loads keeps its default one. json.loads builds
# a new decoder whenever it is given an option, which cost about a microsecond for
# each conditions text read the first time.
_STRICT_DECODER = json.JSONDecoder(parse_constant=_reject_non_finite_constant)


def strict_json_loads(source: str) -> Any:
    """Decode standards compliant JSON without Python's NaN and Infinity extensions."""
    # json.loads alone takes bytes and names a leading byte order mark, so anything
    # else goes through it, with the same answers and errors as before.
    if type(source) is str and not source.startswith("﻿"):
        return _STRICT_DECODER.decode(source)
    return json.loads(source, parse_constant=_reject_non_finite_constant)
