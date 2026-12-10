"""The evaluation contract: every evaluation, a getter's or a package's, runs beforeEvaluation,
the evaluation, afterEvaluation and observeEvaluation once each. These hold what no fixture
carries, as JavaScript's evaluationContract.spec.ts does, and what the ports learned."""

from __future__ import annotations

import collections
import datetime as dt
import decimal
import enum
import gc
import sys
import threading
import time
import types
import unittest
import uuid
import weakref
from collections.abc import Mapping
from typing import Any

from featurevisor import FeaturevisorModule, create_featurevisor
from featurevisor.evaluate import EvaluationReason


def datafile(revision: str = "1") -> dict[str, Any]:
    everyone = {"key": "everyone", "conditions": "*", "percentage": 100000}
    return {
        "schemaVersion": "4",
        "revision": revision,
        "segments": {},
        "features": {
            "paid": {"hash": "f1", "bucketBy": "userId", "traffic": [everyone]},
            "plain": {
                "hash": "f2", "bucketBy": "userId",
                "variations": [{"value": "control"}, {"value": "treatment"}],
                "variablesSchema": {"limit": {"type": "integer", "defaultValue": 5}},
                "traffic": [{**everyone, "allocation": [{"variation": "treatment", "range": [0, 100000]}]}],
            },
            "checkout": {"hash": "f3", "bucketBy": "userId",
                         "traffic": [{"key": "paying", "conditions": [{"feature": "paid"}], "percentage": 100000}]},
            "beta": {"hash": "f4", "bucketBy": "userId", "traffic": [{
                "key": "light", "conditions": [{"variable": "theme", "operator": "equals", "value": "light"}],
                "percentage": 100000}]},
            "loop": {"hash": "f5", "bucketBy": "userId",
                     "traffic": [{"key": "self", "conditions": [{"feature": "loop"}], "percentage": 100000}]},
            "twice": {"hash": "f6", "bucketBy": "userId", "traffic": [
                {"key": "dutch", "conditions": [{"feature": "paid"}, {"attribute": "country", "operator": "equals", "value": "nl"}],
                 "percentage": 100000},
                {"key": "paying", "conditions": [{"feature": "paid"}], "percentage": 100000},
            ]},
            "old": {"hash": "f7", "bucketBy": "userId", "deprecated": True,
                    "variablesSchema": {"size": {"type": "integer", "defaultValue": 1, "deprecated": True}},
                    "traffic": [everyone]},
        },
        "variables": {
            "theme": {"hash": "v1", "type": "string", "defaultValue": "light"},
            "retired": {"hash": "v2", "type": "string", "defaultValue": "gone", "deprecated": True},
            "gated": {"hash": "v3", "type": "string", "defaultValue": "on", "conditions": {"feature": "paid"}},
        },
        "tests": {"first": {"value": revision}},
    }


def observer(seen: list[str], name: str = "audit", **extra: Any) -> dict[str, Any]:
    def observe(evaluation: dict[str, Any], options: dict[str, Any]) -> None:
        seen.append(f"{evaluation['type']} {evaluation.get('key')} {evaluation['reason']} {options['source']}")

    return {"name": name, "observeEvaluation": observe, **extra}


def setup(modules: list[Any] | None = None, **options: Any):
    api: dict[str, Any] = {}
    diagnostics: list[str] = []
    f = create_featurevisor({
        "datafile": datafile(), "logLevel": "error", "context": {"userId": "user-1"},
        "onDiagnostic": lambda diagnostic: diagnostics.append(diagnostic["code"]),
        **options,
    })
    for module in modules or []:
        f.add_module(module)
    f.add_module({"name": "@featurevisor/test", "setup": api.update})
    return f, api, diagnostics


