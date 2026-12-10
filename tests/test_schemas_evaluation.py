"""A schema validation answers through the module API's evaluate, as a schema evaluation
modules see through every phase. These hold what no fixture carries, as JavaScript's
evaluation.spec.ts does, and what the ports learned."""

from __future__ import annotations

import asyncio
import copy
import json
import unittest
from typing import Any

from featurevisor import create_featurevisor
from featurevisor.schemas import Refinement, create_schemas

SIGN_UP = {
    "hash": "s1",
    "type": "object",
    "properties": {
        "email": {"type": "string", "minLength": 3},
        "country": {"type": "string"},
        "state": {"type": "string"},
    },
    "required": ["email"],
    "messages": {"email": {"minLength": "At least {minLength} characters"}},
    "mutations": [
        {
            "key": "unitedStates",
            "conditions": [{"input": "country", "operator": "equals", "value": "US"}],
            "operations": [{"op": "set", "path": ["required"], "value": ["email", "state"]}],
        },
        {
            "key": "loops",
            "conditions": [{"feature": "loop"}],
            "operations": [{"op": "set", "path": ["required"], "value": ["email", "country"]}],
        },
    ],
}


def datafile(cyclic: bool = False) -> dict[str, Any]:
    schema = copy.deepcopy(SIGN_UP)
    if not cyclic:
        schema["mutations"].pop()
    return {
        "schemaVersion": "4",
        "revision": "1",
        "segments": {},
        "features": {
            "loop": {"hash": "f1", "bucketBy": "userId",
                     "traffic": [{"key": "self", "conditions": [{"feature": "loop"}], "percentage": 100000}]},
        },
        "variables": {},
        "schemas": {"signUp": schema},
    }


def setup(module: dict[str, Any] | None = None, cyclic: bool = False, **options: Any):
    diagnostics: list[str] = []
    f = create_featurevisor({
        "datafile": datafile(cyclic), "logLevel": "error", "context": {"userId": "user-1"},
        "onDiagnostic": lambda diagnostic: diagnostics.append(diagnostic["code"]),
    })
    if module is not None:
        f.add_module(module)
    return f, create_schemas(f, **options), diagnostics


def plain(value: Any) -> Any:
    return json.loads(json.dumps(value))


