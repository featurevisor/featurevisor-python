from __future__ import annotations

import uuid
from typing import Any, Callable

DiagnosticHandler = Callable[[dict[str, Any]], None]


class PackageEvaluationScope:
    """What a package evaluation's callback reads with: the context after every
    module's beforeEvaluation, as a getter's conditions see it, and conditions
    answered with it in the evaluation's one dependency session.

    That session is not safe for threads. Conditions that read only attributes
    and the package's readers may be matched from several threads in one scope,
    each call with its own readers, but match those that read a feature, a
    variable or a segment needing the session from one thread at a time.
    Separate package evaluations are safe from many threads."""

    def __init__(self, context: dict[str, Any], match: Callable[..., bool]) -> None:
        self.context = context
        self._match = match

    def match_conditions(self, conditions: Any, readers: dict[str, Callable[[str], Any]] | None = None) -> bool:
        """Answers conditions as the module API's match_conditions does, with
        readers for leaves only the package knows, such as "input"."""
        return self._match(conditions, readers)

    matchConditions = match_conditions


class FeaturevisorModule:
    def __init__(self, options: dict[str, Any] | None = None) -> None:
        options = options or {}
        self.id = str(uuid.uuid4())
        self.name = options.get("name")
        self.setup = options.get("setup")
        self.bucket_key = options.get("bucketKey") or options.get("bucket_key")
        self.bucket_value = options.get("bucketValue") or options.get("bucket_value")
        self.before_evaluation = options.get("beforeEvaluation") or options.get("before_evaluation")
        self.after_evaluation = options.get("afterEvaluation") or options.get("after_evaluation")
        self.close = options.get("close")

    def call_setup(self, api: dict[str, Any]) -> None:
        if self.setup:
            self.setup(api)

    def call_bucket_key(self, options: dict[str, Any]) -> str:
        if not self.bucket_key:
            return options["bucketKey"]
        return self.bucket_key(options)

    def call_bucket_value(self, options: dict[str, Any]) -> int:
        if not self.bucket_value:
            return options["bucketValue"]
        return self.bucket_value(options)

    def call_before_evaluation(self, options: dict[str, Any]) -> dict[str, Any]:
        if not self.before_evaluation:
            return options
        return self.before_evaluation(options)

    def call_after_evaluation(self, evaluation: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
        if not self.after_evaluation:
            return evaluation
        return self.after_evaluation(evaluation, options)

    def call_close(self) -> None:
        if self.close:
            self.close()


class ModulesManager:
    def __init__(
        self,
        *,
        modules: list[dict[str, Any] | FeaturevisorModule] | None = None,
        report_diagnostic: Callable[[dict[str, Any], FeaturevisorModule | None], None] | None = None,
        module_api_factory: Callable[[FeaturevisorModule], dict[str, Any]] | None = None,
        clear_module_diagnostic_subscriptions: Callable[[FeaturevisorModule], None] | None = None,
    ) -> None:
        self.modules: list[FeaturevisorModule] = []
        self.has_before_evaluation = self.has_after_evaluation = False
        self.has_bucket_key = self.has_bucket_value = False
        self.report_diagnostic = report_diagnostic
        self.module_api_factory = module_api_factory
        self.clear_module_diagnostic_subscriptions = clear_module_diagnostic_subscriptions

        for module in modules or []:
            self.add(module)

    def _set_modules(self, modules: list[FeaturevisorModule]) -> None:
        # The list is replaced whole on every change, so which phases any module
        # takes part in is known up front, and a getter skips the others. A
        # module without hooks, such as a package's, costs evaluations nothing.
        self.modules = modules
        if not modules:
            self.has_before_evaluation = self.has_after_evaluation = False
            self.has_bucket_key = self.has_bucket_value = False
            return
        self.has_before_evaluation = any(module.before_evaluation for module in modules)
        self.has_after_evaluation = any(module.after_evaluation for module in modules)
        self.has_bucket_key = any(module.bucket_key for module in modules)
        self.has_bucket_value = any(module.bucket_value for module in modules)

    def add(self, module: dict[str, Any] | FeaturevisorModule):
        module = FeaturevisorModule(module) if isinstance(module, dict) else module
        if module is None:
            return None

        if module.name and any(existing.name == module.name for existing in self.modules):
            self._report(
                {
                    "level": "error",
                    "code": "duplicate_module",
                    "message": "Duplicate module name",
                    "moduleName": module.name,
                },
                None,
            )
            return None

        if self.module_api_factory:
            try:
                module.call_setup(self.module_api_factory(module))
            except Exception as exc:
                if self.clear_module_diagnostic_subscriptions:
                    self.clear_module_diagnostic_subscriptions(module)
                self._report(
                    {
                        "level": "error",
                        "code": "module_setup_error",
                        "message": "Module setup failed",
                        "moduleName": module.name,
                        "originalError": exc,
                    },
                    None,
                )
                self._close_module(module)
                return None

        # Replace membership so an active phase keeps its starting list.
        self._set_modules([*self.modules, module])

        def remove() -> None:
            self.remove(module)

        return remove

    def remove(self, name_or_module: str | FeaturevisorModule) -> None:
        removed: list[FeaturevisorModule] = []
        kept: list[FeaturevisorModule] = []
        for module in self.modules:
            matches = module is name_or_module or module.name == name_or_module
            if matches:
                removed.append(module)
            else:
                kept.append(module)
        self._set_modules(kept)

        for module in removed:
            if self.clear_module_diagnostic_subscriptions:
                self.clear_module_diagnostic_subscriptions(module)
            self._close_module(module)

    def get_all(self) -> list[FeaturevisorModule]:
        return list(self.modules)

    def run_before_evaluation_modules(self, options: dict[str, Any], on_option: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        current = options
        if on_option:
            on_option(current)
        for module in self.modules:
            current = module.call_before_evaluation(current)
            if on_option and isinstance(current, dict):
                on_option(current)
        return current

    def run_bucket_key_modules(self, options: dict[str, Any]) -> str:
        bucket_key = options["bucketKey"]
        for module in self.modules:
            bucket_key = module.call_bucket_key({**options, "bucketKey": bucket_key})
        return bucket_key

    def run_bucket_value_modules(self, options: dict[str, Any]) -> int:
        bucket_value = options["bucketValue"]
        for module in self.modules:
            bucket_value = module.call_bucket_value({**options, "bucketValue": bucket_value})
        return bucket_value

    def run_after_evaluation_modules(self, evaluation: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
        current = evaluation
        for module in self.modules:
            current = module.call_after_evaluation(current, options)
        return current

    def close_all(self) -> None:
        for module in self.modules:
            if self.clear_module_diagnostic_subscriptions:
                self.clear_module_diagnostic_subscriptions(module)
            self._close_module(module)
        self._set_modules([])

    def _close_module(self, module: FeaturevisorModule) -> None:
        try:
            module.call_close()
        except Exception as exc:
            self._report(
                {
                    "level": "error",
                    "code": "module_close_error",
                    "message": "Module close failed",
                    "moduleName": module.name,
                    "originalError": exc,
                },
                None,
            )

    def _report(self, diagnostic: dict[str, Any], module: FeaturevisorModule | None = None) -> None:
        if self.report_diagnostic:
            self.report_diagnostic(diagnostic, module)

    getAll = get_all
    runBeforeEvaluationModules = run_before_evaluation_modules
    runBucketKeyModules = run_bucket_key_modules
    runBucketValueModules = run_bucket_value_modules
    runAfterEvaluationModules = run_after_evaluation_modules
    closeAll = close_all
