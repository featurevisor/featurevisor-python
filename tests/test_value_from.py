from __future__ import annotations

import unittest

from featurevisor import create_featurevisor
from featurevisor.conditions import (
    MISSING, condition_is_matched, prepare_conditions, prepared_condition_is_matched, _reads_are_matched,
)


def rule(conditions, key="subject"):
    return {"key": key, "conditions": conditions, "percentage": 100000}


def datafile(subject_conditions, **extra):
    features = {
        "subject": {"bucketBy": "userId", "traffic": [rule(subject_conditions), {**rule("*", "fallback"), "percentage": 0}]},
        # Off for everyone, and its variable has no disabledValue, so it has no value.
        "off": {"bucketBy": "userId", "variablesSchema": {"limit": {"type": "integer", "defaultValue": 10}},
                "traffic": [{"key": "nobody", "conditions": "*", "percentage": 0}]},
        "shipping": {"bucketBy": "userId", "variablesSchema": {
            "threshold": {"type": "integer", "defaultValue": 5000},
            "markets": {"type": "object", "defaultValue": {"nl": {"minimum": 2500}}},
        }, "traffic": [{"key": "all", "conditions": "*", "percentage": 100000}]},
    }
    variables = {
        "limit": {"type": "integer", "defaultValue": 4000},
        # Its conditions never match and it has no disabledValue, so it has no value.
        "unset": {"type": "integer", "defaultValue": 1, "conditions": [{"attribute": "never", "operator": "exists"}]},
    }
    return {"schemaVersion": "4", "revision": "1", "segments": extra.pop("segments", {}),
            "features": {**features, **extra.pop("features", {})}, "variables": variables}


def counting(datafile_content, level="warn"):
    reads: list[tuple] = []
    diagnostics: list[dict] = []
    f = create_featurevisor({"datafile": datafile_content, "logLevel": level, "onDiagnostic": diagnostics.append})
    f.add_module({"name": "count", "beforeEvaluation": lambda options: reads.append(
        (options["type"], options.get("featureKey"), options.get("variableKey"), options.get("dependencyOf"))) or options})
    return f, reads, diagnostics


def variable_reads(reads, key):
    return [read for read in reads if read[0] == "variable" and read[2] == key]


