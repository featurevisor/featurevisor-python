"""The API round of 18 December 2026: one wire shape, flattening any issues, constants, and unknown keys."""

import json
import unittest
from pathlib import Path

from featurevisor import create_featurevisor
from featurevisor.schemas import (IssueCode, RenderAs, SchemaIssue, create_schemas, flatten_issues,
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
        flat = json.loads(json.dumps(result.flattened.to_dict()))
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
        self.assertIn(s.get("signUp").render_as, vars(RenderAs).values())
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


def datafile_of(schemas, revision="1"):
    return {"schemaVersion": "4", "revision": revision, "segments": {}, "features": {}, "variables": {}, "schemas": schemas}


def schemas_for(schemas, **options):
    f = create_featurevisor({"datafile": datafile_of(schemas), "logLevel": "fatal", **options})
    return f, create_schemas(f)


class DeepReviewTests(unittest.TestCase):
    def test_a_context_that_changes_during_a_read_is_not_kept_as_newer(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"city": {"type": "string", "enum": ["a", "b"]}},
                         "mutations": [{"key": "nl", "conditions": [{"attribute": "country", "operator": "equals", "value": "nl"}],
                                        "operations": [{"op": "set", "path": ["properties", "city", "enum"],
                                                        "value": ["x", "y"]}]}]}}
        f, s = schemas_for(schemas, context={"country": "de"})
        handle = s.get("s")
        view = handle.with_input({})
        store = s._store
        original = type(store).read
        fired = []

        def read(self, schema, context, callback):
            def late(scope):
                # Another thread sets the context after the read took its own and before the answer is kept.
                if not fired:
                    fired.append(1)
                    f.set_context({"country": "nl"})
                return callback(scope)
            return original(self, schema, context, late)

        type(store).read = read  # type: ignore[method-assign]
        try:
            first = [option.value for option in view.field("city").options]
        finally:
            type(store).read = original  # type: ignore[method-assign]
        self.assertEqual(first, ["a", "b"])
        self.assertEqual([option.value for option in view.field("city").options], ["x", "y"])
        self.assertEqual([option.value for option in handle.with_input({}).field("city").options], ["x", "y"])

    def test_issue_params_share_nothing_with_the_datafile(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object", "properties": {
            "pick": {"enum": [{"a": [1]}, "z"]}, "fixed": {"const": {"k": [1]}}}}}
        _f, s = schemas_for(schemas)
        handle = s.get("s")
        issues = handle.validate({"pick": "q", "fixed": 1}).issues
        by_code = {issue.code: issue for issue in issues}
        by_code["enum"].params["options"][0]["a"].append(99)
        by_code["enum"].params["options"].append("hack")
        by_code["const"].params["const"]["k"].append(99)
        self.assertTrue(handle.validate({"pick": {"a": [1]}, "fixed": {"k": [1]}}).valid)
        self.assertFalse(handle.validate({"pick": "hack"}).valid)

    def test_a_context_that_listens_before_it_is_marked(self) -> None:
        f, s = schemas_for({"s": {"hash": "h", "type": "object"}})
        store = s._store
        first = store.context_version()
        f.set_context({"a": 1})
        self.assertGreater(store.context_version(), first)

    def test_a_frame_that_failed_to_enter_is_never_left(self) -> None:
        from featurevisor import _evaluation_session as sessions
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"a": {"type": "string"}},
                         "mutations": [{"key": "m", "conditions": [{"input": "a", "operator": "equals", "value": "x"}],
                                        "operations": [{"op": "set", "path": ["properties", "a", "minLength"], "value": 2}]}]}}
        _f, s = schemas_for(schemas)
        left = []
        enter, leave = sessions._Frame.__enter__, sessions._Frame.__exit__

        def broken(self):
            raise sessions.RequirementInputError("Circular evaluation requirement")

        def recorded(self, *exc):
            left.append(1)
            return leave(self, *exc)

        sessions._Frame.__enter__ = broken  # type: ignore[method-assign]
        sessions._Frame.__exit__ = recorded  # type: ignore[method-assign]
        try:
            result = s.get("s").validate({"a": "x"})
        finally:
            sessions._Frame.__enter__ = enter  # type: ignore[method-assign]
            sessions._Frame.__exit__ = leave  # type: ignore[method-assign]
        self.assertEqual(left, [])
        self.assertEqual([issue.code for issue in result.issues], ["refineError"])

    def test_the_context_is_merged_once_per_evaluation(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"a": {"type": "string"}},
                         "mutations": [{"key": "m", "conditions": [{"input": "a", "operator": "equals", "value": "x"}],
                                        "operations": [{"op": "set", "path": ["properties", "a", "minLength"], "value": 2}]}]}}
        f, s = schemas_for(schemas)
        handle = s.get("s")
        handle.validate({"a": "x"}, {"b": 1})
        calls = []
        original = f.get_context
        f.get_context = lambda context=None: (calls.append(1), original(context))[1]  # type: ignore[method-assign]
        try:
            handle.validate({"a": "x"}, {"b": 1})
        finally:
            f.get_context = original  # type: ignore[method-assign]
        self.assertEqual(len(calls), 1)


