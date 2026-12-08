from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from featurevisor import create_featurevisor

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "conformance" / "conditions-value-from.json").read_text())
GROUPS = {"unsupported", "known"}


class ConditionsValueFromConformanceTests(unittest.TestCase):
    """Runs conformance/conditions-value-from.json: comparisons whose other side is read
    through valueFrom, and conditions this SDK does not know failing closed."""

    def test_fixture_version(self) -> None:
        self.assertEqual(FIXTURE["version"], 1)
        self.assertEqual(len(FIXTURE["cases"]), 80)
        self.assertEqual({case["group"] for case in FIXTURE["cases"]}, {"unsupported", "attribute", "variable", "feature", "known"})

    def test_every_case(self) -> None:
        for case in FIXTURE["cases"]:
            if case["group"] not in GROUPS:
                continue
            with self.subTest(case=case["name"]):
                diagnostics: list[dict] = []
                datafile = copy.deepcopy(case["datafile"])
                f = create_featurevisor({"datafile": datafile, "logLevel": "warn", "onDiagnostic": diagnostics.append})
                # A datafile that fails to load must never pass as an evaluation error.
                self.assertEqual(f.get_revision(), case["datafile"]["revision"])
                expected = case["expected"]
                # Twice, so a cached answer is the answer and each diagnostic comes once.
                for _ in range(2):
                    if case["type"] == "flag":
                        evaluation = f.evaluate_flag("subject", case["context"])
                    else:
                        evaluation = f.evaluate_variable("subject", case["context"])
                    for field, value in expected.items():
                        self.assertEqual(evaluation.get(field), value, field)
                unsupported = [item for item in diagnostics if item["code"] == "condition_unsupported"]
                self.assertEqual(len(unsupported), len(case["diagnostics"]))
                for actual, wanted in zip(unsupported, case["diagnostics"]):
                    self.assertEqual(actual["level"], wanted["level"])
                    for name, value in wanted["details"].items():
                        self.assertEqual(actual["details"].get(name), value, name)
                    # The construct is free text, but always there.
                    self.assertIsInstance(actual["details"].get("construct"), str)
                # No other warning or error, except an error where the evaluation is one.
                others = [
                    item for item in diagnostics
                    if item["code"] != "condition_unsupported"
                    and not (item["level"] == "error" and expected.get("reason") == "error")
                ]
                self.assertEqual(others, [])
                self.assertEqual(datafile, case["datafile"])
                f.close()


if __name__ == "__main__":
    unittest.main()
