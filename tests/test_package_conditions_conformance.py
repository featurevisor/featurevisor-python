import copy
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
        self.assertEqual(FIXTURE["schemaVersion"], 3)
        self.assertTrue(FIXTURE["cases"])

    def test_every_case(self) -> None:
        for case in FIXTURE["cases"]:
            if "calls" in case:
                with self.subTest(case=case["name"]):
                    self.check_calls(case)
                continue
            # As written, and as JSON text, which Core writes, each with a fresh instance.
            # Conditions already written as text, or a segment key, run once as they are.
            written = case["conditions"]
            forms = [("as written", written)]
            if isinstance(written, (dict, list)):
                forms.append(("as text", json.dumps(written)))
            for form, conditions in forms:
                with self.subTest(case=case["name"], form=form):
                    self.check(case, conditions)

    def test_every_read(self) -> None:
        self.assertTrue(FIXTURE["reads"])
        for case in FIXTURE["reads"]:
            with self.subTest(case=case["name"]):
                f, _, _, others, api = self.create(case)
                # Twice, so a cached answer is the answer.
                for _ in range(2):
                    others.clear()
                    answer = api["read"](
                        {"type": "schema", "key": "subject", "context": case.get("context", {})},
                        lambda scope: scope.read(case["source"]),
                    )
                    self.assertEqual(answer, MISSING if case.get("missing") else case["expected"])
                    self.assertEqual(others, [f"error {code}" for code in case.get("diagnostics", [])])
                f.close()

    def create(self, case: dict):
        """An instance whose package evaluations match, with the reports and other diagnostics it collects."""
        reports: list[dict] = []
        others: list[str] = []

        def collect(diagnostic: dict) -> None:
            if diagnostic["code"] == "condition_unsupported":
                details = diagnostic["details"]
                reports.append({"entityType": details.get("entityType"), "entityKey": details.get("entityKey")})
            else:
                # Any warning or error other than an unknown construct failed the case for another reason.
                others.append(f"{diagnostic['level']} {diagnostic['code']}")

        f = create_featurevisor({
            "datafile": FIXTURE["datafile"], "context": FIXTURE["context"],
            "logLevel": "warn", "onDiagnostic": collect,
        })
        if "module" in case:
            added = case["module"]["context"]
            # A module whose beforeEvaluation merges this context over every evaluation's.
            f.add_module({
                "name": "context",
                "beforeEvaluation": lambda options, added=added: {**options, "context": {**options["context"], **added}},
            })
        api: dict = {}
        f.add_module({"name": "package", "setup": lambda module_api: api.update(module_api)})
        values = case.get("input", {})

        def read(path: str):
            # An absent key reads as nothing, which differs from null.
            return values.get(path, MISSING)

        def match(conditions, key: str, names: list[str]) -> bool:
            # Readers in the order given, as a dict keeps it.
            readers = {name: read for name in names}
            return api["read"](
                {"type": "schema", "key": key, "context": case.get("context", {})},
                lambda scope: scope.match_conditions(conditions, readers),
            )

        return f, match, reports, others, api

    def check(self, case: dict, conditions) -> None:
        f, match, reports, others, _ = self.create(case)
        names = ["input"] if "input" in case else []
        # Twice, so a cached answer is the answer, each in a package evaluation as a package makes one.
        for _ in range(2):
            self.assertEqual(match(conditions, "subject", names), case["expected"])
        self.assertEqual(reports, case.get("reports", []))
        self.assertEqual(others, [])
        f.close()

    def check_calls(self, case: dict) -> None:
        f, match, reports, others, _ = self.create(case)
        # One conditions object the package keeps and changes in place, as a package holding its own may.
        conditions = copy.deepcopy(case["conditions"])
        for index, call in enumerate(case["calls"]):
            for patch in call.get("patch", []):
                target = conditions
                for step in patch["path"][:-1]:
                    target = target[step]
                target[patch["path"][-1]] = copy.deepcopy(patch["value"])
            reports.clear()
            names = call.get("readers", ["input"] if "input" in case else [])
            self.assertEqual(match(conditions, call.get("key", "subject"), names), call["expected"], f"call {index}")
            self.assertEqual(reports, call.get("reports", []), f"call {index}")
        self.assertEqual(others, [])
        f.close()


if __name__ == "__main__":
    unittest.main()
