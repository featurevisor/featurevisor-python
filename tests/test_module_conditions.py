import unittest

from featurevisor import create_featurevisor
from featurevisor.conditions import MISSING


DATAFILE = {
    "schemaVersion": "4",
    "revision": "1",
    "segments": {
        "dutch": {"hash": "d1", "conditions": [{"attribute": "country", "operator": "equals", "value": "nl"}]},
        "payingDutch": {"hash": "p1", "conditions": {"and": ["dutch", {"feature": "paid"}]}},
    },
    "features": {"paid": {"hash": "f1", "bucketBy": "userId", "traffic": [{"key": "everyone", "conditions": "*", "percentage": 100000}]}},
    "variables": {},
}


class ModuleConditionsTests(unittest.TestCase):
    """match_conditions on the module API, as the JavaScript SDK's moduleConditions.spec.ts pins it."""

    def setup_api(self, modules=()):
        diagnostics = []
        f = create_featurevisor({
            "datafile": DATAFILE,
            "logLevel": "error",
            "context": {"country": "nl"},
            "onDiagnostic": lambda diagnostic: diagnostics.append(diagnostic["code"]),
        })
        for module in modules:
            f.add_module(module)
        api = {}
        f.add_module({"name": "@featurevisor/schemas", "setup": lambda module_api: api.update(module_api)})
        return api, diagnostics

    def test_answers_attributes_segments_and_feature_leaves(self) -> None:
        api, diagnostics = self.setup_api()
        match = api["match_conditions"]
        self.assertTrue(match("*", {}))
        self.assertTrue(match([{"attribute": "country", "operator": "equals", "value": "nl"}], {}))
        self.assertFalse(match("dutch", {"country": "de"}))
        self.assertTrue(match("payingDutch", {}))
        self.assertFalse(match({"not": [{"feature": "paid"}]}, {}))
        # Conditions as JSON text, as Core writes them by default.
        self.assertTrue(match('["dutch"]', {}))
        self.assertEqual(diagnostics, [])

    def test_reads_leaves_only_the_package_knows(self) -> None:
        api, _ = self.setup_api()
        match = api["matchConditions"]
        value = {"accountType": "business", "password": "a", "confirm": "a"}
        readers = {"readers": {"input": lambda path: value.get(path, MISSING)}}
        self.assertTrue(match({"and": ["dutch", {"input": "accountType", "operator": "equals", "value": "business"}]}, {}, readers))
        same = {"input": "confirm", "operator": "equals", "valueFrom": {"input": "password"}}
        self.assertTrue(match(same, {}, readers))
        value["confirm"] = "b"
        self.assertFalse(match(same, {}, readers))
        # "value" is always a value, even an object naming a reader.
        value["confirm"] = "a"
        self.assertFalse(match({"input": "confirm", "operator": "equals", "value": {"input": "password"}}, {}, readers))
        # A pattern read from a value never runs.
        self.assertFalse(match({"input": "confirm", "operator": "matches", "valueFrom": {"input": "password"}}, {}, readers))
        # An attribute on the other side is read from the context, as any comparison reads it.
        self.assertFalse(match({"input": "confirm", "operator": "equals", "valueFrom": {"attribute": "country"}}, {}, readers))
        self.assertTrue(match({"input": "confirm", "operator": "equals", "valueFrom": {"attribute": "country"}}, {"country": "a"}, readers))
        # A source neither the SDK nor a reader knows does not match.
        self.assertFalse(match({"not": [{"input": "confirm", "operator": "equals", "valueFrom": {"session": "id"}}]}, {}, readers))
        # Without a reader for its kind, a leaf does not match.
        self.assertFalse(match({"input": "accountType", "operator": "equals", "value": "business"}, {}))
        # Absent differs from null.
        self.assertTrue(match({"input": "missing", "operator": "notExists"}, {}, readers))
        self.assertFalse(match({"input": "missing", "operator": "isNull"}, {}, readers))
        # Without a value to compare, JavaScript compares with undefined, which only an absent read equals.
        value["nothing"] = None
        self.assertTrue(match({"input": "missing", "operator": "equals"}, {}, readers))
        self.assertFalse(match({"input": "nothing", "operator": "equals"}, {}, readers))
        self.assertTrue(match({"input": "nothing", "operator": "notEquals"}, {}, readers))
        self.assertFalse(match({"input": "nothing", "operator": "equals", "valueFrom": {"input": "missing"}}, {}, readers))

    def test_feature_leaves_reach_modules_as_dependencies_of_the_entry(self) -> None:
        seen = []

        def after(evaluation, options):
            seen.append({"featureKey": evaluation.get("featureKey"), "dependencyOf": options.get("dependencyOf")})
            return evaluation

        api, _ = self.setup_api([{"name": "observer", "afterEvaluation": after}])
        self.assertTrue(api["match_conditions"]([{"feature": "paid"}], {}, {"type": "schema", "key": "signUp"}))
        self.assertEqual(seen, [{"featureKey": "paid", "dependencyOf": {"type": "schema", "key": "signUp"}}])

    def test_evaluate_runs_the_modules_for_the_entry_as_a_getter_does_and_answers_in_one_session(self) -> None:
        before = []
        after = []

        def geo_before(options):
            if options.get("key"):
                before.append({"type": options["type"], "key": options["key"], "country": options["context"].get("country")})
            # A module that adds context, as one reading a request's country would.
            return {**options, "context": {**options["context"], "country": "nl"}}

        def geo_after(evaluation, options):
            after.append({"featureKey": evaluation.get("featureKey"), "dependencyOf": options.get("dependencyOf")})
            return evaluation

        api, _ = self.setup_api([{"name": "geo", "beforeEvaluation": geo_before, "afterEvaluation": geo_after}])
        result = api["evaluate"](
            {"type": "schema", "key": "signUp", "context": {"country": "de"}},
            lambda scope: {
                "country": scope.context["country"],
                "dutch": scope.match_conditions("dutch"),
                "paid": scope.match_conditions([{"feature": "paid"}]),
                "payingDutch": scope.match_conditions("payingDutch"),
            },
        )

        self.assertEqual(result, {"country": "nl", "dutch": True, "paid": True, "payingDutch": True})
        self.assertEqual(before, [{"type": "schema", "key": "signUp", "country": "de"}])
        # The feature is read once in the evaluation's session, for the entry.
        self.assertEqual(after, [{"featureKey": "paid", "dependencyOf": {"type": "schema", "key": "signUp"}}])

    def test_a_condition_that_cannot_be_answered_reports_evaluation_error(self) -> None:
        api, diagnostics = self.setup_api()

        def broken(path):
            raise RuntimeError("broken reader")

        self.assertFalse(api["match_conditions"]({"input": "x", "operator": "equals", "value": 1}, {}, {"readers": {"input": broken}}))
        self.assertEqual(diagnostics, ["evaluation_error"])

    def test_evaluate_without_a_before_evaluation_module_answers_in_one_session(self) -> None:
        after = []
        api, diagnostics = self.setup_api([{
            "name": "reads",
            "after_evaluation": lambda evaluation, options: (
                after.append({"featureKey": evaluation.get("featureKey"), "dependencyOf": options.get("dependencyOf")}) or evaluation
            ),
        }])

        result = api["evaluate"]({"type": "schema", "key": "signUp"}, lambda scope: [
            scope.match_conditions([{"feature": "paid"}]),
            scope.match_conditions("payingDutch"),
        ])

        self.assertEqual(result, [True, True])
        self.assertEqual(after, [{"featureKey": "paid", "dependencyOf": {"type": "schema", "key": "signUp"}}])

    def test_json_text_is_parsed_once_per_datafile(self) -> None:
        import featurevisor.instance as instance_module

        f = create_featurevisor({"datafile": DATAFILE, "logLevel": "fatal", "context": {"country": "nl"}})
        api = {}
        f.add_module({"name": "@featurevisor/schemas", "setup": lambda module_api: api.update(module_api)})
        text = '{"attribute": "country", "operator": "equals", "value": "nl"}'
        calls = []
        original = instance_module.strict_json_loads
        instance_module.strict_json_loads = lambda value: calls.append(value) or original(value)
        try:
            self.assertTrue(api["match_conditions"](text, {}))
            self.assertFalse(api["match_conditions"](text, {"country": "de"}))
            self.assertEqual(calls.count(text), 1)
            f.set_datafile({**DATAFILE, "revision": "2"})
            self.assertTrue(api["match_conditions"](text, {}))
            self.assertEqual(calls.count(text), 2)
        finally:
            instance_module.strict_json_loads = original

    def test_json_text_that_does_not_parse_is_reported_on_every_call(self) -> None:
        api, diagnostics = self.setup_api()

        self.assertFalse(api["match_conditions"]('{"attribute":', {}))
        self.assertFalse(api["match_conditions"]('{"attribute":', {}))
        self.assertEqual(diagnostics.count("conditions_parse_error"), 2)


if __name__ == "__main__":
    unittest.main()