class ObserveEvaluationTests(unittest.TestCase):
    def test_sees_every_application_read_once_with_its_key_and_the_context_after_every_before(self) -> None:
        seen: list[str] = []
        contexts: list[Any] = []

        def observe(evaluation, options):
            seen.append(f"{evaluation['type']} {evaluation['key']} {evaluation['reason']} {options['source']}")
            contexts.append(options["context"].get("region"))

        f, _, _ = setup([{
            "name": "audit",
            "beforeEvaluation": lambda options: {**options, "context": {**options["context"], "region": "eu"}},
            "observeEvaluation": observe,
        }])

        self.assertTrue(f.is_enabled("paid"))
        self.assertEqual(f.get_variation("plain"), "treatment")
        self.assertEqual(f.get_variable("plain", "limit"), 5)
        self.assertEqual(f.get_variable("theme"), "light")

        self.assertEqual(seen, [
            "flag paid rule application",
            "variation plain allocated application",
            "variable plain variable_default application",
            "variable theme variable_default application",
        ])
        self.assertEqual(contexts, ["eu", "eu", "eu", "eu"])

    def test_sees_dependencies_as_their_own_evaluations_before_the_one_that_asked(self) -> None:
        seen: list[str] = []
        f, _, _ = setup([observer(seen)])

        self.assertTrue(f.is_enabled("checkout"))
        self.assertTrue(f.is_enabled("beta"))
        self.assertEqual(f.get_variable("gated"), "on")

        self.assertEqual(seen, [
            "flag paid rule dependency",
            "flag checkout rule application",
            "variable theme variable_default dependency",
            "flag beta rule application",
            "flag paid rule dependency",
            "variable gated variable_default application",
        ])

    def test_observes_a_dependency_read_twice_once_whatever_numbers_or_dates_the_context_holds(self) -> None:
        context = {
            "score": float("nan"), "limit": float("inf"), "floor": float("-inf"), "zero": -0.0,
            "when": dt.datetime(2026, 12, 9, tzinfo=dt.timezone.utc), "naive": dt.datetime(2026, 12, 9, 8, 30),
            "day": dt.date(2026, 12, 9), "nested": {"values": [float("nan"), -0.0, {"at": dt.datetime(2026, 1, 1)}]},
        }
        for name, extra in [("everything", context), *(((key,), {key: value}) for key, value in context.items())]:
            with self.subTest(context=name):
                seen: list[str] = []
                after: list[str] = []
                f, api, _ = setup([observer(seen, afterEvaluation=lambda evaluation, options: after.append(
                    f"{evaluation['type']} {evaluation.get('key')}") or evaluation)])

                self.assertTrue(f.is_enabled("twice", extra))
                answer = api["evaluate"]({"type": "test", "key": "first", "context": extra}, lambda scope: {
                    "reason": "answered",
                    "details": [scope.match_conditions([{"feature": "paid"}]), scope.match_conditions([{"feature": "paid"}])],
                })

                self.assertEqual(answer["details"], [True, True])
                self.assertEqual(seen, [
                    "flag paid rule dependency", "flag twice rule application",
                    "flag paid rule dependency", "test first answered application",
                ])
                # afterEvaluation saw each dependency once too, since the memo held.
                self.assertEqual(after, ["flag paid", "flag twice", "flag paid", "test first"])

    def test_observes_a_dependency_read_twice_once_whatever_collection_the_context_holds(self) -> None:
        point = collections.namedtuple("point", "x y")
        collections_ = {
            "read only mapping": types.MappingProxyType({"a": 1, "b": [1, 2]}),
            "user dict": collections.UserDict({"a": 1}),
            "ordered dict": collections.OrderedDict([("b", 2), ("a", 1)]),
            "default dict": collections.defaultdict(list, {"a": [1]}),
            "tuple": (1, "two", None),
            "named tuple": point(1, 2),
            "user list": collections.UserList([1, 2]),
            "deque": collections.deque([1, 2]),
            "set": {1, 2, "three"},
            "frozen set": frozenset({1, 2}),
            "range": range(3),
            "bytes": b"bytes",
            "byte array": bytearray(b"bytes"),
            "nested": {"list": [types.MappingProxyType({"set": frozenset({(1, 2)})})]},
        }
        for name, value in collections_.items():
            with self.subTest(collection=name):
                seen: list[str] = []
                f, _, _ = setup([observer(seen)])

                self.assertTrue(f.is_enabled("twice", {"held": value}))

                self.assertEqual(seen, ["flag paid rule dependency", "flag twice rule application"])

    def test_a_dependency_is_observed_once_for_each_evaluation_that_reads_it(self) -> None:
        seen: list[str] = []
        f, _, _ = setup([observer(seen)])
        f.set_datafile({**datafile(), "features": {**datafile()["features"], "both": {
            "hash": "f8", "bucketBy": "userId",
            "traffic": [{"key": "all", "conditions": [{"feature": "checkout"}, {"feature": "paid"}], "percentage": 100000}],
        }}}, True)

        self.assertTrue(f.is_enabled("both"))

        # paid is read by checkout and by both, each its own requester.
        self.assertEqual(seen, [
            "flag paid rule dependency", "flag checkout rule dependency",
            "flag paid rule dependency", "flag both rule application",
        ])

    def test_sees_bulk_reads_as_bulk_and_a_childs_other_reads_as_application(self) -> None:
        seen: list[str] = []
        f, _, _ = setup([observer(seen)])

        f.get_feature_evaluations({}, ["paid", "plain"])
        f.get_variable_evaluations({}, ["theme"])
        child = f.spawn({"userId": "user-2"})
        child.is_enabled("paid")
        child.get_feature_evaluations({}, ["paid"])
        child.get_variable_evaluations({}, ["gated"])

        self.assertEqual(seen, [
            "flag paid rule bulk",
            "flag plain rule bulk", "variation plain allocated bulk", "variable plain variable_default bulk",
            "variable theme variable_default bulk",
            "flag paid rule application",
            "flag paid rule bulk",
            "flag paid rule dependency", "variable gated variable_default bulk",
        ])

    def test_sees_what_an_observer_reads_during_a_bulk_read_as_application(self) -> None:
        seen: list[str] = []
        reading = [False]
        f: Any = None

        def observe(evaluation, options):
            seen.append(f"{evaluation['type']} {evaluation['key']} {options['source']}")
            # A guard, since the observer sees its own read too.
            if reading[0]:
                return
            reading[0] = True
            f.is_enabled("paid")
            reading[0] = False

        f, _, _ = setup([{"name": "reader", "observeEvaluation": observe}])
        f.get_feature_evaluations({}, ["paid"])

        self.assertEqual(seen, ["flag paid bulk", "flag paid application"])

    def test_sees_a_read_on_another_thread_during_a_bulk_read_as_application(self) -> None:
        seen: list[str] = []
        lock = threading.Lock()
        started = threading.Event()
        finished = threading.Event()

        def observe(evaluation, options):
            with lock:
                seen.append(f"{evaluation['key']} {options['source']} {threading.current_thread().name}")
            # The bulk read waits on its first read until the other thread has read.
            if threading.current_thread().name == "bulk" and not started.is_set():
                started.set()
                finished.wait(5)

        f, _, _ = setup([{"name": "audit", "observeEvaluation": observe}])
        bulk = threading.Thread(target=lambda: f.get_feature_evaluations({}, ["paid", "checkout"]), name="bulk")
        bulk.start()
        self.assertTrue(started.wait(5))
        other = threading.Thread(target=lambda: f.is_enabled("checkout"), name="other")
        other.start()
        other.join(5)
        finished.set()
        bulk.join(5)

        self.assertEqual(sorted(seen), sorted([
            "paid bulk bulk", "paid dependency bulk", "checkout bulk bulk",
            "paid dependency other", "checkout application other",
        ]))

    def test_reads_the_observers_when_observing_begins_so_one_removed_during_after_does_not_observe(self) -> None:
        calls: list[str] = []
        f: Any = None

        def remove(evaluation, options):
            f.remove_module("removed")
            return evaluation

        f, _, _ = setup([
            {"name": "remover", "afterEvaluation": remove},
            {"name": "removed", "close": lambda: calls.append("close"), "observeEvaluation": lambda e, o: calls.append("observe")},
        ])
        f.is_enabled("paid")

        self.assertEqual(calls, ["close"])

    def test_sees_what_after_returned_and_errors_which_after_never_gets(self) -> None:
        after: list[str] = []
        seen: list[Any] = []

        def before(options):
            if options["type"] == "flag" and options.get("featureKey") == "plain":
                raise RuntimeError("boom")
            return options

        def change(evaluation, options):
            after.append(f"{evaluation['type']} {evaluation['key']}")
            return {**evaluation, "enabled": False} if evaluation["type"] == "flag" else evaluation

        f, _, diagnostics = setup([{
            "name": "kill switch", "beforeEvaluation": before, "afterEvaluation": change,
            "observeEvaluation": lambda evaluation, options: seen.append(
                (evaluation["key"], evaluation["reason"], evaluation.get("enabled"))),
        }])

        self.assertFalse(f.is_enabled("paid"))
        self.assertFalse(f.is_enabled("plain"))

        self.assertEqual(after, ["flag paid"])
        self.assertEqual(seen, [("paid", "rule", False), ("plain", "error", None)])
        self.assertEqual(diagnostics, ["evaluation_error"])

    def test_ignores_what_an_observer_returns_and_reports_one_that_raises_once_per_module_and_revision(self) -> None:
        seen: list[str] = []

        def broken(evaluation, options):
            if evaluation["key"] == "paid":
                raise RuntimeError("observer failed")
            return {**evaluation, "enabled": False}

        f, _, diagnostics = setup([{"name": "broken", "observeEvaluation": broken}, observer(seen)])

        self.assertTrue(f.is_enabled("paid"))
        self.assertTrue(f.is_enabled("paid"))
        self.assertEqual(f.get_variable("theme"), "light")
        # The observers after it still see every evaluation.
        self.assertEqual([item.split()[1] for item in seen], ["paid", "paid", "theme"])
        self.assertEqual(diagnostics.count("module_observer_error"), 1)

        f.set_datafile(datafile("2"), True)
        f.is_enabled("paid")
        self.assertEqual(diagnostics.count("module_observer_error"), 2)

    def test_reports_an_observer_error_with_the_module_and_the_evaluation(self) -> None:
        reported: list[dict[str, Any]] = []

        def broken(evaluation, options):
            raise RuntimeError("observer failed")

        f = create_featurevisor({"datafile": datafile(), "logLevel": "error", "context": {"userId": "user-1"},
                                 "onDiagnostic": reported.append, "modules": [{"name": "broken", "observeEvaluation": broken}]})
        f.is_enabled("paid")

        self.assertEqual(len(reported), 1)
        self.assertEqual(reported[0]["level"], "error")
        self.assertEqual(reported[0]["code"], "module_observer_error")
        self.assertEqual(reported[0]["moduleName"], "broken")
        self.assertEqual(str(reported[0]["originalError"]), "observer failed")
        self.assertEqual(reported[0]["details"], {"type": "flag", "key": "paid"})

    def test_observes_through_a_module_with_only_observe_evaluation_by_either_name_and_a_module_object(self) -> None:
        seen: list[str] = []
        f, _, _ = setup([
            {"observe_evaluation": lambda evaluation, options: seen.append(f"snake {evaluation['key']}")},
            FeaturevisorModule({"observeEvaluation": lambda evaluation, options: seen.append(f"object {evaluation['key']}")}),
        ])
        f.is_enabled("paid")

        self.assertEqual(seen, ["snake paid", "object paid"])

    def test_hands_the_callers_own_evaluation_to_observers(self) -> None:
        kept: list[Any] = []
        f, _, _ = setup([{"name": "keep", "observeEvaluation": lambda evaluation, options: kept.append(evaluation)}])

        evaluation = f.evaluate_flag("paid")

        self.assertIs(kept[0], evaluation)

    def test_lets_an_interrupt_from_an_observer_through_and_keeps_working(self) -> None:
        interrupt = [True]

        def observe(evaluation, options):
            if interrupt[0]:
                raise KeyboardInterrupt()

        f, _, diagnostics = setup([{"name": "interrupted", "observeEvaluation": observe}])

        with self.assertRaises(KeyboardInterrupt):
            f.is_enabled("checkout")
        interrupt[0] = False
        self.assertTrue(f.is_enabled("checkout"))
        self.assertEqual(diagnostics, [])


