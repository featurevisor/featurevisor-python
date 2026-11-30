from __future__ import annotations

from datetime import date
from typing import Any

from .dependencies import add_datafile_dependency_changes, create_datafile_dependency_index
from .evaluation_data_provider import _InstanceEvaluationDataProvider

# How deep two context values are compared. A value nested deeper, such as one
# that contains itself, counts as changed.
_ATTRIBUTE_VALUE_DEPTH = 64


def get_changed_context_keys(previous: dict[str, Any], next_context: dict[str, Any], incoming: dict[str, Any] | None = None) -> list[str]:
    """The top level keys whose values differ between two contexts, compared by
    value. A merge can change only the keys it carries, given as ``incoming``,
    and a replace any key of either context. None is a value, so a key set to
    None where it was absent has changed."""
    if previous is next_context or previous is incoming:
        # The stored context given back may have been changed in place, so
        # every key in it may have changed.
        return list(previous) + [key for key in next_context if key not in previous]
    if incoming is not None:
        return [
            key for key in incoming
            if key not in previous or not _same_attribute_value(previous[key], next_context[key], 0)
        ]
    keys = [
        key for key, value in previous.items()
        if key not in next_context or not _same_attribute_value(value, next_context[key], 0)
    ]
    return keys + [key for key in next_context if key not in previous]


def _same_attribute_value(before: Any, after: Any, depth: int) -> bool:
    """Whether an attribute keeps its value. Numbers compare by numeric value,
    though a bool is never a number, dicts key by key and lists item by item.
    A dict or list given again as the same object counts as changed, since it
    may have been changed in place."""
    if before is after:
        return not isinstance(before, (dict, list))
    if depth > _ATTRIBUTE_VALUE_DEPTH:
        return False
    if isinstance(before, bool) or isinstance(after, bool):
        return isinstance(before, bool) and isinstance(after, bool) and before == after
    if isinstance(before, (int, float)) and isinstance(after, (int, float)):
        return before == after
    if isinstance(before, dict):
        return (
            isinstance(after, dict)
            and len(before) == len(after)
            and all(key in after and _same_attribute_value(value, after[key], depth + 1) for key, value in before.items())
        )
    if isinstance(before, (list, tuple)):
        return (
            isinstance(after, (list, tuple))
            and len(before) == len(after)
            and all(_same_attribute_value(item, other, depth + 1) for item, other in zip(before, after))
        )
    if isinstance(before, (str, date)) or before is None:
        return type(before) is type(after) and before == after
    try:
        return bool(before == after)
    except Exception:
        return False


def get_params_for_sticky_features_set_event(previous_sticky_features: dict | None = None, new_sticky_features: dict | None = None, replace: bool = False) -> dict:
    previous_sticky_features = previous_sticky_features or {}
    new_sticky_features = new_sticky_features or {}
    all_keys = list(previous_sticky_features.keys()) + list(new_sticky_features.keys())
    features = []
    for key in all_keys:
        if key not in features:
            features.append(key)
    return {"features": features, "replaced": replace}


def get_params_for_sticky_variables_set_event(previous: dict | None = None, new: dict | None = None, replace: bool = False) -> dict:
    keys = list((previous or {}).keys()) + list((new or {}).keys())
    return {"variables": list(dict.fromkeys(keys)), "replaced": replace}


def get_params_for_datafile_set_event(previous_datafile: _InstanceEvaluationDataProvider, new_datafile: _InstanceEvaluationDataProvider, replace: bool = False, incoming: dict | None = None) -> dict:
    previous_revision = previous_datafile.get_revision()
    previous_feature_keys = previous_datafile.get_feature_keys()
    new_revision = new_datafile.get_revision()
    new_feature_keys = new_datafile.get_feature_keys()
    # An empty instance already announces every new feature and variable.
    # The first actual update pays the initial graph extraction.
    if not previous_feature_keys and not previous_datafile.variables and not previous_datafile.segments:
        return {
            "revision": new_revision,
            "previousRevision": previous_revision,
            "revisionChanged": previous_revision != new_revision,
            "features": new_feature_keys,
            "variables": new_datafile.get_variable_keys(),
            "segments": new_datafile.get_segment_keys(),
            "replaced": replace,
        }
    removed_features = [key for key in previous_feature_keys if key not in new_datafile.features]
    changed_features = [
        key
        for key in previous_feature_keys
        if key in new_datafile.features
        and (
            not (previous_datafile.features.get(key) or {}).get("hash")
            or not (new_datafile.features.get(key) or {}).get("hash")
            or (previous_datafile.features.get(key) or {}).get("hash") != (new_datafile.features.get(key) or {}).get("hash")
        )
    ]
    added_features = [key for key in new_feature_keys if key not in previous_datafile.features]
    features = list(dict.fromkeys(removed_features + changed_features + added_features))
    previous_variable_keys = previous_datafile.get_variable_keys()
    new_variable_keys = new_datafile.get_variable_keys()
    variables = [
        key for key in dict.fromkeys(previous_variable_keys + new_variable_keys)
        if _entity_changed(previous_datafile.variables.get(key), new_datafile.variables.get(key))
    ]
    segment_keys = dict.fromkeys(previous_datafile.get_segment_keys() + new_datafile.get_segment_keys())
    changed_segments = [
        key for key in segment_keys
        if previous_datafile.segments.get(key) is not new_datafile.segments.get(key)
        and previous_datafile.segments.get(key) != new_datafile.segments.get(key)
    ]

    index = previous_datafile.dependency_index
    if index is None:
        index = create_datafile_dependency_index(previous_datafile.get_datafile())
    next_datafile = new_datafile.get_datafile()
    if replace or incoming is None:
        incoming = {name: dict.fromkeys(list(getattr(previous_datafile, name)) + list(next_datafile[name]))
                    for name in ("segments", "features", "variables")}
    # Preserve graph generation order rather than inventing union paths.
    add_datafile_dependency_changes(features, variables, changed_segments, index)
    index.update(next_datafile, incoming, previous_datafile.get_datafile())
    if replace:
        index.reorder(next_datafile)
    add_datafile_dependency_changes(features, variables, changed_segments, index)
    new_datafile.dependency_index = index
    return {
        "revision": new_revision,
        "previousRevision": previous_revision,
        "revisionChanged": previous_revision != new_revision,
        "features": features,
        "variables": variables,
        # The dependency changes add features and variables only, so these are the changed definitions.
        "segments": changed_segments,
        "replaced": replace,
    }


def _entity_changed(previous, current) -> bool:
    if previous is None or current is None:
        return True
    return not previous.get("hash") or not current.get("hash") or previous.get("hash") != current.get("hash")


def get_changed_sections(previous_datafile, new_datafile) -> dict[str, list[str]]:
    """The changed entries of every section in either datafile, by hash: added,
    changed or, on replace, removed. The first datafile reports every entry."""
    names = [name for name, value in previous_datafile.sections.items() if isinstance(value, dict)]
    names += [name for name, value in new_datafile.sections.items() if isinstance(value, dict) and name not in names]
    sections: dict[str, list[str]] = {}
    for name in names:
        before = previous_datafile.get_section(name) or {}
        after = new_datafile.get_section(name) or {}
        if not before:
            sections[name] = list(after.keys())
            continue
        keys = [
            key for key, entry in before.items()
            if key not in after
            or not isinstance(entry, dict) or not entry.get("hash")
            or not isinstance(after[key], dict) or not after[key].get("hash")
            or entry.get("hash") != after[key].get("hash")
        ]
        keys += [key for key in after if key not in before]
        sections[name] = keys
    return sections
