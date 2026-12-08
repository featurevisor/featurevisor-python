from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from featurevisor import create_featurevisor

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "conformance" / "conditions-value-from.json").read_text())


class ConditionsValueFromConformanceTests(unittest.TestCase):
    """Runs conformance/conditions-value-from.json: comparisons whose other side is read
    through valueFrom, and conditions this SDK does not know failing closed."""

    def test_fixture_version(self) -> None:
        self.assertEqual(FIXTURE["version"], 3)
        self.assertEqual(len(FIXTURE["cases"]), 112)
        self.assertEqual(len({case["name"] for case in FIXTURE["cases"]}), len(FIXTURE["cases"]))
        self.assertEqual(
            {case["group"] for case in FIXTURE["cases"]},
            {"unsupported", "attribute", "variable", "feature", "known", "update", "malformed"},
        )

    def test_every_case(self) -> None:
        for case in FIXTURE["cases"]:
            with self.subTest(case=case["name"]):
                self.check(case)

    def check(self, case: dict) -> None:
        # Diagnostics go to the step running now: the case itself, then each of its updates.
        step = case
        diagnostics: list[dict] = []
        others: list[dict] = []

        # Warnings a case tolerates may come any number of times, or never.
        tolerated = set(case.get("tolerated", []))

        def collect(diagnostic: dict) -> None:
            if diagnostic["code"] == "condition_unsupported":
                diagnostics.append(diagnostic)
            elif diagnostic["level"] == "warn" and diagnostic["code"] in tolerated:
                pass
            # No other warning or error, except an error where the evaluation is one.
            elif not (diagnostic["level"] == "error" and step["expected"].get("reason") == "error"):
                others.append(diagnostic)

        datafile = copy.deepcopy(case["datafile"])
        f = create_featurevisor({"datafile": datafile, "logLevel": "warn", "onDiagnostic": collect})
        # A datafile that fails to load must never pass as an evaluation error.
        self.assertEqual(f.get_revision(), case["datafile"]["revision"])

        def evaluate(name: str) -> None:
            expected = step["expected"]
            # Twice, so a cached answer is the answer and each diagnostic comes once.
            for _ in range(2):
                if case["type"] == "flag":
                    evaluation = f.evaluate_flag("subject", case["context"])
                else:
                    evaluation = f.evaluate_variable("subject", case["context"])
                for field, value in expected.items():
                    self.assertEqual(evaluation.get(field), value, f"{name}: {field}")
            self.assertEqual(len(diagnostics), len(step["diagnostics"]), name)
            for actual, wanted in zip(diagnostics, step["diagnostics"]):
                self.assertEqual(actual["level"], wanted["level"], name)
                for detail, value in wanted["details"].items():
                    self.assertEqual(actual["details"].get(detail), value, f"{name}: {detail}")
                # The construct is free text, but always there.
                self.assertIsInstance(actual["details"].get("construct"), str, name)

        evaluate("first datafile")
        updates = []
        for index, update in enumerate(case.get("updates", [])):
            step = update
            diagnostics.clear()
            # Merged, or replacing, as the update says, its loading reported with it.
            incoming = copy.deepcopy(update["datafile"])
            updates.append((incoming, update["datafile"]))
            self.assertTrue(f.set_datafile(incoming, update["replace"]), f"update {index}")
            self.assertEqual(f.get_revision(), update["datafile"]["revision"], f"update {index}")
            evaluate(f"update {index}")
        self.assertEqual(others, [])
        # Neither the first datafile nor an update is changed by loading or evaluating it.
        self.assertEqual(datafile, case["datafile"])
        for incoming, written in updates:
            self.assertEqual(incoming, written)
        f.close()


if __name__ == "__main__":
    unittest.main()