class SchemaEvaluationTests(unittest.TestCase):
    def test_modules_observe_validations_with_their_reason_and_details_never_values_or_messages(self) -> None:
        seen: list[dict[str, Any]] = []
        _, s, _ = setup({"name": "audit", "observeEvaluation": lambda evaluation, options: (
            seen.append(evaluation) if evaluation["type"] == "schema" else None)})

        result = s.get("signUp").validate({"email": "ada@example.com"})
        self.assertTrue(result.valid)
        self.assertEqual(result.value, {"email": "ada@example.com"})
        s.get("signUp").validate({"email": "a", "country": "US"})
        s.get("missing").validate({})

        self.assertEqual(plain(seen), [
            {"type": "schema", "key": "signUp", "reason": "valid", "details": {"valid": True, "hash": "s1", "issues": []}},
            {"type": "schema", "key": "signUp", "reason": "invalid", "details": {"valid": False, "hash": "s1", "issues": [
                {"path": ["state"], "code": "required", "mutation": "unitedStates"},
                {"path": ["email"], "code": "minLength"},
            ]}},
            {"type": "schema", "key": "missing", "reason": "schema_not_found",
             "details": {"valid": False, "issues": [{"path": [], "code": "schemaNotFound"}]}},
        ])
        self.assertNotRegex(json.dumps(plain(seen)), "ada@example.com|At least")

    def test_an_issue_keeps_its_own_path_and_a_valid_answer_shares_an_empty_list_no_module_can_change(self) -> None:
        seen: list[dict[str, Any]] = []
        _, s, _ = setup({"name": "audit", "observeEvaluation": lambda evaluation, options: seen.append(evaluation)})

        invalid = s.get("signUp").validate({"email": "a"})
        s.get("signUp").validate({"email": "ada@example.com"})
        s.get("signUp").validate({"email": "grace@example.com"})

        self.assertIs(seen[0]["details"]["issues"][0]["path"], invalid.issues[0].path)
        self.assertIsInstance(seen[1]["details"]["issues"], tuple)
        self.assertIs(seen[1]["details"]["issues"], seen[2]["details"]["issues"])
        with self.assertRaises(AttributeError):
            seen[1]["details"]["issues"].append({"path": (), "code": "refine"})  # type: ignore[attr-defined]

    def test_describing_a_field_or_reading_its_sources_is_a_read_so_nothing_is_observed(self) -> None:
        seen: list[Any] = []
        _, s, _ = setup({"name": "audit", "observeEvaluation": lambda evaluation, options: seen.append(evaluation)})

        self.assertTrue(s.get("signUp").with_input({"country": "US"}).field("state").constraints.required)
        self.assertEqual(s.get("signUp").field("email").options, [])

        self.assertEqual(seen, [])

    def test_answers_from_what_after_returns_valid_drops_the_issues_invalid_with_none_fails_closed(self) -> None:
        turn: list[str | None] = [None]

        def after(evaluation, options):
            if evaluation["type"] == "schema" and turn[0]:
                return {**evaluation, "reason": turn[0]}
            return evaluation

        _, s, _ = setup({"name": "override", "afterEvaluation": after})

        turn[0] = "valid"
        result = s.get("signUp").validate({"email": "a"})
        self.assertEqual((result.valid, result.issues), (True, ()))

        turn[0] = "invalid"
        result = s.get("signUp").validate({"email": "ada@example.com"})
        self.assertEqual([(issue.path, issue.code) for issue in result.issues], [((), "refineError")])

    def test_a_mutation_whose_condition_fails_fails_the_value_closed_reported_once(self) -> None:
        seen: list[str] = []
        _, s, diagnostics = setup({"name": "audit", "observeEvaluation": lambda evaluation, options: seen.append(
            evaluation["reason"])}, cyclic=True)

        result = s.get("signUp").validate({"email": "ada@example.com"})

        self.assertEqual([(issue.path, issue.code) for issue in result.issues], [((), "refineError")])
        self.assertEqual(diagnostics.count("evaluation_error"), 1)
        self.assertEqual(seen, ["error"])

    def test_a_module_that_raises_in_before_fails_the_value_closed(self) -> None:
        def before(options):
            if options["type"] == "schema":
                raise RuntimeError("before failed")
            return options

        _, s, diagnostics = setup({"name": "broken", "beforeEvaluation": before})

        result = s.get("signUp").validate({"email": "ada@example.com"})

        self.assertEqual([(issue.path, issue.code) for issue in result.issues], [((), "refineError")])
        self.assertEqual(diagnostics, ["evaluation_error"])

    def test_words_the_issue_of_a_value_failed_closed_through_the_applications_translator(self) -> None:
        f = create_featurevisor({"datafile": datafile(cyclic=True), "logLevel": "fatal"})
        s = create_schemas(f, translate=lambda issue, info: f"translated {issue.code}")

        result = s.get("signUp").validate({"email": "ada@example.com"})

        self.assertEqual([(issue.path, issue.code, issue.message) for issue in result.issues],
                         [((), "refineError", "translated refineError")])

    def test_words_nothing_the_caller_never_gets_once_a_condition_failed_in_a_view_too(self) -> None:
        worded: list[str] = []

        def translate(issue, info):
            worded.append(issue.code)
            if issue.code != "refineError":
                raise RuntimeError("translator broke")
            return None

        f = create_featurevisor({"datafile": datafile(cyclic=True), "logLevel": "fatal"})
        s = create_schemas(f, translate=translate)

        # The field's own issue is not worded once the cycle failed the evaluation, in a view
        # where a mutation's condition is matched while the field is located.
        result = s.get("signUp").with_input({"country": "NL"}).field("email").validate("a")

        self.assertEqual([(issue.path, issue.code) for issue in result.issues], [((), "refineError")])
        self.assertEqual(worded, ["refineError"])

    def test_only_message_functions_chosen_before_a_failure_run_and_the_translator_words_what_the_caller_gets(self) -> None:
        data = datafile()
        # A field whose mutation reads a cycle, validated after a field with an issue.
        data["schemas"]["signUp"]["properties"]["state"] = {"type": "string", "mutations": [{
            "key": "loops", "conditions": [{"feature": "loop"}],
            "operations": [{"op": "set", "path": ["minLength"], "value": 2}],
        }]}
        chosen: list[str] = []
        worded: list[str] = []
        f = create_featurevisor({"datafile": data, "logLevel": "fatal"})

        def translate(issue, info):
            worded.append(issue.code)
            return None

        s = create_schemas(f, translate=translate)
        handle = s.get("signUp", messages={"email": {"minLength": lambda params, info: chosen.append("email") or "Too short"}})

        result = handle.validate({"email": "a", "state": "x"})

        self.assertEqual([(issue.path, issue.code) for issue in result.issues], [((), "refineError")])
        # The email's message was chosen as its issue was reported, before the condition failed.
        self.assertEqual(chosen, ["email"])
        self.assertEqual(worded, ["refineError"])

    def test_an_error_of_the_applications_own_reaches_the_caller_once_modules_saw_the_evaluation_fail(self) -> None:
        seen: list[str] = []
        f = create_featurevisor({"datafile": datafile(), "logLevel": "fatal"})
        f.add_module({"name": "audit", "observeEvaluation": lambda evaluation, options: seen.append(evaluation["reason"])})

        def broken(issue, info):
            raise RuntimeError("translator broke")

        s = create_schemas(f, translate=broken)

        with self.assertRaisesRegex(RuntimeError, "translator broke"):
            s.get("signUp").validate({})
        self.assertEqual(seen, ["error"])

    def test_a_field_in_a_root_view_with_a_check_is_observed_once(self) -> None:
        seen: list[str] = []
        f = create_featurevisor({"datafile": datafile(), "logLevel": "fatal"})
        f.add_module({"name": "audit", "observeEvaluation": lambda evaluation, options: seen.append(
            f"{evaluation['type']} {evaluation['key']} {evaluation['reason']}")})
        s = create_schemas(f)
        handle = s.get("signUp", refine=[Refinement("notTaken", lambda value, info: value != "taken@example.com",
                                                    path="email", reads=["country"])])

        result = handle.with_input({"country": "NL"}).field("email").validate("taken@example.com")

        self.assertEqual([issue.code for issue in result.issues], ["refine"])
        self.assertEqual(seen, ["schema signUp valid"])

    def test_avalidate_answers_through_the_evaluation_too(self) -> None:
        seen: list[str] = []
        _, s, _ = setup({"name": "audit", "observeEvaluation": lambda evaluation, options: seen.append(evaluation["reason"])})

        async def free(value, info):
            return True

        result = asyncio.run(s.get("signUp", refine=[Refinement("free", free, path="email")]).avalidate({"email": "a"}))

        self.assertEqual([issue.code for issue in result.issues], ["minLength"])
        self.assertEqual(seen, ["invalid"])

    def test_registering_refuses_a_featurevisor_without_read(self) -> None:
        class Older:
            def __init__(self) -> None:
                self.f = create_featurevisor({"datafile": datafile(), "logLevel": "fatal"})

            def add_module(self, module):
                api = self.f.create_module_api(module)
                api.pop("read")
                module.call_setup(api)
                return lambda: None

            def on(self, event, callback):
                return lambda: None

        with self.assertRaisesRegex(RuntimeError, "answer package evaluations, 4.3.0 or later"):
            create_schemas(Older())


if __name__ == "__main__":
    unittest.main()
