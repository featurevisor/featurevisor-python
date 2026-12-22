import unittest

from featurevisor.tester import _run_schema_assertion

SCHEMAS = {
    "account": {"hash": "a1", "type": "object", "required": ["name"], "properties": {
        "name": {"type": "string", "maxLength": 5, "minLength": {"variable": "shortest", "ifMissing": {"value": 1}}},
        "age": {"type": "integer", "exclusiveMinimum": 17},
        "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 3},
        "passport": {"type": "string", "excluded": True},
        "guests": {"type": "array", "items": {"type": "object", "required": ["email"],
                                              "properties": {"email": {"type": "string"}}}},
    }},
}


def datafile(**more):
    return {"schemaVersion": "4", "revision": "1", "segments": {}, "features": {},
            "variables": {"shortest": {"type": "integer", "defaultValue": 2}}, "schemas": SCHEMAS, **more}


def run(assertion, file=None):
    return _run_schema_assertion("account", assertion, datafile() if file is None else file)


class SchemaSpecTests(unittest.TestCase):
    def test_a_lists_limits_are_compared(self) -> None:
        passing = run({"value": {"name": "Ada"}, "expectedConstraints": [{"path": ["tags"], "minItems": 1, "maxItems": 3}]})
        self.assertTrue(passing["passed"], passing["errors"])
        failing = run({"value": {"name": "Ada"}, "expectedConstraints": [{"path": ["tags"], "minItems": 2}]})
        self.assertIn('["tags"] minItems: expected 2, found 1', failing["errors"][0]["message"])

    def test_excluded_fields_are_compared_as_sets_of_paths(self) -> None:
        passing = run({"value": {"name": "Ada"}, "expectedExcluded": [["passport"]]})
        self.assertTrue(passing["passed"], passing["errors"])
        self.assertTrue(run({"value": {}, "expectedExcluded": [["passport"]]})["passed"])
        failing = run({"value": {"name": "Ada"}, "expectedExcluded": [["guests", 0, "email"]]})
        self.assertEqual(failing["errors"][0]["message"], "\n".join([
            "The excluded fields differ from expectedExcluded:",
            '       missing: ["guests",0,"email"]',
            '       unexpected: ["passport"]']))
        self.assertTrue(run({"value": {"name": "Ada"}, "expectedExcluded": [["passport"]]})["passed"])

    def test_constraints_are_compared_as_a_form_reads_them(self) -> None:
        result = run({"value": {"name": "Ada"}, "expectedConstraints": [
            {"path": ["name"], "required": True, "maxLength": 5, "minLength": 2},
            {"path": ["age"], "required": False, "min": 18, "step": 1},
            {"path": ["tags"], "multiple": True},
            {"path": [], "required": False},
            {"path": ["guests", 0]},
        ]})
        self.assertTrue(result["passed"], result["errors"])

    def test_constraints_that_differ_say_which_with_what_was_found(self) -> None:
        result = run({"value": {}, "expectedConstraints": [
            {"path": ["name"], "required": False, "maxLength": 6, "min": 1},
            {"path": ["age"], "min": 18.0},
        ]})
        self.assertFalse(result["passed"])
        error = result["errors"][0]
        self.assertEqual(error["type"], "schema")
        self.assertEqual(error["message"], "\n".join([
            "The constraints differ from expectedConstraints:",
            '       ["name"] required: expected false, found true',
            '       ["name"] maxLength: expected 6, found 5',
            '       ["name"] min: expected 1, found undefined',
        ]))
        self.assertEqual(error["actual"][0], {"required": True, "minLength": 2, "maxLength": 5})
        self.assertEqual(error["actual"][1], {"min": 18, "step": 1})

    def test_sticky_variables_reach_what_a_keyword_reads(self) -> None:
        result = run({"value": {"name": "A"}, "stickyVariables": {"shortest": 3}, "expectedIssues": [
            {"path": ["name"], "code": "minLength", "params": {"minLength": 3}}]})
        self.assertTrue(result["passed"], result["errors"])
        self.assertFalse(run({"value": {"name": "A"}, "expectedToBeValid": True})["passed"])

    def test_a_datafile_without_the_schema_says_why(self) -> None:
        for assertion, file, message in (
            ({"target": "web", "value": {}}, datafile(schemas={}),
             'Target "web" does not deliver schema "account". Tag the schema for it, or list it in its includeSchemas.'),
            ({"value": {}, "environment": "production"}, datafile(schemas={}),
             'The datafile for environment "production" lacks schema "account", since its file could not be read. '
             "Run lint to see why."),
            ({"target": "web", "value": {}}, {**datafile(schemas={}), "schemaVersion": "2"},
             'Target "web" builds datafiles with schema "2", which carry no schemas. Test schema "account" without a '
             'target, or with one that builds schema "4".'),
        ):
            with self.subTest(message):
                result = run(assertion, file)
                self.assertEqual(result["errors"][0]["message"], message)
        # What a spec says of constraints still fails where the datafile lacks the schema, whatever it found.
        self.assertFalse(run({"value": {}, "expectedConstraints": [{"path": ["name"], "required": True}]},
                             datafile(schemas={}))["passed"])


if __name__ == "__main__":
    unittest.main()
