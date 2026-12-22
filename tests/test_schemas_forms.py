import json
import math
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import parse_qs, parse_qsl

from featurevisor import create_featurevisor
from featurevisor.schemas import Refinement, create_schemas, order_issues

ROOT = Path(__file__).resolve().parents[1]

READING = {
    "profile": {"hash": "p1", "type": "object", "required": ["name"], "properties": {
        "name": {"type": "string", "trim": True, "minLength": 2, "annotations": {"title": "Name"}},
        "nickname": {"type": "string", "blank": "absent", "minLength": 2},
        "age": {"type": "number", "blank": "absent"},
        "token": {"type": "string", "excluded": True},
        "tags": {"type": "array", "items": {"type": "string", "trim": True}},
    }},
}

VARIANTS = {
    "payment": {"hash": "pay", "type": "object", "required": ["amount"],
                "properties": {"amount": {"type": "integer", "minimum": 1}},
                "oneOf": [
                    {"type": "object", "properties": {"method": {"const": "card"}, "cardToken": {"type": "string"}},
                     "required": ["cardToken"]},
                    {"type": "object", "properties": {"method": {"const": "bank"},
                                                      "iban": {"type": "string", "minLength": 4}},
                     "required": ["iban"]},
                ]},
}

FORM = {
    "signup": {"hash": "s1", "type": "object", "required": ["email", "kind"], "properties": {
        "email": {"type": "string", "annotations": {"title": "Email", "default": "a@b.co"}},
        "kind": {"type": "string", "enum": ["personal", "business"], "annotations": {"default": "personal"}},
        "company": {"type": "string", "excluded": True},
        "newsletter": {"type": "boolean"},
        "guests": {"type": "array", "items": {"type": "object", "required": ["name"],
                                              "properties": {"name": {"type": "string"}}}},
        "amount": {"type": "integer"}},
        "dependentRequired": {"email": ["company"]},
        "mutations": [{"key": "business",
                       "conditions": [{"input": "kind", "operator": "equals", "value": "business"}],
                       "operations": [{"op": "set", "path": ["properties", "company", "excluded"], "value": False},
                                      {"op": "appendUnique", "path": ["required"], "value": "company"}]}]},
}

OVERRIDES = {
    "contact": {"hash": "c1", "type": "object", "properties": {"kind": {"type": "string", "enum": ["email", "phone"]}}},
    "trip": {"hash": "t1", "type": "object", "properties": {"guest": {"schema": "contact"}, "other": {"schema": "contact"}},
             "mutations": [{"key": "mail", "conditions": "*", "operations": [
                 {"op": "set", "path": ["properties", "guest", "properties", "kind", "enum"], "value": ["email"]}]}]},
}

KEYWORDS = {
    "order": {"hash": "o1", "type": "object", "properties": {
        "total": {"type": "integer", "maximum": {"variable": "orderLimit", "ifMissing": {"value": 100}}},
        "city": {"type": "string", "enum": {"lookup": {"table": {"nl": ["Delft", "Utrecht"]}},
                                            "key": {"input": "country"}, "ifMissing": "skip"}},
        "country": {"type": "string"},
        "age": {"type": "integer", "minimum": {"attribute": "minimumAge"}}}},
}


def instance(schemas, context=None, variables=None, diagnostics=None):
    f = create_featurevisor({
        "datafile": {"schemaVersion": "4", "revision": "1", "segments": {}, "features": {},
                     "variables": variables or {}, "schemas": schemas},
        "context": context or {}, "logLevel": "error",
        "onDiagnostic": (lambda diagnostic: diagnostics.append(diagnostic["code"])) if diagnostics is not None else None,
    })
    return f, create_schemas(f)


def canonical(value):
    return json.dumps(value, sort_keys=True, default=lambda each: each.__dict__)


@dataclass
class Profile:
    name: str
    nickname: str = ""
    tags: list = field(default_factory=list)