class KeyTests(unittest.TestCase):
    def test_sets_key_on_every_evaluation_the_feature_read_a_redirected_one_included(self) -> None:
        def redirect(options):
            if options["type"] == "flag" and options.get("featureKey") == "renamed":
                return {**options, "featureKey": "paid"}
            return options

        f, _, _ = setup([{"name": "redirect", "beforeEvaluation": redirect}])

        self.assertEqual(f.evaluate_flag("paid")["key"], "paid")
        redirected = f.evaluate_flag("renamed")
        self.assertEqual((redirected["key"], redirected["featureKey"]), ("paid", "paid"))
        self.assertEqual(f.evaluate_variation("plain")["key"], "plain")
        self.assertEqual(f.evaluate_variable("plain", "limit")["key"], "plain")
        self.assertEqual(f.evaluate_variable("theme")["key"], "theme")
        missing = f.evaluate_flag("missing")
        self.assertEqual((missing["key"], missing["reason"]), ("missing", "feature_not_found"))
        self.assertEqual(f.evaluate_variable("missing")["key"], "missing")

    def test_sets_key_without_any_module_on_every_detailed_getter(self) -> None:
        f = create_featurevisor({"datafile": datafile(), "logLevel": "fatal", "context": {"userId": "user-1"}})

        self.assertEqual(f.evaluate_flag("checkout")["key"], "checkout")
        self.assertEqual(f.evaluate_flag("loop")["key"], "loop")
        self.assertEqual(f.evaluate_variation("paid")["key"], "paid")
        self.assertEqual(f.evaluate_variable("theme")["key"], "theme")

    def test_names_a_failed_evaluation_by_the_feature_a_module_redirected_to_with_its_context(self) -> None:
        seen: list[Any] = []

        def redirect(options):
            if options.get("featureKey") == "paid":
                return {**options, "featureKey": "loop", "context": {**options["context"], "region": "eu"}}
            return options

        f, _, diagnostics = setup([{
            "name": "redirect", "beforeEvaluation": redirect,
            "observeEvaluation": lambda evaluation, options: seen.append(
                (evaluation["key"], evaluation["featureKey"], evaluation["reason"], options["context"].get("region"))),
        }])

        evaluation = f.evaluate_flag("paid")

        self.assertEqual((evaluation["key"], evaluation["featureKey"], evaluation["reason"]), ("loop", "loop", "error"))
        self.assertEqual(seen, [("loop", "loop", "error", "eu")])
        self.assertEqual(diagnostics, ["evaluation_error"])

    def test_a_before_phase_that_raises_leaves_none_of_its_changes(self) -> None:
        seen: list[Any] = []

        def redirect(options):
            if options.get("featureKey") == "paid":
                return {**options, "featureKey": "checkout", "context": {**options["context"], "region": "eu"}}
            return options

        def fail(options):
            if options.get("featureKey") == "checkout":
                raise RuntimeError("module failed")
            return options

        observe = {"name": "audit", "observeEvaluation": lambda evaluation, options: seen.append(
            (evaluation["key"], evaluation["featureKey"], evaluation["reason"], options["context"].get("region")))}
        f, _, _ = setup([{"name": "redirect", "beforeEvaluation": redirect}, {"name": "fail", "beforeEvaluation": fail}, observe])

        evaluation = f.evaluate_flag("paid")

        self.assertEqual((evaluation["key"], evaluation["featureKey"], evaluation["reason"]), ("paid", "paid", "error"))
        self.assertEqual(seen, [("paid", "paid", "error", None)])

    def test_names_a_global_variable_redirected_by_a_module_and_failed_by_another(self) -> None:
        seen: list[Any] = []

        def redirect(options):
            if options.get("variableKey") == "theme":
                return {**options, "variableKey": "gated"}
            return options

        def fail(evaluation, options):
            if evaluation.get("key") == "gated":
                raise RuntimeError("after failed")
            return evaluation

        f, _, _ = setup([{"name": "redirect", "beforeEvaluation": redirect, "afterEvaluation": fail,
                          "observeEvaluation": lambda evaluation, options: seen.append(
                              (evaluation["type"], evaluation["key"], evaluation["reason"]))}])

        evaluation = f.evaluate_variable("theme")

        self.assertEqual((evaluation["key"], evaluation["variableKey"], evaluation["reason"]), ("gated", "gated", "error"))
        self.assertNotIn("featureKey", evaluation)
        self.assertEqual(seen[-1], ("variable", "gated", "error"))

    def test_puts_key_in_the_evaluation_every_diagnostic_carries(self) -> None:
        reported: list[dict[str, Any]] = []
        f = create_featurevisor({"datafile": datafile(), "logLevel": "debug", "context": {"userId": "user-1"},
                                 "onDiagnostic": reported.append})
        reported.clear()

        f.evaluate_flag("paid")
        f.evaluate_flag("missing")
        f.evaluate_variable("retired")
        f.evaluate_variable("theme")
        f.evaluate_flag("loop")

        evaluations = [(item["code"], item["details"]["evaluation"]) for item in reported if "evaluation" in item["details"]]
        self.assertTrue(evaluations)
        for code, evaluation in evaluations:
            with self.subTest(code=code):
                self.assertIn("key", evaluation)
        codes = [code for code, _ in evaluations]
        self.assertIn("deprecated_variable", codes)
        self.assertIn("evaluation_error", codes)
        self.assertIn("feature_not_found", codes)


class PackageEvaluationTests(unittest.TestCase):
    def test_evaluate_answers_through_every_phase_with_a_new_evaluation_built_from_the_answer(self) -> None:
        calls: list[str] = []
        seen: list[Any] = []
        shared = {"reason": "answered", "details": {"value": 1}}

        def before(options):
            calls.append(f"before {options['type']}")
            return {**options, "context": {**options["context"], "region": "eu"}}

        def after(evaluation, options):
            calls.append(f"after {evaluation['type']}")
            return evaluation

        def observe(evaluation, options):
            calls.append(f"observe {evaluation['type']}")
            seen.append((evaluation, options))

        _, api, _ = setup([{"name": "phases", "beforeEvaluation": before, "afterEvaluation": after, "observeEvaluation": observe}])

        def callback(scope):
            calls.append("callback")
            return {"reason": "answered", "details": {"value": [scope.context["region"], scope.context["plan"],
                                                                 scope.match_conditions("*")]}}

        evaluation = api["evaluate"]({"type": "test", "key": "first", "context": {"plan": "pro"}}, callback)

        self.assertEqual(evaluation, {"type": "test", "key": "first", "reason": "answered", "details": {"value": ["eu", "pro", True]}})
        self.assertEqual(calls, ["before test", "callback", "after test", "observe test"])
        self.assertIs(seen[0][0], evaluation)
        self.assertEqual(seen[0][1]["source"], "application")
        self.assertEqual((seen[0][1]["context"]["region"], seen[0][1]["context"]["plan"]), ("eu", "pro"))

        # A package may answer with one shared answer, and each evaluation is a new dict.
        first = api["evaluate"]({"type": "test", "key": "first"}, lambda scope: shared)
        second = api["evaluate"]({"type": "test", "key": "first"}, lambda scope: shared)
        self.assertIsNot(first, shared)
        self.assertIsNot(first, second)
        self.assertEqual(shared, {"reason": "answered", "details": {"value": 1}})
        self.assertNotIn("details", api["evaluate"]({"type": "test", "key": "first"}, lambda scope: {"reason": "answered"}))

    def test_names_a_package_evaluation_by_the_request_whatever_a_module_returns(self) -> None:
        seen: list[str] = []
        _, api, _ = setup([observer(seen, beforeEvaluation=lambda options: {**options, "type": "other", "key": "else"})])

        evaluation = api["evaluate"]({"type": "test", "key": "first"}, lambda scope: {"reason": "answered"})
        failed = api["evaluate"]({"type": "test", "key": "second"}, lambda scope: 1 / 0)

        self.assertEqual((evaluation["type"], evaluation["key"]), ("test", "first"))
        self.assertEqual((failed["type"], failed["key"], failed["reason"]), ("test", "second", "error"))
        self.assertEqual(seen, ["test first answered application", "test second error application"])

    def test_a_failed_dependency_fails_the_answer_once_even_when_the_callback_catches_it(self) -> None:
        seen: list[str] = []
        later: list[Any] = []
        _, api, diagnostics = setup([observer(seen)])

        def callback(scope):
            try:
                scope.match_conditions([{"feature": "loop"}])
            except Exception:  # noqa: BLE001
                pass  # A package that catches broadly cannot answer in part.
            try:
                scope.match_conditions("*")
            except Exception as error:  # noqa: BLE001
                later.append(error)
            return {"reason": "answered"}

        evaluation = api["evaluate"]({"type": "test", "key": "first"}, callback)

        self.assertEqual((evaluation["type"], evaluation["key"], evaluation["reason"]), ("test", "first", "error"))
        self.assertIs(evaluation["reason"], EvaluationReason.ERROR)
        self.assertIn("Circular", str(evaluation["error"]))
        self.assertEqual(later, [evaluation["error"]])
        self.assertEqual(diagnostics.count("evaluation_error"), 1)
        self.assertEqual(seen, ["test first error application"])

    def test_an_exception_in_the_callback_or_a_module_answers_error_observed(self) -> None:
        seen: list[str] = []
        fail_in = [""]

        def before(options):
            if fail_in[0] == "before":
                raise RuntimeError("before failed")
            return options

        def after(evaluation, options):
            if fail_in[0] == "after":
                raise RuntimeError("after failed")
            return evaluation

        _, api, diagnostics = setup([observer(seen, beforeEvaluation=before, afterEvaluation=after)])
        answers = []
        for phase in ("callback", "before", "after"):
            fail_in[0] = phase

            def callback(scope, phase=phase):
                if phase == "callback":
                    raise RuntimeError("callback failed")
                return {"reason": "answered"}

            answers.append(api["evaluate"]({"type": "test", "key": "first"}, callback))

        self.assertEqual([(item["reason"], str(item["error"])) for item in answers],
                         [("error", "callback failed"), ("error", "before failed"), ("error", "after failed")])
        self.assertEqual(diagnostics.count("evaluation_error"), 3)
        self.assertEqual(seen, ["test first error application"] * 3)

    def test_evaluate_answers_error_naming_read_when_the_callback_answers_no_reason(self) -> None:
        seen: list[str] = []
        _, api, diagnostics = setup([observer(seen)])

        for answer in (True, None, {"details": {}}, {"reason": 1}):
            with self.subTest(answer=answer):
                evaluation = api["evaluate"]({"type": "test", "key": "first"}, lambda scope, answer=answer: answer)
                self.assertEqual(evaluation["reason"], "error")
                self.assertIsInstance(evaluation["error"], TypeError)
                self.assertIn("read", str(evaluation["error"]))
        self.assertEqual(diagnostics.count("evaluation_error"), 4)
        self.assertEqual(seen, ["test first error application"] * 4)

    def test_evaluate_treats_an_answered_error_as_a_raised_one(self) -> None:
        seen: list[str] = []
        after: list[str] = []
        _, api, diagnostics = setup([observer(seen, afterEvaluation=lambda evaluation, options: after.append(
            evaluation["reason"]) or evaluation)])

        evaluation = api["evaluate"]({"type": "test", "key": "first"}, lambda scope: {"reason": "error", "details": {}})

        self.assertEqual(evaluation["reason"], "error")
        self.assertIn("Raise the error instead", str(evaluation["error"]))
        self.assertNotIn("details", evaluation)
        self.assertEqual(diagnostics.count("evaluation_error"), 1)
        self.assertEqual(after, [])
        self.assertEqual(seen, ["test first error application"])

    def test_an_after_that_returns_nothing_fails_the_evaluation_a_getters_and_a_packages_alike(self) -> None:
        seen: list[str] = []
        f, api, diagnostics = setup([{"name": "forgetful", "afterEvaluation": lambda evaluation, options: None}, observer(seen)])

        flag = f.evaluate_flag("paid")
        self.assertEqual((flag["key"], flag["reason"]), ("paid", "error"))
        self.assertFalse(f.is_enabled("paid"))
        self.assertIsNone(f.get_variable("theme"))
        evaluation = api["evaluate"]({"type": "test", "key": "first"}, lambda scope: {"reason": "answered", "details": {}})

        self.assertEqual(evaluation["reason"], "error")
        self.assertIn("forgetful returned no evaluation", str(evaluation["error"]))
        self.assertEqual(diagnostics.count("evaluation_error"), 4)
        self.assertEqual(seen, ["flag paid error application", "flag paid error application",
                                "variable theme error application", "test first error application"])

    def test_read_returns_the_callbacks_result_as_released_with_no_after_and_nothing_observed(self) -> None:
        calls: list[str] = []
        _, api, _ = setup([{
            "name": "audit",
            "afterEvaluation": lambda evaluation, options: calls.append("after") or evaluation,
            "observeEvaluation": lambda evaluation, options: calls.append("observe"),
        }])

        result = api["read"]({"type": "schema", "key": "signUp", "context": {"region": "eu"}},
                             lambda scope: {"matched": scope.match_conditions("*"), "region": scope.context["region"]})

        self.assertEqual(result, {"matched": True, "region": "eu"})
        self.assertEqual(calls, [])

    def test_read_fails_only_the_condition_that_failed_with_one_evaluation_error(self) -> None:
        _, api, diagnostics = setup()

        result = api["read"]({"type": "test", "key": "first"},
                             lambda scope: [scope.match_conditions([{"feature": "loop"}]), scope.match_conditions("*")])

        self.assertEqual(result, [False, True])
        self.assertEqual(diagnostics.count("evaluation_error"), 1)

    def test_a_failed_package_evaluation_or_read_reaches_every_diagnostic_subscriber_the_callers_own_included(self) -> None:
        heard: list[str] = []
        api: dict[str, Any] = {}

        def setup_package(module_api):
            api.update(module_api)
            module_api["on_diagnostic"](lambda diagnostic: heard.append(diagnostic["message"]), {"level": "error"})

        def before(options):
            if options.get("key") == "broken":
                raise RuntimeError("before failed")
            return options

        f = create_featurevisor({"datafile": datafile(), "logLevel": "fatal"})
        f.add_module({"name": "before", "beforeEvaluation": before})
        f.add_module({"name": "package", "setup": setup_package})

        api["evaluate"]({"type": "test", "key": "first"}, lambda scope: 1 / 0)
        api["read"]({"type": "test", "key": "first"}, lambda scope: scope.match_conditions([{"feature": "loop"}]))
        api["read"]({"type": "test", "key": "broken"}, lambda scope: True)
        api["match_conditions"]([{"feature": "loop"}], {})

        self.assertEqual(heard, ["Package evaluation failed", "matchConditions failed", "beforeEvaluation failed",
                                 "matchConditions failed"])


