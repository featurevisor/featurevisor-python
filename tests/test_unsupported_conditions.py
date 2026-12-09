from __future__ import annotations

import json
import sys
import unittest

from featurevisor import create_featurevisor
from featurevisor.conditions import MISSING
from featurevisor._supported import find_unsupported_condition

UNKNOWN_OPERATOR = {"attribute": "country", "operator": "equalsIgnoringCase", "value": "NL"}
DUTCH = {"attribute": "country", "operator": "equals", "value": "nl"}


class Built(dict):
    """A mapping built in code rather than parsed."""


def flag(rule, **extra):
    return {"bucketBy": "userId", "traffic": [
        {"key": "subject", "conditions": rule, "percentage": 100000},
        {"key": "fallback", "conditions": "*", "percentage": 0},
    ], **extra}


def instance(datafile, level="warn"):
    diagnostics: list[dict] = []
    f = create_featurevisor({"datafile": datafile, "logLevel": level, "onDiagnostic": diagnostics.append})
    return f, diagnostics


def codes(diagnostics):
    return [item["code"] for item in diagnostics]


class FindUnsupportedConditionTests(unittest.TestCase):
    def test_known_shapes_are_known(self) -> None:
        known = [
            "*", "dutch", None, 5, True, [], {"and": []},
            DUTCH,
            {"attribute": "email", "operator": "matches", "value": "^a", "regexFlags": "i"},
            {"attribute": "total", "operator": "lessThan", "valueFrom": {"attribute": "limit"}},
            {"variable": "limit", "operator": "exists"},
            {"variable": "v", "feature": "f", "path": ["a", 0], "operator": "equals", "value": 1},
            {"attribute": "total", "operator": "lessThan", "valueFrom": {"variable": "limit", "path": ["a"]}},
            {"attribute": "total", "operator": "lessThan", "valueFrom": {"feature": "f", "variable": "v", "path": []}},
            {"feature": "f"}, {"feature": "f", "enabled": False, "variation": "b"},
            {"not": [{"or": [DUTCH, "dutch", {"and": [{"feature": "f"}]}]}]},
            # An operator that is not text is answered as before, never matching.
            {"attribute": "country", "operator": 5, "value": "nl"},
        ]
        for conditions in known:
            with self.subTest(conditions=conditions):
                self.assertIsNone(find_unsupported_condition(conditions))

    def test_unknown_constructs_name_the_first_found(self) -> None:
        cases = [
            (UNKNOWN_OPERATOR, "operator equalsIgnoringCase"),
            ({"session": "pages", "operator": "greaterThan", "value": 3}, "comparison operator,session,value"),
            ({**DUTCH, "caseInsensitive": True}, "key caseInsensitive"),
            # Keys are named in sorted order, whatever order the mapping was built in.
            ({**DUTCH, "z": 1, "b": 2}, "key b"),
            ({"z": 1, **DUTCH, "b": 2}, "key b"),
            # A comparison is found before a group, so the group's key is the one named.
            ({"and": [DUTCH], "attribute": "x"}, "key and"),
            ({"and": [DUTCH], "or": [DUTCH]}, "key or"),
            ({"not": [DUTCH], "and": []}, "key not"),
            ({"feature": "f", "operator": "equals"}, "key operator"),
            ({"feature": "f", "valueFrom": {"attribute": "x"}}, "key valueFrom"),
            ({**DUTCH, "valueFrom": {"session": "x"}}, "valueFrom session"),
            ({**DUTCH, "valueFrom": {"attribute": "x", "path": ["a"]}}, "valueFrom attribute,path"),
            ({**DUTCH, "valueFrom": {"variable": "v", "scale": 2}}, "valueFrom scale,variable"),
            # A feature's source always names its variable, as text.
            ({**DUTCH, "valueFrom": {"feature": "f"}}, "valueFrom feature"),
            ({**DUTCH, "valueFrom": {"feature": "f", "variable": 1}}, "valueFrom feature,variable"),
            ({**DUTCH, "valueFrom": {"attribute": 5}}, "valueFrom attribute"),
            ({**DUTCH, "valueFrom": None}, "valueFrom "),
            ({**DUTCH, "valueFrom": "country"}, "valueFrom "),
            ([DUTCH, {"not": [UNKNOWN_OPERATOR]}], "operator equalsIgnoringCase"),
            # A reader's key is unknown without that reader.
            ({"input": "a", "operator": "equals", "value": 1}, "comparison input,operator,value"),
        ]
        for conditions, construct in cases:
            with self.subTest(conditions=conditions):
                self.assertEqual(find_unsupported_condition(conditions), construct)

    def test_readers_make_their_keys_known(self) -> None:
        readers = {"input": lambda path: MISSING}
        self.assertIsNone(find_unsupported_condition({"input": "a", "operator": "equals", "valueFrom": {"input": "b"}}, readers))
        self.assertIsNone(find_unsupported_condition({"attribute": "a", "operator": "equals", "valueFrom": {"input": "b"}}, readers))
        self.assertIsNone(find_unsupported_condition({"input": "a", "operator": "lessThan", "valueFrom": {"variable": "v"}}, readers))
        self.assertEqual(find_unsupported_condition({"input": "a", "path": ["x"], "operator": "equals"}, readers), "key path")
        self.assertEqual(find_unsupported_condition({"input": "a", "operator": "equals", "valueFrom": {"input": "b", "path": []}}, readers), "valueFrom input,path")
        self.assertEqual(find_unsupported_condition({"input": "a", "operator": "equals", "valueFrom": {"input": 1}}, readers), "valueFrom input")
        # A reader's usual leaf, its key, an operator and a value, is known without a walk
        # of its keys, and answers as the walk does, whatever the readers are named.
        self.assertIsNone(find_unsupported_condition({"input": "a", "operator": "equals", "value": 1}, readers))
        self.assertIsNone(find_unsupported_condition(Built({"value": 1, "input": "a", "operator": "equals"}), readers))
        self.assertEqual(find_unsupported_condition({"input": "a", "operator": "bogus", "value": 1}, readers), "operator bogus")
        self.assertIsNone(find_unsupported_condition({"input": "a", "operator": 5, "value": 1}, readers))
        self.assertEqual(find_unsupported_condition({"input": "a", "operator": "equals", "scale": 1}, readers), "key scale")
        self.assertEqual(find_unsupported_condition({"input": "a", "value": 1, "scale": 1}, readers), "key scale")
        session = {"session": "a", "operator": "equals", "value": 1}
        for names, construct in ((("operator",), "key session"), (("value",), "key session"),
                                 (("operator", "session"), "key session"), (("session", "value"), None)):
            with self.subTest(readers=names):
                named = {name: (lambda path: MISSING) for name in names}
                self.assertEqual(find_unsupported_condition(session, named), construct)

    def test_leaves_and_groups_in_a_list_answer_as_they_do_alone(self) -> None:
        # A list checks its common leaves and its groups in place, without the call that
        # checks an object alone. Both ways must find the same construct, or none.
        leaves = [
            DUTCH,
            Built(DUTCH),
            {"attribute": "country", "operator": "in", "value": ["nl", "be"]},
            {"attribute": "userId", "operator": "exists"},
            {"attribute": "email", "operator": "matches", "value": "^a", "regexFlags": "i"},
            {"attribute": "total", "operator": "lessThan", "valueFrom": {"attribute": "limit"}},
            {"attribute": "total", "operator": "lessThan", "valueFrom": {"session": "limit"}},
            {"attribute": "country", "value": "nl", "caseInsensitive": True},
            {**DUTCH, "caseInsensitive": True},
            Built({**DUTCH, "caseInsensitive": True}),
            UNKNOWN_OPERATOR,
            Built(UNKNOWN_OPERATOR),
            # Operators that are not text, hashable or not, answer as before.
            {"attribute": "country", "operator": 5, "value": "nl"},
            {"attribute": "country", "operator": None, "value": "nl"},
            {"attribute": "country", "operator": ["equals"], "value": "nl"},
            {"attribute": "country", "operator": {"equals": True}, "value": "nl"},
            {"attribute": "country", "operator": type("Text", (str,), {})("equals"), "value": "nl"},
            {"attribute": "country", "operator": type("Text", (str,), {})("equalsIgnoringCase"), "value": "nl"},
            {"attribute": "country", "operator": "equals", "variable": "v"},
            {"variable": "v", "operator": "equals", "value": 1},
            {"variable": "v", "operator": "equalsIgnoringCase", "value": 1},
            {"feature": "f"},
            {"feature": "f", "operator": "equals"},
            {"session": "pages", "operator": "greaterThan", "value": 3},
            {"and": [DUTCH]},
            {"or": [UNKNOWN_OPERATOR]},
            {"not": [{"and": [{"or": [DUTCH, {**DUTCH, "z": 1}]}]}]},
            Built({"not": [UNKNOWN_OPERATOR]}),
            # A group that holds an object, text or nothing is checked as what it holds.
            {"not": UNKNOWN_OPERATOR},
            {"and": DUTCH},
            {"or": "dutch"},
            {"and": None},
            {"and": [DUTCH], "or": [DUTCH]},
            {"and": [DUTCH], "attribute": "x"},
            {}, Built(),
        ]
        for leaf in leaves:
            alone = find_unsupported_condition(leaf)
            for wrapped in ([leaf], [DUTCH, leaf], [[leaf]], {"and": [leaf]}, [{"not": [leaf]}]):
                with self.subTest(leaf=leaf, wrapped=wrapped):
                    self.assertEqual(find_unsupported_condition(wrapped), alone)
        # A reader's leaf with its key, an operator and a value is checked in the list's
        # own loop too, so readers named like other kinds or like the keys beside it are
        # checked both ways.
        reader_leaves = [
            {"input": "a", "operator": "equals", "value": 1}, {"input": "a", "operator": "bogus"},
            {"input": "a", "operator": "bogus", "value": 1}, {"input": "a", "operator": 5, "value": 1},
            {"input": "a", "operator": ["equals"], "value": 1}, Built({"value": 1, "operator": "in", "input": "a"}),
            {"session": "a", "operator": "equals", "value": 1},
            {"and": [{"input": "a", "operator": "equals"}]}, {"and": "a", "operator": "equals"},
            {"and": "a", "operator": "equals", "value": 1}, {"not": "a", "operator": "equals", "value": 1},
            {"feature": "f", "operator": "equals", "value": 1}, {"variable": "v", "operator": "bogus", "value": 1},
        ]
        read = lambda path: MISSING  # noqa: E731
        for names in (("input", "and"), ("input", "operator"), ("value", "session"), ("feature", "variable", "not"), ("session",)):
            readers = {name: read for name in names}
            for leaf in reader_leaves:
                with self.subTest(leaf=leaf, readers=names):
                    self.assertEqual(find_unsupported_condition([leaf], readers), find_unsupported_condition(leaf, readers))
                    self.assertEqual(find_unsupported_condition([DUTCH, {"not": [leaf]}], readers),
                                     find_unsupported_condition(leaf, readers))


