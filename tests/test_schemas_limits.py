"""What a request can make a validation do, what the fields of a view share, and what a listener registered
before the schemas instance reads."""

import copy
import json
import pickle
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from featurevisor import create_featurevisor
from featurevisor.modules import PackageEvaluationScope
from featurevisor.schemas import Refinement, SchemaError, SchemaIssue, create_schemas, flatten_issues
from featurevisor.schemas import _engine

FIXTURE = json.loads((Path(__file__).resolve().parent.parent / "conformance" / "schemas-datafile.json").read_text())
LIMITS = FIXTURE["limits"]

# A feature nobody has, unless a sticky value gives it.
BETA = {"key": "beta", "bucketBy": "userId",
        "traffic": [{"key": "all", "segments": "*", "percentage": 0, "allocation": []}]}

TREE = {"hash": "t", "type": "object",
        "properties": {"name": {"type": "string"}, "children": {"type": "array", "items": {"schema": "tree"}}}}

RULE = {"hash": "r", "oneOf": [
    {"type": "object", "properties": {"not": {"schema": "rule"}, "a": {"type": "string"}}},
    {"type": "object", "properties": {"not": {"schema": "rule"}, "b": {"type": "string", "trim": True}},
     "required": ["b"]},
]}


def datafile(schemas, revision="1"):
    return {"schemaVersion": "4", "revision": revision, "segments": {}, "features": {"beta": BETA},
            "variables": {}, "schemas": schemas}


def instance(schemas, **options):
    return create_featurevisor({"datafile": datafile(schemas), "logLevel": "fatal", **options})


def schemas_of(schemas, **options):
    return create_schemas(instance(schemas, **options))


def nest(value, under, levels):
    for _ in range(levels):
        value = {under: value}
    return value


def nest_beside(value, levels):
    for _ in range(levels):
        value = {"not": value, "a": "x"}
    return value


class FixtureLimitsTests(unittest.TestCase):
    def schemas(self):
        return create_schemas(create_featurevisor({"datafile": LIMITS["datafile"], "logLevel": "fatal"}))

    def test_values(self):
        for case in LIMITS["values"]:
            with self.subTest(schema=case["schema"], levels=case["levels"]):
                value = nest(case["value"], case["under"], case["levels"])
                issues = self.schemas().validate(case["schema"], value).issues
                self.assertEqual([issue.to_dict() for issue in issues],
                                 [{key: each[key] for key in ("message", "path", "code", "params", "schema")
                                   if key in each} for each in case["issues"]])

    def test_names(self):
        for case in LIMITS["names"]:
            with self.subTest(times=case["times"]):
                name = case["repeat"] * case["times"] + case["last"]
                value = self.schemas().get(case["schema"]).from_form_data([(name, "x")])
                depth = 0
                while isinstance(value, dict) and case["under"] in value:
                    depth, value = depth + 1, value[case["under"]]
                self.assertEqual(depth, case["depth"])

    def test_fields(self):
        for case in LIMITS["fields"]:
            with self.subTest(times=case["times"]):
                path = case["repeat"] * case["times"] + case["last"]
                view = self.schemas().get(case["schema"]).with_input(case["input"])
                issues = view.field(path).validate(case["value"]).issues
                self.assertEqual([issue.to_dict() for issue in issues], case["issues"])
                if "dependents" in case:
                    self.assertEqual(view.dependents(path), case["dependents"])