class ReadingTests(unittest.TestCase):
    def test_a_value_the_rules_read_as_it_is_comes_back_as_given(self) -> None:
        _, s = instance(READING)
        given = Profile("Ada", "", ["a"])
        # A nickname left empty is absent, so a request struct with one is read otherwise than as given.
        self.assertIsNot(s.validate("profile", given).value, given)
        clean = Profile("Ada", "Ad")
        result = s.validate("profile", clean)
        self.assertTrue(result.valid)
        self.assertIs(result.value, clean)
        self.assertIs(s.parse("profile", clean), clean)
        plain = {"name": "Ada"}
        self.assertIs(s.validate("profile", plain).value, plain)
        self.assertIs(s.parse("profile", plain), plain)

    def test_a_value_the_rules_change_comes_back_as_maps_and_the_value_given_never_changes(self) -> None:
        _, s = instance(READING)
        given = {"name": " Ada ", "nickname": "  ", "token": "x", "tags": [" a ", "b"]}
        before = canonical(given)
        result = s.validate("profile", given)
        self.assertTrue(result.valid, result.issues)
        wanted = {"name": "Ada", "tags": ["a", "b"]}
        self.assertEqual(result.value, wanted)
        self.assertEqual(s.parse("profile", given), wanted)
        self.assertEqual(canonical(given), before)
        view = s.get("profile").with_input(given)
        self.assertEqual(view.payload, wanted)
        self.assertTrue(view.field("token").excluded)
        self.assertFalse(view.field("name").excluded)
        self.assertEqual(view.field("name").payload, "Ada")
        self.assertIsNone(view.field("nickname").payload)
        self.assertIsNone(s.get("profile").payload)

    def test_a_value_that_failed_is_the_value_given(self) -> None:
        _, s = instance(READING)
        given = {"name": " A ", "nickname": "  "}
        result = s.validate("profile", given)
        self.assertEqual([issue.code for issue in result.issues], ["minLength"])
        self.assertIs(result.value, given)

    def test_a_number_that_is_not_one_is_blank(self) -> None:
        _, s = instance(READING)
        result = s.validate("profile", {"name": "Ada", "age": math.nan})
        self.assertTrue(result.valid)
        self.assertEqual(result.value, {"name": "Ada"})
        issues = s.validate("profile", {"name": " ", "age": math.nan}).issues
        self.assertEqual([issue.code for issue in issues], ["minLength"])

    def test_white_space_is_what_javascript_trims(self) -> None:
        _, s = instance({"line": {"hash": "l", "type": "string", "trim": True}})
        # U+FEFF and U+1680 are white space to JavaScript and not to Python, and U+0085 and U+001C the other way round.
        self.assertEqual(s.validate("line", "﻿    x 　﻿").value, "x")
        self.assertEqual(s.validate("line", "\u0085x\u001c").value, "\u0085x\u001c")

    def test_a_key_with_a_null_value_is_there(self) -> None:
        _, s = instance({"form": {"hash": "f", "type": "object", "required": ["a"], "properties": {
            "a": {"oneOf": [{"type": "string"}, {"const": None}]},
            "b": {"type": "string"}}, "dependentRequired": {"a": ["b"]}}})
        self.assertEqual([issue.params for issue in s.validate("form", {"a": None}).issues], [{"key": "b", "dependentOn": "a"}])

    def test_variants_are_one_object_for_a_value_and_the_other_branches_fields_are_left_out(self) -> None:
        _, s = instance(VARIANTS)
        issues = s.validate("payment", {"amount": 5}).issues
        self.assertEqual([(issue.code, issue.path) for issue in issues], [("required", ("method",))])
        self.assertEqual([issue.code for issue in s.validate("payment", {"amount": 5, "method": "cash"}).issues], ["enum"])
        bank = {"amount": 5, "method": "bank", "iban": "NL12", "cardToken": "left over"}
        result = s.validate("payment", bank)
        self.assertTrue(result.valid, result.issues)
        self.assertEqual(result.value, {"amount": 5, "method": "bank", "iban": "NL12"})
        view = s.get("payment").with_input({"method": "bank"})
        self.assertTrue(view.field("cardToken").excluded)
        self.assertFalse(view.field("iban").excluded)
        # Before a variant is chosen, only the shared fields and what tells variants apart are there.
        self.assertEqual([field.name for field in s.get("payment").fields], ["amount", "method"])
        self.assertEqual(sorted(s.get("payment").dependents("method")), ["cardToken", "iban"])

    def test_a_mutation_past_a_reference_changes_that_use_alone(self) -> None:
        _, s = instance(OVERRIDES)
        issues = s.validate("trip", {"guest": {"kind": "phone"}, "other": {"kind": "phone"}}).issues
        self.assertEqual([(issue.path, issue.mutation) for issue in issues], [(("guest", "kind"), "mail")])
        self.assertEqual(len(s.get("trip").field("guest.kind").options), 1)
        self.assertEqual(len(s.get("trip").field("other.kind").options), 2)

    def test_keywords_read_a_variable_a_table_and_an_attribute(self) -> None:
        f, s = instance(KEYWORDS, {"minimumAge": 18},
                        {"orderLimit": {"type": "integer", "defaultValue": 50}})
        self.assertEqual(len(s.validate("order", {"total": 60, "age": 17}).issues), 2)
        self.assertEqual(len(s.validate("order", {"total": 50, "age": 18}).issues), 0)
        self.assertEqual([issue.code for issue in s.validate("order", {"country": "nl", "city": "Amsterdam"}).issues], ["enum"])
        self.assertEqual(s.validate("order", {"country": "be", "city": "Gent"}).issues, ())
        # A description reads them too, and follows the context.
        city = s.get("order").with_input({"country": "nl"}).field("city")
        self.assertEqual([option.value for option in city.options], ["Delft", "Utrecht"])
        f.set_context({"minimumAge": 21})
        self.assertEqual(s.get("order").field("age").constraints.min, 21)

    def test_a_handle_says_when_to_validate_again(self) -> None:
        f, s = instance(KEYWORDS, {"minimumAge": 18})
        view = s.get("order").with_input({"age": 17})
        before = view.version
        self.assertEqual(view.hash, "o1")
        self.assertIsNone(s.get("nothing").hash)
        f.set_context({"minimumAge": 21})
        self.assertNotEqual(view.version, before)
        self.assertTrue(s.get("order").version)
        # A schema whose rules read nothing outside the value keeps its version, whatever the context does.
        _, plain = instance(FORM, {"a": 1})
        first = plain.get("signup").version
        self.assertEqual(plain.get("signup").version, first)

    def test_a_date_renders_as_a_date_and_an_unknown_format_fails_closed(self) -> None:
        diagnostics: list[str] = []
        _, s = instance({"day": {"hash": "d", "type": "string", "format": "date"},
                         "mail": {"hash": "m", "type": "string", "format": "email"}}, diagnostics=diagnostics)
        self.assertEqual(s.get("day").render_as, "date")
        self.assertEqual([issue.code for issue in s.validate("day", "2026-02-30").issues], ["format"])
        self.assertTrue(s.is_valid("day", "2026-02-28"))
        self.assertEqual([issue.code for issue in s.validate("mail", "a@b.co").issues], ["refineError"])
        self.assertEqual(diagnostics, ["schema_keyword_unsupported"])


