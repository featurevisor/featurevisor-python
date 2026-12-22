import copy
import unittest

from featurevisor import create_featurevisor
from featurevisor.conditions import MISSING

DATAFILE = {
    "schemaVersion": "4",
    "revision": "1",
    "segments": {},
    "features": {
        "checkout": {
            "bucketBy": "userId",
            "traffic": [{"key": "everyone", "conditions": "*", "percentage": 100000}],
            "variablesSchema": {"limits": {"type": "object", "defaultValue": {"rows": 5}}},
        },
    },
    "variables": {
        "limit": {
            "type": "integer",
            "defaultValue": 10,
            "overrides": [
                {"key": "nl", "conditions": [{"attribute": "country", "operator": "equals", "value": "nl"}], "value": 20},
            ],
        },
        "list": {"type": "object", "defaultValue": {"items": ["a", "b"]}},
        "loop": {
            "type": "integer",
            "defaultValue": 1,
            "overrides": [
                {"key": "self", "conditions": [{"variable": "loop", "operator": "equals", "value": 1}], "value": 2},
            ],
        },
    },
}


class PackageReadsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.diagnostics: list[dict] = []
        self.f = create_featurevisor({
            "datafile": copy.deepcopy(DATAFILE),
            "context": {"userId": "user-1", "country": "nl", "account": {"plan": "paid"}},
            "logLevel": "error",
            "onDiagnostic": lambda diagnostic: self.diagnostics.append(
                {"code": diagnostic["code"], "details": diagnostic["details"]}),
        })
        self.api: dict = {}
        self.f.add_module({"name": "package", "setup": lambda given: self.api.update(given)})

    def read(self, source, context=None):
        return self.api["read"]({"type": "schema", "key": "signUp", "context": context or {}},
                                lambda scope: scope.read(source))

    def test_reads_attributes_global_variables_and_features_variables(self) -> None:
        self.assertEqual(self.read({"attribute": "country"}), "nl")
        self.assertEqual(self.read({"attribute": "account.plan"}), "paid")
        self.assertIs(self.read({"attribute": "missing"}), MISSING)
        self.assertEqual(self.read({"variable": "limit"}), 20)
        self.assertEqual(self.read({"variable": "limit"}, {"country": "de"}), 10)
        self.assertEqual(self.read({"variable": "list", "path": ["items", 1]}), "b")
        self.assertEqual(self.read({"feature": "checkout", "variable": "limits", "path": ["rows"]}), 5)
        self.assertIs(self.read({"variable": "missing"}), MISSING)

    def test_reads_sticky_values_and_depends_on_the_entry(self) -> None:
        seen: list = []

        def before(options):
            if options["type"] == "variable":
                seen.append(options.get("dependencyOf"))
            return options

        self.f.add_module({"name": "observer", "beforeEvaluation": before})
        self.assertEqual(self.read({"variable": "limit"}), 20)
        self.assertEqual(seen, [{"type": "schema", "key": "signUp"}])
        self.f.set_sticky_variables({"limit": 7})
        self.assertEqual(self.read({"variable": "limit"}), 7)

    def test_a_read_that_fails_answers_nothing_in_read_and_fails_evaluate(self) -> None:
        self.assertIs(self.read({"variable": "loop"}), MISSING)
        self.assertEqual(self.diagnostics, [{"code": "evaluation_error", "details": {"type": "schema", "key": "signUp"}}])

        def callback(scope):
            try:
                scope.read({"variable": "loop"})
            except Exception:
                # What the callback does with it changes nothing.
                pass
            return {"reason": "valid", "details": {}}

        evaluation = self.api["evaluate"]({"type": "schema", "key": "signUp", "context": {}}, callback)
        self.assertEqual(evaluation["reason"], "error")


if __name__ == "__main__":
    unittest.main()
