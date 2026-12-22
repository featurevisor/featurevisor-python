import asyncio
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from featurevisor import create_featurevisor
from featurevisor.schemas import OptionSource, Refinement, SchemaValidationError, create_schemas

SCHEMAS = {
    "signUp": {"hash": "s1", "type": "object",
               "properties": {
                   "username": {"type": "string", "minLength": 3, "annotations": {"title": "Username"}},
                   "password": {"type": "string", "minLength": 8},
                   "confirm": {"type": "string"},
                   "city": {"type": "string"},
                   "country": {"type": "string", "enum": ["nl", "de"]},
                   "code": {"type": "string", "pattern": "^[A-Z]{2}$"},
                   "tags": {"type": "array", "items": {"type": "string"}},
               },
               "required": ["username", "password"]},
    "spaced": {"hash": "p1", "type": "string", "pattern": "^a\\sb$"},
    "braces": {"hash": "b1", "type": "string", "pattern": "^a{$"},
    "dots": {"hash": "d1", "type": "string", "pattern": "^a.b$"},
    "digits": {"hash": "n1", "type": "string", "pattern": "^\\d+$"},
    "broken": {"hash": "x1", "type": "string", "pattern": "(?<name>x)"},
}

VALID = {"username": "ada", "password": "long enough", "confirm": "long enough"}


def datafile(revision, schemas):
    return {"schemaVersion": "4", "revision": revision, "segments": {}, "features": {}, "variables": {}, "schemas": schemas}


@dataclass
class Request:
    username: str
    password: str


