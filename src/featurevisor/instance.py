from __future__ import annotations

import uuid
from threading import Lock
from typing import Any, cast

from .child import FeaturevisorChildInstance
from ._evaluation_session import DependencySnapshot, EvaluationSession, RequirementInputError, dependency_of, refresh_evaluation_state
from .evaluation_data_provider import _InstanceEvaluationDataProvider
from .emitter import Emitter
from .evaluate import EvaluationReason, evaluate_with_modules, with_default
from .events import get_changed_context_keys, get_params_for_datafile_set_event, get_params_for_sticky_features_set_event, get_params_for_sticky_variables_set_event
from .helpers import get_value_by_type
from ._json import strict_json_loads
from .conditions import (
    is_conditions_text,
    MISSING, get_value_from_context, _reads_are_matched, _reads_attribute, value_is_matched,
    _value_or_nothing_is_matched, _strict_equal,
)
from .evaluation_data_provider import DATAFILE_KEYS
from .events import get_changed_sections
from .normalize import normalize_datafile, InvalidConditions, ConditionsParseFailure
from .diagnostics import (DEFAULT_LOG_LEVEL, LOG_LEVELS, _LOG_LEVEL_INDEX, _EvaluationDiagnostics, should_report,
                          write_diagnostic_to_console)
from .mutations import _array_index, apply_variable_operations
from .modules import FeaturevisorModule, ModulesManager, PackageEvaluationScope
from ._supported import find_unsupported_condition, unsupported_diagnostic
from .types import DatafileContent, LogLevel

empty_datafile: DatafileContent = {"schemaVersion": "2", "revision": "unknown", "segments": {}, "features": {}, "variables": {}}

# Bounds on what a package's conditions keep, since a package may make up conditions
# at run time: parsed texts, checks and reports. A memory that reaches its bound is
# cleared and starts over, as JavaScript's do, so a construct reports again at most
# once per cycle, and one not seen before always reports. A new datafile clears them all.
_PACKAGE_PARSES_LIMIT = 1000
_PACKAGE_CHECKS_LIMIT = 4096
_PACKAGE_REPORTS_LIMIT = 1000


def _value_at_path(value: Any, path: Any) -> Any:
    """A compiled path into a variable's value, MISSING where it reads nothing."""
    if not isinstance(path, list):
        raise RequirementInputError("Variable requirement path must be compiled")
    for part in path:
        if isinstance(part, str) and part in {"__proto__", "prototype", "constructor"}:
            raise RequirementInputError("Unsafe variable requirement path")
        index = _array_index(part)
        if index is not None:
            value = value[index] if isinstance(value, list) and index < len(value) else MISSING
        elif isinstance(part, str):
            if isinstance(value, dict):
                value = value[part] if part in value else MISSING
            elif isinstance(value, list) and part == "length":
                value = len(value)
            elif (
                isinstance(value, list)
                and part.isdigit()
                and str(int(part)) == part
                and int(part) < len(value)
            ):
                value = value[int(part)]
            else:
                value = MISSING
        else:
            # A part that is neither text nor an index, such as a negative number or a
            # fraction, reads nothing, as a path that finds nothing does in JavaScript too,
            # so the comparison never fails the evaluation.
            value = MISSING
    return value


def _bulk_options(options: dict[str, Any] | None) -> dict[str, Any]:
    """The options a bulk getter reads with: the caller's, marked as its own reads, which
    observers see as bulk. The mark goes down the call, so a child's bulk reads carry it."""
    return {**options, "__featurevisor_bulk": True} if options else {"__featurevisor_bulk": True}


def _handler_failed(error: Exception) -> None:
    """Says that a diagnostic handler raised, and never raises itself, even for an error whose
    text cannot be read, so a handler that fails stops no getter and no observer after it."""
    try:
        print("[Featurevisor] Diagnostic handler failed:", error)
    except Exception:  # noqa: BLE001
        pass


def _reader_names(readers: dict[str, Any]) -> str:
    """The names of a package's readers, apart from their order, as a check is kept by them."""
    if not readers:
        return ""
    if len(readers) == 1:
        return next(iter(readers))
    return "\x00".join(sorted(readers))


