"""Conditions this SDK can read.

A comparison of a kind, with an operator, or with a key it does not know was
written for a newer release. Matching it anyway would answer without that part,
and "not" around such an answer would match everyone, so its whole conditions
block does not match instead, as conditions that fail to parse do.

Only shapes a newer release could write count. Segment keys, "*" and values
that are not objects keep the answers they have always had. Where a construct
is named for a diagnostic, keys are taken in sorted order, so the text does not
depend on the order a mapping was built in.
"""

from __future__ import annotations

from typing import Any, Mapping

# Every operator the condition engine compares.
OPERATORS = frozenset((
    "equals", "notEquals", "exists", "notExists", "isNull", "notNull", "empty", "notEmpty",
    "greaterThan", "greaterThanOrEquals", "lessThan", "lessThanOrEquals",
    "contains", "notContains", "startsWith", "endsWith",
    "semverEquals", "semverNotEquals", "semverGreaterThan", "semverGreaterThanOrEquals",
    "semverLessThan", "semverLessThanOrEquals", "before", "after",
    "includes", "notIncludes", "includesAny", "notIncludesAny", "matches", "notMatches", "in", "notIn",
))

# The keys each kind of comparison may have.
_ATTRIBUTE_KEYS = frozenset(("attribute", "operator", "value", "valueFrom", "regexFlags"))
_VARIABLE_KEYS = frozenset(("variable", "feature", "path", "operator", "value", "valueFrom", "regexFlags"))
_FEATURE_KEYS = frozenset(("feature", "enabled", "variation"))

# What valueFrom reads, with the keys each source takes.
_SOURCES = {
    "attribute": frozenset(("attribute",)),
    "variable": frozenset(("variable", "path")),
    "feature": frozenset(("feature", "variable", "path")),
}

# A package's reads, such as "input", take these beside their own key.
_READER_KEYS = frozenset(("operator", "value", "valueFrom", "regexFlags"))

_NONE: frozenset[str] = frozenset()
_GROUPS = ("and", "or", "not")
_GROUP_KEYS = frozenset(_GROUPS)
# Keys that make a leaf another kind before any reader is looked for.
_OTHER_KINDS = frozenset(("variable", "feature", *_GROUPS))
# {feature, variable} reads a feature's variable, so "feature" decides first.
_SOURCE_KINDS = ("feature", "attribute", "variable")


def _first_key(record: dict[str, Any], names: tuple[str, ...], readers: Mapping[str, Any] | None) -> str | None:
    """The first of names a record has, or else its first key, in sorted order, naming one of a package's readers."""
    for name in names:
        if name in record:
            return name
    found: str | None = None
    if readers:
        # A package has few readers, so walking them is cheaper than walking the record.
        for name in readers:
            if name in record and (found is None or name < found):
                found = name
    return found


def _unknown_key(record: dict[str, Any], known: frozenset[str], own: str | None = None) -> str | None:
    """The first key of a record, in sorted order, that known does not list, besides own."""
    found: str | None = None
    for key in record:
        if key != own and key not in known and (found is None or key < found):
            found = key
    return found


def _record_keys(record: dict[str, Any]) -> str:
    return ",".join(sorted(record))


