import json
import unittest
from pathlib import Path

from featurevisor import create_featurevisor
from featurevisor.conditions import MISSING

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "conformance" / "sdk-package-conditions.json").read_text())


class PackageConditionsConformanceTests(unittest.TestCase):
    """Runs conformance/sdk-package-conditions.json: conditions in a package evaluation, as packages answer them."""

    def test_fixture_version(self) -> None:
        self.assertEqual(FIXTURE["kind"], "featurevisor.sdk-package-conditions")
        self.assertEqual(FIXTURE["schemaVersion"], 1)
        self.assertTrue(FIXTURE["cases"])

    def test_every_case(self) -> None:
        for case in FIXTURE["cases"]:
            with self.subTest(case=case["name"]):
                f = create_featurevisor({"datafile": FIXTURE["datafile"], "context": FIXTURE["context"], "logLevel": "fatal"})
                if "module" in case:
                    added = case["module"]["context"]
                    # A module whose beforeEvaluation merges this context over every evaluation's.
                    f.add_module({
                        "name": "context",
                        "beforeEvaluation": lambda options, added=added: {**options, "context": {**options["context"], **added}},
                    })
                api = {}
                f.add_module({"name": "package", "setup": lambda module_api: api.update(module_api)})
                readers = {}
                if "input" in case:
                    values = case["input"]
                    # An absent key reads as nothing, which differs from null.
                    readers["input"] = lambda path, values=values: values.get(path, MISSING)
                # Twice, so a cached answer is the answer, each in a package evaluation as a package makes one.
                for _ in range(2):
                    matched = api["evaluate"](
                        {"type": "schema", "key": "subject", "context": case.get("context", {})},
                        lambda scope: scope.match_conditions(case["conditions"], readers),
                    )
                    self.assertEqual(matched, case["expected"])


if __name__ == "__main__":
    unittest.main()
