from __future__ import annotations

import threading
import uuid
from typing import Any, Callable

from .conditions import MISSING

DiagnosticHandler = Callable[[dict[str, Any]], None]


class PackageEvaluationScope:
    """What a package evaluation's callback reads with: the context after every
    module's beforeEvaluation, as a getter's conditions see it, and conditions
    answered and values read with it in the evaluation's one dependency session.

    Use a scope only inside the callback it is passed to, one call at a time,
    since its conditions answer in that one session. Separate package
    evaluations are safe from many threads."""

    def __init__(self, context: Any, match: Callable[..., bool],
                 read: Callable[[dict[str, Any]], Any] = lambda source: MISSING) -> None:
        # A dict, unless a module's beforeEvaluation returned a context of another kind.
        self.context: Any = context
        self._match = match
        self._read = read

    def match_conditions(self, conditions: Any, readers: dict[str, Callable[[str], Any]] | None = None) -> bool:
        """Answers conditions as the module API's match_conditions does, with
        readers for leaves only the package knows, such as "input". In read, a
        condition that cannot be answered reports evaluation_error and does not
        match. In evaluate, it raises, and so does every later one, so the
        evaluation answers error."""
        return self._match(conditions, readers)

    matchConditions = match_conditions

    def read(self, source: dict[str, Any]) -> Any:
        """Reads a value as a condition's valueFrom does, in the same session: an attribute
        of the context, or a global or a feature's variable, with sticky values and
        modules, and a path into it as a list. Answers conditions.MISSING when there is no
        value, which a null is not. A read that fails reports evaluation_error and answers
        MISSING in read, and raises in evaluate, which answers error whatever the callback
        does with it."""
        return self._read(source)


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
        self.observe_evaluation = options.get("observeEvaluation") or options.get("observe_evaluation")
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


class Membership:
    """The modules at one moment, whether any takes part in each phase, and those with
    observe_evaluation alone. Built whole whenever modules change and published with one
    write, so a phase reads one membership when it starts, never a mix of old and new."""

    __slots__ = ("modules", "before", "after", "bucket_key", "bucket_value", "observers")

    def __init__(self, modules: tuple[FeaturevisorModule, ...]) -> None:
        self.modules = modules
        # Which phases any module takes part in is known up front, so a getter skips the
        # others, and a module without hooks, such as a package's, costs evaluations nothing.
        self.before = any(module.before_evaluation for module in modules)
        self.after = any(module.after_evaluation for module in modules)
        self.bucket_key = any(module.bucket_key for module in modules)
        self.bucket_value = any(module.bucket_value for module in modules)
        self.observers = tuple(module for module in modules if module.observe_evaluation)


_NO_MODULES = Membership(())


