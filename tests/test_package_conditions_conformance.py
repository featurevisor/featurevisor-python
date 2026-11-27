import json
import unittest
from pathlib import Path

from featurevisor import create_featurevisor
from featurevisor.conditions import MISSING

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "conformance" / "sdk-package-conditions.json").read_text())


class PackageConditionsConformanceTests(unittest.TestCase):
    """Runs conformance/sdk-package-conditions.json: match_conditions with readers, as packages call it."""

    def test_fixture_version(self) -> None:
        self.assertEqual(FIXTURE["kind"], "featurevisor.sdk-package-conditions")
        self.assertEqual(FIXTURE["schemaVersion"], 1)
        self.assertTrue(FIXTURE["cases"])

    def test_every_case(self) -> None:
        for case in FIXTURE["cases"]:
            with self.subTest(case=case["name"]):
                f = create_featurevisor({"datafile": FIXTURE["datafile"], "context": FIXTURE["context"], "logLevel": "fatal"})
                api = {}
                f.add_module({"name": "package", "setup": lambda module_api: api.update(module_api)})
                options = None
                if "input" in case:
                    values = case["input"]
                    # An absent key reads as nothing, which differs from null.
                    options = {"readers": {"input": lambda path, values=values: values.get(path, MISSING)}}
                # Twice, so a cached answer is the answer.
                for _ in range(2):
                    matched = api["match_conditions"](case["conditions"], case.get("context", {}), options)
                    self.assertEqual(matched, case["expected"])


if __name__ == "__main__":
    unittest.main()
