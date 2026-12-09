from __future__ import annotations

import json
import unittest
from pathlib import Path

from featurevisor import create_featurevisor
from featurevisor.diagnostics import _create_evaluation_diagnostics
from featurevisor.evaluation_data_provider import _InstanceEvaluationDataProvider

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "conformance" / "conditions-today.json").read_text())


class ConditionsTodayConformanceTests(unittest.TestCase):
    """Runs conformance/conditions-today.json: every operator against a literal value, with
    the attribute matching, not matching, of another type, missing and null. Comparisons
    with a literal value keep these answers."""

    def test_fixture_version(self) -> None:
        self.assertEqual(FIXTURE["version"], 1)
        self.assertEqual(len(FIXTURE["cases"]), 168)

    def test_every_case_through_the_condition_matcher(self) -> None:
        reader = _InstanceEvaluationDataProvider(
            datafile={"schemaVersion": "4", "revision": "conditions-today", "segments": {}, "features": {}},
            diagnostics=_create_evaluation_diagnostics(),
        )
        for case in FIXTURE["cases"]:
            with self.subTest(case=case["name"]):
                self.assertEqual(reader.all_conditions_are_matched(case["condition"], case["context"]), case["expected"])

    def test_every_case_as_a_rule(self) -> None:
        for case in FIXTURE["cases"]:
            with self.subTest(case=case["name"]):
                diagnostics: list[dict] = []
                f = create_featurevisor({
                    "datafile": {
                        "schemaVersion": "4", "revision": "conditions-today", "segments": {},
                        "features": {"subject": {"bucketBy": "userId", "traffic": [
                            {"key": "subject", "conditions": case["condition"], "percentage": 100000},
                        ]}},
                    },
                    "logLevel": "warn",
                    "onDiagnostic": diagnostics.append,
                })
                # Twice, so a cached answer is the answer.
                for _ in range(2):
                    self.assertEqual(f.is_enabled("subject", {**case["context"], "userId": "user-1"}), case["expected"])
                self.assertEqual(diagnostics, [])


if __name__ == "__main__":
    unittest.main()