class ValueFromTests(unittest.TestCase):
    def test_a_variable_with_no_value_is_evaluated_once_per_request(self) -> None:
        for source in ({"feature": "off", "variable": "limit"}, {"variable": "unset"}):
            with self.subTest(source=source):
                conditions = {"or": [
                    {"attribute": "total", "operator": "lessThan", "valueFrom": source},
                    {"attribute": "total", "operator": "notEquals", "valueFrom": source},
                ]}
                f, reads, diagnostics = counting(datafile(conditions))
                # No value is a missing other side: lessThan does not match, notEquals does.
                self.assertEqual(f.evaluate_flag("subject", {"userId": "user-1", "total": 5})["ruleKey"], "subject")
                self.assertEqual(len(variable_reads(reads, source["variable"])), 1)
                self.assertEqual(diagnostics, [])

    def test_the_other_side_is_not_read_when_the_left_side_is_missing(self) -> None:
        f, reads, _ = counting(datafile([{"attribute": "total", "operator": "notEquals", "valueFrom": {"variable": "limit"}}]))
        self.assertEqual(f.evaluate_flag("subject", {"userId": "user-1"})["ruleKey"], "fallback")
        self.assertEqual(variable_reads(reads, "limit"), [])
        self.assertEqual(f.evaluate_flag("subject", {"userId": "user-1", "total": 1})["ruleKey"], "subject")
        self.assertEqual(variable_reads(reads, "limit"), [("variable", None, "limit", {"type": "flag", "featureKey": "subject"})])

    def test_a_feature_variable_is_read_as_a_dependency_with_its_path(self) -> None:
        conditions = [{"attribute": "total", "operator": "greaterThanOrEquals",
                       "valueFrom": {"feature": "shipping", "variable": "markets", "path": ["nl", "minimum"]}}]
        f, reads, _ = counting(datafile(conditions))
        self.assertTrue(f.is_enabled("subject", {"userId": "user-1", "total": 2500}))
        self.assertFalse(f.is_enabled("subject", {"userId": "user-1", "total": 2499}))
        self.assertIn(("variable", "shipping", "markets", {"type": "flag", "featureKey": "subject"}), reads)
        # Sticky values reach what valueFrom reads, as they reach a variable leaf.
        self.assertFalse(f.is_enabled("subject", {"userId": "user-1", "total": 10}))
        f.set_sticky_features({"shipping": {"enabled": True, "variables": {"markets": {"nl": {"minimum": 5}}}}})
        self.assertTrue(f.is_enabled("subject", {"userId": "user-1", "total": 10}))

    def test_operators_that_take_no_value_never_compare_with_a_read(self) -> None:
        for operator in ("exists", "notExists", "isNull", "notNull", "empty", "notEmpty", "matches", "notMatches"):
            with self.subTest(operator=operator):
                for source in ({"attribute": "other"}, {"variable": "limit"}):
                    f, _, _ = counting(datafile([{"attribute": "value", "operator": operator, "valueFrom": source}]))
                    self.assertFalse(f.is_enabled("subject", {"userId": "user-1", "value": "", "other": "x"}))
                    self.assertFalse(f.is_enabled("subject", {"userId": "user-1", "value": None, "other": None}))
                    self.assertFalse(f.is_enabled("subject", {"userId": "user-1"}))

    def test_a_literal_still_reads_a_variable_with_no_value_as_null(self) -> None:
        for path in (None, []):
            leaf = {"feature": "off", "variable": "limit", "operator": "isNull"}
            if path is not None:
                leaf["path"] = path
            with self.subTest(path=path):
                f, _, _ = counting(datafile([leaf]))
                self.assertTrue(f.is_enabled("subject", {"userId": "user-1"}))
        # Through a path that reads nothing, it is missing, as before.
        f, _, _ = counting(datafile([{"feature": "off", "variable": "limit", "path": ["a"], "operator": "notExists"}]))
        self.assertTrue(f.is_enabled("subject", {"userId": "user-1"}))

    def test_a_path_written_as_text_fails_the_evaluation_not_the_datafile(self) -> None:
        conditions = [{"attribute": "total", "operator": "lessThan", "valueFrom": {"variable": "limit", "path": "a.b"}}]
        f, _, diagnostics = counting(datafile(conditions))
        self.assertEqual(f.get_revision(), "1")
        self.assertEqual(f.evaluate_flag("subject", {"userId": "user-1", "total": 1})["reason"], "error")
        self.assertEqual([item["code"] for item in diagnostics], ["evaluation_error"])

    def test_two_attributes_stay_on_the_attribute_fast_path(self) -> None:
        segments = {
            "abroad": {"conditions": [{"attribute": "shipping", "operator": "notEquals", "valueFrom": {"attribute": "address.country"}}]},
            "express": {"conditions": [{"attribute": "total", "operator": "greaterThanOrEquals", "valueFrom": {"variable": "limit"}}]},
        }
        f, reads, _ = counting(datafile({"or": ["abroad", "express"]}, segments=segments))
        provider = f.datafile
        self.assertIsNotNone(provider.get_attribute_selector(provider.get_segment("abroad")["conditions"]))
        self.assertIsNone(provider.get_attribute_selector(provider.get_segment("express")["conditions"]))
        self.assertTrue(f.is_enabled("subject", {"userId": "user-1", "shipping": "nl", "address": {"country": "de"}}))
        self.assertEqual(variable_reads(reads, "limit"), [])
        self.assertTrue(f.is_enabled("subject", {"userId": "user-1", "shipping": "nl", "address": {"country": "nl"}, "total": 4000}))
        # A segment adds no frame, so the variable is read for the feature using it.
        self.assertEqual(variable_reads(reads, "limit"), [("variable", None, "limit", {"type": "flag", "featureKey": "subject"})])

    def test_a_variable_on_the_left_compares_with_an_attribute(self) -> None:
        conditions = [{"variable": "limit", "operator": "lessThanOrEquals", "valueFrom": {"attribute": "total"}}]
        f, _, _ = counting(datafile(conditions))
        self.assertTrue(f.is_enabled("subject", {"userId": "user-1", "total": 4000}))
        self.assertFalse(f.is_enabled("subject", {"userId": "user-1", "total": 3999}))
        self.assertFalse(f.is_enabled("subject", {"userId": "user-1"}))

    def test_the_module_matchers_read_two_attributes(self) -> None:
        leaf = {"attribute": "a", "operator": "equals", "valueFrom": {"attribute": "b.c"}}
        self.assertTrue(condition_is_matched(leaf, {"a": 1, "b": {"c": 1}}, lambda *_: None))
        self.assertFalse(condition_is_matched(leaf, {"b": {"c": 1}}, lambda *_: None))
        self.assertFalse(condition_is_matched({**leaf, "valueFrom": {"variable": "v"}}, {"a": 1}, lambda *_: None))
        self.assertTrue(_reads_are_matched(1, MISSING, "notEquals"))
        self.assertFalse(_reads_are_matched(MISSING, 1, "notEquals"))
        self.assertFalse(_reads_are_matched(1, 1, 5))


