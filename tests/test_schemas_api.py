"""The API round of 18 December 2026: one wire shape, flattening any issues, constants, and unknown keys."""

import json
import unittest
from pathlib import Path

from featurevisor import create_featurevisor
from featurevisor.schemas import (RENDER_AS, IssueCode, SchemaIssue, create_schemas, flatten_issues,
                                  order_issues)

ROOT = Path(__file__).resolve().parents[1]
BUILT = json.loads((ROOT / "conformance" / "schemas-datafile.json").read_text())


def make():
    f = create_featurevisor({"datafile": BUILT["datafile"], "logLevel": "fatal"})
    return f, create_schemas(f)


class WireShapeTests(unittest.TestCase):
    def test_failing_sign_up_serialises_as_javascript(self) -> None:
        _f, s = make()
        case = next(c for c in BUILT["cases"] if c["schema"] == "signUp" and c["issues"])
        result = s.validate("signUp", case["value"])
        wire = json.loads(json.dumps([issue.to_dict() for issue in result.issues]))
        self.assertEqual(sorted(map(json.dumps, wire)), sorted(json.dumps(issue) for issue in case["issues"]))
        flat = json.loads(json.dumps(result.flatten().to_dict()))
        self.assertEqual(set(flat), {"formErrors", "fieldErrors"})
        self.assertEqual(flat["fieldErrors"]["accountType"], ["Account type is required."])

    def test_mutation_is_left_out_when_absent(self) -> None:
        issue = SchemaIssue("m", ("a",), "refine")
        self.assertNotIn("mutation", issue.to_dict())
        self.assertEqual(SchemaIssue("m", ("a",), "refine", mutation="x").to_dict()["mutation"], "x")

    def test_progress_and_constraints_names(self) -> None:
        _f, s = make()
        progress = s.get("signUp").progress.to_dict()
        self.assertEqual(progress, {"required": ["accountType", "displayName"], "missing": ["accountType", "displayName"]})
        self.assertEqual(s.get("signUp").field("displayName").constraints.to_dict(),
                         {"required": True, "minLength": 2, "maxLength": 40})


class StepTests(unittest.TestCase):
    def test_a_step_is_never_truncated(self) -> None:
        datafile = {"schemaVersion": "2", "revision": "1", "segments": {}, "features": {}, "schemas": {
            "price": {"hash": "p", "type": "object", "properties": {"amount": {"type": "integer", "multipleOf": 0.5}}}}}
        s = create_schemas(create_featurevisor({"datafile": datafile, "logLevel": "fatal"}))
        self.assertEqual(s.get("price").field_constraints["amount"].to_dict(), {"step": 0.5})


class OwnIssuesTests(unittest.TestCase):
    def test_flattens_and_orders_a_mixed_list(self) -> None:
        _f, s = make()
        handle = s.get("signUp")
        ours = SchemaIssue("That name is registered", ("displayName",), "unique")
        theirs = s.validate("signUp", {}).issues
        mixed = [ours, SchemaIssue("Try later", (), "busy"), *theirs]
        ordered = order_issues(mixed, handle)
        self.assertEqual(ordered[0].message, "Try later")
        self.assertEqual([i.path for i in ordered[1:]], [("accountType",), ("displayName",), ("displayName",)])
        flat = flatten_issues(ordered)
        self.assertEqual(flat.form_errors, ["Try later"])
        self.assertEqual(flat.field_errors["displayName"], ["That name is registered", "Display name is required."])
        self.assertEqual(ours.params, {})
        self.assertEqual(ours.schema, "")

    def test_flattens_anything_with_a_path_and_a_message(self) -> None:
        class Mine:
            path = ["items", 0, "name"]
            message = "bad"

        self.assertEqual(flatten_issues([Mine()]).field_errors, {"items.0.name": ["bad"]})


class ConstantsTests(unittest.TestCase):
    def test_codes_are_their_wire_strings(self) -> None:
        self.assertEqual(IssueCode.REQUIRED, "required")
        self.assertEqual(IssueCode.MIN_LENGTH, "minLength")
        self.assertEqual(IssueCode.SCHEMA_NOT_FOUND, "schemaNotFound")
        _f, s = make()
        self.assertEqual(s.validate("nope", {}).issues[0].code, IssueCode.SCHEMA_NOT_FOUND)

    def test_render_as_values(self) -> None:
        _f, s = make()
        self.assertIn(s.get("signUp").render_as, RENDER_AS)
        self.assertEqual(s.get("signUp").field("accountType").render_as, "select")


class UnknownKeysTests(unittest.TestCase):
    def test_unknown_keys_leave_nothing_behind(self) -> None:
        _f, s = make()
        store = s._store
        s.validate("signUp", {})
        before = {name: len(by_key) for name, by_key in store._facts.items()}
        for index in range(3000):
            self.assertFalse(s.validate(f"missing-{index}", {}).valid)
            s.get(f"missing-{index}").field("a.b")
        self.assertEqual({name: len(by_key) for name, by_key in store._facts.items()}, before)
        self.assertLessEqual(len(store._reported), 1024)
        self.assertNotIn("missing-0", s._handles)


if __name__ == "__main__":
    unittest.main()
