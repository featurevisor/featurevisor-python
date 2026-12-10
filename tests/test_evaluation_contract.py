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


class BeforeReturnsNothingTests(unittest.TestCase):
    def test_a_before_that_returns_no_options_fails_every_kind_of_evaluation_named_as_asked(self) -> None:
        seen: list[str] = []
        f, api, diagnostics = setup([{
            "name": "broken", "beforeEvaluation": lambda options: None,
            "observeEvaluation": lambda evaluation, options: seen.append(
                f"{evaluation['type']} {evaluation.get('key')} {evaluation['reason']}"),
        }])

        self.assertEqual(f.evaluate_flag("paid")["reason"], "error")
        self.assertEqual(f.evaluate_variable("theme")["reason"], "error")
        self.assertEqual(f.evaluate_variable("plain", "limit")["reason"], "error")
        evaluation = api["evaluate"]({"type": "test", "key": "first"}, lambda scope: {"reason": "answered"})

        self.assertIsInstance(evaluation["error"], TypeError)
        self.assertIn("returned no options", str(evaluation["error"]))
        self.assertEqual(seen, ["flag paid error", "variable theme error", "variable plain error", "test first error"])
        self.assertEqual(diagnostics, ["evaluation_error"] * 4)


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

    def test_two_modules_of_one_name_added_at_once_leave_one(self) -> None:
        for _ in range(10):
            closed: list[int] = []
            diagnostics: list[str] = []
            f = create_featurevisor({"logLevel": "error", "onDiagnostic": lambda d: diagnostics.append(d["code"])})
            barrier = threading.Barrier(2)

            def add(index: int) -> None:
                barrier.wait()
                f.add_module({"name": "same", "setup": lambda api: time.sleep(0.002),
                              "close": lambda: closed.append(index)})

            threads = [threading.Thread(target=add, args=(index,)) for index in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

            self.assertEqual(sum(1 for module in f.modules_manager.modules if module.name == "same"), 1)
            self.assertEqual(diagnostics, ["duplicate_module"])
            self.assertEqual(len(closed), 1)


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


if __name__ == "__main__":
    unittest.main()