class RequestTests(unittest.TestCase):
    """What a request can name, which is bounded."""

    def test_paths_lose_one_quote_at_each_end_and_no_more(self) -> None:
        built = json.loads((ROOT / "conformance" / "schemas-datafile.json").read_text())
        f = create_featurevisor({"datafile": built["datafile"], "logLevel": "fatal"})
        s = create_schemas(f)
        for case in built["paths"]:
            with self.subTest(case["field"]):
                handle = s.get(case["schema"]).field(case["field"])
                self.assertEqual((handle.path, handle.name), (case["path"], case["name"]))

    def test_what_is_kept_for_what_a_request_names_is_bounded(self) -> None:
        _, s = instance(FORM)
        for index in range(3000):
            s.validate(f"missing {index}", {})
            s._store._once(f"key {index}")
        self.assertLessEqual(len(s._store._reported), 1024)
        handle = s.get("signup")
        for index in range(3000):
            handle.field(f"guests.{index}.name")
        self.assertLessEqual(len(handle._handles), 1024)
        issues = [issue for index in range(2000) for issue in s.validate(
            "signup", {"guests": [{} for _ in range(1)]}).issues]
        self.assertEqual(len(order_issues(issues, handle)), len(issues))

    def test_many_values_under_one_name_stay_linear(self) -> None:
        _, s = instance(FORM)
        data = [("guests[].name", "x")] * 20000
        self.assertEqual(len(s.get("signup").from_form_data(data)["guests"]), 20000)

    def test_a_dataclass_that_holds_itself_and_a_decimal_are_values_the_rules_name(self) -> None:
        from decimal import Decimal

        _, s = instance({"any": {"hash": "a", "type": "object"}, "number": {"hash": "n", "type": "number"}})

        @dataclass
        class Node:
            child: object = None

        node = Node()
        node.child = node
        self.assertFalse(s.validate("any", node).valid)
        self.assertEqual([issue.params["received"] for issue in s.validate("number", Decimal("1.5")).issues],
                         ["decimal"])

    def test_a_number_in_a_message_is_the_double(self) -> None:
        _, s = instance({"n": {"hash": "n", "type": "integer", "maximum": 5}})
        self.assertIn("(got 9007199254740992)", s.validate("n", 9007199254740993).issues[0].message)