class SchemasTests(unittest.TestCase):
    def setUp(self) -> None:
        self.diagnostics = []
        self.f = create_featurevisor({"datafile": datafile("1", SCHEMAS), "logLevel": "warn",
                                      "onDiagnostic": lambda diagnostic: self.diagnostics.append(diagnostic["code"])})

    def test_context_a_module_adds_reaches_mutations_issue_entries_and_views_as_it_reaches_flags(self) -> None:
        seen = []

        def geo(options):
            seen.append((options.get("type"), options.get("key")))
            return {**options, "context": {**options["context"], "country": "nl"}}

        dutch = [{"attribute": "country", "operator": "equals", "value": "nl"}]
        f = create_featurevisor({
            "datafile": {
                **datafile("1", {"signUp": {
                    "hash": "s1", "type": "object",
                    "properties": {"taxId": {"type": "string"}, "name": {"type": "string"}},
                    "mutations": [{"key": "dutch", "conditions": dutch,
                                   "operations": [{"op": "appendUnique", "path": ["required"], "value": "taxId"}]}],
                    "issues": [{"key": "noAda", "conditions": ["dutch", {"input": "name", "operator": "equals", "value": "Ada"}],
                                "path": "name", "message": "Pick another name"}],
                }}),
                "segments": {"dutch": {"conditions": dutch}},
            },
            "logLevel": "fatal",
            "modules": [{"name": "geo", "beforeEvaluation": geo}],
        })
        s = create_schemas(f)

        def codes(result):
            return [(issue.code, ".".join(str(part) for part in issue.path)) for issue in result.issues]

        # The entry about the name reads no field, so a missing VAT number does not hold it back.

        self.assertEqual(codes(s.validate("signUp", {"name": "Ada"})), [("required", "taxId"), ("refine", "name")])
        self.assertEqual(codes(s.validate("signUp", {"name": "Ada", "taxId": "x"})), [("refine", "name")])
        self.assertTrue(s.get("signUp").with_input({}).field("taxId").constraints.required)
        # One evaluation per validation and per view, each the schema's own.
        self.assertTrue(seen)
        self.assertEqual(set(seen), {("schema", "signUp")})

    def test_validates_dicts_dataclasses_and_tuples(self) -> None:
        s = create_schemas(self.f)
        self.assertTrue(s.validate("signUp", VALID).valid)
        result = s.validate("signUp", Request("ad", "short"))
        self.assertEqual([issue.code for issue in result.issues], ["minLength", "minLength"])
        self.assertTrue(s.is_valid("signUp", {**VALID, "tags": ("a", "b")}))
        # A bool is never a number, though Python makes it an int.
        self.assertEqual(s.validate("signUp", {**VALID, "username": True}).issues[0].params["received"], "boolean")

    def test_parse_raises_with_the_issues_and_flattens_them(self) -> None:
        s = create_schemas(self.f)
        self.assertIs(s.parse("signUp", VALID), VALID)
        with self.assertRaises(SchemaValidationError) as raised:
            s.parse("signUp", {"password": "x"})
        self.assertEqual(raised.exception.schema, "signUp")
        self.assertEqual(str(raised.exception), 'signUp: 2 issues. Username is required.')
        self.assertEqual(raised.exception.flatten().field_errors["password"],
                         ['Value at "password" must be at least 8 characters long (got 1).'])

    def test_words_issues_from_the_form_the_application_and_the_translator(self) -> None:
        s = create_schemas(self.f, messages={"required": "{title} is needed",
                                             "minLength": lambda params, info: f"At least {params['minLength']}"})
        self.assertEqual(sorted(issue.message for issue in s.validate("signUp", {"password": "x"}).issues),
                         ["At least 8", "Username is needed"])
        form = s.get("signUp", messages={"password": {"minLength": "Use {minLength} characters or more"}})
        self.assertEqual(sorted(issue.message for issue in form.validate({"password": "x"}).issues),
                         ["Use 8 characters or more", "Username is needed"])
        translated = create_schemas(self.f, translate=lambda issue, info: "Vereist" if issue.code == "required" else None)
        self.assertEqual(translated.validate("signUp", {"password": "long enough"}).issues[0].message, "Vereist")

    def test_refinements_run_after_the_rules_where_they_found_nothing(self) -> None:
        async def free(value, info):
            await asyncio.sleep(0.001)
            return value != "taken"

        def down(value, info):
            raise RuntimeError("down")

        sign_up = create_schemas(self.f).get("signUp", refine=[
            Refinement("passwordsMatch", lambda value, info: value == info.read("password"), path="confirm",
                       reads=["password"], message="Passwords must match"),
            Refinement("usernameFree", free, path="username"),
            Refinement("broken", down, path="city"),
        ])
        self.assertTrue(asyncio.run(sign_up.avalidate(VALID)).valid)
        result = asyncio.run(sign_up.avalidate({"username": "taken", "password": "long enough", "confirm": "other", "city": "Utrecht"}))
        self.assertEqual([issue.code for issue in result.issues], ["refine", "refine", "refineError"])
        self.assertEqual(result.issues[0].message, "Passwords must match")
        self.assertEqual(dict(result.issues[1].params), {"refine": "usernameFree", "title": "Username"})
        self.assertEqual(result.issues[2].message, 'Value at "city" could not be checked.')
        # Without awaiting, a check that answers later cannot pass.
        self.assertEqual([issue.code for issue in sign_up.validate(VALID).issues], ["refineError"])
        # A rule's issue at the field, or in a field a check reads, holds the check back.
        held = asyncio.run(sign_up.avalidate({"username": "ab", "password": "short", "confirm": "other"}))
        self.assertEqual([issue.code for issue in held.issues], ["minLength", "minLength"])

    def test_option_sources_look_up_values_and_suggest_choices(self) -> None:
        cities = {"utrecht": "Utrecht", "rotterdam": "Rotterdam", "amsterdam": "Amsterdam"}

        async def search(query, info):
            return [{"value": value, "title": title} for value, title in cities.items() if title.lower().startswith(query.lower())]

        source = OptionSource("cities", "city", search=search,
                              lookup=lambda value, info: {"title": cities[value]} if value in cities else None)
        sign_up = create_schemas(self.f).get("signUp", option_sources=[source])
        city = sign_up.field("city")
        self.assertTrue(city.can_search)
        self.assertFalse(sign_up.field("username").can_search)
        suggestions = asyncio.run(city.search("ut"))
        self.assertEqual([option.value for option in suggestions], ["utrecht"])
        self.assertEqual(suggestions[0].title, "Utrecht")
        self.assertEqual(asyncio.run(city.lookup("rotterdam")).title, "Rotterdam")
        self.assertIsNone(asyncio.run(city.lookup("amstelveen")))
        # The schema's own choices come first.
        self.assertEqual(asyncio.run(sign_up.field("country").lookup("nl")).value, "nl")
        result = sign_up.validate({"username": "ada", "password": "long enough", "city": "amstelveen"})
        self.assertEqual([issue.code for issue in result.issues], ["enum"])
        self.assertEqual(dict(result.issues[0].params), {"optionSource": "cities"})
        self.assertEqual(result.issues[0].message, 'Value at "city" is not one of its choices.')

    def test_patterns_mean_what_they_mean_in_javascript(self) -> None:
        s = create_schemas(self.f)
        # A dollar sign is the end of the value, never a final line break.
        self.assertTrue(s.is_valid("signUp", {**VALID, "code": "DE"}))
        self.assertFalse(s.is_valid("signUp", {**VALID, "code": "DE\n"}))
        # A whitespace class takes JavaScript's whitespace, the BOM included and U+001C not.
        self.assertTrue(s.is_valid("spaced", "a b"))
        self.assertTrue(s.is_valid("spaced", "a﻿b"))
        self.assertFalse(s.is_valid("spaced", "a\u001cb"))
        # A brace that starts no quantifier does not compile with the u flag, so it fails every value, as in JavaScript.
        self.assertFalse(s.is_valid("braces", "a{"))
        # The u flag reads code points, so a dot takes an emoji whole.
        self.assertTrue(s.is_valid("dots", "a\U0001F600b"))
        # A dot refuses a carriage return, as JavaScript's does.
        self.assertTrue(s.is_valid("dots", "a\u0085b"))
        self.assertFalse(s.is_valid("dots", "a\rb"))
        # A digit is an ASCII digit.
        self.assertTrue(s.is_valid("digits", "123"))
        self.assertFalse(s.is_valid("digits", "١٢"))
        # A pattern Python cannot compile fails every value, and says so once.
        self.assertEqual([issue.code for issue in s.validate("broken", "x").issues], ["pattern"])
        s.validate("broken", "y")
        self.assertEqual(self.diagnostics.count("schema_pattern_unsupported"), 2)

    def test_a_missing_schema_or_field_is_an_issue_reported_once(self) -> None:
        s = create_schemas(self.f)
        missing = s.validate("nothing", {})
        self.assertEqual([issue.code for issue in missing.issues], ["schemaNotFound"])
        self.assertEqual(missing.issues[0].message, 'Schema "nothing" was not found.')
        s.validate("nothing", {})
        self.assertEqual(self.diagnostics.count("schema_not_found"), 1)
        self.assertEqual(dict(s.get("signUp").field("address.city").validate("x").issues[0].params),
                         {"schema": "signUp", "field": "address.city"})
        self.assertEqual(s.keys(), ["braces", "broken", "digits", "dots", "signUp", "spaced"])
        self.assertTrue(s.has("signUp"))
        self.assertFalse(s.has("nothing"))

    def test_handles_read_the_current_datafile_and_tell_when_their_schema_changes(self) -> None:
        s = create_schemas(self.f)
        sign_up = s.get("signUp")
        self.assertIs(sign_up, s.get("signUp"))
        self.assertIs(sign_up.field("username"), sign_up.field("username"))
        changes = []
        stop = sign_up.subscribe(lambda: changes.append(1))
        self.assertEqual(sign_up.field("username").constraints.min_length, 3)
        # A datafile that leaves the schema alone changes nothing.
        self.f.set_datafile(datafile("2", {}))
        self.assertEqual(changes, [])
        self.f.set_datafile(datafile("3", {"signUp": {"hash": "s2", "type": "object", "properties": {"username": {"type": "string", "minLength": 5}}}}))
        self.assertEqual(len(changes), 1)
        self.assertEqual(sign_up.field("username").constraints.min_length, 5)
        self.assertEqual([issue.code for issue in sign_up.validate({"username": "ada"}).issues], ["minLength"])
        stop()
        self.f.set_datafile(datafile("4", {"signUp": {"hash": "s3", "type": "object"}}))
        self.assertEqual(len(changes), 1)

    def test_a_schema_that_references_itself_follows_the_value_and_fails_closed_in_a_loop(self) -> None:
        self.f.set_datafile(datafile("2", {
            "list": {"hash": "l1", "type": "array", "items": {"oneOf": [{"schema": "list"}, {"type": "string"}]}},
            "tree": {"hash": "t1", "oneOf": [{"schema": "tree"}, {"type": "string"}]},
        }), True)
        s = create_schemas(self.f)
        self.assertTrue(s.is_valid("list", ["a", ["b", ["c"]]]))
        self.assertEqual([issue.code for issue in s.validate("list", [1]).issues], ["oneOf"])
        # A branch that leads back to the schema at the same value fails at once, so a string is taken twice.
        self.assertEqual([issue.params for issue in s.validate("tree", "a").issues], [{"matches": 2}])
        self.assertEqual([issue.code for issue in s.validate("tree", 1).issues], ["oneOf"])
        self.assertEqual(self.diagnostics.count("schema_reference_depth"), 1)

    def test_instances_share_a_featurevisor_instance_and_close_cleanly(self) -> None:
        first, second = create_schemas(self.f), create_schemas(self.f)
        self.assertTrue(first.is_valid("signUp", VALID) and second.is_valid("signUp", VALID))
        first.close()
        self.assertTrue(second.is_valid("signUp", VALID))
        with create_schemas(self.f) as third:
            self.assertTrue(third.is_valid("signUp", VALID))
        self.assertNotIn("duplicate_module", self.diagnostics)

    def test_an_application_message_that_is_not_text_or_a_function_is_passed_over(self) -> None:
        s = create_schemas(self.f, messages={"required": 5, "minLength": None})  # type: ignore[dict-item]
        messages = sorted(issue.message for issue in s.validate("signUp", {"password": "x"}).issues)
        self.assertEqual(messages, ["Username is required.",
                                    "Value at \"password\" must be at least 8 characters long (got 1)."])
        form = s.get("signUp", messages={"password": {"minLength": 5}})  # type: ignore[dict-item]
        self.assertEqual(form.validate({"username": "ada", "password": "x"}).issues[0].code, "minLength")

    def test_a_field_whose_key_starts_with_a_digit_is_the_handle_at_gives(self) -> None:
        f = create_featurevisor({"datafile": datafile("1", {"account": {
            "hash": "a1", "type": "object", "properties": {"2fa": {"type": "boolean"}, "2024": {"type": "string"}}}}),
            "logLevel": "error"})
        handle = create_schemas(f).get("account")
        by_key = {field.name: field for field in handle.fields}
        self.assertIs(by_key["2fa"], handle.field("2fa"))
        self.assertEqual(by_key["2fa"].path, "2fa")
        self.assertEqual(by_key["2024"].path, "2024")
        self.assertEqual(by_key["2024"].render_as, "text")

    def test_one_compiled_validator_serves_every_view_and_field_of_an_instance(self) -> None:
        s = create_schemas(self.f)
        store = s._store
        handle = s.get("signUp")
        handle.is_valid(VALID)
        counts = []
        for index in range(3):
            view = handle.with_input({"username": f"user-{index}"})
            view.field("username").validate("ada")
            view.validate(VALID)
            counts.append(len(store._memos["compiled"]._now))
        self.assertEqual(counts[0], counts[-1])

    def test_a_field_named_like_a_built_in_member_is_kept_when_flattening(self) -> None:
        f = create_featurevisor({"datafile": datafile("1", {"closed": {
            "hash": "c1", "type": "object", "properties": {"name": {"type": "string"}},
            "additionalProperties": False}}), "logLevel": "error"})
        result = create_schemas(f).validate("closed", {"constructor": 1, "__proto__": 2})
        self.assertEqual(result.flatten().field_errors.keys(), {"constructor", "__proto__"})

    def test_compiled_validators_survive_a_datafile_that_keeps_the_schema_and_go_after_two_that_do_not_use_it(self) -> None:
        from unittest import mock
        from featurevisor.schemas import _store

        s = create_schemas(self.f)
        store = s._store
        sign_up = s.get("signUp")
        with mock.patch.object(_store, "compile_node", wraps=_store.compile_node) as compiling:
            sign_up.validate(VALID)
            sign_up.field("username").validate("ada")
            first = compiling.call_count
            self.assertGreater(first, 0)
            # A merge that leaves the schemas out keeps the entry objects.
            self.f.set_datafile(datafile("2", {}))
            sign_up.validate(VALID)
            sign_up.field("username").validate("ada")
            self.assertEqual(compiling.call_count, first)
        # Two more changes that never touch signUp drop it.
        s.validate("spaced", "a b")
        self.f.set_datafile(datafile("3", {}))
        s.validate("spaced", "a b")
        self.f.set_datafile(datafile("4", {}))
        s.validate("spaced", "a b")
        entry = store.entry("signUp")
        self.assertNotIn(id(entry), store._memos["compiled"]._now)
        self.assertNotIn(id(entry), store._memos["compiled"]._before)

    def test_validates_from_many_threads_at_once(self) -> None:
        sign_up = create_schemas(self.f).get("signUp")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda index: sign_up.is_valid(VALID) if index % 2 == 0
                                    else not sign_up.is_valid({"username": "a", "password": "b"}), range(400)))
        self.assertTrue(all(results))


if __name__ == "__main__":
    unittest.main()