class EntityConditionsTests(unittest.TestCase):
    def datafile(self, schema="4", **features):
        return {"schemaVersion": schema, "revision": "1", "featurevisorVersion": "4.99.0", "segments": {
            "future": {"conditions": json.dumps([UNKNOWN_OPERATOR])},
            "dutch": {"conditions": [DUTCH]},
        }, "features": features, "variables": {}}

    def test_reported_once_per_definition_on_first_read_and_again_after_a_new_datafile(self) -> None:
        datafile = self.datafile(subject=flag([UNKNOWN_OPERATOR, {**DUTCH, "z": 1}]))
        f, diagnostics = instance(datafile)
        self.assertEqual(diagnostics, [])
        for _ in range(3):
            self.assertFalse(f.is_enabled("subject", {"country": "nl", "userId": "user-1"}))
        self.assertEqual(diagnostics, [{
            "level": "warn", "code": "condition_unsupported",
            "message": "Conditions with operator equalsIgnoringCase are newer than this SDK, so they do not match",
            "details": {"entityType": "feature", "entityKey": "subject", "construct": "operator equalsIgnoringCase",
                        "featurevisorVersion": "4.99.0"},
        }])
        f.set_datafile({**datafile, "revision": "2"})
        self.assertFalse(f.is_enabled("subject", {"country": "nl", "userId": "user-1"}))
        self.assertEqual(codes(diagnostics), ["condition_unsupported"] * 2)

    def test_a_retained_entity_does_not_report_again_after_a_partial_merge(self) -> None:
        for schema in ("4", "2"):
            with self.subTest(schema=schema):
                def partial(revision, **features):
                    return {"schemaVersion": schema, "revision": revision, "featurevisorVersion": "4.99.0",
                            "segments": {}, "features": features}

                f, diagnostics = instance(partial("1", subject=flag([UNKNOWN_OPERATOR]), other=flag([DUTCH])))
                context = {"country": "nl", "userId": "user-1"}
                self.assertFalse(f.is_enabled("subject", context))
                self.assertEqual(codes(diagnostics), ["condition_unsupported"])
                # Another entity merged in leaves this one as it was read, so it says nothing again.
                self.assertTrue(f.set_datafile(partial("2", other=flag([DUTCH])), False))
                self.assertFalse(f.is_enabled("subject", context))
                self.assertTrue(f.is_enabled("other", context))
                self.assertEqual(codes(diagnostics), ["condition_unsupported"])
                # Replacing it in a partial merge lets it report again.
                self.assertTrue(f.set_datafile(partial("3", subject=flag([{**UNKNOWN_OPERATOR, "value": "BE"}])), False))
                self.assertFalse(f.is_enabled("subject", context))
                self.assertEqual(codes(diagnostics), ["condition_unsupported"] * 2)

    def test_schema_2_is_checked_on_loading(self) -> None:
        datafile = self.datafile("2", subject=flag(json.dumps([UNKNOWN_OPERATOR])))
        datafile["features"]["subject"]["traffic"][0]["segments"] = "*"
        f, diagnostics = instance(datafile)
        self.assertEqual([(item["code"], item["details"]["entityType"], item["details"]["entityKey"]) for item in diagnostics],
                         [("condition_unsupported", "feature", "subject"), ("condition_unsupported", "segment", "future")])
        self.assertFalse(f.is_enabled("subject", {"country": "nl", "userId": "user-1"}))
        self.assertEqual(len(diagnostics), 2)

    def test_without_a_featurevisor_version_the_detail_is_left_out(self) -> None:
        datafile = self.datafile(subject=flag([UNKNOWN_OPERATOR]))
        del datafile["featurevisorVersion"]
        f, diagnostics = instance(datafile)
        f.is_enabled("subject", {"userId": "user-1"})
        self.assertNotIn("featurevisorVersion", diagnostics[0]["details"])

    def test_not_and_segment_references_cannot_flip_it(self) -> None:
        f, diagnostics = instance(self.datafile(
            under_not=flag({"not": [UNKNOWN_OPERATOR]}),
            segment=flag("future"),
            segment_under_not=flag({"not": ["future"]}),
            segment_in_or=flag({"or": ["future", "dutch"]}),
            known=flag({"not": ["dutch"]}),
        ))
        context = {"country": "de", "userId": "user-1"}
        for key in ("under_not", "segment", "segment_under_not", "segment_in_or"):
            with self.subTest(key=key):
                evaluation = f.evaluate_flag(key, context)
                self.assertEqual((evaluation["enabled"], evaluation["ruleKey"]), (False, "fallback"))
        self.assertTrue(f.is_enabled("known", context))
        self.assertEqual(sorted(item["details"]["entityKey"] for item in diagnostics), ["future", "under_not"])

    def test_root_conditions_force_entries_and_overrides_fail_alone(self) -> None:
        feature = flag("*", conditions=[{**DUTCH, "unknown": 1}])
        forced = flag("*", force=[{"conditions": [UNKNOWN_OPERATOR], "enabled": False}, {"conditions": [DUTCH], "variation": "b"}],
                      variations=[{"value": "a"}, {"value": "b"}])
        forced["traffic"][0]["allocation"] = [{"variation": "a", "range": [0, 100000]}]
        overridden = flag("*", variablesSchema={"label": {"type": "string", "defaultValue": "default"}})
        overridden["traffic"][0]["variableOverrides"] = {"label": [
            {"conditions": [UNKNOWN_OPERATOR], "value": "future"}, {"conditions": [DUTCH], "value": "dutch"},
        ]}
        datafile = self.datafile(root=feature, forced=forced, overridden=overridden)
        datafile["variables"] = {"global": {"type": "string", "defaultValue": "default", "overrides": [
            {"conditions": [UNKNOWN_OPERATOR], "value": "future"}, {"conditions": [DUTCH], "value": "dutch"},
        ]}}
        f, diagnostics = instance(datafile)
        context = {"country": "nl", "userId": "user-1"}
        self.assertEqual(f.evaluate_flag("root", context)["reason"], "conditions_unmet")
        self.assertEqual(f.get_variation("forced", context), "b")
        self.assertEqual(f.get_variable("overridden", "label", context), "dutch")
        self.assertEqual(f.get_variable("global", context), "dutch")
        self.assertEqual([(item["details"]["entityType"], item["details"]["entityKey"]) for item in diagnostics],
                         [("feature", "root"), ("feature", "forced"), ("feature", "overridden"), ("variable", "global")])

    def test_a_variable_leaf_with_an_unknown_key_fails_closed(self) -> None:
        datafile = self.datafile(subject=flag([{"variable": "limit", "operator": "equals", "value": 1, "scale": 2}]))
        datafile["variables"] = {"limit": {"type": "integer", "defaultValue": 1}}
        f, diagnostics = instance(datafile)
        self.assertFalse(f.is_enabled("subject", {"userId": "user-1"}))
        self.assertEqual(diagnostics[0]["details"]["construct"], "key scale")