class PackageValueFromTests(unittest.TestCase):
    def test_reads_on_either_side_of_a_reader(self) -> None:
        f, reads, diagnostics = counting(datafile("*"))
        api: dict = {}
        f.add_module({"name": "@featurevisor/schemas", "setup": lambda module_api: api.update(module_api)})
        value = {"guests": 5000, "total": 10}
        readers = {"input": lambda path: value.get(path, MISSING)}

        def match(conditions, context=None):
            return api["evaluate"]({"type": "schema", "key": "booking", "context": context or {}},
                                   lambda scope: scope.match_conditions(conditions, readers))

        self.assertTrue(match({"input": "guests", "operator": "greaterThan", "valueFrom": {"variable": "limit"}}))
        self.assertIn(("variable", None, "limit", {"type": "schema", "key": "booking"}), reads)
        self.assertTrue(match({"input": "guests", "operator": "lessThanOrEquals", "valueFrom": {"feature": "shipping", "variable": "threshold"}}))
        self.assertTrue(match({"attribute": "cartTotal", "operator": "greaterThan", "valueFrom": {"input": "total"}}, {"cartTotal": 11}))
        self.assertFalse(match({"attribute": "cartTotal", "operator": "greaterThan", "valueFrom": {"input": "total"}}))
        # A variable with no value on the left matches nothing.
        self.assertFalse(match({"feature": "off", "variable": "limit", "operator": "notEquals", "valueFrom": {"input": "total"}}))
        # The safe rule for a missing side, which two reads of the package do not follow.
        self.assertTrue(match({"input": "total", "operator": "notEquals", "valueFrom": {"variable": "unset"}}))
        self.assertFalse(match({"input": "missing", "operator": "notEquals", "valueFrom": {"variable": "limit"}}))
        self.assertTrue(match({"input": "missing", "operator": "equals", "valueFrom": {"input": "absent"}}))
        self.assertEqual(diagnostics, [])


class PreparedComparisonTests(unittest.TestCase):
    def test_prepared_and_unprepared_comparisons_agree(self) -> None:
        # Cached evaluations match prepared comparisons, a package's are matched as they
        # are. Two attributes are prepared apart from a literal, so both ways must agree.
        def get_regex(pattern: str, flags: str):
            import re
            return re.compile(pattern)

        leaves = [
            {"attribute": "total", "operator": "lessThan", "valueFrom": {"attribute": "limit"}},
            {"attribute": "shipping.country", "operator": "notEquals", "valueFrom": {"attribute": "billing.country"}},
            {"attribute": "total", "operator": "equals", "valueFrom": {"attribute": "billing.country"}},
            {"attribute": "total", "operator": "exists", "valueFrom": {"attribute": "limit"}},
            {"attribute": "total", "operator": "in", "valueFrom": {"attribute": "allowed"}},
            {"attribute": "total", "operator": 5, "valueFrom": {"attribute": "limit"}},
            {"attribute": 5, "operator": "equals", "valueFrom": {"attribute": "limit"}},
            {"attribute": "total", "operator": "equals", "valueFrom": {"variable": "limit"}},
            {"attribute": "total", "operator": "equals", "valueFrom": "limit"},
            {"attribute": "total", "operator": "lessThan", "value": 10},
            {"attribute": "shipping.country", "operator": "equals", "value": "nl"},
            {"attribute": 5, "operator": "equals", "value": "nl"},
        ]
        contexts = [
            {"total": 5, "limit": 10, "allowed": [5, 6], "shipping": {"country": "nl"}, "billing": {"country": "de"}},
            {"total": 10, "limit": 5, "shipping": {"country": "nl"}, "billing": {"country": "nl"}},
            {"total": None, "limit": None, "shipping": "nl", "billing": {}},
            {},
        ]
        for leaf in leaves:
            prepared = prepare_conditions(leaf)
            for context in contexts:
                with self.subTest(leaf=leaf, context=context):
                    self.assertEqual(prepared_condition_is_matched(prepared, context, get_regex),
                                     condition_is_matched(leaf, context, get_regex))


if __name__ == "__main__":
    unittest.main()