class NestedFailureTests(unittest.TestCase):
    def check(self, variables: dict[str, Any], features: dict[str, Any] | None = None, modules: list[Any] = ()):  # type: ignore[assignment]
        seen: list[str] = []
        f, _, diagnostics = setup([*modules, observer(seen)])
        f.set_datafile({**datafile(), "features": {**datafile()["features"], **(features or {})},
                        "variables": variables}, True)
        return f, seen, diagnostics

    def test_a_nested_composition_that_fails_fails_the_outer_evaluation_once_and_is_not_observed(self) -> None:
        cases = {
            "a cycle": {"a": {"type": "string", "compose": "b"}, "b": {"type": "string", "compose": "c"},
                        "c": {"type": "string", "compose": "a"}},
            "an invalid member": {"a": {"type": "object", "compose": [{"key": "x", "variable": "b"}]},
                                  "b": {"type": "object", "compose": [{"key": "__proto__", "variable": "c"}]},
                                  "c": {"type": "string", "defaultValue": "c"}},
            "an empty composition": {"a": {"type": "object", "compose": [{"key": "x", "variable": "b"}]},
                                     "b": {"type": "object", "compose": [{"key": "y", "variable": "c"}]},
                                     "c": {"type": "object", "compose": []}},
            "a feature reading a cycle": {"a": {"type": "object", "compose": [{"key": "on", "feature": "outer"}]}},
            "a member that is not an object": {"a": {"type": "object", "compose": [{"key": "x", "variable": "b"}]},
                                               "b": {"type": "object", "compose": ["c"]},
                                               "c": {"type": "string", "defaultValue": "c"}},
        }
        features = {
            "outer": {"bucketBy": "userId", "traffic": [{"key": "r", "conditions": [{"feature": "inner"}], "percentage": 100000}]},
            "inner": {"bucketBy": "userId", "traffic": [{"key": "r", "conditions": [{"feature": "loop"}], "percentage": 100000}]},
        }
        for name, variables in cases.items():
            with self.subTest(case=name):
                f, seen, diagnostics = self.check(variables, features)
                diagnostics.clear()

                evaluation = f.evaluate_variable("a")

                # Not swallowed into a value, reported once, and observed only where it was asked for.
                self.assertEqual(evaluation["reason"], "error")
                self.assertNotIn("variableValue", evaluation)
                self.assertEqual(diagnostics, ["evaluation_error"])
                self.assertEqual(seen, ["variable a error application"])

    def test_a_member_whose_module_fails_is_reported_once_observed_and_read_as_null(self) -> None:
        def fail(options):
            if options.get("variableKey") == "c":
                raise RuntimeError("module failed")
            return options

        f, seen, diagnostics = self.check({"a": {"type": "string", "compose": "b"}, "b": {"type": "string", "compose": "c"},
                                           "c": {"type": "string", "defaultValue": "c"}},
                                          modules=[{"name": "fail", "beforeEvaluation": fail}])
        diagnostics.clear()

        evaluation = f.evaluate_variable("a")

        self.assertEqual((evaluation["reason"], evaluation["variableValue"]), ("variable_composed", None))
        self.assertEqual(diagnostics, ["evaluation_error"])
        self.assertEqual(seen, ["variable c error dependency", "variable b variable_composed dependency",
                                "variable a variable_composed application"])