class Featurevisor:
    def __init__(self, options: dict[str, Any] | None = None) -> None:
        options = options or {}
        self.context = options.get("context") or {}
        self.log_level = cast(LogLevel, options.get("logLevel") or DEFAULT_LOG_LEVEL)
        self.on_diagnostic = options.get("onDiagnostic") or options.get("on_diagnostic")
        self.emitter = Emitter()
        self.sticky_features = options.get("stickyFeatures")
        self.sticky_variables = options.get("stickyVariables")
        self.closed = False
        self._state_version = 0
        # A package's conditions as Core writes them, JSON text, parsed once per
        # text for the current datafile.
        self._package_conditions: dict[str, Any] = {}
        # Whether a package's conditions hold a construct this SDK does not know, by the
        # names of the readers they were checked with and their text, or for conditions
        # given as objects their id: the conditions, kept so an id cannot be reused while
        # its check is, and the construct, or "" when it knows them all.
        self._package_checks: dict[tuple[Any, str], tuple[Any, str]] = {}
        # The constructs reported for each entry and set of readers, so each is reported
        # once per datafile, or once per cycle past the bound. Each is claimed with one
        # setdefault, which no other thread can split, so building an instance builds no lock.
        self._package_reports: dict[tuple[Any, ...], object] = {}
        self._datafile_lock = Lock()
        # Merges into the context and sticky values, and the state version, from several
        # threads at once lose no update. Never held while application code runs.
        self._state_lock = Lock()
        # Replaced whole under a lock on every change, so a report reads one list without
        # copying it, and subscribing and unsubscribing from several threads lose nothing.
        self.module_diagnostic_subscriptions: list[dict[str, Any]] = []
        self._subscriptions_lock = Lock()
        self.evaluation_diagnostics = _EvaluationDiagnostics(
            self.report_diagnostic,
            self._diagnostic_is_observed,
        )
        self.datafile = _InstanceEvaluationDataProvider(datafile=empty_datafile, diagnostics=self.evaluation_diagnostics)
        self.datafile.conditions_are_matched = self._conditions_are_matched
        self.modules_manager = ModulesManager(
            modules=options.get("modules") or [],
            report_diagnostic=self.report_diagnostic,
            module_api_factory=self.create_module_api,
            clear_module_diagnostic_subscriptions=self.clear_module_diagnostic_subscriptions,
        )

        if options.get("datafile") is not None:
            self.set_datafile(options["datafile"], True)

        self.report_diagnostic(
            {
                "level": "info",
                "code": "sdk_initialized",
                "message": "SDK initialized",
            }
        )

    def set_log_level(self, level: LogLevel) -> None:
        if level not in LOG_LEVELS:
            raise ValueError("Invalid log level")
        self.log_level = level

    def set_datafile(self, datafile, replace: bool = False) -> bool:
        """Return whether the datafile was accepted, even if unchanged."""
        if self.closed:
            return False

        try:
            parsed = strict_json_loads(datafile) if isinstance(datafile, str) else datafile
            if not (
                isinstance(parsed, dict)
                and isinstance(parsed.get("schemaVersion"), str)
                and isinstance(parsed.get("revision"), str)
                and isinstance(parsed.get("segments"), dict)
                and isinstance(parsed.get("features"), dict)
                and (parsed.get("variables") is None or isinstance(parsed.get("variables"), dict))
            ):
                raise ValueError("Invalid datafile")
            errors = []
            if parsed["schemaVersion"] == "2":
                parsed, errors = normalize_datafile(parsed)
            # Serialize read, merge and publication, but never application callbacks.
            with self._datafile_lock:
                if self.closed:
                    return False
                previous_datafile = self.datafile
                next_datafile = parsed if replace else self._merge_datafiles(previous_datafile.get_datafile(), parsed)
                new_datafile = _InstanceEvaluationDataProvider(datafile=cast(DatafileContent, next_datafile), diagnostics=self.evaluation_diagnostics)
                new_datafile.conditions_are_matched = self._conditions_are_matched
                if not replace:
                    incoming = {"feature": parsed.get("features", {}), "segment": parsed.get("segments", {}),
                                "variable": parsed.get("variables") or {}}
                    new_datafile.retain_entities(previous_datafile, incoming)
                # Only a datafile_set listener or an info diagnostic receiver reads the
                # details, so only then are they and the dependency closure worked out.
                # Without them the new provider keeps no index, and the next update that
                # is read builds it again from the datafile it has.
                details: dict[str, Any] | None = None
                if self.emitter.listeners.get("datafile_set") or self._diagnostic_is_observed("info"):
                    details = get_params_for_datafile_set_event(previous_datafile, new_datafile, replace, parsed)
                    details["sections"] = get_changed_sections(previous_datafile, new_datafile)
                self.datafile = new_datafile
                self._package_conditions.clear()
                self._package_checks.clear()
                self._package_reports.clear()
                with self._state_lock:
                    self._state_version += 1
            for diagnostic in errors:
                self.report_diagnostic(diagnostic)
            if details is not None:
                self.report_diagnostic({"level": "info", "code": "datafile_set", "message": "Datafile set", "details": details})
                self.emitter.trigger("datafile_set", details)
            return True
        except Exception as exc:
            self.report_diagnostic({"level": "error", "code": "invalid_datafile", "message": "Could not parse datafile", "originalError": exc})
            return False

    def set_sticky_features(self, sticky: dict[str, Any], replace: bool = False) -> None:
        if self.closed:
            return
        with self._state_lock:
            previous = self.sticky_features or {}
            current = self.sticky_features = dict(sticky) if replace else {**(self.sticky_features or {}), **sticky}
            self._state_version += 1
        params = get_params_for_sticky_features_set_event(previous, current, replace)
        self.report_diagnostic({"level": "info", "code": "sticky_features_set", "message": "Sticky features set", "details": params})
        self.emitter.trigger("sticky_features_set", params)

    def set_sticky_variables(self, sticky: dict[str, Any], replace: bool = False) -> None:
        if self.closed:
            return
        with self._state_lock:
            previous = self.sticky_variables or {}
            current = self.sticky_variables = dict(sticky) if replace else {**(self.sticky_variables or {}), **sticky}
            self._state_version += 1
        params = get_params_for_sticky_variables_set_event(previous, current, replace)
        self.report_diagnostic({"level": "info", "code": "sticky_variables_set", "message": "Sticky variables set", "details": params})
        self.emitter.trigger("sticky_variables_set", params)

    def get_revision(self) -> str:
        return self.datafile.get_revision()

    def get_schema_version(self) -> str:
        return self.datafile.get_schema_version()

    def get_segment(self, segment_key: str):
        return self.datafile.get_segment(segment_key)

    def get_feature_keys(self) -> list[str]:
        return self.datafile.get_feature_keys()

    def get_variable_keys(self, feature_key: str | None = None) -> list[str]:
        return self.datafile.get_variable_keys(feature_key)

    def has_variations(self, feature_key: str) -> bool:
        return self.datafile.has_variations(feature_key)

    def get_feature(self, feature_key: str):
        return self.datafile.get_feature(feature_key)

    def add_module(self, module: dict[str, Any] | FeaturevisorModule):
        if self.closed:
            return None
        added = self.modules_manager.add(module)
        if added is None:
            return None
        self._count_change()

        def remove() -> None:
            added()
            self._count_change()

        return remove

    def remove_module(self, name: str) -> None:
        if self.closed:
            return
        self.modules_manager.remove(name)
        self._count_change()

    def _count_change(self) -> None:
        with self._state_lock:
            self._state_version += 1

    def _get_generation(self) -> int:
        """A number that grows whenever what evaluations read can have changed: the datafile, the context,
        sticky values or the modules. It grows before any listener hears of the change."""
        return self._state_version

    def on(self, event_name, callback):
        if self.closed:
            return lambda: None
        return self.emitter.on(event_name, callback)

    def close(self) -> None:
        with self._datafile_lock:
            if self.closed:
                return
            self.closed = True
        self.modules_manager.close_all()
        with self._subscriptions_lock:
            self.module_diagnostic_subscriptions = []
        self.datafile.close()
        self.emitter.clear_all()

    def set_context(self, context: dict[str, Any], replace: bool = False) -> None:
        if self.closed:
            return
        # A new dict each time, never written into, so an evaluation or an observer holding
        # the one before keeps it as it was.
        with self._state_lock:
            previous = self.context
            current = self.context = dict(context) if replace else {**self.context, **context}
            self._state_version += 1
        details: dict[str, Any] = {"context": current, "replaced": replace}
        # Only a listener or a debug diagnostic receiver reads the changed keys,
        # so only then are they worked out.
        if self.emitter.listeners.get("context_set") or self._diagnostic_is_observed("debug"):
            details["keys"] = get_changed_context_keys(previous, current, None if replace else context)
        self.emitter.trigger("context_set", details)
        self.report_diagnostic({
            "level": "debug",
            "code": "context_set",
            "message": "Context replaced" if replace else "Context updated",
            "details": details,
        })

    def get_context(self, context: dict[str, Any] | None = None) -> dict[str, Any]:
        return {**self.context, **context} if context else self.context

    def spawn(self, context: dict[str, Any] | None = None, options: dict[str, Any] | None = None) -> FeaturevisorChildInstance:
        options = options or {}
        return FeaturevisorChildInstance(
            parent=self,
            context=self.get_context(context or {}),
            sticky_features=options.get("stickyFeatures"),
            sticky_variables=options.get("stickyVariables"),
        )

    def _get_evaluation_dependencies(self, context: dict[str, Any], options: dict[str, Any] | None = None) -> dict[str, Any]:
        options = options or {}
        child_version = options.get("__featurevisor_child_state_version")
        state_version = (lambda: (self._state_version, child_version())) if callable(child_version) else (lambda: self._state_version)
        generation = state_version()
        child_source = options.get("__featurevisor_child_sticky_source") or (lambda: (self.sticky_features, self.sticky_variables))
        child_initial = options.get("__featurevisor_child_initial_sticky", (self.sticky_features, self.sticky_variables))
        sticky_features = options.get("__featurevisor_child_sticky_features", self.sticky_features)
        sticky_variables = options.get("__featurevisor_child_sticky_variables", self.sticky_variables)
        dependencies = {
            "context": context if options.get("__featurevisor_context_is_effective") else self.get_context(context),
            "diagnostics": self.evaluation_diagnostics,
            "reportDiagnostic": self.report_diagnostic,
            "modulesManager": self.modules_manager,
            "datafile": self.datafile,
            "stickyFeatures": sticky_features,
            "stickyVariables": sticky_variables,
            "_evaluationSession": options.get("__featurevisor_session") or EvaluationSession(),
            "__featurevisor_state_version": state_version,
            "__featurevisor_child_state_version": child_version,
            "__featurevisor_child_sticky_source": child_source,
            "__featurevisor_child_initial_sticky": child_initial,
            "__featurevisor_datafile_source": lambda: self.datafile,
            "__featurevisor_initial_datafile": self.datafile,
        }
        # Fresh root inputs already carry current owner maps. Inherited child
        # and dependency inputs still need their identity based refresh below.
        if ("__featurevisor_child_sticky_source" not in options
                or options.get("__featurevisor_refreshed_state_version") == generation):
            dependencies["__featurevisor_refreshed_state_version"] = generation
        refresh_evaluation_state(dependencies)
        if "defaultVariationValue" in options:
            dependencies["defaultVariationValue"] = options["defaultVariationValue"]
        if "defaultVariableValue" in options:
            dependencies["defaultVariableValue"] = options["defaultVariableValue"]
        # A bulk getter's own reads, which observers see as bulk. It goes down the call,
        # never on the instance, so another thread's read, or one an observer makes
        # meanwhile, is the application's own.
        if "__featurevisor_bulk" in options:
            dependencies["__featurevisor_bulk"] = True
        return dependencies

    def evaluate_flag(self, feature_key: str, context: dict[str, Any] | None = None, options: dict[str, Any] | None = None):
        return evaluate_with_modules({**self._get_evaluation_dependencies(context or {}, options), "type": "flag", "featureKey": feature_key})

    def is_enabled(self, feature_key: str, context: dict[str, Any] | None = None, options: dict[str, Any] | None = None) -> bool:
        try:
            return self.evaluate_flag(feature_key, context or {}, options).get("enabled") is True
        except Exception as exc:
            self.report_diagnostic({"level": "error", "code": "evaluation_error", "message": "isEnabled failed", "originalError": exc, "details": {"featureKey": feature_key}})
            return False

    def evaluate_variation(self, feature_key: str, context: dict[str, Any] | None = None, options: dict[str, Any] | None = None):
        return evaluate_with_modules({**self._get_evaluation_dependencies(context or {}, options), "type": "variation", "featureKey": feature_key})

    def get_variation(self, feature_key: str, context: dict[str, Any] | None = None, options: dict[str, Any] | None = None):
        try:
            evaluation = self.evaluate_variation(feature_key, context or {}, options)
            if "variationValue" in evaluation:
                return evaluation["variationValue"]
            if evaluation.get("variation"):
                return evaluation["variation"]["value"]
            return None
        except Exception as exc:
            self.report_diagnostic({"level": "error", "code": "evaluation_error", "message": "getVariation failed", "originalError": exc, "details": {"featureKey": feature_key}})
            return (options or {}).get("defaultVariationValue")

    def evaluate_variable(self, feature_or_variable_key: str, variable_key_or_context=None, context_or_options=None, options=None):
        if isinstance(variable_key_or_context, str):
            return evaluate_with_modules({
                **self._get_evaluation_dependencies(context_or_options or {}, options),
                "type": "variable", "featureKey": feature_or_variable_key, "variableKey": variable_key_or_context,
            })
        return self._evaluate_global_variable(
            feature_or_variable_key,
            variable_key_or_context or {},
            context_or_options or {},
        )

    def get_variable(self, feature_or_variable_key: str, variable_key_or_context=None, context_or_options=None, options=None):
        try:
            evaluation = self.evaluate_variable(feature_or_variable_key, variable_key_or_context, context_or_options, options)
            if "variableValue" in evaluation:
                value = evaluation.get("variableValue")
                variable_type = (evaluation.get("variableSchema") or {}).get("type") or (evaluation.get("variable") or {}).get("type")
                if variable_type == "json" and isinstance(value, str) and "compose" not in (evaluation.get("variable") or {}):
                    return strict_json_loads(value)
                return value
            return None
        except Exception as exc:
            self.report_diagnostic({"level": "error", "code": "evaluation_error", "message": "getVariable failed", "originalError": exc, "details": {"variableKey": feature_or_variable_key}})
            getter_options = options if isinstance(variable_key_or_context, str) else context_or_options
            return (getter_options or {}).get("defaultVariableValue")

    def get_variable_boolean(self, *args):
        return get_value_by_type(self.get_variable(*args), "boolean")

    def get_variable_string(self, *args):
        return get_value_by_type(self.get_variable(*args), "string")

    def get_variable_integer(self, *args):
        return get_value_by_type(self.get_variable(*args), "integer")

    def get_variable_number(self, *args):
        """Return a number variable, whole or fractional, as a float."""
        return get_value_by_type(self.get_variable(*args), "number")

    def get_variable_array(self, *args):
        return get_value_by_type(self.get_variable(*args), "array")

    def get_variable_object(self, *args):
        return get_value_by_type(self.get_variable(*args), "object")

    def get_variable_json(self, *args):
        return get_value_by_type(self.get_variable(*args), "json")

    def _conditions_are_matched(self, conditions, dependencies) -> bool:
        try:
            return self._match_conditions(conditions, dependencies)
        except ConditionsParseFailure:
            return False

    def _match_conditions(self, conditions, dependencies) -> bool:
        if isinstance(conditions, InvalidConditions):
            raise ConditionsParseFailure()
        if conditions == "*":
            return True
        if isinstance(conditions, str):
            refresh_evaluation_state(dependencies)
            session = dependencies["_evaluationSession"]
            provider = dependencies["datafile"]
            segment = provider.get_segment(conditions)
            if segment is None:
                return False
            prepared = provider.get_attribute_selector(segment.get("conditions"))
            if prepared is not None:
                return provider.all_conditions_are_matched(prepared, dependencies["context"])
            if conditions in session.segments:
                raise RequirementInputError("Circular dependency")
            if len(session.segments) + len(session.active) - 1 >= 256:
                raise RequirementInputError("Evaluation dependency depth exceeded")
            session.segments.add(conditions)
            try:
                return self._match_conditions(segment.get("conditions"), dependencies)
            finally:
                session.segments.remove(conditions)
        if isinstance(conditions, dict):
            # Attributes first: after the unknown check nothing else sits beside one.
            if "attribute" in conditions:
                # Two attributes compared need only the context. Anything else on the
                # other side is read through the dependency session.
                if "valueFrom" in conditions and not _reads_attribute(conditions["valueFrom"]):
                    return self._comparison_is_matched(conditions, dependencies)
                # A package's comparisons are matched as they are now, never prepared and kept.
                if "readers" in dependencies:
                    return dependencies["datafile"].package_condition_is_matched(conditions, dependencies["context"])
                return dependencies["datafile"].all_conditions_are_matched(conditions, dependencies["context"])
            if "variable" in conditions:
                if "valueFrom" in conditions:
                    return self._comparison_is_matched(conditions, dependencies)
                return self._variable_condition_is_matched(conditions, dependencies)
            if "feature" in conditions:
                flag = self._evaluate_dependency(conditions, dependencies, "flag")
                if (flag.get("enabled") is True) != conditions.get("enabled", True):
                    return False
                if "variation" in conditions:
                    variation = self._evaluate_dependency(conditions, dependencies, "variation")
                    actual = variation.get("variationValue", (variation.get("variation") or {}).get("value"))
                    return _strict_equal(actual, conditions["variation"])
                return True
            for operator in ("and", "or", "not"):
                if isinstance(conditions.get(operator), list):
                    items = conditions[operator]
                    if not items:
                        return False
                    if operator == "or":
                        return any(self._match_conditions(item, dependencies) for item in items)
                    result = all(self._match_conditions(item, dependencies) for item in items)
                    return not result if operator == "not" else result
            # A leaf only a package knows, such as "input", is read through the package's
            # reader. The unknown check leaves one reader's key per leaf, so walking the
            # readers, of which there are few, finds it.
            readers = dependencies.get("readers")
            if readers:
                for name in readers:
                    if name in conditions:
                        return self._reader_leaf_is_matched(conditions, name, readers, dependencies)
        if isinstance(conditions, list):
            return bool(conditions) and all(self._match_conditions(item, dependencies) for item in conditions)
        return False

    def _evaluate_dependency(self, reference, dependencies, type_, purpose="condition"):
        session = dependencies["_evaluationSession"]
        nested = {key: value for key, value in dependencies.items()
                  if key not in {"type", "featureKey", "variableKey", "defaultVariableValue",
                                 "defaultVariationValue", "dependencyOf", "dependencyPurpose", "key", "readers"}}
        if reference.get("feature") is None and type_ == "variable":
            result = self._evaluate_global_variable(reference["variable"], dependencies["context"], {
                "__featurevisor_session": session, "__dependency_of": session.parent(),
                "__dependency_purpose": purpose, "__featurevisor_context_is_effective": True,
                "__featurevisor_child_sticky_features": dependencies.get("stickyFeatures"),
                "__featurevisor_child_sticky_variables": dependencies.get("stickyVariables"),
                "__featurevisor_child_state_version": dependencies.get("__featurevisor_child_state_version"),
                "__featurevisor_child_sticky_source": dependencies.get("__featurevisor_child_sticky_source"),
                "__featurevisor_child_initial_sticky": dependencies.get("__featurevisor_child_initial_sticky"),
            })
        else:
            result = evaluate_with_modules({
                **nested, "type": type_, "featureKey": reference["feature"],
                **({"variableKey": reference["variable"]} if type_ == "variable" else {}),
                "dependencyOf": session.parent(), "dependencyPurpose": purpose,
            })
        if isinstance(result.get("error"), RecursionError):
            raise RequirementInputError("Host recursion limit exceeded during dependency evaluation") from result["error"]
        if isinstance(result.get("error"), RequirementInputError):
            raise result["error"]
        return result

    def _evaluate_required_variable(self, required: dict[str, Any], dependencies: dict[str, Any], purpose="condition"):
        """A variable a comparison or a composition reads, MISSING when it has no value,
        such as a disabled feature's without a disabledValue. The dependency memo keeps
        that answer too, so a second read evaluates nothing."""
        evaluation = self._evaluate_dependency(required, dependencies, "variable", purpose)
        if isinstance(evaluation.get("error"), RequirementInputError):
            raise evaluation["error"]
        if isinstance(evaluation, DependencySnapshot) and hasattr(evaluation, "getter_value"):
            return evaluation.getter_value
        value = evaluation.get("variableValue", MISSING)
        variable_type = (evaluation.get("variableSchema") or {}).get("type") or (evaluation.get("variable") or {}).get("type")
        if variable_type == "json" and isinstance(value, str) and "compose" not in (evaluation.get("variable") or {}):
            try:
                value = strict_json_loads(value)
            except RecursionError as exc:
                raise RequirementInputError("Host recursion limit exceeded during dependency evaluation") from exc
            except Exception as exc:
                details = {"variableKey": required["variable"]}
                if "feature" in required:
                    details["featureKey"] = required["feature"]
                self.report_diagnostic({"level": "error", "code": "evaluation_error", "message": "getVariable failed", "originalError": exc, "details": details})
                value = None
        if isinstance(evaluation, DependencySnapshot):
            evaluation.getter_value = value
        return value

    def _variable_condition_is_matched(self, required, dependencies: dict[str, Any]) -> bool:
        """A variable compared with a literal value."""
        value = self._evaluate_required_variable(required, dependencies)
        if "path" in required:
            value = _value_at_path(value, required["path"])
        # A variable with no value has always compared as null with a literal, read whole,
        # with no path or an empty one.
        if value is MISSING and not required.get("path"):
            value = None
        try:
            return value_is_matched(value, required, self.datafile.get_regex)
        except Exception as exc:
            raise RequirementInputError(str(exc)) from exc

    def _comparison_is_matched(self, leaf, dependencies: dict[str, Any]) -> bool:
        """An attribute, a variable or a feature's variable compared with what its
        valueFrom reads, with the safe rule for a missing side. Nothing on the other
        side is read when the left side is missing, since nothing can match."""
        value = self._read(leaf, dependencies)
        if value is MISSING:
            return False
        other = self._read(leaf["valueFrom"], dependencies)
        try:
            return _reads_are_matched(value, other, leaf.get("operator"))
        except Exception as exc:
            raise RequirementInputError(str(exc)) from exc

    def _read(self, source, dependencies: dict[str, Any]) -> Any:
        """What one side of a comparison reads: an attribute from the context, a key a
        package's reader answers, or a global or feature's variable through the
        dependency session, with its compiled path. A variable with no value reads as
        MISSING, as does a path that finds nothing."""
        attribute = source.get("attribute")
        if isinstance(attribute, str):
            return get_value_from_context(dependencies["context"], attribute)
        readers = dependencies.get("readers")
        if readers:
            for name in readers:
                if name in source:
                    return readers[name](source[name])
        if not isinstance(source.get("variable"), str):
            return MISSING
        value = self._evaluate_required_variable(source, dependencies)
        return _value_at_path(value, source["path"]) if "path" in source else value

    def _evaluate_global_variable(self, variable_key: str, context: dict[str, Any], options: dict[str, Any]):
        session: EvaluationSession = options.get("__featurevisor_session") or EvaluationSession()
        options = {**options, "__featurevisor_session": session}
        identity = {"type": "variable", "variableKey": variable_key}
        try:
            with session.frame(identity):
                result, evaluation, observed_context = self._evaluate_global_variable_impl(variable_key, context, options, session)
        except (RequirementInputError, RecursionError) as exc:
            if isinstance(exc, RecursionError):
                exc = RequirementInputError("Host recursion limit exceeded during dependency evaluation")
            result = evaluation = {"type": "variable", "key": variable_key, "variableKey": variable_key,
                                   "reason": EvaluationReason.ERROR, "error": exc}
            with_default(evaluation, options)
            observed_context = context if options.get("__featurevisor_context_is_effective") else self.get_context(context)
        # Observed once the evaluation's frame of the session has ended, as a feature's is, reading the
        # observers as the phase starts, so one a module or a diagnostic handler added meanwhile observes
        # too, with where it came from. A dependency that failed is not handed on: what asked for it fails with it.
        observers = self.modules_manager.membership.observers
        if evaluation is not None and observers:
            if "__dependency_of" not in options:
                self.modules_manager.observe(evaluation, observed_context,
                                             "bulk" if "__featurevisor_bulk" in options else "application",
                                             self.datafile.failed_observers, observers)
            elif not isinstance(evaluation.get("error"), RequirementInputError):
                self.modules_manager.observe(evaluation, observed_context, "dependency",
                                             self.datafile.failed_observers, observers)
        return result

    def _evaluate_global_variable_impl(self, variable_key: str, context: dict[str, Any], options: dict[str, Any],
                                       session: EvaluationSession) -> tuple[dict[str, Any], dict[str, Any] | None, Any]:
        """The global variable's evaluation, as (what the caller reads, what observers see, the
        context it used). A dependency's caller reads the memo's snapshot, and a memo hit is
        observed by nobody, since the read it repeats was."""
        options = {
            **options,
            "__featurevisor_child_sticky_source": options.get("__featurevisor_child_sticky_source") or
                (lambda: (self.sticky_features, self.sticky_variables)),
            "__featurevisor_child_initial_sticky": options.get("__featurevisor_child_initial_sticky",
                                                               (self.sticky_features, self.sticky_variables)),
        }
        evaluation_options: dict[str, Any] = {
            "type": "variable",
            "variableKey": variable_key,
            "context": context if options.get("__featurevisor_context_is_effective") else self.get_context(context),
        }
        if "defaultVariableValue" in options:
            evaluation_options["defaultVariableValue"] = options["defaultVariableValue"]
        if "__dependency_of" in options:
            evaluation_options["dependencyOf"] = options["__dependency_of"]
            evaluation_options["dependencyPurpose"] = options.get("__dependency_purpose", "condition")
        child_version = options.get("__featurevisor_child_state_version")
        state_version = (lambda: (self._state_version, child_version())) if callable(child_version) else (lambda: self._state_version)
        evaluation_options["__featurevisor_state_version"] = state_version
        generation = state_version()
        session.retain(evaluation_options)
        sticky_features = options.get("__featurevisor_child_sticky_features", self.sticky_features)
        sticky_variables = options.get("__featurevisor_child_sticky_variables", self.sticky_variables)
        child_source = options.get("__featurevisor_child_sticky_source")
        child_initial = options.get("__featurevisor_child_initial_sticky")
        if callable(child_source) and isinstance(child_initial, tuple):
            current_features, current_variables = child_source()
            baseline = list(child_initial)
            if sticky_features is child_initial[0]:
                sticky_features = current_features
                baseline[0] = current_features
            if sticky_variables is child_initial[1]:
                sticky_variables = current_variables
                baseline[1] = current_variables
            options["__featurevisor_child_initial_sticky"] = tuple(baseline)
        # These inherited maps were just refreshed. Reuse that generation only
        # if callbacks and diagnostics leave both owners unchanged.
        options["__featurevisor_refreshed_state_version"] = generation
        # Outer requests cannot reuse a dependency memo entry.
        cache_key = session.key({
            **evaluation_options,
            "datafile": self.datafile,
            "modulesManager": self.modules_manager,
            "stickyFeatures": sticky_features,
            "stickyVariables": sticky_variables,
        }) if "dependencyOf" in evaluation_options else None
        cached = session.get(cache_key)
        if cached is not None:
            return cached, None, None
        input_options = evaluation_options
        try:
            # Each phase reads the membership once, when it starts.
            membership = self.modules_manager.membership
            had_modules = membership.before
            if had_modules:
                evaluation_options = self.modules_manager.run_before_evaluation_modules(
                    {key: value for key, value in evaluation_options.items() if not key.startswith("__featurevisor_")},
                    session.retain, membership,
                )
            session.update(evaluation_options)
            resolved_key = evaluation_options["variableKey"]
            resolved_context = evaluation_options["context"]
            nested_options = {**options, "__dependency_of": session.parent(),
                              "__featurevisor_context_is_effective": True}
            variable = self.datafile.get_global_variable(resolved_key)
            evaluation: dict[str, Any] = {
                "type": "variable", "key": resolved_key, "variableKey": resolved_key, "reason": "variable_not_found"
            }
            dependencies = {
                **self._get_evaluation_dependencies(resolved_context, {
                    **nested_options, "__featurevisor_session": session,
                    "__featurevisor_child_sticky_features": evaluation_options.get("stickyFeatures", sticky_features),
                    "__featurevisor_child_sticky_variables": evaluation_options.get("stickyVariables", sticky_variables),
                }),
                "type": "variable", "variableKey": resolved_key,
            }
            sticky = dependencies.get("stickyVariables") or {}

            # The common answers are built whole, since a dict grown past its first table is
            # copied into a larger one, which key, the field before them, would otherwise cost.
            if resolved_key in sticky:
                evaluation = {"type": "variable", "key": resolved_key, "variableKey": resolved_key, "reason": "sticky",
                              "variable": variable, "variableValue": sticky[resolved_key]}
            elif variable:
                composed = "compose" in variable
                if "conditions" in variable and not self._conditions_are_matched(variable["conditions"], dependencies):
                    evaluation.update(reason="conditions_unmet", variable=variable, conditions=variable["conditions"])
                    value_key = "defaultValue" if not composed and variable.get("useDefaultWhenDisabled") else "disabledValue"
                    if value_key in variable:
                        value = variable[value_key]
                        evaluation["variableValue"] = dict(value) if isinstance(variable.get("compose"), list) and isinstance(value, dict) else value
                    elif composed:
                        evaluation["variableValue"] = None
                else:
                    source_value = self._compose_variable(variable["compose"], dependencies) if composed else variable.get("defaultValue")
                    program = variable.get("overrideProgram")
                    overrides = program if program is not None else (variable.get("overrides") or [])
                    accumulated_value = source_value
                    applied_paths: list[list[str]] = []
                    matched_index: int | None = None
                    matched_override: dict[str, Any] | None = None
                    index = 0
                    while index < len(overrides):
                        override = overrides[index]
                        matched = "conditions" not in override or self._conditions_are_matched(override["conditions"], dependencies)
                        if matched:
                            if program is not None:
                                accumulated_value = apply_variable_operations(accumulated_value, override.get("operations"))
                                applied_paths.append(override.get("keyPath") or [override.get("key")])
                            matched_index = index
                            matched_override = override
                            if program is None:
                                break
                        next_index = override.get("onMatch" if matched else "onMiss") if program is not None else index + 1
                        if program is not None and (
                            not isinstance(next_index, int) or isinstance(next_index, bool)
                            or next_index <= index or next_index > len(overrides)
                        ):
                            raise ValueError("Invalid variable override program jump")
                        index = next_index
                    if matched_override is not None:
                        evaluation = {"type": "variable", "key": resolved_key, "variableKey": resolved_key,
                                      "reason": "variable_override_rule", "variable": variable,
                                      "variableValue": accumulated_value if program is not None else matched_override.get("value"),
                                      "variableOverrideIndex": matched_index}
                        if "key" in matched_override:
                            evaluation["variableOverrideKey"] = matched_override["key"]
                        if "keyPath" in matched_override:
                            evaluation["variableOverridePath"] = matched_override["keyPath"]
                        if program is not None:
                            evaluation["variableOverridePaths"] = applied_paths
                    elif composed or "defaultValue" in variable:
                        evaluation = {"type": "variable", "key": resolved_key, "variableKey": resolved_key,
                                      "reason": "variable_composed" if composed else "variable_default",
                                      "variable": variable, "variableValue": source_value}
                    else:
                        evaluation = {"type": "variable", "key": resolved_key, "variableKey": resolved_key,
                                      "reason": "variable_default", "variable": variable}
                    if isinstance(variable.get("compose"), list) and isinstance(evaluation.get("variableValue"), dict):
                        evaluation["variableValue"] = dict(evaluation["variableValue"])
                if variable.get("deprecated"):
                    self.report_diagnostic({
                        "level": "warn", "code": "deprecated_variable",
                        "message": f'Variable "{resolved_key}" is deprecated',
                        "details": {"variableKey": resolved_key, "evaluation": evaluation},
                    })

            if "variableValue" not in evaluation and "defaultVariableValue" in evaluation_options:
                evaluation["variableValue"] = evaluation_options["defaultVariableValue"]
            membership = self.modules_manager.membership
            if membership.after:
                public_options = (evaluation_options if had_modules else {
                    key: value for key, value in evaluation_options.items()
                    if not key.startswith("__featurevisor_")
                })
                evaluation = self.modules_manager.run_after_evaluation_modules(evaluation, public_options, membership)
            if self._diagnostic_is_observed("debug"):
                # The reason as a module left it, text or not, so a debug receiver never changes the answer.
                self.report_diagnostic({
                    "level": "debug", "code": str(evaluation.get("reason")),
                    "message": "Global variable evaluated", "details": dict(evaluation),
                })
            # Only a dependency read has a key, so an application read builds nothing to check it.
            kept = cache_key is not None and session.unchanged(cache_key, {
                **input_options, "datafile": self.datafile, "modulesManager": self.modules_manager,
                "stickyFeatures": sticky_features, "stickyVariables": sticky_variables})
            snapshot = session.put(cache_key, evaluation) if kept else None
            return (snapshot if snapshot is not None else evaluation), evaluation, resolved_context
        except Exception as exc:
            if isinstance(exc, RecursionError):
                exc = RequirementInputError("Host recursion limit exceeded during dependency evaluation")
            # Named as a successful evaluation would be, after every beforeEvaluation, or as
            # asked when that phase raised and so left none of its changes.
            failed_key = evaluation_options.get("variableKey")
            evaluation = {"type": "variable", "key": failed_key, "variableKey": failed_key, "reason": EvaluationReason.ERROR, "error": exc}
            if evaluation_options.get("dependencyOf") is None or not isinstance(exc, RequirementInputError):
                self.report_diagnostic({"level": "error", "code": "evaluation_error", "message": "Global variable evaluation failed", "originalError": exc, "details": evaluation})
            # The call's default applies whatever failed, as for a feature's variable.
            with_default(evaluation, evaluation_options)
            if cache_key is not None and session.unchanged(cache_key, {
                    **input_options, "datafile": self.datafile, "modulesManager": self.modules_manager,
                    "stickyFeatures": sticky_features, "stickyVariables": sticky_variables}):
                session.put(cache_key, evaluation)
            return evaluation, evaluation, evaluation_options.get("context")

    def _compose_variable(self, compose, dependencies):
        if isinstance(compose, str) and compose:
            value = self._evaluate_required_variable({"variable": compose}, dependencies, "composition")
            # Compositions hold null for a variable with no value.
            return None if value is MISSING else value
        if not isinstance(compose, list) or not compose:
            raise RequirementInputError("Invalid composition")
        value = {}
        for reference in compose:
            # A member that cannot be read fails the composition, and what asked for it, once.
            if not isinstance(reference, dict):
                raise RequirementInputError("Invalid composition member")
            key = reference.get("key")
            if not isinstance(key, str) or not key or key in {"__proto__", "constructor", "prototype"}:
                raise RequirementInputError("Invalid composition property")
            if "variable" in reference:
                member = self._evaluate_required_variable(reference, dependencies, "composition")
                if member is MISSING:
                    member = None
            elif "feature" in reference:
                type_ = "variation" if reference.get("variation") is True else "flag"
                result = self._evaluate_dependency(reference, dependencies, type_, "composition")
                member = (result.get("enabled") is True if type_ == "flag" else
                          result.get("variationValue", (result.get("variation") or {}).get("value")))
            else:
                raise RequirementInputError("Invalid composition source")
            value[key] = member
        return value

    def get_feature_evaluations(self, context: dict[str, Any] | None = None, feature_keys: list[str] | None = None, options: dict[str, Any] | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {}
        # Every read is marked as the bulk getter's own, whether or not a module observes when
        # it starts, so one that starts observing meanwhile sees each later read as bulk.
        read = _bulk_options(options)
        keys = feature_keys or self.datafile.get_feature_keys()
        for feature_key in keys:
            evaluated: dict[str, Any] = {"enabled": self.is_enabled(feature_key, context or {}, read)}
            if self.datafile.has_variations(feature_key):
                variation = self.get_variation(feature_key, context or {}, read)
                if variation is not None:
                    evaluated["variation"] = variation
            variable_keys = self.datafile.get_variable_keys(feature_key)
            if variable_keys:
                evaluated["variables"] = {
                    variable_key: self.get_variable(feature_key, variable_key, context or {}, read)
                    for variable_key in variable_keys
                }
            result[feature_key] = evaluated
        return result

    def get_variable_evaluations(self, context: dict[str, Any] | None = None, variable_keys: list[str] | None = None, options: dict[str, Any] | None = None) -> dict[str, Any]:
        # Every read is marked as the bulk getter's own, as get_feature_evaluations marks them.
        read = _bulk_options(options)
        keys = variable_keys or self.datafile.get_variable_keys()
        return {key: self.get_variable(key, context or {}, read) for key in keys}

    def create_module_api(self, module: FeaturevisorModule) -> dict[str, Any]:
        def on_diagnostic(handler, options: dict[str, Any] | None = None):
            options = options or {}
            subscription = {
                "id": str(uuid.uuid4()),
                "moduleId": module.id,
                "handler": handler,
                "level": options.get("level") or options.get("logLevel") or "info",
            }
            with self._subscriptions_lock:
                self.module_diagnostic_subscriptions = [*self.module_diagnostic_subscriptions, subscription]

            def unsubscribe() -> None:
                with self._subscriptions_lock:
                    self.module_diagnostic_subscriptions = [
                        item for item in self.module_diagnostic_subscriptions if item["id"] != subscription["id"]
                    ]

            return unsubscribe

        return {
            "getRevision": self.get_revision,
            "get_revision": self.get_revision,
            "getGeneration": self._get_generation,
            "get_generation": self._get_generation,
            "onDiagnostic": on_diagnostic,
            "on_diagnostic": on_diagnostic,
            "reportDiagnostic": lambda diagnostic: self.report_diagnostic(diagnostic, module),
            "report_diagnostic": lambda diagnostic: self.report_diagnostic(diagnostic, module),
            "getEntry": self._get_entry,
            "get_entry": self._get_entry,
            "getEntryKeys": self._get_entry_keys,
            "get_entry_keys": self._get_entry_keys,
            "matchConditions": lambda conditions, context=None, options=None: self._match_package_conditions(conditions, context, options, module),
            "match_conditions": lambda conditions, context=None, options=None: self._match_package_conditions(conditions, context, options, module),
            "findUnsupportedCondition": self._find_unsupported_condition,
            "find_unsupported_condition": self._find_unsupported_condition,
            "evaluate": lambda request, callback: self._evaluate_package(request, callback, True),
            "read": lambda request, callback: self._evaluate_package(request, callback),
        }

    def _find_unsupported_condition(self, conditions: Any, options: dict[str, Any] | None = None) -> str | None:
        """The first construct in conditions this SDK does not know, in words, or None when it knows them all,
        with the leaves the readers name known too. Conditions given as text are parsed. It reports nothing, so
        a package whose conditions tighten what it accepts can fail closed instead of not matching."""
        readers = (options or {}).get("readers")
        parsed = conditions
        if isinstance(conditions, str):
            if not is_conditions_text(conditions):
                return None
            try:
                parsed = strict_json_loads(conditions)
            except ValueError:
                return None
        if not isinstance(parsed, (dict, list)):
            return None
        return find_unsupported_condition(parsed, readers)

    def _get_entry(self, section: str, key: str) -> Any:
        """An entry of a datafile section, such as ("schemas", "signUp"), as stored, so treat it as read only, or None."""
        entries = self.datafile.get_section(section)
        return entries.get(key) if entries is not None else None

    def _get_entry_keys(self, section: str) -> list[str]:
        entries = self.datafile.get_section(section)
        return list(entries.keys()) if entries is not None else []

    def _match_package_conditions(self, conditions, context, options, module: FeaturevisorModule) -> bool:
        """A package's conditions, answered in one dependency session of their own,
        whose feature and variable leaves read as dependencies of the package's entry."""
        options = options or {}
        type_ = options.get("type") or module.name or "package"
        key = options.get("key")
        readers = options.get("readers") or {}
        dependencies = self._get_evaluation_dependencies(context or {})
        session = dependencies["_evaluationSession"]
        parent = {"type": type_, **({"key": key} if key is not None else {})}
        try:
            with session.frame({"type": type_, "featureKey": None, "variableKey": key}, parent=parent):
                return self._package_conditions_are_matched(conditions, dependencies, readers, type_, key)
        except Exception as error:
            # Every subscriber hears of it, the calling module's own too.
            self.report_diagnostic({
                "level": "error", "code": "evaluation_error", "message": "matchConditions failed",
                "originalError": error, "details": {"type": type_, **({"key": key} if key is not None else {})},
            })
            return False

    def _evaluate_package(self, request, callback, strict: bool = False):
        """A package's own entry, evaluated as a getter evaluates a feature, for the
        module API's read and, strict, its evaluate. The request's context is merged
        over the instance's, and every module's beforeEvaluation runs in registration
        order with options whose "type" is the request's, such as "schema", and whose
        "key" is its key. The callback reads with the context that results, and every
        condition it matches answers in this one dependency session, with the entry as
        the requester of feature and variable leaves.

        read returns the callback's result as it is. A module that raises reports
        evaluation_error and the evaluation goes on with the options before the
        modules, and a condition that fails only fails itself.

        evaluate keeps the first failure, a module's in any phase, the callback's own
        or a condition's: every later condition raises it, and the answer is error
        whatever the callback returns. Otherwise the callback answers {"reason",
        "details"}, and the evaluation, a new dict named by the request, goes through
        afterEvaluation. Either way it is observed and returned."""
        type_ = request.get("type")
        key = request.get("key")
        # The entry, as the session's requester and as a failure's details, which
        # report_diagnostic copies, so nothing is built for a failure that rarely happens.
        identity = {"type": type_, "key": key} if key is not None else {"type": type_}
        given = request.get("context") or {}
        modules_manager = self.modules_manager
        # What conditions and reads need, made when one does, or at once for a module's beforeEvaluation.
        dependencies: dict[str, Any] | None = None
        context = self.get_context(given)
        # The first failure of an answering evaluation, kept so nothing after it can answer in part.
        failure: Exception | None = None
        module_options: dict[str, Any] | None = None
        # The session's frame and the copy of the options for conditions are made the first time a condition
        # or a read needs them, or at once when a module's beforeEvaluation must see the evaluation. A
        # package that matches no condition and reads nothing makes neither.
        evaluated: dict[str, Any] | None = None
        frame: Any = None

        def enter() -> dict[str, Any]:
            nonlocal evaluated, frame, dependencies
            if evaluated is None:
                if dependencies is None:
                    # The context is the one the callback has, so it is not merged again.
                    dependencies = self._get_evaluation_dependencies(
                        context, {"__featurevisor_context_is_effective": True})
                session = dependencies["_evaluationSession"]
                entering = session.frame({"type": type_, "featureKey": None, "variableKey": key}, parent=identity)
                entering.__enter__()
                # Only a frame that was entered is left.
                frame = entering
                session.retain(dependencies)
                evaluated = {**dependencies, "type": type_, "key": key}
            return evaluated

        def leave() -> None:
            nonlocal frame
            if frame is not None:
                ended, frame = frame, None
                ended.__exit__(None, None, None)

        def current() -> dict[str, Any]:
            if evaluated is None:
                refresh_evaluation_state(enter())
            return evaluated  # type: ignore[return-value]

        try:
            # Each phase reads the membership once, when it starts.
            membership = modules_manager.membership
            if membership.before:
                options = enter()
                assert dependencies is not None
                session = dependencies["_evaluationSession"]
                private = {name: value for name, value in options.items()
                           if name == "_evaluationSession" or name.startswith("__featurevisor_")}
                public = {name: value for name, value in options.items() if name not in private}
                try:
                    module_options = modules_manager.run_before_evaluation_modules(public, session.retain, membership)
                    # The SDK's own options and the instance's state, whatever a module returned, as a getter keeps them.
                    evaluated = {**module_options, **private, "datafile": dependencies["datafile"],
                                 "diagnostics": dependencies["diagnostics"],
                                 "reportDiagnostic": dependencies["reportDiagnostic"], "modulesManager": modules_manager}
                    session.retain(evaluated)
                except Exception as error:
                    # The phase applies whole or not at all, so the evaluation goes on as asked.
                    module_options = None
                    if strict:
                        failure = error
                    else:
                        # Every subscriber hears of it, the calling module's own too.
                        self.report_diagnostic({
                            "level": "error", "code": "evaluation_error", "message": "beforeEvaluation failed",
                            "originalError": error, "details": identity,
                        })
                if evaluated is not None:
                    refresh_evaluation_state(evaluated)

            def match(conditions, readers=None) -> bool:
                nonlocal failure
                if failure is not None:
                    raise failure
                try:
                    return self._package_conditions_are_matched(conditions, current(), readers or {}, type_, key)
                except Exception as error:
                    if strict:
                        failure = error
                        raise
                    self.report_diagnostic({
                        "level": "error", "code": "evaluation_error", "message": "matchConditions failed",
                        "originalError": error, "details": identity,
                    })
                    return False

            def read(source):
                nonlocal failure
                if failure is not None:
                    raise failure
                try:
                    return self._read(source, current())
                except Exception as error:
                    # As a condition that fails: it fails the whole of evaluate, and only itself in read.
                    if strict:
                        failure = error
                        raise
                    self.report_diagnostic({
                        "level": "error", "code": "evaluation_error", "message": "read failed",
                        "originalError": error, "details": identity,
                    })
                    return MISSING

            if not strict:
                return callback(PackageEvaluationScope(
                    (evaluated.get("context") if evaluated is not None else context), match, read))

            evaluation: dict[str, Any]
            try:
                answer = callback(PackageEvaluationScope(
                    (evaluated.get("context") if evaluated is not None else context), match, read)) if failure is None else None
                # A failure, a module's or a condition's, fails the answer whatever the callback did with it.
                if failure is not None:
                    raise failure
                reason = answer.get("reason") if isinstance(answer, dict) else None
                if not isinstance(reason, str):
                    raise TypeError(
                        f'The callback of evaluate for {type_} "{key}" answered no reason. Answer '
                        '{"reason": ..., "details": ...}, or use read for a result that is not an answer.')
                # An error is raised, so it has an error, one diagnostic, and no afterEvaluation.
                if reason == "error":
                    raise ValueError(f'The callback of evaluate for {type_} "{key}" answered error. Raise the error instead.')
                answered = answer.get("details", MISSING)  # type: ignore[union-attr]
                evaluation = ({"type": type_, "key": key, "reason": reason} if answered is MISSING
                              else {"type": type_, "key": key, "reason": reason, "details": answered})
                membership = modules_manager.membership
                if membership.after:
                    if module_options is None:
                        module_options = {name: value for name, value in current().items()
                                          if name != "_evaluationSession" and not name.startswith("__featurevisor_")}
                    evaluation = modules_manager.run_after_evaluation_modules(evaluation, module_options, membership)
            except Exception as error:
                evaluation = {"type": type_, "key": key, "reason": EvaluationReason.ERROR,
                              "error": failure if failure is not None else error}
                # Every subscriber hears of it, the calling module's own too.
                self.report_diagnostic({
                    "level": "error", "code": "evaluation_error", "message": "Package evaluation failed",
                    "originalError": evaluation["error"], "details": identity,
                })
        finally:
            leave()
        # Observed once the evaluation's session has ended, with the context after every beforeEvaluation,
        # by the observers there are now.
        observers = modules_manager.membership.observers
        if observers:
            modules_manager.observe(evaluation, (evaluated.get("context") if evaluated is not None else context), "application",
                                    self.datafile.failed_observers, observers)
        return evaluation

    def _package_conditions_are_matched(self, conditions, dependencies, readers, type_, key) -> bool:
        """A package's conditions, such as a schema mutation's, answered by the
        instance's engine in the same session, the readers answering the leaves only
        the package knows, such as "input". Conditions written as JSON text, as Core
        writes them by default, are parsed once per text for the datafile, and a bare
        segment key stays a key. Conditions holding a construct neither this SDK nor
        the readers know do not match, even under not."""
        parsed = conditions
        text = None
        if isinstance(conditions, str):
            if is_conditions_text(conditions):
                parsed = self._package_conditions.get(conditions, MISSING)
                if parsed is MISSING:
                    try:
                        parsed = strict_json_loads(conditions)
                    except ValueError as error:
                        # Reported on every call, as JavaScript does, and never kept.
                        self.report_diagnostic({
                            "level": "error", "code": "conditions_parse_error",
                            "message": "Error parsing conditions", "originalError": error,
                            "details": {"conditions": conditions},
                        })
                        return False
                    # Text a package makes up at run time cannot grow the cache without bound.
                    # It holds parses, not reports, so a clear costs nothing visible.
                    if len(self._package_conditions) >= _PACKAGE_PARSES_LIMIT:
                        self._package_conditions.clear()
                    self._package_conditions[conditions] = parsed
                text = conditions
        if isinstance(parsed, (dict, list)) and self._package_conditions_unsupported(parsed, text, readers, type_, key, dependencies):
            return False
        # A copy for this call's readers, so two calls in one package evaluation never
        # read each other's. The session is shared by reference, so the dependency memo
        # stays one, which is why a scope is used only inside its callback, one call at
        # a time. A segment failing closed anywhere in the block fails the whole block,
        # even under not.
        return self._conditions_are_matched(parsed, {**dependencies, "readers": readers})

    def _package_conditions_unsupported(self, conditions, text, readers, type_, key, dependencies) -> bool:
        """Whether a package's conditions hold a construct neither this SDK nor the
        package's readers know, reported once for each entry, set of readers and
        construct, until the reports start over at their bound. Conditions are checked
        once per text, or object, and set of readers, a check costing one lookup after that."""
        names = _reader_names(readers)
        check = (text if text is not None else id(conditions), names)
        kept = self._package_checks.get(check)
        if kept is not None:
            found = kept[1]
        else:
            found = find_unsupported_condition(conditions, readers) or ""
            if len(self._package_checks) >= _PACKAGE_CHECKS_LIMIT:
                self._package_checks.clear()
            self._package_checks[check] = (conditions, found)
        if not found:
            return False
        report = (type_, key, names, found)
        reports = self._package_reports
        if report in reports:
            return True
        if len(reports) >= _PACKAGE_REPORTS_LIMIT:
            reports.clear()
        # Of two threads finding the same construct at once, only the one whose claim
        # is kept reports it.
        claim = object()
        if reports.setdefault(report, claim) is not claim:
            return True
        self.report_diagnostic(unsupported_diagnostic(type_, key, found, dependencies["datafile"].featurevisor_version))
        return True

    def _reader_leaf_is_matched(self, leaf, kind, readers, dependencies) -> bool:
        """A leaf a package's reader answers, compared with a value or what its valueFrom reads."""
        operator = leaf.get("operator")
        if not isinstance(operator, str):
            return False
        get_regex = dependencies["datafile"].get_regex
        actual = readers[kind](leaf[kind])
        # "value" is always a value. Without one, JavaScript compares with undefined, which only an absent read equals.
        if "valueFrom" not in leaf:
            return _value_or_nothing_is_matched(actual, operator, leaf.get("value", MISSING), leaf.get("regexFlags", ""), get_regex)
        # "valueFrom" reads the other side, such as another input.
        source = leaf["valueFrom"]
        other = None
        if isinstance(source, dict):
            for name in readers:
                if name in source:
                    other = name
                    break
        if other is None:
            # An attribute, a variable or a feature's variable is read as any comparison
            # reads them, with the safe rule for a missing side.
            return _reads_are_matched(actual, MISSING if actual is MISSING else self._read(source, dependencies), operator)
        # Two of a package's reads keep the answers they have had since 4.14. A pattern
        # read from a value is one nobody reviewed, so it never runs.
        if operator.endswith("atches"):
            return False
        return _value_or_nothing_is_matched(actual, operator, readers[other](source[other]), "", get_regex)

    def clear_module_diagnostic_subscriptions(self, module: FeaturevisorModule) -> None:
        """A removed module's subscriptions go, and so does any record of its observer failing."""
        self.datafile.failed_observers.pop(module.id, None)
        with self._subscriptions_lock:
            self.module_diagnostic_subscriptions = [
                item for item in self.module_diagnostic_subscriptions if item["moduleId"] != module.id
            ]

    def report_diagnostic(self, diagnostic: dict[str, Any], source_module: FeaturevisorModule | None = None) -> None:
        level = (diagnostic or {}).get("level") or "info"
        if not self._diagnostic_is_observed(level, source_module):
            return
        diagnostic = dict(diagnostic or {})
        diagnostic["level"] = level
        if source_module and source_module.name:
            diagnostic["module"] = source_module.name
        details = dict(diagnostic.get("details") or {})
        reserved = {"level", "code", "message", "module", "moduleName", "originalError", "details"}
        for key, value in list(diagnostic.items()):
            if key not in reserved:
                details[key] = value
                del diagnostic[key]
        diagnostic["details"] = details

        for subscription in self.module_diagnostic_subscriptions:
            if source_module and subscription["moduleId"] == source_module.id:
                continue
            if self._should_report_diagnostic(diagnostic["level"], subscription["level"]):
                try:
                    subscription["handler"](diagnostic)
                except Exception as exc:
                    _handler_failed(exc)

        if self.on_diagnostic:
            if self._should_report_diagnostic(diagnostic["level"], self.log_level):
                try:
                    self.on_diagnostic(diagnostic)
                except Exception as exc:
                    _handler_failed(exc)
        elif self._should_report_diagnostic(diagnostic["level"], self.log_level):
            try:
                write_diagnostic_to_console(diagnostic)
            except Exception:  # noqa: BLE001
                pass  # A console that cannot be written to fails no evaluation.

        if diagnostic["level"] == "error":
            self.emitter.trigger("error", {"diagnostic": diagnostic})

    def _diagnostic_is_observed(
        self,
        diagnostic_level: str,
        source_module: FeaturevisorModule | None = None,
    ) -> bool:
        if diagnostic_level == "error":
            return True
        # should_report inline, since every getter asks whether anyone receives its debug diagnostic.
        level = _LOG_LEVEL_INDEX.get(diagnostic_level)
        if level is None:
            return False
        for subscription in self.module_diagnostic_subscriptions:
            if source_module and subscription["moduleId"] == source_module.id:
                continue
            if self._should_report_diagnostic(diagnostic_level, subscription["level"]):
                return True
        configured = _LOG_LEVEL_INDEX.get(self.log_level)
        return configured is not None and configured >= level

    def _should_report_diagnostic(self, diagnostic_level: str, subscriber_level: str) -> bool:
        return should_report(subscriber_level, diagnostic_level)

    def _merge_datafiles(self, previous: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
        merged = {
            "schemaVersion": incoming.get("schemaVersion"),
            "revision": incoming.get("revision"),
            "featurevisorVersion": incoming.get("featurevisorVersion"),
            "segments": {**(previous.get("segments") or {}), **(incoming.get("segments") or {})},
            "features": {**(previous.get("features") or {}), **(incoming.get("features") or {})},
            "variables": {**(previous.get("variables") or {}), **(incoming.get("variables") or {})},
        }
        # Sections merge by entry, as segments do. A top level value that is not an object is replaced whole.
        for source in (previous, incoming):
            for key, value in source.items():
                if key in DATAFILE_KEYS:
                    continue
                current = merged.get(key)
                if source is incoming and isinstance(value, dict) and isinstance(current, dict):
                    merged[key] = {**current, **value}
                else:
                    merged[key] = value
        return merged

    setLogLevel = set_log_level
    setDatafile = set_datafile
    setStickyFeatures = set_sticky_features
    setStickyVariables = set_sticky_variables
    getRevision = get_revision
    getSchemaVersion = get_schema_version
    getSegment = get_segment
    getFeatureKeys = get_feature_keys
    getVariableKeys = get_variable_keys
    hasVariations = has_variations
    getFeature = get_feature
    addModule = add_module
    removeModule = remove_module
    setContext = set_context
    getContext = get_context
    evaluateFlag = evaluate_flag
    isEnabled = is_enabled
    evaluateVariation = evaluate_variation
    getVariation = get_variation
    evaluateVariable = evaluate_variable
    getVariable = get_variable
    getVariableBoolean = get_variable_boolean
    getVariableString = get_variable_string
    getVariableInteger = get_variable_integer
    getVariableNumber = get_variable_number
    getVariableArray = get_variable_array
    getVariableObject = get_variable_object
    getVariableJSON = get_variable_json
    getFeatureEvaluations = get_feature_evaluations
    getVariableEvaluations = get_variable_evaluations


def create_featurevisor(options: dict[str, Any] | None = None) -> Featurevisor:
    return Featurevisor(options or {})