def find_unsupported_condition(conditions: Any, readers: Mapping[str, Any] | None = None) -> str | None:
    """The first construct in conditions this SDK does not know, described for a
    diagnostic, or None when it knows them all. readers are the package reads a
    caller answers, such as "input"."""
    if isinstance(conditions, list):
        for item in conditions:
            if isinstance(item, dict):
                if "attribute" in item:
                    # An attribute compared with a value, the most common leaf, is known
                    # without a call when it has exactly those keys and a known operator,
                    # or, without valueFrom, when every key and its operator are known.
                    if len(item) == 3 and "operator" in item and "value" in item:
                        operator = item["operator"]
                        if type(operator) is str and operator in OPERATORS:
                            continue
                    elif "valueFrom" not in item and _ATTRIBUTE_KEYS.issuperset(item):
                        operator = item.get("operator")
                        if not isinstance(operator, str) or operator in OPERATORS:
                            continue
                elif len(item) == 1:
                    # A group with nothing beside it is checked as what it holds, here,
                    # without a call for the group itself.
                    (name,) = item
                    if name in _GROUP_KEYS:
                        found = find_unsupported_condition(item[name], readers)
                        if found is not None:
                            return found
                        continue
                elif (readers and len(item) == 3 and "operator" in item and "value" in item
                      and "operator" not in readers and "value" not in readers):
                    # A reader's leaf compared with a value, its key, an operator and a
                    # value, is known without a call when its operator is. Its third key
                    # is the reader's, unless no reader has it or it names another kind.
                    fits = False
                    for name in readers:
                        if name in item:
                            operator = item["operator"]
                            fits = name not in _OTHER_KINDS and type(operator) is str and operator in OPERATORS
                            break
                    if fits:
                        continue
            elif not isinstance(item, list):
                continue
            found = find_unsupported_condition(item, readers)
            if found is not None:
                return found
        return None
    if not isinstance(conditions, dict):
        return None
    # Comparisons first, as they are most of what conditions hold. Something beside
    # a group is unknown whichever is found first, only its description differs.
    own: str | None = None
    if "attribute" in conditions:
        known = _ATTRIBUTE_KEYS
    elif "variable" in conditions:
        known = _VARIABLE_KEYS
    elif "feature" in conditions:
        known = _FEATURE_KEYS
    else:
        for group in _GROUPS:
            if group in conditions:
                if len(conditions) > 1:
                    return f"key {_unknown_key(conditions, _NONE, group)}"
                return find_unsupported_condition(conditions[group], readers)
        own = _first_key(conditions, (), readers)
        if own is None:
            return f"comparison {_record_keys(conditions)}"
        known = _READER_KEYS
    if own is None:
        # The set compares every key in one call, and only a key it does not list is named.
        if not known.issuperset(conditions):
            other = _unknown_key(conditions, known)
            if other is not None:
                return f"key {other}"
    elif not (len(conditions) == 3 and "operator" in conditions and "value" in conditions
              and own != "operator" and own != "value"):
        # A reader's own key is not among the keys every reader takes, so the set cannot
        # list them all. Its usual leaf, the key, an operator and a value, holds nothing
        # else, and any other is walked.
        other = _unknown_key(conditions, known, own)
        if other is not None:
            return f"key {other}"
    operator = conditions.get("operator")
    if isinstance(operator, str) and operator not in OPERATORS:
        return f"operator {operator}"
    if "valueFrom" not in conditions:
        return None
    source = conditions["valueFrom"]
    read = source if isinstance(source, dict) else {}
    source_kind = _first_key(read, _SOURCE_KINDS, readers)
    if source_kind is None:
        return f"valueFrom {_record_keys(read)}"
    source_keys = _SOURCES.get(source_kind)
    # A source names what it reads in text, and a feature's source always names its variable.
    fits = (
        isinstance(read[source_kind], str)
        and (_unknown_key(read, source_keys) if source_keys is not None else _unknown_key(read, _NONE, source_kind)) is None
        and (source_kind != "feature" or isinstance(read.get("variable"), str))
    )
    return None if fits else f"valueFrom {_record_keys(read)}"


def unsupported_diagnostic(
    entity_type: str,
    entity_key: str | None,
    construct: str,
    featurevisor_version: str | None,
) -> dict[str, Any]:
    """The warning for conditions with a construct this SDK does not know."""
    details: dict[str, Any] = {"entityType": entity_type}
    # Left out when a package gives no key, rather than null.
    if entity_key is not None:
        details["entityKey"] = entity_key
    details["construct"] = construct
    if featurevisor_version is not None:
        details["featurevisorVersion"] = featurevisor_version
    return {
        "level": "warn",
        "code": "condition_unsupported",
        "message": f"Conditions with {construct} are newer than this SDK, so they do not match",
        "details": details,
    }