class ConcurrentStateTests(unittest.TestCase):
    def test_merges_into_the_context_and_sticky_values_from_many_threads_lose_no_update(self) -> None:
        f = create_featurevisor({"datafile": datafile(), "logLevel": "fatal"})
        child = f.spawn()
        barrier = threading.Barrier(8)
        rounds = 60

        def merge(index: int) -> None:
            barrier.wait()
            for round_ in range(rounds):
                key = f"k{index}-{round_}"
                f.set_context({key: round_})
                child.set_context({key: round_})
                f.set_sticky_features({key: {"enabled": True}})
                child.set_sticky_variables({key: round_})

        # Switching threads often makes a lost update likely wherever a merge is not guarded.
        interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            threads = [threading.Thread(target=merge, args=(index,)) for index in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        finally:
            sys.setswitchinterval(interval)

        self.assertEqual(len(f.get_context()), 8 * rounds)
        self.assertEqual(len(child.context), 8 * rounds)
        self.assertEqual(len(f.sticky_features), 8 * rounds)
        self.assertEqual(len(child.sticky_variables), 8 * rounds)


class OwnershipTests(unittest.TestCase):
    def test_an_unclosed_instance_is_collected_while_its_module_lives_on(self) -> None:
        seen: list[str] = []
        module = FeaturevisorModule({"name": "shared", "observeEvaluation": lambda evaluation, options: seen.append(evaluation["key"])})

        f = create_featurevisor({"datafile": datafile(), "logLevel": "fatal", "modules": [module]})
        f.is_enabled("paid")
        collected = weakref.ref(f)
        del f
        gc.collect()

        self.assertIsNone(collected())
        self.assertEqual(seen, ["paid"])

        other = create_featurevisor({"datafile": datafile(), "logLevel": "fatal", "modules": [module]})
        other.is_enabled("checkout")
        self.assertEqual(seen, ["paid", "paid", "checkout"])

    def test_everything_at_once_from_many_threads(self) -> None:
        errors: list[BaseException] = []
        counts = {"observed": 0}
        lock = threading.Lock()

        def observe(evaluation, options):
            with lock:
                counts["observed"] += 1
            if evaluation.get("key") == "beta":
                raise RuntimeError("observer failed")

        f, api, diagnostics = setup([{"name": "audit", "observeEvaluation": observe,
                                      "afterEvaluation": lambda evaluation, options: evaluation}])
        stop = threading.Event()

        def guard(work):
            def run():
                try:
                    while not stop.is_set():
                        work()
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)
            return run

        def getters():
            assert f.is_enabled("checkout") is True
            assert f.get_variable("plain", "limit") == 5
            assert f.get_variable("gated") == "on"
            f.is_enabled("beta")

        def bulk():
            result = f.get_feature_evaluations({}, ["paid", "plain", "checkout"])
            assert result["checkout"]["enabled"] is True
            f.spawn({"userId": "user-3"}).get_variable_evaluations({}, ["theme", "gated"])

        def package():
            evaluation = api["evaluate"]({"type": "test", "key": "first"},
                                         lambda scope: {"reason": "answered", "details": scope.match_conditions([{"feature": "paid"}])})
            assert evaluation["details"] is True, evaluation

        def churn():
            remove = f.add_module({"observeEvaluation": lambda evaluation, options: 1 / 0})
            f.set_datafile(datafile("2"), True)
            f.set_context({"userId": "user-2"})
            if remove:
                remove()
            f.set_datafile(datafile("1"))

        threads = [threading.Thread(target=guard(work)) for work in (getters, getters, bulk, package, churn)]
        for thread in threads:
            thread.start()
        threading.Event().wait(1.5)
        stop.set()
        for thread in threads:
            thread.join(10)

        self.assertEqual(errors, [])
        self.assertGreater(counts["observed"], 0)
        self.assertTrue(set(diagnostics) <= {"module_observer_error"}, set(diagnostics))


class Plan(enum.Enum):
    FREE = "free"


class Tier(str, enum.Enum):
    GOLD = "gold"


class CountingMapping(Mapping):
    """A read only mapping that counts how often its entries are walked."""

    def __init__(self, entries: dict[str, Any], walks: list[int], length: int | None = None) -> None:
        self.entries = entries
        self.walks = walks
        self.length = length

    def __getitem__(self, key: str) -> Any:
        return self.entries[key]

    def __iter__(self):
        self.walks[0] += 1
        return iter(self.entries)

    def __len__(self) -> int:
        return len(self.entries) if self.length is None else self.length


class FailedWhileEvaluatingTests(unittest.TestCase):
    """An evaluation that fails while evaluating, as when a bucketKey hook raises, reaches observers
    alone, and a variation or variable whose flag failed so reports once."""

    @staticmethod
    def failing_bucket_key(options):
        raise RuntimeError("bucketKey failed")

    def test_after_never_gets_an_evaluation_that_failed_while_evaluating(self) -> None:
        after: list[str] = []
        seen: list[str] = []
        f, _, diagnostics = setup([
            {"name": "bucket", "bucketKey": self.failing_bucket_key},
            observer(seen, afterEvaluation=lambda evaluation, options: after.append(evaluation["reason"]) or evaluation),
        ])

        self.assertFalse(f.is_enabled("paid"))
        self.assertIsNone(f.get_variation("plain"))
        self.assertIsNone(f.get_variable("plain", "limit"))

        self.assertEqual(after, [])
        self.assertEqual(seen, ["flag paid error application", "variation plain error application",
                                "variable plain error application"])
        # One evaluation_error for each read, the variation's and the variable's flag reporting nothing.
        self.assertEqual(diagnostics, ["evaluation_error"] * 3)

    def test_an_after_cannot_turn_a_failed_evaluation_into_an_answer(self) -> None:
        f, _, diagnostics = setup([{
            "name": "bucket", "bucketKey": self.failing_bucket_key,
            "afterEvaluation": lambda evaluation, options: {**evaluation, "reason": "rule", "enabled": True, "error": None},
        }])

        self.assertFalse(f.is_enabled("paid"))
        self.assertEqual(diagnostics, ["evaluation_error"])

    def test_defaults_still_apply_to_an_evaluation_that_failed_while_evaluating(self) -> None:
        f, _, _ = setup([{"name": "bucket", "bucketKey": self.failing_bucket_key}])

        variation = f.evaluate_variation("plain", {}, {"defaultVariationValue": "fallback"})
        variable = f.evaluate_variable("plain", "limit", {}, {"defaultVariableValue": 9})

        self.assertEqual((variation["reason"], variation["variationValue"]), ("error", "fallback"))
        self.assertEqual((variable["reason"], variable["variableValue"]), ("error", 9))

    def test_a_bucket_by_that_cannot_be_read_fails_while_evaluating_keeping_defaults_and_skipping_after(self) -> None:
        after: list[str] = []
        seen: list[str] = []
        f, _, diagnostics = setup([observer(seen, afterEvaluation=lambda evaluation, options: after.append(
            evaluation["key"]) or evaluation)])
        plain = datafile()["features"]["plain"]
        f.set_datafile({**datafile(), "features": {**datafile()["features"], "odd": {**plain, "hash": "f9", "bucketBy": 5}}}, True)
        diagnostics.clear()

        variation = f.evaluate_variation("odd", {}, {"defaultVariationValue": "fallback"})
        variable = f.evaluate_variable("odd", "limit", {}, {"defaultVariableValue": 9})

        self.assertEqual((variation["reason"], variation["variationValue"]), ("error", "fallback"))
        self.assertEqual((variable["reason"], variable["variableValue"]), ("error", 9))
        self.assertEqual(f.get_variation("odd", {}, {"defaultVariationValue": "fallback"}), "fallback")
        self.assertEqual(after, [])
        self.assertEqual(seen, ["variation odd error application", "variable odd error application",
                                "variation odd error application"])
        self.assertEqual(diagnostics.count("evaluation_error"), 3)


class BeforeReturnsNothingTests(unittest.TestCase):
    def test_a_before_that_returns_no_options_fails_every_kind_of_evaluation_named_as_asked(self) -> None:
        seen: list[str] = []
        f, api, diagnostics = setup([{
            "name": "broken", "beforeEvaluation": lambda options: None,
            "observeEvaluation": lambda evaluation, options: seen.append(
                f"{evaluation['type']} {evaluation.get('key')} {evaluation['reason']}"),
        }])

        failed = [f.evaluate_flag("paid"), f.evaluate_variable("theme"), f.evaluate_variable("plain", "limit"),
                  api["evaluate"]({"type": "test", "key": "first"}, lambda scope: {"reason": "answered"})]
        self.assertIsNone(f.get_variable("theme"))

        for evaluation in failed:
            with self.subTest(type=evaluation["type"], key=evaluation["key"]):
                self.assertEqual(evaluation["reason"], "error")
                self.assertIsInstance(evaluation["error"], TypeError)
                # The error names the module, as one an afterEvaluation returns nothing for does.
                self.assertEqual(str(evaluation["error"]), "beforeEvaluation of broken returned no options")
        self.assertEqual(seen, ["flag paid error", "variable theme error", "variable plain error", "test first error",
                                "variable theme error"])
        self.assertEqual(diagnostics, ["evaluation_error"] * 5)


class LateObserverTests(unittest.TestCase):
    def test_an_observer_added_during_before_observes_that_evaluation(self) -> None:
        for read in ("flag", "global variable", "package"):
            with self.subTest(read=read):
                seen: list[str] = []
                added = [False]
                f: Any = None

                def before(options):
                    if not added[0]:
                        added[0] = True
                        f.add_module({"name": "late", "observeEvaluation": lambda evaluation, o: seen.append(evaluation["key"])})
                    return options

                f, api, _ = setup([{"name": "adder", "beforeEvaluation": before}])
                if read == "flag":
                    f.is_enabled("paid")
                elif read == "global variable":
                    f.get_variable("theme")
                else:
                    api["evaluate"]({"type": "test", "key": "first"}, lambda scope: {"reason": "answered"})

                self.assertEqual(seen, [{"flag": "paid", "global variable": "theme", "package": "first"}[read]])


