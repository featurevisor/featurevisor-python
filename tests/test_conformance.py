from __future__ import annotations

import json
import unittest
from pathlib import Path

from featurevisor.evaluation_data_provider import _InstanceEvaluationDataProvider
from featurevisor.evaluate import EvaluationReason
from featurevisor.helpers import get_value_by_type
from featurevisor.diagnostics import _create_evaluation_diagnostics
from featurevisor.bucketer import get_bucket_key, get_bucketed_number
from featurevisor.murmurhash import murmurhash_v3
from featurevisor import create_featurevisor


class SDKV3ConformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = json.loads(Path("conformance/sdk-v3.json").read_text())

    def test_evaluation_reason_is_python_310_compatible_and_string_like(self) -> None:
        reason = EvaluationReason.FEATURE_NOT_FOUND
        self.assertIsInstance(reason, str)
        self.assertEqual(str(reason), "feature_not_found")
        self.assertEqual(json.dumps({"reason": reason}), '{"reason": "feature_not_found"}')

    def test_allocation_and_typed_value_contracts(self) -> None:
        self.assertEqual(self.fixture["version"], 16)
        self.assertEqual(len(self.fixture["conditionCases"]), 189)
        reader = _InstanceEvaluationDataProvider(
            datafile={"schemaVersion": "2", "revision": "conformance", "segments": {}, "features": {}},
            diagnostics=_create_evaluation_diagnostics(),
        )
        traffic = {"allocation": self.fixture["bucketing"]["allocations"]}

        for bucket, expected in self.fixture["bucketing"]["allocationExpectations"].items():
            allocation = reader.get_matched_allocation(traffic, int(bucket))
            self.assertIsNotNone(allocation)
            self.assertEqual(allocation["variation"], expected)

        for item in self.fixture["typedVariables"]:
            # The fixture names the fractional number getter by its v3 name.
            field_type = "number" if item["type"] == "double" else item["type"]
            actual = get_value_by_type(item["value"], field_type)
            self.assertEqual(actual is not None, item["valid"])

        # MurmurHash3 of each key's UTF-8 bytes under seed 1, and the bucket derived from it.
        self.assertTrue(self.fixture["bucketedNumbers"])
        for item in self.fixture["bucketedNumbers"]:
            self.assertEqual(murmurhash_v3(item["bucketKey"], 1), item["hash"], repr(item["bucketKey"]))
            self.assertEqual(get_bucketed_number(item["bucketKey"]), item["bucketedNumber"], repr(item["bucketKey"]))

        for item in self.fixture["numericBucketKeys"]:
            actual = get_bucket_key(
                featureKey="feature",
                bucketBy="value",
                context={"value": item["value"]},
                diagnostics=_create_evaluation_diagnostics(),
            )
            self.assertEqual(actual, f'{item["expected"]}.feature')

        for item in self.fixture["regularExpressions"]["portableCases"]:
            actual = reader.all_conditions_are_matched(
                {
                    "attribute": "value",
                    "operator": "matches",
                    "value": item["pattern"],
                    "regexFlags": item["flags"],
                },
                {"value": item["value"]},
            )
            self.assertEqual(
                actual,
                item["expected"],
                f'pattern {item["pattern"]}, flags {item["flags"]}',
            )

        executed_any = 0
        for item in self.fixture["conditionCases"]:
            self.assertEqual(
                reader.all_conditions_are_matched(item["condition"], item["context"]),
                item["expected"],
                item["name"],
            )
            if "includesAny" in json.dumps(item["condition"]) or "notIncludesAny" in json.dumps(item["condition"]):
                executed_any += 1
        self.assertEqual(executed_any, 73)

        aggregate_case = self.fixture["defaults"]["aggregateCase"]
        featurevisor = create_featurevisor({"datafile": aggregate_case["datafile"]})
        evaluated = featurevisor.get_feature_evaluations(
            {},
            [],
            {"defaultVariationValue": aggregate_case["defaultVariationValue"]},
        )["experiment"]
        self.assertEqual(evaluated["enabled"], aggregate_case["expected"]["enabled"])
        self.assertEqual(evaluated["variation"], aggregate_case["expected"]["variation"])

    def test_global_variables_and_overloaded_api(self) -> None:
        fixture = self.fixture["globalVariables"]
        for case in fixture["cases"]:
            f = create_featurevisor({
                "datafile": fixture["datafile"],
                "stickyVariables": case.get("stickyVariables", {}),
                "logLevel": "fatal",
            })
            options = {}
            if "defaultVariableValue" in case:
                options["defaultVariableValue"] = case["defaultVariableValue"]
            evaluation = f.evaluate_variable(case["key"], case.get("context", {}), options)
            self.assertEqual(evaluation.get("variableValue"), case.get("expectedValue"), case["name"])
            self.assertEqual(str(evaluation["reason"]), case["expectedReason"], case["name"])
            self.assertEqual(evaluation.get("variableOverrideIndex"), case.get("expectedOverrideIndex"), case["name"])
            self.assertEqual(evaluation.get("variableOverrideKey"), case.get("expectedOverrideKey"), case["name"])
            self.assertEqual(evaluation.get("variableOverridePath"), case.get("expectedOverridePath"), case["name"])

        boundary = fixture["overloadCase"]
        f = create_featurevisor({"datafile": fixture["datafile"], "logLevel": "fatal"})
        self.assertEqual(f.get_variable(boundary["sharedKey"]), boundary["expectedGlobalValue"])
        self.assertEqual(
            f.get_variable(boundary["sharedKey"], boundary["featureVariableKey"]),
            boundary["expectedFeatureValue"],
        )
        self.assertIn(boundary["sharedKey"], f.get_variable_keys())

    def test_canonical_required_features(self) -> None:
        fixture = self.fixture["requiredFeatures"]
        f = create_featurevisor({"datafile": fixture["datafile"], "logLevel": "fatal"})
        for case in fixture["cases"]:
            self.assertEqual(f.is_enabled(case["feature"]), case["expectedEnabled"], case["name"])
        case = fixture["featureVariableCase"]
        evaluation = f.evaluate_variable(case["feature"], case["variable"])
        self.assertEqual(evaluation.get("variableValue"), case["expectedValue"])
        self.assertEqual(evaluation.get("variableOverrideKey"), case["expectedOverrideKey"])

    def test_required_feature_evaluation_cases(self) -> None:
        fixture = self.fixture["requiredFeatures"]
        cases = fixture["evaluationCases"]
        self.assertTrue(cases)
        f = create_featurevisor({"datafile": fixture["datafile"], "logLevel": "fatal"})
        self.addCleanup(f.close)
        for case in cases:
            with self.subTest(name=case["name"]):
                context = case.get("context", {})
                if case["type"] == "flag":
                    actual = f.evaluate_flag(case["feature"], context)
                elif case["type"] == "variation":
                    actual = f.evaluate_variation(case["feature"], context)
                elif case["type"] == "variable":
                    actual = (f.evaluate_variable(case["feature"], case["variable"], context)
                              if "feature" in case else f.evaluate_variable(case["variable"], context))
                else:
                    self.fail(f"Unknown evaluation type: {case['type']}")
                self.assertTrue(case["expected"])
                for key, expected in case["expected"].items():
                    self.assertIn(key, actual)
                    self.assertEqual(actual[key], expected, key)

    def test_recursive_required_feature_groups(self) -> None:
        for case in self.fixture["requiredFeatureGroups"]:
            for inputs, expected in zip(self.fixture["requiredFeatureGroupInputs"], case["results"]):
                datafile = {
                    "schemaVersion": "2",
                    "revision": "groups",
                    "segments": {},
                    "features": {
                        "a": {"bucketBy": "userId", "force": [{"segments": "*", "enabled": inputs["a"]}], "traffic": []},
                        "b": {"bucketBy": "userId", "force": [{"segments": "*", "enabled": inputs["b"]}], "traffic": []},
                        "subject": {
                            "bucketBy": "userId",
                            "requiredFeatures": case["requirements"],
                            "traffic": [{"key": "all", "segments": "*", "percentage": 100000}],
                        },
                    },
                }
                sdk = create_featurevisor({"datafile": datafile, "logLevel": "fatal"})
                self.assertEqual(sdk.is_enabled("subject"), expected, f'{case["name"]}: {inputs}')

    def test_required_variables_conformance(self) -> None:
        fixture = self.fixture["requiredVariables"]
        for case in fixture["stickyCases"]:
            sdk = create_featurevisor({
                "datafile": fixture["datafile"],
                "stickyFeatures": case["stickyFeatures"],
                "stickyVariables": case["stickyVariables"],
                "logLevel": "fatal",
            })
            self.assertEqual(sdk.is_enabled("gated"), case["matched"], case["name"])
            self.assertEqual(sdk.get_variable("root"), fixture["expected"]["matchedValue"] if case["matched"] else fixture["expected"]["defaultValue"], case["name"])
            self.assertEqual(sdk.get_variable("override"), fixture["expected"]["matchedValue"] if case["matched"] else fixture["expected"]["defaultValue"], case["name"])
            self.assertEqual(sdk.get_variable("featureOverride", "message"), fixture["expected"]["matchedValue"] if case["matched"] else fixture["expected"]["defaultValue"], case["name"])
            self.assertEqual(sdk.get_variable("accumulated"), case["accumulated"], case["name"])
        sdk = create_featurevisor({"datafile": fixture["datafile"], "logLevel": "fatal"})
        null_evaluation = sdk.evaluate_variable("nullGate")
        self.assertEqual(null_evaluation.get("variableValue"), fixture["expected"]["matchedValue"])

    def test_datafile_dependency_events(self) -> None:
        fixture = self.fixture["globalVariables"]
        update = fixture["datafileUpdateCase"]
        f = create_featurevisor({"datafile": update["initial"], "logLevel": "fatal"})
        events = []
        f.on("datafile_set", events.append)
        f.set_datafile(update["merge"])
        self.assertEqual(sorted(f.get_feature_keys()), update["expectedAfterMerge"]["features"])
        self.assertEqual(sorted(f.get_variable_keys()), update["expectedAfterMerge"]["variables"])
        self.assertEqual(sorted(events[-1]["features"]), sorted(update["expectedAfterMerge"]["changedFeatures"]))
        self.assertEqual(sorted(events[-1]["variables"]), sorted(update["expectedAfterMerge"]["changedVariables"]))
        f.set_datafile(update["replacement"], True)
        self.assertEqual(sorted(events[-1]["features"]), sorted(update["expectedAfterReplacement"]["changedFeatures"]))
        self.assertEqual(sorted(events[-1]["variables"]), sorted(update["expectedAfterReplacement"]["changedVariables"]))

        dependencies = fixture["dependencyUpdateCase"]
        for mode in dependencies["modes"]:
            f = create_featurevisor({"datafile": dependencies["initial"], "logLevel": "fatal"})
            events = []
            f.on("datafile_set", events.append)
            f.set_datafile(dependencies["updated"], mode["replace"])
            self.assertEqual(sorted(events[-1]["features"]), dependencies["expectedChangedFeatures"], mode["name"])
            self.assertEqual(sorted(events[-1]["variables"]), dependencies["expectedChangedVariables"], mode["name"])

        f = create_featurevisor({"datafile": dependencies["initial"], "logLevel": "fatal"})
        events = []
        f.on("datafile_set", events.append)
        f.set_datafile(dependencies["withoutSegment"], True)
        self.assertEqual(sorted(events[-1]["features"]), dependencies["expectedRemovedSegmentFeatures"])
        self.assertEqual(sorted(events[-1]["variables"]), dependencies["expectedRemovedSegmentVariables"])

    def test_global_modules_sticky_children_and_aggregates(self) -> None:
        fixture = self.fixture["globalVariables"]
        observed = []
        f = create_featurevisor({
            "datafile": fixture["datafile"],
            "stickyVariables": {"stringValue": "parent-sticky"},
            "modules": [{
                "name": "unified",
                "beforeEvaluation": lambda options: observed.append(("before", options["variableKey"])) or options,
                "afterEvaluation": lambda evaluation, options: observed.append(("after", evaluation["reason"])) or evaluation,
            }],
            "logLevel": "fatal",
        })
        self.assertEqual(f.get_variable("stringValue"), "parent-sticky")
        self.assertEqual(observed, [("before", "stringValue"), ("after", "sticky")])
        self.assertIn("integerValue", f.get_variable_evaluations({}, ["integerValue"]))

        child = f.spawn({}, {"stickyVariables": {"stringValue": "child-sticky"}})
        self.assertEqual(child.get_variable("stringValue"), "child-sticky")
        child.set_sticky_variables({"integerValue": 99})
        self.assertEqual(child.get_variable("integerValue"), 99)
        self.assertEqual(f.get_variable("integerValue"), 1)

    def test_required_features_use_modules_and_module_phases_are_ordered(self) -> None:
        order = []
        modules = []
        for name in ("first", "second"):
            modules.append({
                "name": name,
                "beforeEvaluation": lambda options, name=name: order.append(f"beforeEvaluation:{name}") or options,
                "afterEvaluation": lambda evaluation, _options, name=name: order.append(f"afterEvaluation:{name}") or evaluation,
            })
        f = create_featurevisor({
            "datafile": self.fixture["requiredFeatures"]["datafile"],
            "modules": modules,
            "logLevel": "fatal",
        })
        self.assertTrue(f.is_enabled("enabledFeature"))
        self.assertEqual(order, self.fixture["modulePipeline"]["featureOrder"])

        f = create_featurevisor({
            "datafile": self.fixture["requiredFeatures"]["datafile"],
            "modules": [{
                "name": "redirect-required-feature",
                "beforeEvaluation": lambda options: {
                    **options,
                    "featureKey": "disabledFeature" if options.get("featureKey") == "enabledFeature" else options.get("featureKey"),
                },
            }],
            "logLevel": "fatal",
        })
        self.assertFalse(f.is_enabled("stringRequirement"))


if __name__ == "__main__":
    unittest.main()