class PackageConditionsTests(unittest.TestCase):
    def setup_api(self, datafile=None):
        diagnostics: list[dict] = []
        f = create_featurevisor({
            "datafile": datafile or {"schemaVersion": "4", "revision": "1", "featurevisorVersion": "4.99.0", "segments": {
                "dutch": {"conditions": [DUTCH]},
            }, "features": {}},
            "context": {"country": "nl"},
            "logLevel": "warn",
            "onDiagnostic": diagnostics.append,
        })
        api: dict = {}
        f.add_module({"name": "@featurevisor/schemas", "setup": lambda module_api: api.update(module_api)})
        return f, api, diagnostics

    def test_reported_once_per_entry_and_readers_with_the_package_as_entity(self) -> None:
        f, api, diagnostics = self.setup_api()
        text = json.dumps({"not": [UNKNOWN_OPERATOR]})
        for _ in range(3):
            self.assertFalse(api["match_conditions"](text, {}, {"type": "schema", "key": "signUp"}))
        self.assertEqual(diagnostics, [{
            "level": "warn", "code": "condition_unsupported",
            "message": "Conditions with operator equalsIgnoringCase are newer than this SDK, so they do not match",
            "details": {"entityType": "schema", "entityKey": "signUp", "construct": "operator equalsIgnoringCase",
                        "featurevisorVersion": "4.99.0"},
        }])
        # Each entry reports its own, so two entries with the same conditions both say so.
        self.assertFalse(api["match_conditions"](text, {}, {"type": "schema", "key": "register"}))
        self.assertEqual([item["details"]["entityKey"] for item in diagnostics], ["signUp", "register"])
        # Without a key, the detail is left out rather than null, and the module's name is the type.
        self.assertFalse(api["match_conditions"](text, {}))
        self.assertEqual(diagnostics[-1]["details"], {"entityType": "@featurevisor/schemas", "construct": "operator equalsIgnoringCase",
                                                      "featurevisorVersion": "4.99.0"})
        # A new datafile may check and report again.
        f.set_datafile({**f.datafile.get_datafile(), "revision": "2"})
        self.assertFalse(api["match_conditions"](text, {}, {"type": "schema", "key": "signUp"}))
        self.assertEqual(len(diagnostics), 4)

    def test_checked_per_set_of_readers_whatever_their_order(self) -> None:
        _, api, diagnostics = self.setup_api()
        leaf = json.dumps({"input": "a", "operator": "exists"})
        value = {"a": 1}
        read = lambda path: value.get(path, MISSING)  # noqa: E731
        options = {"type": "schema", "key": "signUp"}
        # Without the reader its leaf is unknown, with it the same text is known.
        self.assertFalse(api["match_conditions"](leaf, {}, options))
        self.assertTrue(api["match_conditions"](leaf, {}, {**options, "readers": {"input": read}}))
        self.assertTrue(api["match_conditions"](leaf, {}, {**options, "readers": {"input": read, "other": read}}))
        self.assertTrue(api["match_conditions"](leaf, {}, {**options, "readers": {"other": read, "input": read}}))
        self.assertEqual(codes(diagnostics), ["condition_unsupported"])

    def test_text_and_objects_are_checked_once_and_reported_once(self) -> None:
        import featurevisor.instance as instance_module

        f, api, diagnostics = self.setup_api()
        calls = []
        original = instance_module.find_unsupported_condition
        instance_module.find_unsupported_condition = lambda *args: calls.append(args) or original(*args)
        try:
            text = json.dumps([DUTCH])
            known = [DUTCH]
            unknown = [UNKNOWN_OPERATOR]
            for _ in range(3):
                self.assertTrue(api["match_conditions"](text, {}))
                self.assertTrue(api["match_conditions"](known, {}))
                self.assertFalse(api["match_conditions"](unknown, {}))
            self.assertEqual(len(calls), 3)
            # An object made for each call is a new object, checked again.
            for _ in range(2):
                self.assertTrue(api["match_conditions"]([{**DUTCH}], {}))
            self.assertEqual(len(calls), 5)
            # Each check keeps its object, so no later object can take its id.
            self.assertTrue(all(kept[0] is not None for kept in f._package_checks.values()))
            self.assertIn(known, [kept[0] for kept in f._package_checks.values()])
            # A new datafile lets go of them, and checks again.
            f.set_datafile({**f.datafile.get_datafile(), "revision": "2"})
            self.assertEqual(f._package_checks, {})
            self.assertTrue(api["match_conditions"](known, {}))
            self.assertEqual(len(calls), 6)
        finally:
            instance_module.find_unsupported_condition = original
        self.assertEqual(codes(diagnostics), ["condition_unsupported"])

    def test_memories_start_over_at_their_bounds(self) -> None:
        import featurevisor.instance as instance_module

        f, api, diagnostics = self.setup_api()
        names = ("_PACKAGE_PARSES_LIMIT", "_PACKAGE_CHECKS_LIMIT", "_PACKAGE_REPORTS_LIMIT")
        kept = {name: getattr(instance_module, name) for name in names}
        checked: list = []
        original = instance_module.find_unsupported_condition

        def counting(conditions, readers=None):
            checked.append(conditions)
            return original(conditions, readers)

        instance_module._PACKAGE_PARSES_LIMIT = 3
        instance_module._PACKAGE_CHECKS_LIMIT = 3
        instance_module._PACKAGE_REPORTS_LIMIT = 2
        instance_module.find_unsupported_condition = counting
        try:
            def match(conditions, key="signUp"):
                self.assertFalse(api["match_conditions"](conditions, {}, {"type": "schema", "key": key}))
                # No memory ever holds more than its bound.
                self.assertLessEqual(len(f._package_conditions), 3)
                self.assertLessEqual(len(f._package_checks), 3)
                self.assertLessEqual(len(f._package_reports), 2)

            def reported():
                return [item["details"]["construct"] for item in diagnostics]

            # Six constructs, each new, each report, past every bound.
            texts = [json.dumps([{**UNKNOWN_OPERATOR, "operator": f"op{index}"}]) for index in range(6)]
            for text in texts:
                match(text)
            self.assertEqual(reported(), [f"operator op{index}" for index in range(6)])
            # A construct still remembered never reports again, however often it is matched,
            # and its text is checked once, a check costing one lookup after that.
            diagnostics.clear()
            checked.clear()
            for _ in range(5):
                match(texts[5])
            self.assertEqual(reported(), [])
            self.assertEqual(len(checked), 0)
            # Once the reports have started over, one forgotten reports again, once per cycle.
            for _ in range(3):
                match(texts[0])
            self.assertEqual(reported(), ["operator op0"])
            # Objects are checked by identity and start over at the same bound.
            objects = [[{**UNKNOWN_OPERATOR, "operator": "op0"}] for _ in range(5)]
            diagnostics.clear()
            for item in objects:
                match(item, key="register")
            self.assertEqual(reported(), ["operator op0"])
        finally:
            for name, value in kept.items():
                setattr(instance_module, name, value)
            instance_module.find_unsupported_condition = original

    def test_threads_finding_one_construct_at_once_report_it_once(self) -> None:
        import threading

        _, api, diagnostics = self.setup_api()
        text = json.dumps([UNKNOWN_OPERATOR])
        objects = [[dict(UNKNOWN_OPERATOR)] for _ in range(8)]
        start = threading.Barrier(8)
        answers: list[bool] = []

        def run(index: int) -> None:
            start.wait()
            for _ in range(50):
                # Separate package evaluations, each from its own thread, as text and as objects.
                answers.append(api["match_conditions"](text, {}, {"type": "schema", "key": "signUp"}))
                answers.append(api["match_conditions"](objects[index], {}, {"type": "schema", "key": "signUp"}))

        threads = [threading.Thread(target=run, args=(index,)) for index in range(8)]
        interval = sys.getswitchinterval()
        # Threads switch as often as they can, so a check and a claim made apart would split.
        sys.setswitchinterval(1e-6)
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        finally:
            sys.setswitchinterval(interval)
        self.assertEqual(set(answers), {False})
        self.assertEqual(codes(diagnostics), ["condition_unsupported"])

    def test_a_segment_failing_closed_fails_the_whole_block(self) -> None:
        _, api, _ = self.setup_api({"schemaVersion": "4", "revision": "1", "segments": {
            "future": {"conditions": [UNKNOWN_OPERATOR]}, "dutch": {"conditions": [DUTCH]},
        }, "features": {}})
        # Reached, as an "or" whose earlier branch matched never reaches it.
        for conditions in ({"not": ["future"]}, {"or": ["future", "dutch"]}, ["dutch", {"not": [{"not": ["future"]}]}]):
            with self.subTest(conditions=conditions):
                self.assertFalse(api["match_conditions"](conditions, {}))
                self.assertFalse(api["evaluate"]({"type": "schema", "key": "s"}, lambda scope, c=conditions: scope.match_conditions(c)))
        self.assertTrue(api["match_conditions"]({"not": ["dutch"]}, {"country": "de"}))
        self.assertTrue(api["match_conditions"]({"or": ["dutch", "future"]}, {}))

    def test_a_leaf_compared_with_nothing_includes_nothing(self) -> None:
        _, api, _ = self.setup_api()
        value = {"tags": ["a"], "nothing": None}
        readers = {"readers": {"input": lambda path: value.get(path, MISSING)}}
        match = api["match_conditions"]
        self.assertFalse(match({"input": "tags", "operator": "includes"}, {}, readers))
        self.assertFalse(match({"input": "tags", "operator": "notIncludes"}, {}, readers))
        self.assertTrue(match({"input": "tags", "operator": "notIncludes", "value": None}, {}, readers))
        self.assertTrue(match({"input": "missing", "operator": "equals"}, {}, readers))
        self.assertFalse(match({"input": "nothing", "operator": "equals"}, {}, readers))

    def test_calls_in_one_scope_each_read_with_their_own_readers(self) -> None:
        # A scope is used one call at a time, and each call reads through its own readers,
        # never an earlier call's, on either side of a comparison. Each call has a literal
        # per leaf, so a leaf answered with another call's readers fails.
        _, api, diagnostics = self.setup_api()
        answers: list[bool] = []

        def callback(scope):
            for index in range(4):
                readers = {"input": lambda path, index=index: index}
                conditions = [
                    {"input": "first", "operator": "equals", "value": index},
                    {"input": "first", "operator": "equals", "valueFrom": {"input": "expected"}},
                    {"attribute": "country", "operator": "notEquals", "valueFrom": {"input": "second"}},
                    {"input": "second", "operator": "equals", "value": index},
                ]
                answers.append(scope.match_conditions(conditions, readers))
            # Without readers, a reader's leaf is unknown, whatever readers came before.
            answers.append(scope.match_conditions([{"input": "first", "operator": "equals", "value": 3}]))

        api["evaluate"]({"type": "schema", "key": "s"}, callback)
        self.assertEqual(answers, [True, True, True, True, False])
        self.assertEqual(codes(diagnostics), ["condition_unsupported"])

    def test_comparisons_a_package_makes_up_are_never_kept(self) -> None:
        f, api, diagnostics = self.setup_api()
        for index in range(1500):
            self.assertTrue(api["match_conditions"]([{"attribute": "country", "operator": "equals", "value": "nl", "regexFlags": str(index)}], {}))
        self.assertEqual(len(f.datafile.prepared_conditions), 0)
        # A comparison that cannot be answered still warns and does not match.
        self.assertFalse(api["match_conditions"]([{"attribute": "country", "operator": "semverEquals", "value": "1.0.0"}], {}))
        self.assertEqual(codes(diagnostics), ["condition_match_error"])

    def test_a_package_that_changes_its_conditions_gets_answers_for_them(self) -> None:
        _, api, _ = self.setup_api()
        readers = {"input": lambda path: "nl"}
        leaf = {"attribute": "country", "operator": "equals", "value": "nl"}
        read = {"input": "country", "operator": "equals", "value": "be"}
        conditions = [{"or": [leaf, read]}]

        def scope_match():
            return api["evaluate"]({"type": "schema", "key": "s"}, lambda scope: scope.match_conditions(conditions, readers))

        self.assertTrue(api["match_conditions"](conditions, {}, {"readers": readers}))
        self.assertTrue(scope_match())
        # The same objects, changed after the first match, are matched as they are now.
        leaf["value"] = "de"
        self.assertFalse(api["match_conditions"](conditions, {}, {"readers": readers}))
        self.assertFalse(scope_match())
        read["value"] = "nl"
        self.assertTrue(api["match_conditions"](conditions, {}, {"readers": readers}))
        self.assertTrue(scope_match())

    def test_readers_stay_with_the_package(self) -> None:
        seen = []
        datafile = {"schemaVersion": "4", "revision": "1", "segments": {}, "features": {
            "paid": {"bucketBy": "userId", "traffic": [{"key": "all", "conditions": "*", "percentage": 100000}]},
        }}
        f, api, _ = self.setup_api(datafile)
        f.add_module({"name": "observer", "beforeEvaluation": lambda options: seen.append("readers" in options) or options})
        readers = {"readers": {"input": lambda path: 1}}
        self.assertTrue(api["match_conditions"]([{"feature": "paid"}, {"input": "a", "operator": "equals", "value": 1}], {}, readers))
        self.assertEqual(seen, [False])


if __name__ == "__main__":
    unittest.main()