class SameRevisionTests(unittest.TestCase):
    def test_a_datafile_with_the_same_revision_reaches_every_cache(self) -> None:
        shared = {"hash": "a", "type": "object", "properties": {"x": {"schema": "b"}}}
        f, s = schemas_for({"a": shared, "b": {"hash": "b1", "type": "string", "enum": ["p", "q"]}})
        field = s.get("a").field("x")
        self.assertEqual([option.value for option in field.options], ["p", "q"])
        f.set_datafile(datafile_of({"a": shared, "b": {"hash": "b2", "type": "string", "enum": ["r"]}}))
        self.assertEqual([option.value for option in field.options], ["r"])
        self.assertTrue(s.get("a").validate({"x": "r"}).valid)

    def test_a_diagnostic_is_told_again_for_each_datafile(self) -> None:
        f, s = schemas_for({"s": {"hash": "h", "type": "object"}})
        store = s._store
        self.assertTrue(store._once("k"))
        self.assertFalse(store._once("k"))
        f.set_datafile(datafile_of({"s": {"hash": "h", "type": "object"}}))
        self.assertTrue(store._once("k"))

    def test_a_list_of_constants_is_decided_for_the_schemas_it_leads_to(self) -> None:
        one_of = {"hash": "t", "oneOf": [{"schema": "c1"}, {"schema": "c2"}]}
        f, s = schemas_for({"t": one_of, "c1": {"hash": "1", "const": "a"}, "c2": {"hash": "2", "const": "b"}})
        self.assertFalse(s.get("t").validate("zzz").valid)
        self.assertTrue(s.get("t").validate("a").valid)
        f.set_datafile(datafile_of({"t": one_of, "c1": {"hash": "3", "type": "string"}, "c2": {"hash": "2", "const": "b"}}))
        self.assertTrue(s.get("t").validate("zzz").valid)


class FarIndexTests(unittest.TestCase):
    def test_an_index_far_past_the_list_grows_nothing(self) -> None:
        import time
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"items": {"type": "array", "items": {
            "type": "object", "properties": {"name": {"type": "string", "minLength": 2}}}}}}}
        _f, s = schemas_for(schemas)
        view = s.get("s").with_input({"items": [{"name": "ab"}]})
        started = time.perf_counter()
        far = view.field("items.900000000.name")
        self.assertEqual([issue.code for issue in far.validate("x").issues], ["minLength"])
        self.assertTrue(far.validate("xy").valid)
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertTrue(view.field("items.0.name").validate("ab").valid)