class MemoBoundTests(unittest.TestCase):
    def test_observes_a_dependency_read_twice_once_whatever_python_value_the_context_holds(self) -> None:
        values = {
            "uuid": uuid.UUID("12345678-1234-5678-1234-567812345678"),
            "decimal": decimal.Decimal("9.99"),
            "decimal nan": decimal.Decimal("NaN"),
            "enum": Plan.FREE,
            "text enum": Tier.GOLD,
            "time": dt.time(8, 30, tzinfo=dt.timezone.utc),
            "timedelta": dt.timedelta(days=2),
        }
        for name, value in values.items():
            with self.subTest(value=name):
                seen: list[str] = []
                f, _, _ = setup([observer(seen)])

                self.assertTrue(f.is_enabled("twice", {"held": value}))

                self.assertEqual(seen, ["flag paid rule dependency", "flag twice rule application"])

    def test_observes_a_dependency_read_twice_once_whatever_plain_values_a_large_context_holds(self) -> None:
        contexts = {
            "text": {"tags": [f"tag-{index}" for index in range(4000)]},
            "a dict of text": {"attributes": {f"k{index}": f"v{index}" for index in range(4000)}},
            "floats": {"scores": [index * 0.5 for index in range(3000)] + [-0.0, float("nan"), float("inf")]},
            "small records": {"items": [{"id": index, "name": f"item-{index}", "active": index % 2 == 0, "note": None}
                                        for index in range(1000)]},
            "mixed": {"values": [index if index % 3 else str(index) if index % 2 else index % 4 == 0 for index in range(3000)]},
            "a dict of floats": {"weights": {f"w{index}": index / 7 for index in range(2000)}},
            "a set of numbers": {"ids": frozenset(range(3000))},
            "a text enum": {"plan": Tier.GOLD},
        }
        for name, context in contexts.items():
            with self.subTest(context=name):
                seen: list[str] = []
                f, _, _ = setup([observer(seen)])

                self.assertTrue(f.is_enabled("twice", context))

                self.assertEqual(seen, ["flag paid rule dependency", "flag twice rule application"])

    def test_a_context_past_ten_thousand_values_turns_the_memo_off_without_walking_it(self) -> None:
        walks = [0]
        seen: list[str] = []
        f, _, _ = setup([observer(seen)])

        f.is_enabled("twice", {"held": CountingMapping({"a": 1}, walks, length=10_001)})

        # Read twice, so observed twice, and never walked, since its length is past the bound.
        self.assertEqual(seen, ["flag paid rule dependency", "flag paid rule dependency", "flag twice rule application"])
        self.assertEqual(walks, [0])

        seen.clear()
        # Every value counts, at any depth: the context's own 3 entries, 9,000 and 1 and the rest.
        f.is_enabled("twice", {"held": list(range(9_000)), "more": {"a": list(range(996))}})
        self.assertEqual(seen, ["flag paid rule dependency", "flag twice rule application"])
        seen.clear()
        f.is_enabled("twice", {"held": list(range(9_000)), "more": {"a": list(range(997))}})
        self.assertEqual(seen, ["flag paid rule dependency", "flag paid rule dependency", "flag twice rule application"])

    def test_walks_the_context_once_for_each_dependency_read(self) -> None:
        from featurevisor._evaluation_session import _fingerprint

        walks = [0]
        held = CountingMapping({"a": 1, "b": [2]}, walks)
        _fingerprint(held)
        once = walks[0]
        walks[0] = 0
        f, _, _ = setup()

        self.assertTrue(f.is_enabled("checkout", {"held": held}))

        # The key is taken before the dependency is evaluated and checked after it without a walk.
        self.assertEqual(walks[0], once)


