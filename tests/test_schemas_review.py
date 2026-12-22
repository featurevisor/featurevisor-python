import asyncio
import unittest

from featurevisor import create_featurevisor
from featurevisor.schemas import Refinement, create_schemas
from featurevisor.schemas._json import number_text


def datafile(revision, schemas, segments=None):
    return {"schemaVersion": "4", "revision": revision, "segments": segments or {}, "features": {},
            "variables": {}, "schemas": schemas}


def make(schemas, revision="1", **options):
    diagnostics = []
    f = create_featurevisor({"datafile": datafile(revision, schemas), "logLevel": "warn",
                             "onDiagnostic": diagnostics.append, **options})
    return f, diagnostics


ADDRESS = {"type": "object", "properties": {"city": {"type": "string", "minLength": 2}, "country": {"enum": ["nl", "de"]}},
           "required": ["city"]}


class ReleaseReviewTests(unittest.TestCase):
    def test_a_schema_used_twice_keeps_its_constraints_and_choices_in_both_places(self) -> None:
        f, _ = make({
            "address": ADDRESS,
            "checkout": {"type": "object", "properties": {"billing": {"schema": "address"}, "shipping": {"schema": "address"}}},
            "pick": {"oneOf": [{"schema": "colours"}, {"schema": "colours"}]},
            "colours": {"enum": ["red", "blue"]},
        })
        s = create_schemas(f)
        constraints = s.get("checkout").field_constraints
        self.assertEqual(constraints["billing.city"].min_length, 2)
        self.assertEqual(constraints["shipping.city"].min_length, 2)
        self.assertTrue(constraints["shipping.city"].required)
        options = s.get("checkout").field_options
        self.assertEqual([o.value for o in options["shipping.country"]], ["nl", "de"])
        self.assertEqual([o.value for o in s.get("pick").options], ["red", "blue"])

    def test_kind_stops_on_a_list_of_itself(self) -> None:
        f, _ = make({"tree": {"type": "array", "items": {"schema": "tree"}},
                     "holder": {"type": "object", "properties": {"rows": {"schema": "tree"}}}})
        s = create_schemas(f)
        self.assertEqual(s.get("tree").render_as, "list")
        self.assertEqual(s.get("holder").field("rows").render_as, "list")
        self.assertEqual(s.get("tree").with_input([]).render_as, "list")

    def test_a_missing_field_is_not_a_missing_schema(self) -> None:
        f, diagnostics = make({"a": {"type": "object", "properties": {"x": {"type": "string"}}}})
        s = create_schemas(f)
        result = s.get("a").field("nope").validate("v")
        self.assertEqual([i.code for i in result.issues], ["schemaNotFound"])
        self.assertEqual(result.issues[0].params, {"schema": "a", "field": "nope"})
        self.assertEqual([d["code"] for d in diagnostics], [])
        s.validate("gone", 1)
        s.validate("gone", 1)
        self.assertEqual([d["code"] for d in diagnostics], ["schema_not_found"])

    def test_no_handle_is_kept_for_a_key_the_datafile_lacks(self) -> None:
        f, _ = make({"a": {"type": "string"}})
        s = create_schemas(f)
        for index in range(20):
            s.get(f"missing-{index}")
        s.get("a")
        self.assertEqual(list(s._handles), ["a"])
        self.assertIs(s.get("a"), s.get("a"))

    def test_the_translator_runs_last_and_sees_the_mutation(self) -> None:
        seen = []

        def translate(issue, info):
            seen.append((issue.code, issue.mutation))
            return f"translated {issue.mutation}"

        schema = {"type": "object", "properties": {"n": {"type": "integer"}},
                  "mutations": [{"key": "strict", "conditions": [{"attribute": "country", "operator": "equals", "value": "nl"}],
                                 "operations": [{"op": "set", "path": ["properties", "n", "minimum"], "value": 10}]}]}
        f, _ = make({"s": schema}, context={"country": "nl"})
        s = create_schemas(f, translate=translate)
        result = s.validate("s", {"n": 1})
        self.assertEqual(seen, [("minimum", "strict")])
        self.assertEqual(result.issues[0].message, "translated strict")

    def test_an_unknown_type_fails_every_value(self) -> None:
        f, _ = make({"a": {"type": "null"}, "b": {"type": "constructor"}})
        s = create_schemas(f)
        for key in ("a", "b"):
            for value in (None, 1, "x", {}, []):
                self.assertEqual([i.code for i in s.validate(key, value).issues], ["type"], (key, value))

    def test_required_holds_whatever_properties_holds(self) -> None:
        f, _ = make({"a": {"type": "object", "required": ["k"], "additionalProperties": {"type": "string"}},
                     "b": {"type": "object", "required": ["k"]}})
        s = create_schemas(f)
        for key in ("a", "b"):
            issue = s.validate(key, {}).issues[0]
            self.assertEqual((issue.code, issue.path, issue.params), ("required", ("k",), {"key": "k"}), key)
        self.assertTrue(s.get("a").field("k").constraints.required)

    def test_the_nesting_limit_message(self) -> None:
        f, diagnostics = make({"node": {"type": "object", "properties": {"next": {"schema": "node"}}}})
        s = create_schemas(f)
        value: dict = {}
        cursor = value
        for _ in range(140):
            cursor["next"] = {}
            cursor = cursor["next"]
        result = s.validate("node", value)
        self.assertEqual([i.code for i in result.issues], ["refineError"])
        self.assertEqual(diagnostics[0]["code"], "schema_reference_depth")
        self.assertEqual(diagnostics[0]["message"],
                         'Schema "node" fails the value closed, since its references nest more than 128 deep in the value, or come back to it at the same value.')

    def test_a_check_that_raises_reports_once_per_schema_and_check_and_revision(self) -> None:
        def broken(value, info):
            raise ValueError("no")

        schema = {"type": "object", "properties": {"n": {"type": "string"}}}
        f, diagnostics = make({"s": schema})
        s = create_schemas(f)
        handle = s.get("s", refine=[Refinement("taken", broken, path="n")])
        for _ in range(2):
            result = handle.validate({"n": "x"})
            self.assertEqual([i.code for i in result.issues], ["refineError"])
        found = [d for d in diagnostics if d["code"] == "schema_check_error"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["level"], "error")
        self.assertEqual(found[0]["message"],
                         'Check "taken" of schema "s" threw or rejected, so the value it checks fails closed.')
        self.assertEqual(found[0]["details"], {"schemaKey": "s", "check": "taken", "path": "n"})
        self.assertIsInstance(found[0]["originalError"], ValueError)

        async def rejects(value, info):
            raise ValueError("later")

        later = s.get("s", refine=[Refinement("later", rejects, path="n")])
        asyncio.run(later.avalidate({"n": "x"}))
        asyncio.run(later.avalidate({"n": "x"}))
        self.assertEqual(len([d for d in diagnostics if d["code"] == "schema_check_error"]), 2)

        # A new revision reports again.
        f.set_datafile(datafile("2", {"s": schema}), True)
        handle.validate({"n": "x"})
        self.assertEqual(len([d for d in diagnostics if d["code"] == "schema_check_error"]), 3)

    def test_a_cancelled_check_reports_nothing(self) -> None:
        async def slow(value, info):
            await asyncio.sleep(10)
            return True

        f, diagnostics = make({"s": {"type": "object", "properties": {"n": {"type": "string"}}}})
        handle = create_schemas(f).get("s", refine=[Refinement("slow", slow, path="n")])

        async def run():
            task = asyncio.ensure_future(handle.avalidate({"n": "x"}))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(run())
        self.assertEqual([d for d in diagnostics if d["code"] == "schema_check_error"], [])

    def test_dedupe_sets_reset_on_every_datafile_set(self) -> None:
        schemas = {"p": {"type": "string", "pattern": "(?<x>a)"}}
        f, diagnostics = make(schemas)
        s = create_schemas(f)
        s.validate("p", "a")
        s.validate("p", "a")
        s.validate("gone", 1)
        s.validate("gone", 1)
        self.assertEqual(sorted(d["code"] for d in diagnostics), ["schema_not_found", "schema_pattern_unsupported"])
        # A datafile set again with the same revision is a new datafile, as fixtures often keep one revision.
        f.set_datafile(datafile("1", schemas), True)
        s.validate("p", "a")
        self.assertEqual(len(diagnostics), 3)
        f.set_datafile(datafile("2", schemas), True)
        s.validate("p", "a")
        s.validate("gone", 1)
        self.assertEqual(len(diagnostics), 5)

    def test_a_view_follows_context_and_sticky_values(self) -> None:
        schema = {"type": "object", "properties": {"tax": {"type": "string", "minLength": 1}},
                  "mutations": [{"key": "dutch", "conditions": [{"attribute": "country", "operator": "equals", "value": "nl"}],
                                 "operations": [{"op": "set", "path": ["properties", "tax", "minLength"], "value": 9}]}]}
        f, _ = make({"s": schema}, context={"country": "de"})
        view = create_schemas(f).get("s").with_input({})
        self.assertEqual(view.field("tax").constraints.min_length, 1)
        f.set_context({"country": "nl"})
        self.assertEqual(view.field("tax").constraints.min_length, 9)
        f.set_context({"country": "de"})
        self.assertEqual(view.field("tax").constraints.min_length, 1)

    def test_huge_integers_read_as_infinity(self) -> None:
        f, _ = make({"n": {"type": "number"}, "i": {"type": "integer"}, "any": {"maximum": 5}})
        s = create_schemas(f)
        for key in ("n", "i"):
            for value in (10**400, -(10**400)):
                result = s.validate(key, value)
                self.assertEqual([i.code for i in result.issues], ["type"])
        self.assertIn("Infinity", s.validate("n", 10**400).issues[0].message)
        self.assertEqual([i.code for i in s.validate("any", 10**400).issues], ["maximum"])
        self.assertTrue(s.validate("n", 10**300).valid)

    def test_a_deep_value_validates_without_raising(self) -> None:
        f, _ = make({"o": {"type": "object"}, "a": {"type": "array"},
                     "tree": {"type": "object", "properties": {"next": {"schema": "tree"}}}})
        s = create_schemas(f)
        for size in (400, 600, 5000):
            value: dict = {}
            cursor = value
            for _ in range(size):
                cursor["a"] = {}
                cursor = cursor["a"]
            self.assertEqual([i.code for i in s.validate("o", value).issues], ["type"])
            deep: list = []
            for _ in range(size):
                deep = [deep]
            self.assertEqual([i.code for i in s.validate("a", deep).issues], ["type"])
            nested: dict = {}
            cursor = nested
            for _ in range(size):
                cursor["next"] = {}
                cursor = cursor["next"]
            self.assertEqual([i.code for i in s.validate("tree", nested).issues], ["refineError"])
        cyclic: list = []
        cyclic.append(cyclic)
        cyclic.append(cyclic)
        s.validate("a", cyclic)

    def test_repeated_sets_of_one_revision_keep_the_compiled_cache_bounded(self) -> None:
        schemas = {"s": {"type": "object", "properties": {"n": {"type": "integer"}}}}
        f, _ = make(schemas)
        s = create_schemas(f)
        s.validate("s", {"n": 1})
        for _ in range(50):
            f.set_datafile(datafile("1", schemas), True)
            s.validate("s", {"n": 1})
        store = s._store
        compiled = store._memos["compiled"]
        self.assertLessEqual(len(compiled._now) + len(compiled._before), 8)

    def test_small_floats_are_written_as_javascript_writes_them(self) -> None:
        self.assertEqual(number_text(1.2345e-5), "0.000012345")
        self.assertEqual(number_text(0.00001), "0.00001")
        self.assertEqual(number_text(0.000001), "0.000001")
        self.assertEqual(number_text(1.5e-7), "1.5e-7")

    def test_the_pattern_cache_holds_failures_and_stops_at_4096(self) -> None:
        from featurevisor.schemas import _patterns

        _patterns._cache.clear()
        for index in range(5000):
            _patterns.compile_pattern(f"^x{index}$")
        _patterns.compile_pattern("(?<x>a)")
        self.assertLessEqual(len(_patterns._cache), 4096)
        _patterns._cache.clear()
        _patterns.compile_pattern("(?<x>a)")
        self.assertIn("(?<x>a)", _patterns._cache)
        self.assertIsNone(_patterns._cache["(?<x>a)"])


if __name__ == "__main__":
    unittest.main()