class AlignmentTests(unittest.TestCase):
    def test_a_forms_messages_nested_or_written_out_word_the_same_field(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object", "required": ["address"], "properties": {
            "address": {"type": "object", "required": ["city"], "properties": {"city": {"type": "string"}}},
            "rows": {"type": "array", "items": {"type": "object", "required": ["n"], "properties": {"n": {"type": "string"}}}}}}}
        _f, s = schemas_for(schemas)
        flat = {"address.city": {"required": "Flat city"}, "rows[].n": {"required": "Flat n"}}
        nested = {"address": {"city": {"required": "Flat city"}}, "rows": {"[]": {"n": {"required": "Flat n"}}}}
        mixed = {"address": {"city": {"required": "Flat city"}}, "rows[0].n": {"required": "Flat n"}}
        for messages in (flat, nested, mixed):
            result = s.get("s", messages=messages).validate({"address": {}, "rows": [{}, {}]})
            self.assertEqual(sorted(issue.message for issue in result.issues), ["Flat city", "Flat n", "Flat n"])

    def test_async_twins_wait_for_checks(self) -> None:
        import asyncio
        from featurevisor.schemas import Refinement, SchemaError

        async def taken(value, info):
            return value != "ada"

        schemas = {"s": {"hash": "h", "type": "object", "properties": {"name": {"type": "string"}}}}
        _f, s = schemas_for(schemas)
        handle = s.get("s", refine=[Refinement("taken", taken, "name")])
        self.assertFalse(handle.is_valid({"name": "bo"}))
        self.assertFalse(asyncio.run(handle.ais_valid({"name": "ada"})))
        self.assertTrue(asyncio.run(handle.ais_valid({"name": "bo"})))
        self.assertEqual(asyncio.run(handle.aparse({"name": "bo"})), {"name": "bo"})
        with self.assertRaises(SchemaError):
            asyncio.run(handle.aparse({"name": "ada"}))

    def test_form_data_in_every_shape(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object", "properties": {
            "name": {"type": "string"}, "n": {"type": "integer"}, "tags": {"type": "array", "items": {"type": "string"}}}}}
        _f, s = schemas_for(schemas)
        handle = s.get("s")
        want = {"name": "A b", "n": 5, "tags": ["x", "y"]}
        self.assertEqual(handle.from_form_data("name=A+b&n=5&tags=x&tags=y"), want)
        self.assertEqual(handle.from_form_data(b"name=A%20b&&n=5&tags=x&tags=y&other"), want)
        self.assertEqual(handle.from_form_data([("name", "A b"), ("n", "5"), ("tags", "x"), ("tags", "y")]), want)
        self.assertEqual(handle.from_form_data({"name": ["A b"], "n": ["5"], "tags": ["x", "y"]}), want)
        self.assertEqual(handle.from_form_data("name=%zz%E9").get("name"), "%zz�")

        class Multi(dict):
            def lists(self):
                return [("name", ["A b"]), ("n", ["5"]), ("tags", ["x", "y"])]

        self.assertEqual(handle.from_form_data(Multi()), want)
        with self.assertRaises(TypeError):
            handle.from_form_data(5)

    def test_a_result_serialises_as_standard_schema(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object", "required": ["a"], "properties": {"a": {"type": "string"}}}}
        _f, s = schemas_for(schemas)
        passed = json.loads(json.dumps(s.validate("s", {"a": "x"}).to_dict()))
        failed = json.loads(json.dumps(s.validate("s", {}).to_dict()))
        self.assertEqual(passed, {"value": {"a": "x"}})
        self.assertEqual(set(failed), {"issues"})
        self.assertEqual(failed["issues"][0]["code"], "required")

    def test_an_issue_of_your_own(self) -> None:
        issue = SchemaIssue.of(["email"], "taken", "That email is registered")
        self.assertEqual((issue.path, issue.code, issue.message, issue.schema, dict(issue.params)),
                         (("email",), "taken", "That email is registered", "", {}))

    def test_context_by_position_or_keyword(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"a": {"type": "string", "annotations": {
            "default": {"attribute": "x"}}}}}}
        _f, s = schemas_for(schemas)
        handle = s.get("s")
        self.assertEqual(handle.validate({}, {"x": 1}).valid, handle.validate({}, context={"x": 1}).valid)
        self.assertEqual(handle.starting_values({}, {"x": "1"}), handle.starting_values({}, context={"x": "1"}))
        self.assertEqual(handle.with_input({}, {"x": 1}).payload, handle.with_input({}, context={"x": 1}).payload)

    def test_keys_are_in_code_point_order(self) -> None:
        _f, s = schemas_for({name: {"hash": name, "type": "string"} for name in ("b", "B", "a", "\U0001F600", "￿", "é")})
        self.assertEqual(s.keys(), sorted(s.keys()))
        self.assertEqual(s.keys(), ["B", "a", "b", "é", "￿", "\U0001F600"])