class FormTests(unittest.TestCase):
    def test_choices_written_as_constants_and_nullable_lists_read_by_their_kind(self) -> None:
        _, s = instance({
            "form": {"hash": "f1", "type": "object", "properties": {
                "level": {"oneOf": [{"const": 1}, {"const": 2}]},
                "size": {"oneOf": [{"enum": [1, 2]}, {"const": None}]},
                "extras": {"oneOf": [{"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
                                     {"const": None}]},
                "loop": {"schema": "loop"},
            }},
            "loop": {"hash": "l1", "oneOf": [{"schema": "loop"}, {"const": None}]},
        })
        value = s.get("form").from_form_data("level=2&size=1&extras=a&extras=b&loop=1")
        self.assertEqual(value, {"level": 2, "size": 1, "extras": ["a", "b"], "loop": "1"})

    def test_a_form_starts_with_saved_values_and_defaults(self) -> None:
        _, s = instance(FORM)
        handle = s.get("signup")
        self.assertEqual(handle.starting_values(), {"email": "a@b.co", "kind": "personal"})
        self.assertEqual(handle.starting_values(None), handle.starting_values())
        saved = {"id": 7, "kind": None, "email": "x@y.z", "company": "Acme",
                 "guests": [{"id": 1, "name": "A"}, {}]}
        before = canonical(saved)
        self.assertEqual(handle.starting_values(saved),
                         {"email": "x@y.z", "company": "Acme", "guests": [{"name": "A"}, {}]})
        self.assertEqual(canonical(saved), before)
        self.assertEqual(s.get("nothing").starting_values({"a": 1}), {})
        # What comes back shares nothing with the datafile.
        started = handle.starting_values()
        started["email"] = "changed"
        self.assertEqual(handle.starting_values()["email"], "a@b.co")

    def test_a_view_says_what_is_required_missing_and_what_changes_what(self) -> None:
        _, s = instance(FORM)
        view = s.get("signup").with_input({"kind": "business", "email": "a@b.co", "guests": [{}]})
        progress = view.progress
        self.assertEqual(sorted(progress.required), ["company", "email", "guests.0.name", "kind"])
        self.assertEqual(sorted(progress.missing), ["company", "guests.0.name"])
        self.assertEqual(sorted(s.get("signup").dependents("kind")), ["company"])
        self.assertEqual(sorted(s.get("signup").dependents("email")), ["company"])
        self.assertEqual(s.get("signup").dependents("guests.2.name"), [])
        plain = s.get("signup").progress
        self.assertEqual(plain.required, ("email", "kind"))
        self.assertEqual(plain.missing, plain.required)

    def test_a_form_posted_by_a_browser_reads_by_the_types_of_its_fields(self) -> None:
        _, s = instance(FORM)
        query = "email=a@b.co&kind=business&amount=+12+&guests.1.name=B&guests.0.name=&unknown=x"
        wanted = {"email": "a@b.co", "kind": "business", "amount": 12, "newsletter": False,
                  "guests": [{}, {"name": "B"}]}
        handle = s.get("signup")
        # Pairs keep the order a browser posted, and a mapping of names to lists reads the same.
        self.assertEqual(handle.from_form_data(parse_qsl(query, keep_blank_values=True)), wanted)
        self.assertEqual(handle.from_form_data(parse_qs(query, keep_blank_values=True)), wanted)
        # An ID too long for a number stays text, which the rules refuse, rather than becoming another number.
        self.assertEqual(handle.from_form_data({"amount": ["12345678901234567890"]})["amount"], "12345678901234567890")
        # A far index is one row, since rows are numbered from 0 in index order.
        self.assertEqual(handle.from_form_data({"guests.5000000.name": ["x"], "email": ["a"]}).get("guests", []),
                         [{"name": "x"}])
        # A name too long to follow is left out, and one that nothing describes too.
        self.assertEqual(handle.from_form_data([("guests" + ".0.name" * 300, "x")]).get("guests"), None)

    def test_issues_are_ordered_as_the_form_is(self) -> None:
        _, s = instance(FORM)
        handle = s.get("signup")
        result = s.validate("signup", {"kind": "x", "zzz": 1, "aaa": 2, "guests": [{}, {}]})
        ordered = order_issues(result.issues, handle)
        self.assertEqual(sorted(i.code for i in ordered), sorted(i.code for i in result.issues))
        paths = [issue.field for issue in ordered]
        self.assertLess(paths.index("email"), paths.index("guests.0.name"))
        self.assertLess(paths.index("guests.0.name"), paths.index("guests.1.name"))
        self.assertLess(paths.index("guests.1.name"), paths.index("kind"))
        self.assertLess(paths.index("kind"), paths.index("zzz"))
        self.assertLess(paths.index("zzz"), paths.index("aaa"))
        # Issues at one place keep the order they came in.
        same = [result.issues[0], result.issues[0].__class__("x", result.issues[0].path, "later", {}, "signup")]
        self.assertEqual([issue.code for issue in order_issues(same, handle)], [same[0].code, "later"])

    def test_views_are_safe_from_many_threads(self) -> None:
        _, s = instance(FORM)
        view = s.get("signup").with_input({"kind": "business", "email": " a "})

        def work(index: int) -> bool:
            return (view.field("company").constraints.required and view.excluded is False
                    and view.progress.missing == ("company",) and s.get("signup").starting_values()["kind"] == "personal"
                    and view.from_form_data([("kind", "business")])["kind"] == "business" and index >= 0)

        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertTrue(all(pool.map(work, range(200))))

    def test_what_a_node_caches_is_bounded_across_datafiles(self) -> None:
        f, s = instance(FORM)
        view = s.get("signup").with_input({"kind": "business"})
        for index in range(40):
            f.set_datafile({"schemaVersion": "4", "revision": str(index), "segments": {}, "features": {},
                            "variables": {}, "schemas": FORM}, True)
            view.field("company").constraints
            s.validate("signup", {"kind": "business", "email": "a"})
        for cache in s._store._memos.values():
            self.assertLess(len(cache._now) + len(cache._before), 200)

    def test_checks_in_code_see_what_the_rules_read(self) -> None:
        schemas = {"form": {"hash": "f", "type": "object", "required": ["name"], "properties": {
            "name": {"type": "string", "trim": True, "minLength": 2},
            "nick": {"type": "string", "blank": "absent"},
            "token": {"type": "string", "excluded": True}}}}
        _, s = instance(schemas)
        seen: list = []

        def check(value, info):
            seen.append((value, info.input))
            return True

        handle = s.get("form", refine=[Refinement("name", check, path="name"), Refinement("nick", check, path="nick"),
                                       Refinement("token", check, path="token")])
        self.assertTrue(handle.validate({"name": " Ada ", "nick": " ", "token": "x"}).valid)
        self.assertEqual(seen, [("Ada", {"name": "Ada"})])

    def test_a_form_starts_one_level_deep_in_a_schema_that_comes_back_to_itself(self) -> None:
        _, s = instance({"tree": {"hash": "t", "type": "object", "required": ["name"], "properties": {
            "name": {"type": "string", "annotations": {"default": "node"}},
            "child": {"schema": "tree"},
            "children": {"type": "array", "items": {"schema": "tree"}},
            "meta": {"type": "object", "properties": {"note": {"type": "string", "annotations": {"default": "n"}}},
                     "annotations": {"default": {"note": "set", "more": {"schema": "x"}}}}}}})
        tree = s.get("tree")
        self.assertEqual(tree.starting_values(), {"meta": {"note": "set"}, "name": "node"})
        saved = {"name": "a", "child": {"child": {"name": "c"}},
                 "children": [{}, {"name": "z", "children": [{}]}, None]}
        meta = {"note": "set"}
        self.assertEqual(tree.starting_values(saved), {
            "name": "a", "meta": meta,
            "child": {"name": "node", "meta": meta, "child": {"name": "c", "meta": meta}},
            "children": [{"name": "node", "meta": meta},
                         {"name": "z", "meta": meta, "children": [{"name": "node", "meta": meta}]}, None]})
        deep: dict = {"name": "leaf"}
        for _ in range(400):
            deep = {"name": "n", "child": deep}
        self.assertEqual(tree.starting_values(deep)["name"], "n")

    def test_a_value_nested_beyond_any_limit_is_not_walked_to_its_end(self) -> None:
        _, s = instance({"rows": {"hash": "r", "type": "array", "uniqueItems": True}})
        deep: object = "x"
        for _ in range(5000):
            deep = [deep]
        # The items are lists, which this schema refuses, and finding that must not run out of stack.
        codes = [issue.code for issue in s.validate("rows", [deep, deep]).issues]
        self.assertIn("uniqueItems", codes)
        # A long list is found to repeat in one pass over it.
        self.assertEqual([issue.index if False else issue.params["index"]
                          for issue in s.validate("rows", [[index] for index in range(20000)] + [[5]]).issues
                          if issue.code == "uniqueItems"], [20000])

    def test_a_tree_nested_to_the_reference_limit_validates_with_mutations_and_reading(self) -> None:
        # Python's own stack is the limit here, so the frames a level takes are pinned by the deepest tree there is.
        _, s = instance({"tree": {"hash": "t", "type": "object", "properties": {
            "name": {"type": "string", "trim": True, "annotations": {"title": "Name"}},
            "children": {"type": "array", "items": {"schema": "tree"}}},
            "mutations": [{"key": "m", "conditions": [{"input": "name", "operator": "exists"}], "operations": []}]}})
        tree: dict = {"name": " x ", "children": []}
        for _ in range(128):
            tree = {"name": " x ", "children": [tree]}
        result = s.validate("tree", tree)
        self.assertTrue(result.valid, result.issues)
        self.assertEqual(result.value["name"], "x")
        tree = {"name": "x", "children": [tree]}
        self.assertEqual([issue.code for issue in s.validate("tree", tree).issues], ["refineError"])

    def test_schemas_that_reference_themselves_never_run_out_of_stack(self) -> None:
        # Lint rejects every one, and a datafile it never saw can hold them.
        cases = {
            "itself": {"a": {"hash": "a", "schema": "a"}},
            "each other": {"a": {"hash": "a", "oneOf": [{"schema": "b"}, {"type": "string"}]},
                           "b": {"hash": "b", "oneOf": [{"schema": "a"}, {"type": "number"}]}},
            "a property": {"a": {"hash": "a", "type": "object", "properties": {"x": {"schema": "a"}, "k": {"const": "x"}}}},
            "a nullable": {"a": {"hash": "a", "oneOf": [{"schema": "a"}, {"const": None}]}},
            "a variant of itself": {"a": {"hash": "a", "type": "object", "properties": {"kind": {"const": "x"}},
                                          "oneOf": [{"schema": "a"},
                                                    {"type": "object", "properties": {"kind": {"const": "y"}}}]}},
            "a mutation": {"a": {"hash": "a", "type": "object", "properties": {"x": {"type": "string"}},
                                 "mutations": [{"key": "m", "conditions": "*", "operations": [
                                     {"op": "set", "path": ["properties", "x"], "value": {"schema": "a"}}]}]}},
            "an override": {"b": {"hash": "b", "type": "object", "properties": {"y": {"type": "string"}}},
                            "a": {"hash": "a", "type": "object", "properties": {"x": {"schema": "b"}},
                                  "mutations": [{"key": "m", "conditions": "*", "operations": [
                                      {"op": "set", "path": ["properties", "x", "properties", "y"],
                                       "value": {"schema": "a"}}]}]}},
        }
        for name, schemas in cases.items():
            with self.subTest(name):
                _, s = instance(schemas)
                for value in (None, {}, {"x": {"x": "y"}, "k": "x", "kind": "x"}, [1, "a"], "text"):
                    for handle in (s.get("a"), s.get("a").with_input(value), s.get("a").field("x"),
                                   s.get("a").with_input(value).field("x.y")):
                        handle.validate(value)
                        for member in (handle.progress, handle.fields, handle.reads, handle.dependents("x"),
                                       handle.starting_values(value), handle.from_form_data([("x.y", "1"), ("k", "x")]),
                                       handle.excluded, handle.payload, handle.constraints, handle.options,
                                       handle.render_as, handle.annotations, handle.field_constraints,
                                       handle.field_options, handle.version):
                            self.assertIsNotNone(member if member is not None else 0)


if __name__ == "__main__":
    unittest.main()