class ModulesManager:
    def __init__(
        self,
        *,
        modules: list[dict[str, Any] | FeaturevisorModule] | None = None,
        report_diagnostic: Callable[[dict[str, Any], FeaturevisorModule | None], None] | None = None,
        module_api_factory: Callable[[FeaturevisorModule], dict[str, Any]] | None = None,
        clear_module_diagnostic_subscriptions: Callable[[FeaturevisorModule], None] | None = None,
    ) -> None:
        # Replaced whole on every change, so an active phase keeps the membership it started with.
        self.membership = _NO_MODULES
        # Membership changes read the membership and replace it, so two threads adding at once
        # must not lose one, and a name is held from its check through setup to publication.
        # Evaluations read the membership without it.
        self._membership_lock = threading.Lock()
        self._pending_names: set[str] = set()
        self.report_diagnostic = report_diagnostic
        self.module_api_factory = module_api_factory
        self.clear_module_diagnostic_subscriptions = clear_module_diagnostic_subscriptions

        for module in modules or []:
            self.add(module)

    # The current membership's parts, for code that reads one of them alone. A phase reads
    # `membership` once and takes every part from it.
    @property
    def modules(self) -> tuple[FeaturevisorModule, ...]:
        return self.membership.modules

    @property
    def observers(self) -> tuple[FeaturevisorModule, ...]:
        return self.membership.observers

    @property
    def has_before_evaluation(self) -> bool:
        return self.membership.before

    @property
    def has_after_evaluation(self) -> bool:
        return self.membership.after

    @property
    def has_bucket_key(self) -> bool:
        return self.membership.bucket_key

    @property
    def has_bucket_value(self) -> bool:
        return self.membership.bucket_value

    def add(self, module: dict[str, Any] | FeaturevisorModule):
        module = FeaturevisorModule(module) if isinstance(module, dict) else module
        if module is None:
            return None

        # The name is held from here until the module is published or given up, so of
        # several threads adding one name at once, only one sets its module up.
        name = module.name
        with self._membership_lock:
            duplicate = bool(name) and (name in self._pending_names
                                        or any(existing.name == name for existing in self.membership.modules))
            if not duplicate and name:
                self._pending_names.add(name)
        if duplicate:
            self._report_duplicate(module)
            return None

        try:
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
                            "moduleName": name,
                            "originalError": exc,
                        },
                        None,
                    )
                    self._close_module(module)
                    return None

            # Replace the membership whole, so an active phase keeps the one it started with.
            with self._membership_lock:
                self.membership = Membership((*self.membership.modules, module))
        finally:
            if name:
                with self._membership_lock:
                    self._pending_names.discard(name)

        def remove() -> None:
            self.remove(module)

        return remove

    def remove(self, name_or_module: str | FeaturevisorModule) -> None:
        removed: list[FeaturevisorModule] = []
        kept: list[FeaturevisorModule] = []
        with self._membership_lock:
            for module in self.membership.modules:
                matches = module is name_or_module or module.name == name_or_module
                if matches:
                    removed.append(module)
                else:
                    kept.append(module)
            if removed:
                self.membership = Membership(tuple(kept)) if kept else _NO_MODULES

        for module in removed:
            if self.clear_module_diagnostic_subscriptions:
                self.clear_module_diagnostic_subscriptions(module)
            self._close_module(module)

    def get_all(self) -> list[FeaturevisorModule]:
        return list(self.membership.modules)

    def run_before_evaluation_modules(self, options: dict[str, Any], on_option: Callable[[dict[str, Any]], None] | None = None,
                                      membership: Membership | None = None) -> dict[str, Any]:
        """Runs every module's beforeEvaluation in registration order, each given what the one
        before returned, with the membership the phase started with. A module that returns no
        options fails the evaluation, as one that raises does, naming the module, and the
        caller then goes on with the options it began with."""
        current = options
        if on_option:
            on_option(current)
        for module in (membership or self.membership).modules:
            if not module.before_evaluation:
                continue
            current = module.before_evaluation(current)
            if not isinstance(current, dict):
                raise TypeError(f"beforeEvaluation of {module.name or 'a module'} returned no options")
            if on_option:
                on_option(current)
        return current

    def run_bucket_key_modules(self, options: dict[str, Any], membership: Membership | None = None) -> str:
        bucket_key = options["bucketKey"]
        for module in (membership or self.membership).modules:
            bucket_key = module.call_bucket_key({**options, "bucketKey": bucket_key})
        return bucket_key

    def run_bucket_value_modules(self, options: dict[str, Any], membership: Membership | None = None) -> int:
        bucket_value = options["bucketValue"]
        for module in (membership or self.membership).modules:
            bucket_value = module.call_bucket_value({**options, "bucketValue": bucket_value})
        return bucket_value

    def run_after_evaluation_modules(self, evaluation: dict[str, Any], options: dict[str, Any],
                                     membership: Membership | None = None) -> dict[str, Any]:
        """Runs every module's afterEvaluation in registration order, with the membership the
        phase started with. An evaluation a module returns new without a key gets the one the
        evaluation had, on a copy, so nothing observes it keyless and no module's own dict is
        written into."""
        current = evaluation
        keyed = "key" in evaluation
        for module in (membership or self.membership).modules:
            if not module.after_evaluation:
                continue
            current = module.after_evaluation(current, options)
            # An evaluation fails in any phase rather than reaching the caller as nothing.
            if not isinstance(current, dict):
                raise TypeError(f"afterEvaluation of {module.name or 'a module'} returned no evaluation")
            if keyed and "key" not in current:
                current = {**current, "key": evaluation["key"]}
        return current

    def observe(self, evaluation: dict[str, Any], context: Any, source: str, failed: dict[str, object],
                observers: tuple[FeaturevisorModule, ...] | None = None) -> None:
        """Hands an evaluation the caller gets to every module that observes, with where it
        came from and the context after every beforeEvaluation, with the observers the caller
        read as the phase started. What an observer returns is ignored. One that raises
        changes nothing, the modules after it still observe, and it is reported once per
        module in `failed`, the record of the datafile the evaluation read. Nothing raised
        while reporting it, such as by a diagnostic handler, stops the observers after it."""
        options = {"source": source, "context": context}
        for module in self.membership.observers if observers is None else observers:
            hook = module.observe_evaluation
            if hook is None:
                continue
            try:
                hook(evaluation, options)
            except Exception as error:
                # Of two threads failing at once, only the one whose claim is kept reports it.
                claim = object()
                if failed.setdefault(module.id, claim) is not claim:
                    continue
                try:
                    self._report({
                        "level": "error",
                        "code": "module_observer_error",
                        "message": "observeEvaluation failed",
                        "moduleName": module.name,
                        "originalError": error,
                        "details": {"type": evaluation.get("type"), "key": evaluation.get("key")},
                    }, None)
                except Exception:  # noqa: BLE001
                    pass  # The report is the last thing an observer's failure does.

    def close_all(self) -> None:
        with self._membership_lock:
            modules = self.membership.modules
            self.membership = _NO_MODULES
        for module in modules:
            if self.clear_module_diagnostic_subscriptions:
                self.clear_module_diagnostic_subscriptions(module)
            self._close_module(module)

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

    def _report_duplicate(self, module: FeaturevisorModule) -> None:
        self._report(
            {
                "level": "error",
                "code": "duplicate_module",
                "message": "Duplicate module name",
                "moduleName": module.name,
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