class LimitsTests(unittest.TestCase):
    def test_branches_that_lead_to_the_same_schema_try_each_value_once(self):
        # Without that, forty levels would take 2 to the 40th tries.
        s = schemas_of({"rule": RULE})
        self.assertTrue(s.is_valid("rule", nest_beside({"a": "x"}, 40)))
        self.assertEqual(s.validate("rule", nest_beside({"b": " y "}, 40)).value, nest_beside({"b": "y"}, 40))
        issues = s.validate("rule", nest_beside({"c": 1}, 40)).issues
        self.assertEqual([(issue.path, issue.code, issue.params) for issue in issues],
                         [((), "oneOf", {"matches": 0})])

    def test_a_recursive_one_of_reaches_as_deep_as_references_go_on_a_small_thread(self):
        s = schemas_of({"rule": RULE})
        found = []
        previous = threading.stack_size(512 * 1024)
        try:
            thread = threading.Thread(target=lambda: found.append(s.is_valid("rule", nest_beside({"a": "x"}, 126))))
            thread.start()
            thread.join()
        finally:
            threading.stack_size(previous)
        self.assertEqual(found, [True])

    def test_a_branch_tried_again_beside_another_value_reads_what_is_beside_it_there(self):
        shared = ["a", "b"]
        limit = {"lookup": {"table": {"small": 1, "large": 2}}, "key": {"input": "size"}}
        s = schemas_of({"rows": {"hash": "r", "type": "array", "items": {"type": "object", "properties": {
            "size": {"type": "string"},
            "tags": {"oneOf": [
                {"type": "array", "items": {"type": "string"}, "maxItems": limit},
                {"type": "array", "items": {"type": "string"}, "minItems": 9},
            ]},
        }}}})
        issues = s.validate("rows", [{"size": "large", "tags": shared}, {"size": "small", "tags": shared}]).issues
        self.assertEqual([issue.path for issue in issues], [(1, "tags")])

    def test_what_a_branch_said_is_not_kept_for_the_next_validation(self):
        table = {"lookup": {"table": {"small": 1, "large": 2}}, "key": {"attribute": "size"}}
        s = schemas_of({"tags": {"hash": "r", "oneOf": [
            {"type": "array", "items": {"type": "string"}, "maxItems": table},
            {"type": "array", "items": {"type": "string"}, "minItems": 9},
        ]}})
        value = ["a", "b"]
        self.assertTrue(s.is_valid("tags", value, {"size": "large"}))
        self.assertFalse(s.is_valid("tags", value, {"size": "small"}))
        value.append("c")
        self.assertFalse(s.is_valid("tags", value, {"size": "large"}))

    def test_a_check_beside_many_failing_rows_looks_at_each_issue_once(self):
        s = schemas_of({"team": {"hash": "t", "type": "object", "properties": {
            "rows": {"type": "array", "items": {"type": "object", "properties": {
                "email": {"type": "string", "minLength": 3}}}}}}})
        asked = []
        team = s.get("team", refine=[Refinement(
            "free", path="rows[].email", check=lambda email, info: asked.append(email) is None)])
        rows = [{"email": "user" if at % 2 else "x"} for at in range(20_000)]
        started = time.perf_counter()
        issues = team.validate({"rows": rows}).issues
        # Comparing each row with every issue takes minutes.
        self.assertLess(time.perf_counter() - started, 20)
        self.assertEqual(len(issues), 10_000)
        self.assertEqual(len(asked), 10_000)

    def test_a_node_keeps_a_bounded_number_of_combinations_of_its_mutations(self):
        names = [f"f{at}" for at in range(10)]
        form = {
            "hash": "f", "type": "object", "required": [],
            "properties": {key: value for name in names
                           for key, value in ((name, {"type": "boolean"}), (f"{name}Why", {"type": "string"}))},
            "mutations": [{"key": name, "conditions": {"input": name, "operator": "equals", "value": True},
                           "operations": [{"op": "append", "path": ["required"], "value": f"{name}Why"}]}
                          for name in names],
        }
        s = schemas_of({"form": form})
        compiled = []
        original = _engine.compile_node
        with mock.patch.object(_engine, "compile_node",
                               lambda node, resolve: compiled.append(node) or original(node, resolve)):
            for _ in range(2):
                for bits in range(1024):
                    on = [name for at, name in enumerate(names) if bits & (1 << at)]
                    issues = s.validate("form", {name: True for name in on}).issues
                    self.assertEqual([issue.path[0] for issue in issues], [f"{name}Why" for name in on])
        # The fields no mutation changes are not compiled again for another combination.
        self.assertLess(sum(1 for node in compiled if node.get("type") == "boolean"), 30)
        store = s._store
        entry = store.entry("form")
        first = store.mutated_rules(entry, "0,")
        self.assertIs(store.mutated_rules(entry, "0,"), first)
        for bits in range(256):
            store.mutated_rules(entry, "".join(f"{at}," for at in range(10) if bits & (1 << at)) + "9,")
        self.assertIsNot(store.mutated_rules(entry, "0,"), first)
        self.assertEqual(store.mutated_rules(entry, "0,"), first)

    def test_a_form_name_is_read_up_to_256_steps_deep(self):
        s = schemas_of({"tree": TREE})

        def keys(steps):
            return list(s.get("tree").from_form_data([("children.0." * ((steps - 1) // 2) + "name", "leaf")]))

        self.assertEqual(keys(255), ["children"])
        self.assertEqual(keys(257), [])
        self.assertEqual(keys(20_001), [])

    def test_a_field_path_as_long_as_a_request_likes_is_judged_alone_in_a_view(self):
        s = schemas_of({"tree": TREE})
        path = "children.0." * 20_000 + "name"
        view = s.get("tree").with_input({"name": "root"})
        self.assertEqual(view.field(path).validate(1).issues[0].code, "type")
        self.assertTrue(view.field(path).is_valid("leaf"))
        self.assertEqual(view.field(path).with_input("leaf").render_as, "text")
        self.assertEqual(view.dependents(path), [])
        self.assertEqual(s.get("tree").dependents(path), [])

    def test_a_long_path_of_rows_is_walked_once(self):
        s = schemas_of({"list": {"hash": "l", "type": "array", "items": {"schema": "list"}}})
        path = ".".join(["0"] * 8000)
        started = time.perf_counter()
        for handle in (s.get("list"), s.get("list").with_input([])):
            handle.field(path).validate([])
        # Looking for a list's title from every place on the way takes minutes.
        self.assertLess(time.perf_counter() - started, 10)

    def test_a_posted_number_of_thousands_of_digits_stays_text(self):
        s = schemas_of({"form": {"hash": "n", "type": "object", "properties": {"n": {"type": "integer"}}}})
        for text in ("9" * 5000, "-" + "9" * 5000):
            self.assertEqual(s.get("form").from_form_data([("n", text)]), {"n": text})
        self.assertEqual(s.get("form").from_form_data([("n", "0" * 30 + "12")]), {"n": 12})


class SharedByFieldsTests(unittest.TestCase):
    NAMES = [f"f{at}" for at in range(100)]

    def form(self, **entry):
        return {"form": {
            "hash": "f", "type": "object",
            "properties": {**{name: {"type": "string"} for name in self.NAMES},
                           "code": {"type": "string", "excluded": True}},
            "issues": [{"key": "same", "path": "f1", "message": "Not the same", **entry}],
        }}

    def test_the_views_own_values_are_read_once_for_all_of_them(self):
        s = schemas_of(self.form(conditions={"input": "f0", "operator": "equals", "valueFrom": {"input": "f1"}}))
        view = s.get("form").with_input({**{name: "x" for name in self.NAMES}, "code": "secret"})
        read = type(view)._read_view
        with mock.patch.object(type(view), "_read_view", autospec=True, side_effect=read) as reads:
            failing = [name for name in self.NAMES if not view.field(name).is_valid("x")]
        self.assertEqual(failing, ["f1"])
        self.assertEqual(reads.call_count, 1)
        # A field with a value of its own is judged among the others as they are, and the view stays.
        self.assertTrue(view.field("f1").is_valid("y"))
        self.assertTrue(view.field("f0").is_valid("y"))
        self.assertFalse(view.field("f1").is_valid("x"))

    def test_an_absent_field_given_none_is_not_the_views_own_value(self):
        s = schemas_of(self.form(conditions={"input": "f0", "operator": "exists"}))
        view = s.get("form").with_input({"f1": "x"})
        self.assertTrue(view.field("f1").is_valid("x"))
        self.assertFalse(view.field("f0").is_valid(None))
        self.assertTrue(view.field("f1").is_valid("x"))

    def test_a_modules_context_is_asked_for_every_time(self):
        country = ["nl"]
        module = {"name": "country", "beforeEvaluation":
                  lambda options: {**options, "context": {**options["context"], "country": country[0]}}}
        s = schemas_of(self.form(conditions={"attribute": "country", "operator": "equals", "value": "be"}),
                       modules=[module])
        view = s.get("form").with_input({name: "x" for name in self.NAMES})
        for now, valid in (("nl", True), ("be", False), ("nl", True)):
            country[0] = now
            self.assertEqual(view.field("f1").is_valid("x"), valid, now)

    def test_a_fields_own_object_is_the_callers_to_change(self):
        s = schemas_of({"form": {"hash": "f", "type": "object", "properties": {
            "address": {"type": "object", "properties": {"city": {"type": "string", "trim": True}}}}}})
        address = {"city": " Utrecht "}
        view = s.get("form").with_input({"address": address})
        value = view.field("address").validate(address).value
        self.assertEqual(value, {"city": "Utrecht"})
        value["city"] = "changed"
        self.assertEqual(view.field("address").validate(address).value, {"city": "Utrecht"})
        self.assertEqual(view.field("address.city").validate(" Utrecht ").value, "Utrecht")


class ReferencedSchemaTests(unittest.TestCase):
    def test_a_merge_that_keeps_the_revision_and_changes_a_referenced_schema(self):
        case = FIXTURE["keptRevisionMerged"]
        f = create_featurevisor({"datafile": case["first"], "logLevel": "fatal"})
        heard = [lambda: None]
        f.on("datafile_set", lambda details: heard[0]())
        s = create_schemas(f)
        handle = s.get(case["schema"])

        def check(expected):
            self.assertEqual({name: each.to_dict() for name, each in handle.field_constraints.items()},
                             expected["constraints"])
            for value, result in zip(case["values"], expected["results"]):
                found = handle.validate(value)
                self.assertEqual([issue.to_dict() for issue in found.issues], result["issues"])
                if not result["issues"]:
                    self.assertEqual(found.value, result["value"])

        check(case["before"])
        # A listener registered before the schemas instance reads what a later call does.
        checked = []
        heard[0] = lambda: (check(case["after"]), checked.append(True))
        f.set_datafile(case["merge"])
        self.assertEqual(checked, [True])
        check(case["after"])


    def test_a_branch_takes_another_kind_once_a_schema_inside_it_changes(self):
        pair = {"oneOf": [
            {"type": "object", "properties": {"in": {"schema": "inner"}, "a": {"type": "string"}},
             "required": ["in", "a"]},
            {"type": "object", "properties": {"in": {"const": "x"}, "b": {"type": "string"}}, "required": ["in"]},
        ]}
        outer = {"hash": "o", "oneOf": [pair, {"type": "string"}]}

        def datafile(inner):
            return {"schemaVersion": "4", "revision": "1", "segments": {}, "features": {}, "schemas": inner}

        f = create_featurevisor({"datafile": datafile({"outer": outer, "inner": {"hash": "s", "type": "string"}}),
                                 "logLevel": "fatal"})
        s = create_schemas(f)
        # No constant tells the two apart yet, so the pair cannot say what it takes.
        self.assertEqual([issue.code for issue in s.validate("outer", {"in": "p"}).issues], ["oneOf"])
        f.set_datafile(datafile({"inner": {"hash": "p", "const": "p"}}))
        self.assertEqual([(issue.code, list(issue.path)) for issue in s.validate("outer", {"in": "p"}).issues],
                         [("required", ["a"])])


class EncodingTests(unittest.TestCase):
    def test_an_issue_about_half_a_character_encodes_as_utf_8(self):
        half = "a\udcff"
        schema = {"hash": "m", "type": "object", "additionalProperties": {"type": "string", "maxLength": 1}}
        s = create_schemas(create_featurevisor({"logLevel": "fatal", "datafile": {
            "schemaVersion": "4", "revision": "1", "segments": {}, "features": {}, "schemas": {"m": schema}}}))
        issues = [*s.validate("m", {half: "long"}).issues, *s.get("m").field(half).validate("long").issues]
        self.assertEqual(len(issues), 2)
        made = [issue.to_dict() for issue in issues]
        self.assertEqual([each["path"] for each in made], [["a\ufffd"], []])
        self.assertEqual([each["params"]["key"] for each in made], ["a\ufffd", "a\ufffd"])
        json.dumps(made, ensure_ascii=False).encode()
        json.dumps(flatten_issues(issues).to_dict(), ensure_ascii=False).encode()


class ListenersRegisteredBeforeTests(unittest.TestCase):
    FORM = {
        "hash": "one", "type": "object", "required": [],
        "properties": {"vat": {"type": "string"}, "admin": {"type": "boolean"}},
        "mutations": [
            {"key": "nl", "conditions": {"attribute": "country", "operator": "equals", "value": "nl"},
             "operations": [{"op": "append", "path": ["required"], "value": "vat"}]},
            {"key": "beta", "conditions": {"feature": "beta"},
             "operations": [{"op": "set", "path": ["properties", "admin", "excluded"], "value": True}]},
        ],
    }

    def setup_for(self, event, form=None):
        f = instance({"form": form or self.FORM}, context={"userId": "user-1"})
        heard = []
        say = [lambda: None]
        f.on(event, lambda details: heard.append(say[0]()))
        s = create_schemas(f)
        handle = s.get("form")
        view = handle.with_input({})

        def described():
            return {
                "handle": [handle.field_constraints["vat"].required, handle.field("admin").excluded],
                "view": [view.field_constraints["vat"].required, view.field("admin").excluded],
                "issues": [issue.code for issue in s.validate("form", {"admin": 1}).issues],
            }

        say[0] = described
        return f, heard, described(), handle

    def test_a_change_of_the_context(self):
        f, heard, before, handle = self.setup_for("context_set")
        version = handle.version
        self.assertEqual(before, {"handle": [False, False], "view": [False, False], "issues": ["type"]})
        f.set_context({"country": "nl"})
        self.assertEqual(heard, [{"handle": [True, False], "view": [True, False], "issues": ["required", "type"]}])
        self.assertNotEqual(handle.version, version)

    def test_a_change_of_a_sticky_feature(self):
        f, heard, _before, _handle = self.setup_for("sticky_features_set")
        f.set_sticky_features({"beta": {"enabled": True}})
        self.assertEqual(heard, [{"handle": [False, True], "view": [False, True], "issues": []}])

    def test_a_new_datafile_with_a_revision_of_its_own_or_the_same(self):
        for revision in ("2", "1"):
            with self.subTest(revision=revision):
                f, heard, _before, _handle = self.setup_for("datafile_set")
                following = {**self.FORM, "hash": "two", "required": ["vat"], "mutations": []}
                f.set_datafile(datafile({"form": following}, revision))
                self.assertEqual(heard, [{"handle": [True, False], "view": [True, False],
                                          "issues": ["required", "type"]}])

    def test_a_value_the_new_schema_refuses_does_not_pass(self):
        first = {"hash": "one", "type": "object", "properties": {"name": {"type": "string"}}}
        f = instance({"form": first})
        heard = []
        say = [lambda: None]
        f.on("datafile_set", lambda details: heard.append(say[0]()))
        s = create_schemas(f)
        say[0] = lambda: [issue.code for issue in s.validate("form", {"name": "   ", "admin": True}).issues]
        self.assertEqual(s.validate("form", {"name": "   "}).issues, ())
        following = {"hash": "two", "type": "object", "required": ["name"], "properties": {
            "name": {"type": "string", "trim": True, "blank": "absent"},
            "admin": {"type": "boolean", "excluded": True}}}
        f.set_datafile(datafile({"form": following}))
        # The name is blank, so absent and required, and admin no longer applies.
        self.assertEqual(heard, [["required"]])

    def test_the_count_grows_with_each_change_before_a_listener_hears_of_it(self):
        f = instance({})
        api = {}
        f.add_module({"setup": api.update})
        seen = [api["get_generation"]()]

        def grew():
            seen.append(api["get_generation"]())
            self.assertGreater(seen[-1], seen[-2])

        for event in ("datafile_set", "context_set", "sticky_features_set", "sticky_variables_set"):
            f.on(event, lambda details: grew())
        f.set_datafile(datafile({}))
        f.set_context({"country": "nl"})
        f.set_sticky_features({})
        f.set_sticky_variables({})
        remove = f.add_module({"name": "one"})
        grew()
        remove()
        grew()
        f.add_module({"name": "two"})
        grew()
        f.remove_module("two")
        grew()


class PublicSurfaceTests(unittest.TestCase):
    def test_a_schema_error_survives_pickle_and_copy(self):
        error = SchemaError("signUp", [SchemaIssue("Required", ("name",), "required")])
        for made in (pickle.loads(pickle.dumps(error)), copy.copy(error), copy.deepcopy(error)):
            self.assertEqual((type(made), made.schema, made.issues, str(made)),
                             (SchemaError, "signUp", error.issues, str(error)))

    def test_a_package_scope_built_without_a_read_has_no_values(self):
        from featurevisor.conditions import MISSING

        scope = PackageEvaluationScope({}, lambda conditions, readers: True)
        self.assertIs(scope.read({"attribute": "country"}), MISSING)


if __name__ == "__main__":
    unittest.main()