class RoundOneTests(unittest.TestCase):
    def test_a_checks_params_fill_its_message_and_never_replace_refine_or_title(self) -> None:
        from featurevisor.schemas import Refinement
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"slug": {"type": "string", "annotations": {"title": "Slug"}}}}}
        _f, s = schemas_for(schemas)
        check = Refinement("free", lambda value, info: {"params": {"slug": value, "refine": "x", "title": "y"}},
                           "slug", message="{slug} is taken")
        issue = s.get("s", refine=[check]).validate({"slug": "ada"}).issues[0]
        self.assertEqual((issue.message, issue.params), ("ada is taken", {"slug": "ada", "refine": "free", "title": "Slug"}))

    def test_checks_on_one_place_run_in_order_and_stop_at_the_first_that_fails(self) -> None:
        import asyncio
        from featurevisor.schemas import Refinement
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"iban": {"type": "string"}}}}
        _f, s = schemas_for(schemas)
        calls: list[str] = []

        def checksum(value, info):
            calls.append("checksum")
            return False

        async def account(value, info):
            calls.append("account")
            return True

        handle = s.get("s", refine=[Refinement("checksum", checksum, "iban"), Refinement("account", account, "iban")])
        result = asyncio.run(handle.avalidate({"iban": "x"}))
        self.assertEqual(([issue.params["refine"] for issue in result.issues], calls), (["checksum"], ["checksum"]))

    def test_a_checks_issue_on_a_field_a_mutation_adds_has_its_title(self) -> None:
        from featurevisor.schemas import Refinement
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"name": {"type": "string"}}, "required": [],
                         "mutations": [{"key": "m", "conditions": "*", "operations": [
                             {"op": "set", "path": ["properties", "extra"],
                              "value": {"type": "string", "annotations": {"title": "Extra"}}}]}]}}
        _f, s = schemas_for(schemas)
        issue = s.get("s", refine=[Refinement("never", lambda value, info: False, "extra")]).validate({"extra": "x"}).issues[0]
        self.assertEqual(issue.params.get("title"), "Extra")

    def test_reads_and_dependents_include_what_checks_read(self) -> None:
        from featurevisor.schemas import Refinement
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"orderId": {"type": "string"}, "sku": {"type": "string"}}}}
        _f, s = schemas_for(schemas)
        handle = s.get("s", refine=[Refinement("known", lambda value, info: True, "sku", reads=["orderId"])])
        self.assertEqual(handle.reads, ["orderId"])
        self.assertEqual(handle.dependents("orderId"), ["sku"])
        self.assertEqual(s.get("s").reads, [])

    def test_a_version_follows_what_the_rules_read_and_holds_no_context(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"n": {"type": "string", "maxLength": 10}},
                         "mutations": [{"key": "paying", "conditions": "paying", "operations": [
                             {"op": "set", "path": ["properties", "n", "maxLength"], "value": 80}]}]}}
        f = create_featurevisor({"datafile": {**datafile_of(schemas), "segments": {"paying": {"conditions": json.dumps(
            {"attribute": "plan", "operator": "in", "value": ["paid", "enterprise"]})}}}, "logLevel": "fatal",
            "context": {"plan": "free", "email": "user-1@example.com"}})
        handle = create_schemas(f).get("s")
        free = handle.version
        f.set_context({"locale": "nl"})
        self.assertEqual(handle.version, free)
        f.set_context({"plan": "paid"})
        paid = handle.version
        self.assertNotEqual(paid, free)
        f.set_context({"plan": "enterprise"})
        self.assertEqual(handle.version, paid)
        view = handle.with_input({}, {"email": "user-2@example.com", "plan": "free"})
        self.assertEqual(view.version, free)
        for text in ("example", "free", "paid"):
            self.assertNotIn(text, view.version)

    def test_a_mutation_that_reaches_nothing_fails_closed(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"a": {"type": "string"}},
                         "mutations": [{"key": "m", "conditions": "*", "operations": [
                             {"op": "set", "path": ["properties", "missing", "minLength"], "value": 2}]}]}}
        _f, s = schemas_for(schemas)
        self.assertEqual([issue.code for issue in s.get("s").validate({}).issues], ["refineError"])

    def test_the_sdk_names_a_condition_it_does_not_know(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object"}}
        f, s = schemas_for(schemas)
        find = s._store.api["findUnsupportedCondition"]
        self.assertEqual(find([{"attribute": "plan", "operator": "within", "value": [1]}]), "operator within")
        self.assertIsNone(find("dutch"))
        self.assertIsNone(find([{"input": "age", "operator": "equals", "value": 1}], {"readers": {"input": None}}))


class RoundTwoTests(unittest.TestCase):
    def test_a_check_gives_json_params_or_fails_closed(self) -> None:
        from featurevisor.schemas import Refinement
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"slug": {"type": "string"}}}}
        _f, s = schemas_for(schemas)
        handle = s.get("s", refine=[Refinement("free", lambda value, info: {"params": {"when": object()}}, "slug")])
        self.assertEqual([issue.code for issue in handle.validate({"slug": "a"}).issues], ["refineError"])

    def test_a_check_runs_only_for_a_field_the_rules_have_now(self) -> None:
        from featurevisor.schemas import Refinement
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"slug": {"type": "string", "excluded": True}}}}
        _f, s = schemas_for(schemas)
        calls: list[Any] = []
        handle = s.get("s", refine=[Refinement("free", lambda value, info: calls.append(value) or True, "slug")])
        self.assertTrue(handle.validate({"slug": "a"}).valid)
        self.assertEqual(calls, [])

    def test_a_check_that_reads_its_own_field_across_rows_has_the_other_rows_as_dependents(self) -> None:
        from featurevisor.schemas import Refinement
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"rows": {"type": "array", "items": {
            "type": "object", "properties": {"email": {"type": "string"}}}}}}}
        _f, s = schemas_for(schemas)
        handle = s.get("s", refine=[Refinement("unique", lambda value, info: True, "rows[].email", reads=["rows[].email"])])
        self.assertEqual(handle.dependents("rows.2.email"), ["rows[].email"])

    def test_a_fields_handle_runs_a_check_that_reads_only_inside_the_field(self) -> None:
        from featurevisor.schemas import Refinement
        rows = {"type": "array", "items": {"type": "object", "properties": {"primary": {"type": "boolean"}}}}
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"contact": {"type": "string"},
                                                                       "emergencyContacts": rows}}}
        _f, s = schemas_for(schemas)
        handle = s.get("s", refine=[
            Refinement("onePrimary", lambda value, info: len([row for row in value if row.get("primary")]) == 1,
                       "emergencyContacts", reads=["emergencyContacts[].primary"]),
            Refinement("rowFits", lambda value, info: value.get("primary") is not None, "emergencyContacts[]",
                       reads=["emergencyContacts[].primary"]),
            Refinement("needsContact", lambda value, info: False, "emergencyContacts", reads=["contact"]),
        ])
        field = handle.field("emergencyContacts")
        self.assertEqual([issue.code for issue in field.validate([{"primary": True}, {"primary": True}]).issues],
                         ["refine"])
        self.assertTrue(field.validate([{"primary": True}]).valid)
        # A row's handle does not hold the other rows that a read of [] names, so it runs none of them.
        self.assertTrue(handle.field("emergencyContacts.1").validate({}).valid)

    def test_dependents_of_a_change_include_what_reads_around_and_inside_it(self) -> None:
        from featurevisor.schemas import Refinement
        group = {"type": "object", "properties": {"sms": {"type": "boolean"}, "phone": {"type": "string"}}}
        schemas = {"s": {"hash": "h", "type": "object", "properties": {
            "total": {"type": "string"}, "summary": {"type": "string"},
            "lines": {"type": "array", "items": {"type": "object", "properties": {"qty": {"type": "number"}}}},
            "notifications": group,
            "invites": {"type": "array", "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "email": {"type": "string"}}}}}}}
        _f, s = schemas_for(schemas)
        handle = s.get("s", refine=[
            Refinement("sums", lambda value, info: True, "total", reads=["lines"]),
            Refinement("unique", lambda value, info: True, "invites[].email", reads=["invites[].email"]),
            Refinement("fits", lambda value, info: True, "summary", reads=["invites[].email"]),
        ])
        # A check that reads lines is a dependent of what is inside them.
        self.assertEqual(handle.dependents("lines.0.qty"), ["total"])
        # The unique email check names every row, so it stays for a row and goes for the list.
        self.assertEqual(handle.dependents("invites"), ["summary"])
        self.assertEqual(handle.dependents("invites.0"), ["invites[].email", "summary"])
        self.assertEqual(handle.dependents("nothing.here"), [])

    def test_subscribe_follows_the_version_and_a_context_change(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"n": {"type": "string", "maxLength": 10}},
                         "mutations": [{"key": "paying", "conditions": "paying", "operations": [
                             {"op": "set", "path": ["properties", "n", "maxLength"], "value": 80}]}]}}
        f = create_featurevisor({"datafile": {**datafile_of(schemas), "segments": {"paying": {"conditions": json.dumps(
            {"attribute": "plan", "operator": "equals", "value": "paid"})}}}, "logLevel": "fatal", "context": {"plan": "free"}})
        handle = create_schemas(f).get("s")
        calls: list[int] = []
        stop = handle.subscribe(lambda: calls.append(1))
        f.set_context({"locale": "nl"})
        self.assertEqual(calls, [])
        f.set_context({"plan": "paid"})
        self.assertEqual(calls, [1])
        stop()

    def test_field_takes_a_whole_number_for_a_row(self) -> None:
        schemas = {"s": {"hash": "h", "type": "object", "properties": {"rows": {"type": "array", "items": {"type": "string", "minLength": 2}}}}}
        _f, s = schemas_for(schemas)
        row = s.get("s").with_input({"rows": ["ab", "c"]}).field("rows").field(1)
        self.assertFalse(row.validate("c").valid)