class ConcurrentMembershipTests(unittest.TestCase):
    def test_subscribing_and_unsubscribing_from_many_threads_lose_nothing(self) -> None:
        interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            for _ in range(5):
                f = create_featurevisor({"logLevel": "fatal"})
                apis = []
                for index in range(8):
                    api: dict[str, Any] = {}
                    f.add_module({"name": f"m{index}", "setup": api.update})
                    apis.append(api)
                barrier = threading.Barrier(8)

                def work(api: dict[str, Any]) -> None:
                    barrier.wait()
                    for _ in range(200):
                        api["on_diagnostic"](lambda diagnostic: None, {"level": "error"})
                        api["on_diagnostic"](lambda diagnostic: None, {"level": "error"})()

                threads = [threading.Thread(target=work, args=(api,)) for api in apis]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(30)
                self.assertEqual(len(f.module_diagnostic_subscriptions), 8 * 200)
        finally:
            sys.setswitchinterval(interval)

    def test_modules_of_one_name_added_at_once_leave_one_set_up_once(self) -> None:
        for _ in range(10):
            set_up: list[int] = []
            closed: list[int] = []
            diagnostics: list[str] = []
            f = create_featurevisor({"logLevel": "error", "onDiagnostic": lambda d: diagnostics.append(d["code"])})
            barrier = threading.Barrier(8)

            def add(index: int) -> None:
                barrier.wait()
                f.add_module({"name": "same", "setup": lambda api: set_up.append(index) or time.sleep(0.002),
                              "close": lambda: closed.append(index)})

            threads = [threading.Thread(target=add, args=(index,)) for index in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

            # The name is held from its check through setup, so the others are refused before theirs.
            self.assertEqual(sum(1 for module in f.modules_manager.modules if module.name == "same"), 1)
            self.assertEqual(len(set_up), 1)
            self.assertEqual(diagnostics, ["duplicate_module"] * 7)
            self.assertEqual(closed, [])

    def test_holds_a_modules_name_while_its_setup_runs_so_nothing_added_meanwhile_can_take_it(self) -> None:
        setups: list[str] = []
        diagnostics: list[str] = []
        f: Any = None

        def handler(diagnostic: dict[str, Any]) -> None:
            diagnostics.append(diagnostic["code"])
            # A diagnostic handler that adds one of the name while the first sets up.
            if diagnostic["code"] == "setup_note":
                f.add_module({"name": "only", "setup": lambda api: setups.append("from a handler")})

        f = create_featurevisor({"datafile": datafile(), "logLevel": "error", "onDiagnostic": handler})

        def first(api: dict[str, Any]) -> None:
            setups.append("first")
            f.add_module({"name": "only", "setup": lambda api: setups.append("second")})
            api["report_diagnostic"]({"level": "error", "code": "setup_note", "message": "setting up"})

        self.assertIsNotNone(f.add_module({"name": "only", "setup": first}))

        self.assertEqual(setups, ["first"])
        self.assertEqual(diagnostics, ["duplicate_module", "setup_note", "duplicate_module"])
        self.assertEqual([module.name for module in f.modules_manager.modules], ["only"])

    def test_a_name_whose_setup_failed_can_be_added_again(self) -> None:
        diagnostics: list[str] = []
        f = create_featurevisor({"logLevel": "error", "onDiagnostic": lambda d: diagnostics.append(d["code"])})

        self.assertIsNone(f.add_module({"name": "flaky", "setup": lambda api: 1 / 0}))
        self.assertIsNotNone(f.add_module({"name": "flaky"}))
        self.assertEqual(diagnostics, ["module_setup_error"])


class ReentrancyTests(unittest.TestCase):
    def test_observers_and_hooks_that_change_the_instance_do_not_deadlock(self) -> None:
        f: Any = None
        count = [0]

        def observe(evaluation, options):
            count[0] += 1
            if count[0] > 20:
                return
            f.set_context({"n": count[0]})
            remove = f.add_module({"name": f"tmp-{count[0]}", "observeEvaluation": lambda e, o: None})
            f.set_datafile(datafile(str(count[0])), True)
            f.is_enabled("paid")
            if remove:
                remove()

        def before(options):
            f.set_context({"b": 1})
            f.set_sticky_features({"x": {"enabled": True}})
            return options

        f, api, _ = setup([{"name": "o", "observeEvaluation": observe, "beforeEvaluation": before}])
        done = threading.Event()

        def run() -> None:
            f.is_enabled("checkout")
            f.get_feature_evaluations({}, ["paid", "plain"])
            api["evaluate"]({"type": "t", "key": "k"},
                            lambda scope: {"reason": "ok", "details": scope.match_conditions([{"feature": "paid"}])})
            done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(20)
        self.assertTrue(done.is_set(), "deadlock")



def own_options(options: dict[str, Any]) -> dict[str, Any]:
    """Options a module builds itself from what it read, with a context of its own, and none of the SDK's state."""
    built = {name: options[name] for name in ("type", "featureKey", "variableKey", "key", "dependencyOf",
                                               "dependencyPurpose", "defaultVariationValue", "defaultVariableValue")
             if name in options}
    return {**built, "context": {**options["context"], "region": "eu"}}


class InstanceStateTests(unittest.TestCase):
    """Whatever a module's beforeEvaluation returns, the evaluation goes on with the instance's own datafile,
    diagnostics and modules (the reviews of Java and Ruby)."""

    def test_a_module_that_builds_its_own_options_leaves_every_kind_of_evaluation_working(self) -> None:
        after: list[str] = []
        seen: list[str] = []
        f, api, diagnostics = setup([observer(seen, beforeEvaluation=own_options, afterEvaluation=lambda evaluation, options: (
            after.append(f"{evaluation['type']} {evaluation['key']}") or evaluation))])

        self.assertTrue(f.is_enabled("checkout"))
        self.assertEqual(f.get_variation("plain"), "treatment")
        self.assertEqual(f.get_variable("plain", "limit"), 5)
        self.assertEqual(f.get_variable("gated"), "on")
        evaluation = api["evaluate"]({"type": "test", "key": "first"}, lambda scope: {
            "reason": "answered",
            "details": scope.match_conditions([{"attribute": "region", "operator": "equals", "value": "eu"}, {"feature": "paid"}]),
        })
        read = api["read"]({"type": "test", "key": "first"},
                           lambda scope: scope.match_conditions({"attribute": "region", "operator": "equals", "value": "eu"}))

        self.assertEqual((evaluation["reason"], evaluation["details"]), ("answered", True))
        self.assertIs(read, True)
        self.assertEqual(diagnostics, [])
        self.assertEqual(after, ["flag paid", "flag checkout", "variation plain", "variable plain", "flag paid",
                                 "variable gated", "flag paid", "test first"])
        self.assertEqual(seen, [
            "flag paid rule dependency", "flag checkout rule application", "variation plain allocated application",
            "variable plain variable_default application", "flag paid rule dependency",
            "variable gated variable_default application", "flag paid rule dependency", "test first answered application",
        ])

    def test_a_validation_runs_after_and_matches_its_conditions_when_a_module_builds_its_own_options(self) -> None:
        from featurevisor.schemas import create_schemas

        after: list[str] = []
        content = datafile()
        content["schemas"] = {"signUp": {
            "hash": "s1", "type": "object", "required": ["email"],
            "properties": {"email": {"type": "string", "minLength": 3, "mutations": [{
                "key": "eu", "conditions": [{"attribute": "region", "operator": "equals", "value": "eu"}, {"feature": "paid"}],
                "operations": [{"op": "set", "path": ["minLength"], "value": 5}]}]}},
        }}
        f = create_featurevisor({"datafile": content, "logLevel": "error", "context": {"userId": "user-1"}, "modules": [{
            "name": "own", "beforeEvaluation": own_options,
            "afterEvaluation": lambda evaluation, options: after.append(evaluation["type"]) or evaluation}]})
        s = create_schemas(f)

        result = s.validate("signUp", {"email": "abcd"})

        self.assertEqual([issue.code for issue in result.issues], ["minLength"])
        self.assertEqual(after, ["flag", "schema"])


class NewEvaluationKeyTests(unittest.TestCase):
    """An evaluation afterEvaluation returns new, without a key, keeps the key before anything observes it,
    and nothing writes into what a module returned (JavaScript 3ca2d333)."""

    def test_keeps_the_key_of_every_kind_of_evaluation_on_a_copy(self) -> None:
        returned: list[dict[str, Any]] = []
        keys: list[Any] = []

        def rebuild(evaluation, options):
            rebuilt = {name: value for name, value in evaluation.items() if name != "key"}
            returned.append(rebuilt)
            return rebuilt

        f, api, _ = setup([{"name": "rebuilder", "afterEvaluation": rebuild,
                            "observeEvaluation": lambda evaluation, options: keys.append(evaluation.get("key"))}])

        redirected = setup([{"name": "redirect", "beforeEvaluation": lambda options: {**options, "featureKey": "paid"}
                             if options.get("featureKey") == "renamed" else options},
                            {"name": "rebuilder", "afterEvaluation": rebuild}])[0]
        evaluations = [f.evaluate_flag("paid"), f.evaluate_variation("plain"), f.evaluate_variable("plain", "limit"),
                       f.evaluate_variable("theme"),
                       api["evaluate"]({"type": "test", "key": "first"}, lambda scope: {"reason": "answered"}),
                       redirected.evaluate_flag("renamed")]

        self.assertEqual([evaluation["key"] for evaluation in evaluations], ["paid", "plain", "plain", "theme", "first", "paid"])
        self.assertEqual(keys, ["paid", "plain", "plain", "theme", "first"])
        # The module's own dicts were never written into.
        self.assertTrue(all("key" not in item for item in returned))

    def test_keeps_a_key_a_module_set_itself(self) -> None:
        f, _, _ = setup([{"name": "renamer", "afterEvaluation": lambda evaluation, options: {**evaluation, "key": "other"}}])

        self.assertEqual(f.evaluate_flag("paid")["key"], "other")


class MembershipTests(unittest.TestCase):
    """The modules, which phases they take part in and the observers are one value, published whole
    (the review of Ruby), and each phase reads it once when it starts."""

    def test_membership_is_one_value_replaced_whole(self) -> None:
        f, _, _ = setup()
        manager = f.modules_manager
        before = manager.membership
        names = [module.name for module in before.modules]

        remove = f.add_module({"name": "hooks", "beforeEvaluation": lambda options: options,
                               "observeEvaluation": lambda evaluation, options: None})
        added = manager.membership

        self.assertIsNot(added, before)
        self.assertEqual([module.name for module in before.modules], names)
        self.assertEqual((before.before, before.observers), (False, ()))
        self.assertEqual((added.before, added.after, [module.name for module in added.observers]), (True, False, ["hooks"]))
        self.assertIs(manager.modules, added.modules)
        assert remove is not None
        remove()
        self.assertEqual([module.name for module in manager.membership.modules], names)
        self.assertEqual(manager.membership.observers, ())

    def test_readers_on_other_threads_see_a_membership_whole(self) -> None:
        f, _, _ = setup()
        manager = f.modules_manager
        stop = threading.Event()
        problems: list[str] = []
        rounds = [0]

        def read() -> None:
            while not stop.is_set():
                membership = manager.membership
                if membership.before != any(module.before_evaluation for module in membership.modules):
                    problems.append("before")
                if membership.observers != tuple(module for module in membership.modules if module.observe_evaluation):
                    problems.append("observers")

        def churn() -> None:
            for index in range(300):
                remove = f.add_module({"name": f"m{index}", "beforeEvaluation": lambda options: options,
                                       "observeEvaluation": lambda evaluation, options: None})
                if remove:
                    remove()
                rounds[0] += 1

        interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            readers = [threading.Thread(target=read) for _ in range(3)]
            for thread in readers:
                thread.start()
            churn()
        finally:
            stop.set()
            for thread in readers:
                thread.join(10)
            sys.setswitchinterval(interval)

        self.assertEqual(rounds[0], 300)
        self.assertEqual(problems, [])

    def test_a_removed_modules_observer_failure_goes_with_it(self) -> None:
        def broken(evaluation, options):
            raise RuntimeError("observer failed")

        f, _, diagnostics = setup()
        module = FeaturevisorModule({"name": "broken", "observeEvaluation": broken})

        f.add_module(module)
        f.is_enabled("paid")
        f.remove_module("broken")
        f.add_module(module)
        f.is_enabled("paid")

        # The same module, added again in the same revision, is reported again, and nothing is kept for it meanwhile.
        self.assertEqual(diagnostics.count("module_observer_error"), 2)
        f.remove_module("broken")
        self.assertNotIn(module.id, f.datafile.failed_observers)


class ObserveTimeTests(unittest.TestCase):
    """Observers are read when observing starts, so a module added meanwhile, by a module or by a
    diagnostic handler, observes the evaluation in progress (Rust's final round)."""

    def test_an_observer_a_diagnostic_handler_adds_mid_evaluation_observes_it(self) -> None:
        for read, code in (("flag", "rule"), ("global variable", "variable_default"), ("package", "evaluation_error")):
            with self.subTest(read=read):
                seen: list[str] = []
                added = [False]
                f: Any = None

                def handler(diagnostic: dict[str, Any], code: str = code) -> None:
                    if diagnostic["code"] == code and not added[0]:
                        added[0] = True
                        f.add_module({"name": "late", "observeEvaluation": lambda evaluation, options: seen.append(
                            f"{evaluation['key']} {options['source']}")})

                f = create_featurevisor({"datafile": datafile(), "logLevel": "debug", "context": {"userId": "user-1"},
                                         "onDiagnostic": handler})
                api: dict[str, Any] = {}
                f.add_module({"name": "api", "setup": api.update})
                if read == "flag":
                    f.is_enabled("paid")
                elif read == "global variable":
                    f.get_variable("theme")
                else:
                    api["evaluate"]({"type": "test", "key": "first"}, lambda scope: 1 / 0)

                self.assertEqual(seen, [{"flag": "paid", "global variable": "theme", "package": "first"}[read] + " application"])

    def test_a_bulk_read_marks_every_read_so_an_observer_added_meanwhile_sees_bulk(self) -> None:
        seen: list[str] = []
        added = [False]
        f: Any = None

        def before(options):
            if not added[0]:
                added[0] = True
                f.add_module({"name": "late", "observeEvaluation": lambda evaluation, options: seen.append(
                    f"{evaluation['type']} {evaluation['key']} {options['source']}")})
            return options

        f, _, _ = setup([{"name": "adder", "beforeEvaluation": before}])
        f.get_feature_evaluations({}, ["paid", "plain"])
        f.remove_module("late")
        added[0] = False
        f.get_variable_evaluations({}, ["theme"])

        self.assertEqual(seen, ["flag paid bulk", "flag plain bulk", "variation plain bulk", "variable plain bulk",
                                "variable theme bulk"])


class Unprintable(Exception):
    def __str__(self) -> str:
        raise RuntimeError("no text")


class HandlerFailureTests(unittest.TestCase):
    """A diagnostic handler that fails while an observer's failure is reported escapes nothing and
    stops no observer after it (the review of Ruby)."""

    def test_handlers_and_listeners_that_raise_while_an_observer_failure_is_reported(self) -> None:
        import contextlib
        import io

        seen: list[str] = []

        def raising(*args: Any) -> None:
            raise Unprintable()

        def broken(evaluation, options):
            raise RuntimeError("observer failed")

        def subscribe(api: dict[str, Any]) -> None:
            api["on_diagnostic"](raising, {"level": "error"})

        f = create_featurevisor({"datafile": datafile(), "logLevel": "error", "context": {"userId": "user-1"},
                                 "onDiagnostic": raising})
        f.on("error", raising)
        f.add_module({"name": "subscriber", "setup": subscribe})
        f.add_module({"name": "broken", "observeEvaluation": broken})
        f.add_module(observer(seen, "after"))

        with contextlib.redirect_stdout(io.StringIO()):
            evaluation = f.evaluate_flag("paid")
            self.assertTrue(f.is_enabled("checkout"))

        self.assertEqual(evaluation["reason"], "rule")
        self.assertEqual(seen, ["flag paid rule application", "flag paid rule dependency", "flag checkout rule application"])

    def test_a_console_that_cannot_be_written_to_fails_no_evaluation(self) -> None:
        import contextlib

        class Closed:
            def write(self, text: str) -> int:
                raise ValueError("I/O operation on closed file")

            def flush(self) -> None:
                pass

        seen: list[str] = []
        f, _, _ = setup([{"name": "broken", "observeEvaluation": lambda evaluation, options: 1 / 0}, observer(seen)])
        f.on_diagnostic = None

        with contextlib.redirect_stdout(Closed()):  # type: ignore[type-var]
            self.assertTrue(f.is_enabled("paid"))

        self.assertEqual(seen, ["flag paid rule application"])


class DefaultsOnFailureTests(unittest.TestCase):
    def test_a_failed_variation_or_variable_answers_the_calls_default_whatever_failed(self) -> None:
        def before(options: dict[str, Any]) -> dict[str, Any]:
            if options["type"] == "variable" and not options.get("featureKey"):
                raise RuntimeError("before failed")
            return options

        def after(evaluation: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
            if evaluation["type"] == "variation" or evaluation.get("featureKey") == "plain":
                raise RuntimeError("after failed")
            return evaluation

        f, _, diagnostics = setup([{"name": "failing", "beforeEvaluation": before, "afterEvaluation": after}])

        # afterEvaluation fails a feature's variation and variable, beforeEvaluation a global variable.
        variation = f.evaluate_variation("plain", {}, {"defaultVariationValue": "fallback"})
        self.assertEqual(variation["reason"], "error")
        self.assertEqual(variation["variationValue"], "fallback")
        self.assertEqual(f.get_variation("plain", {}, {"defaultVariationValue": "fallback"}), "fallback")
        self.assertIsNone(f.get_variation("plain"))

        theme = f.evaluate_variable("theme", {}, {"defaultVariableValue": "dark"})
        self.assertEqual(theme["reason"], "error")
        self.assertEqual(theme["variableValue"], "dark")
        self.assertEqual(f.get_variable("theme", {}, {"defaultVariableValue": "dark"}), "dark")
        self.assertIsNone(f.get_variable("theme"))

        limit = f.evaluate_variable("plain", "limit", {}, {"defaultVariableValue": 3})
        self.assertEqual((limit["reason"], limit["variableValue"]), ("error", 3))
        self.assertEqual(f.get_variable("plain", "limit", {}, {"defaultVariableValue": 3}), 3)
        self.assertEqual(f.get_variable_integer("plain", "limit", {}, {"defaultVariableValue": 3}), 3)
        self.assertEqual(diagnostics.count("evaluation_error"), 9)

    def test_a_getter_that_fails_itself_answers_the_default_or_none(self) -> None:
        f, _, _ = setup()

        def broken(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("broken")

        # The getter's own except: a feature's variable with no options must not raise.
        f.evaluate_variable = broken  # type: ignore[method-assign]
        self.assertIsNone(f.get_variable("plain", "limit"))
        self.assertEqual(f.get_variable("plain", "limit", {}, {"defaultVariableValue": 3}), 3)
        self.assertIsNone(f.get_variable("theme"))
        self.assertEqual(f.get_variable("theme", {}, {"defaultVariableValue": "dark"}), "dark")


class ModuleContextTests(unittest.TestCase):
    """A context a module returns that is not a dict fails what reads it and nothing more: no getter raises
    past its evaluation when an observer exists (the review of PHP)."""

    def test_a_context_that_is_not_a_dict_raises_past_no_getter_with_an_observer(self) -> None:
        from featurevisor.schemas import create_schemas

        for context in (None, ["list"], "text", 5):
            with self.subTest(context=context):
                seen: list[Any] = []
                f, api, _ = setup([{"name": "odd", "beforeEvaluation": lambda options, context=context: {**options, "context": context}},
                                   {"name": "audit", "observeEvaluation": lambda evaluation, options: seen.append(options["context"])}])
                s = create_schemas(f)

                self.assertFalse(f.is_enabled("paid"))
                self.assertEqual(f.evaluate_flag("checkout")["reason"], "error")
                self.assertIsNone(f.get_variation("plain"))
                self.assertIsNone(f.get_variable("plain", "limit"))
                self.assertEqual(f.evaluate_variable("gated")["reason"], "conditions_unmet")
                self.assertEqual(f.get_feature_evaluations({}, ["paid"]), {"paid": {"enabled": False}})
                self.assertEqual(f.get_variable_evaluations({}, ["theme"]), {"theme": "light"})
                self.assertEqual(f.spawn({"userId": "user-2"}).evaluate_flag("paid")["reason"], "error")
                evaluation = api["evaluate"]({"type": "test", "key": "first"}, lambda scope: {
                    "reason": "answered", "details": [scope.context, scope.match_conditions([{"feature": "paid"}])]})
                self.assertEqual(evaluation["details"], [context, False])
                self.assertEqual(api["read"]({"type": "test", "key": "first"}, lambda scope: scope.context), context)
                self.assertFalse(s.validate("missing", {}).valid)

                self.assertTrue(seen)
                self.assertTrue(all(item == context for item in seen), seen)


class TextReasonTests(unittest.TestCase):
    """A reason a module answers as text reads as text in diagnostics, and one it leaves out fails nothing,
    whatever level diagnostics are received at (the final rounds of Elixir and Swift)."""

    def test_a_reason_a_module_answers_or_leaves_out_with_debug_diagnostics_received(self) -> None:
        reported: list[dict[str, Any]] = []

        def answer(evaluation, options):
            if evaluation.get("key") in ("paid", "theme"):
                return {**evaluation, "reason": "from_a_module"}
            return {name: value for name, value in evaluation.items() if name != "reason"}

        f = create_featurevisor({"datafile": datafile(), "logLevel": "debug", "context": {"userId": "user-1"},
                                 "onDiagnostic": reported.append, "modules": [{"name": "answers", "afterEvaluation": answer}]})
        reported.clear()

        self.assertEqual(f.evaluate_flag("paid")["reason"], "from_a_module")
        self.assertEqual(f.evaluate_variable("theme")["reason"], "from_a_module")
        self.assertNotIn("reason", f.evaluate_variable("retired"))
        self.assertEqual(f.get_variable("retired"), "gone")

        codes = [item["code"] for item in reported if item["message"] == "Global variable evaluated"]
        self.assertEqual(codes, ["from_a_module", "None", "None"])
        self.assertNotIn("evaluation_error", [item["code"] for item in reported])


if __name__ == "__main__":
    unittest.main()
