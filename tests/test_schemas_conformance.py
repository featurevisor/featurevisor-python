import copy
import json
import os
import unittest
from pathlib import Path

from featurevisor import create_featurevisor
from featurevisor.conditions import MISSING
from featurevisor.schemas import (IssueCode, OptionSource, Refinement, RenderAs, SchemaIssue, create_schemas, flatten_issues,
                                   order_issues)
from featurevisor.schemas._json import stringify

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "conformance" / "schemas-validation.json").read_text())
BUILT = json.loads((ROOT / "conformance" / "schemas-datafile.json").read_text())


def canonical(value):
    """JSON text with keys sorted and numbers by value, so values compare by what they mean."""
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(key) + ":" + canonical(value[key]) for key in sorted(value)) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical(item) for item in value) + "]"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return repr(float(value))
    return stringify(value)


def portable(issue):
    fields = {"code": issue.code, "path": list(issue.path), "params": dict(issue.params)}
    if issue.mutation is not None:
        fields["mutation"] = issue.mutation
    return canonical(fields)


def constraints_of(value):
    return value.to_dict()


def described(handle):
    """What a handle says of itself, as the fixture records it."""
    if handle.render_as == "object":
        constraints = {key: constraints_of(value) for key, value in handle.field_constraints.items()}
        options = {key: [option.to_dict() for option in found] for key, found in handle.field_options.items()}
    else:
        constraints = constraints_of(handle.constraints)
        options = [option.to_dict() for option in handle.options]
    progress = handle.progress
    return {
        "path": handle.path, "fieldKeys": [field.name for field in handle.fields], "constraints": constraints,
        "options": options, "renderAs": handle.render_as, "reads": handle.reads, "annotations": handle.annotations,
        "hash": handle.hash, "dependents": {read: handle.dependents(read) for read in handle.reads},
        "progress": progress.to_dict(),
        "excluded": handle.excluded, "startingValues": handle.starting_values(), "payload": handle.payload,
    }


def sorted_lists(value):
    """Lists in a handle's answer that the contract leaves unordered, sorted, and the rest as they are."""
    return {**value, "dependents": {read: sorted(found) for read, found in value["dependents"].items()}}


class SchemasValidationConformanceTests(unittest.TestCase):
    """Runs conformance/schemas-validation.json, the cases every schemas package passes."""

    def test_fixture_version(self) -> None:
        self.assertEqual(FIXTURE["kind"], "featurevisor.schemas-validation")
        self.assertEqual(FIXTURE["schemaVersion"], 3)
        self.assertTrue(FIXTURE["cases"])

    def test_every_case(self) -> None:
        for case in FIXTURE["cases"]:
            with self.subTest(case=case["name"]):
                diagnostics: list[str] = []
                f = create_featurevisor({
                    "datafile": {"schemaVersion": "4", "revision": "1", "segments": case.get("segments", {}),
                                 "features": {}, "variables": case.get("variables", {}), "schemas": case["schemas"]},
                    # Errors reach onDiagnostic only at their own level or below.
                    "context": case.get("context", {}), "logLevel": "error",
                    "onDiagnostic": lambda diagnostic: diagnostics.append(diagnostic["code"]),
                })
                s = create_schemas(f)
                expected = sorted(canonical({key: issue[key] for key in ("code", "path", "params", "mutation") if key in issue})
                                  for issue in case["issues"])
                given = copy.deepcopy(case["value"])
                handle = s.get(case["schema"])
                # Twice, so a compiled schema answers as a fresh one does.
                for _ in range(2):
                    result = s.validate(case["schema"], given)
                    self.assertEqual(sorted(portable(issue) for issue in result.issues), expected)
                    if not expected:
                        # What validating answers with is the value as the rules read it, and parse is the same.
                        wanted = case.get("validated", case.get("payload", case["value"]))
                        self.assertEqual(canonical(result.value), canonical(wanted))
                        self.assertEqual(canonical(s.parse(case["schema"], given)), canonical(wanted))
                    if "payload" in case:
                        self.assertEqual(canonical(handle.with_input(given).payload), canonical(case["payload"]))
                # The value given is never changed.
                self.assertEqual(canonical(given), canonical(case["value"]))
                # The error diagnostics the case reports, each once, when it gives them.
                if "diagnostics" in case:
                    self.assertEqual(sorted(diagnostics), sorted(case["diagnostics"]))


class BuiltDatafileTests(unittest.TestCase):
    """conformance/schemas-datafile.json: a datafile the CLI built, with conditions as JSON
    text, against what the JavaScript package answers for it, messages and handle members
    included."""

    datafile = BUILT["datafile"]
    expected = BUILT

    def test_fixture_version(self) -> None:
        self.assertEqual(BUILT["kind"], "featurevisor.schemas-datafile")
        self.assertEqual(BUILT["schemaVersion"], 1)

    def schemas(self, context=None):
        return create_schemas(create_featurevisor({"datafile": self.datafile, "context": context or {}, "logLevel": "fatal"}))

    def test_validates_as_javascript_does(self) -> None:
        for case in self.expected["cases"]:
            with self.subTest(schema=case["schema"], value=case["value"]):
                result = self.schemas(case["context"]).validate(case["schema"], case["value"])
                actual = sorted(canonical({"message": issue.message, "path": list(issue.path), "code": issue.code,
                                           "params": dict(issue.params), "schema": issue.schema,
                                           **({"mutation": issue.mutation} if issue.mutation else {})})
                                for issue in result.issues)
                self.assertEqual(actual, sorted(canonical(issue) for issue in case["issues"]))

    def test_tells_the_same_diagnostics_as_javascript_does(self) -> None:
        fixture = self.expected["diagnostics"]
        self.assertTrue(fixture["cases"])
        for case in fixture["cases"]:
            with self.subTest(schema=case["schema"]):
                told: list[str] = []

                def hear(diagnostic) -> None:
                    if diagnostic["code"].startswith("schema_"):
                        told.append(canonical({key: diagnostic[key] for key in ("level", "code", "details")}))

                f = create_featurevisor({"datafile": fixture["first"], "context": fixture["context"],
                                         "logLevel": "debug", "onDiagnostic": hear})
                s = create_schemas(f)

                def validate():
                    told.clear()
                    issues = s.validate(case["schema"], case["value"]).issues
                    return issues, sorted(told)

                issues, first = validate()
                self.assertEqual(first, sorted(canonical(each) for each in case["first"]))
                self.assertEqual(sorted(canonical({"message": issue.message, "path": list(issue.path), "code": issue.code,
                                                   "params": dict(issue.params), "schema": issue.schema,
                                                   **({"mutation": issue.mutation} if issue.mutation else {})})
                                        for issue in issues),
                                 sorted(canonical(issue) for issue in case["issues"]))
                self.assertEqual(validate()[1], sorted(canonical(each) for each in case["again"]))
                f.set_datafile(fixture["second"])
                self.assertEqual(validate()[1], sorted(canonical(each) for each in case["renewed"]))

    def test_describes_fields_as_javascript_does(self) -> None:
        s = self.schemas()
        sign_up = s.get("signUp")
        business = sign_up.with_input({"accountType": "business"})
        bank = s.get("payment").with_input({"method": "bank", "amount": 5000, "cardToken": "a"})
        membership = s.get("membership").with_input({
            "accountType": "personal", "companyName": "Acme", "nickname": "", "seats": None, "password": "",
            "billing": {"city": 5}, "guests": [{"email": " "}]})
        member_business = s.get("membership").with_input({
            "accountType": "business", "companyName": " Acme ", "nickname": "  ", "billing": {"country": "nl"},
            "guests": [{"email": " "}]})
        booking = s.get("booking")
        booking_street = booking.with_input({"street": "Markt", "guests": [{"idType": "passport"}, {}]})
        order = s.get("order")
        dutch_order = order.with_input({"country": "nl", "payment": "giftCard"},
                                       {"country": "nl", "depositLimit": 500})
        handles = {
            "signUp": sign_up, "accountType": sign_up.field("accountType"), "displayName": sign_up.field("displayName"),
            "taxId": sign_up.field("taxId"), "businessTaxId": business.field("taxId"),
            "newsletter": sign_up.field("newsletter"), "businessNewsletter": business.field("newsletter"),
            "business": business, "checkout": s.get("checkout"), "register": s.get("register"),
            "profile": s.get("profile"), "delivery": s.get("delivery"),
            "deliveryExpress": s.get("delivery").with_input({"country": "nl", "express": True}),
            "payment": s.get("payment"), "paymentIban": s.get("payment").field("iban"), "paymentBank": bank,
            "paymentBankMethod": bank.field("method"), "household": s.get("household"),
            "householdHoliday": s.get("household").field("holiday"),
            "householdMoving": s.get("household").with_input({"moving": True}),
            "membership": membership, "membershipCompany": membership.field("companyName"),
            "membershipBusiness": member_business, "membershipBusinessCompany": member_business.field("companyName"),
            "membershipGuest": member_business.field("guests.0"), "booking": booking,
            "bookingCheckIn": booking.field("checkIn"), "bookingStreet": booking_street,
            "bookingStreetCity": booking_street.field("city"), "bookingStreetGuest": booking_street.field("guests.0"),
            "subscription": s.get("subscription"), "subscriptionReader": s.get("subscription").field("readers[]"),
            "subscriptionNotify": s.get("subscription").field("notify"), "order": order, "dutchOrder": dutch_order,
            "dutchOrderKind": dutch_order.field("documentKind"),
            "membershipBusinessBilling": member_business.field("billing").with_input({"country": "nl", "city": 5}),
            "membershipBilling": s.get("membership").field("billing").with_input({"city": 5}),
            "orderInNl": create_schemas(create_featurevisor({
                "datafile": self.datafile, "context": {"country": "nl"}, "logLevel": "fatal"})).get("order"),
        }
        self.assertEqual(sorted(handles), sorted(self.expected["members"]))
        for name, handle in handles.items():
            with self.subTest(handle=name):
                wanted = self.expected["members"][name]
                actual = sorted_lists(described(handle))
                self.assertEqual(canonical(actual), canonical(sorted_lists(wanted)))

    def test_starts_as_javascript_does(self) -> None:
        for case in self.expected["starts"]:
            with self.subTest(schema=case["schema"], saved=case.get("saved")):
                saved = copy.deepcopy(case.get("saved"))
                handle = self.schemas().get(case["schema"])
                actual = handle.starting_values(saved, context=case["context"])
                self.assertEqual(canonical(actual), canonical(case["startingValues"]))
                # What was saved is as it was, and what comes back shares nothing with the datafile.
                self.assertEqual(canonical(saved), canonical(case.get("saved")))

    def test_reads_form_data_as_javascript_does(self) -> None:
        for case in self.expected["forms"]:
            with self.subTest(schema=case["schema"], data=case["data"]):
                handle = self.schemas().get(case["schema"])
                self.assertEqual(canonical(handle.from_form_data([tuple(pair) for pair in case["data"]])),
                                 canonical(case["value"]))
                # A mapping of names to lists, as parse_qs gives, reads the same where the names' order matters to none.
                grouped: dict[str, list[str]] = {}
                for name, text in case["data"]:
                    grouped.setdefault(name, []).append(text)
                if all(grouped_name_unique(case["data"], name) for name in grouped):
                    self.assertEqual(canonical(handle.from_form_data(grouped)), canonical(case["value"]))

    def test_issues_serialise_and_flatten_as_the_fixture_says(self) -> None:
        for case in self.expected["cases"]:
            with self.subTest(schema=case["schema"], value=case["value"]):
                result = self.schemas(case["context"]).validate(case["schema"], case["value"])
                sort = lambda issues: sorted(canonical(issue) for issue in issues)  # noqa: E731
                self.assertEqual(sort(json.loads(json.dumps([issue.to_dict() for issue in result.issues]))), sort(case["issues"]))
                if result.issues:
                    self.assertEqual(canonical(json.loads(json.dumps(result.flattened.to_dict()))), canonical(case["flattened"]))
                    self.assertEqual(set(result.to_dict()), {"issues"})
                else:
                    self.assertEqual(set(result.to_dict()), {"value"})

    def test_reads_a_raw_body_as_javascript_does(self) -> None:
        for case in self.expected["forms"]:
            with self.subTest(schema=case["schema"], body=case["body"]):
                handle = self.schemas().get(case["schema"])
                self.assertEqual(canonical(handle.from_form_data(case["body"])), canonical(case["value"]))
                self.assertEqual(canonical(handle.from_form_data(case["body"].encode("utf-8"))), canonical(case["value"]))

    def test_merges_a_servers_own_issues(self) -> None:
        for case in self.expected["merged"]:
            with self.subTest(schema=case["schema"]):
                s = self.schemas()
                handle = s.get(case["schema"])
                own = [SchemaIssue.of(extra["path"], extra["code"], extra["message"]) for extra in case["extra"]]
                ordered = order_issues([*own, *s.validate(case["schema"], case["value"]).issues], handle)
                self.assertEqual([[list(issue.path), issue.code] for issue in ordered], case["ordered"])
                self.assertEqual(canonical(flatten_issues(ordered).to_dict()), canonical(case["flattened"]))

    def test_a_far_index_is_judged_alone(self) -> None:
        for case in self.expected["farIndexes"]:
            with self.subTest(field=case["field"]):
                field = self.schemas().get(case["schema"]).with_input(case["input"]).field(case["field"])
                self.assertEqual([canonical(issue.to_dict()) for issue in field.validate(case["value"]).issues],
                                 [canonical(issue) for issue in case["issues"]])

    def test_translates_the_last_step(self) -> None:
        def translate(issue, _info):
            return None if issue.code == "required" else f"{issue.code}|{issue.message}"

        for case in self.expected["translations"]:
            with self.subTest(schema=case["schema"]):
                s = create_schemas(create_featurevisor({"datafile": self.datafile, "logLevel": "fatal"}), translate=translate)
                self.assertEqual([issue.message for issue in s.validate(case["schema"], case["value"]).issues], case["messages"])

    def test_one_handle_follows_each_datafile_with_the_same_revision(self) -> None:
        steps = self.expected["updates"]
        f = create_featurevisor({"datafile": steps[0]["datafile"], "logLevel": "fatal"})
        s = create_schemas(f)
        handle = s.get(steps[0]["schema"])
        for step in steps:
            f.set_datafile(step["datafile"])
            with self.subTest(hash=step["datafile"]["schemas"][step["schema"]]["hash"]):
                self.assertEqual([canonical(issue.to_dict()) for issue in handle.validate(step["value"]).issues],
                                 [canonical(issue) for issue in step["issues"]])

    def test_constants_name_exactly_the_codes_and_kinds(self) -> None:
        names = lambda cls: sorted(value for key, value in vars(cls).items() if key.isupper())  # noqa: E731
        self.assertEqual(names(IssueCode), sorted(self.expected["codes"]["issues"]))
        self.assertEqual(names(RenderAs), sorted(self.expected["codes"]["renderAs"]))

    def test_reads_form_data_under_mutations(self) -> None:
        section = self.expected["formsUnderMutations"]
        for case in section["cases"]:
            with self.subTest(schema=case["schema"], body=case["body"], context=case["context"]):
                s = create_schemas(create_featurevisor({"datafile": section["datafile"], "logLevel": "fatal"}))
                self.assertEqual(canonical(s.get(case["schema"]).from_form_data(case["body"], case["context"])),
                                 canonical(case["value"]))

    def test_a_views_field_runs_the_entries_around_it(self) -> None:
        for case in self.expected["viewFields"]:
            with self.subTest(schema=case["schema"], field=case["field"]):
                field = self.schemas().get(case["schema"]).with_input(case["input"]).field(case["field"])
                self.assertEqual([canonical(issue.to_dict()) for issue in field.validate(case["value"]).issues],
                                 [canonical(issue) for issue in case["issues"]])

    def test_an_open_objects_keys_are_worded_by_their_own_key(self) -> None:
        section = self.expected["openKeys"]
        s = create_schemas(create_featurevisor({"datafile": section["datafile"], "logLevel": "fatal"}))
        for case in section["cases"]:
            with self.subTest(schema=case["schema"], field=case.get("field"), value=case.get("value")):
                handle = s.get(case["schema"])
                if "input" in case:
                    handle = handle.with_input(case["input"])
                if "field" in case:
                    handle = handle.field(case["field"])
                    result = handle.validate(case["value"] if "value" in case else MISSING)
                else:
                    result = handle.validate(case["value"])
                self.assertEqual([canonical(issue.to_dict()) for issue in result.issues],
                                 [canonical(issue) for issue in case["issues"]])

    def test_reads_form_data_by_the_value(self) -> None:
        section = self.expected["byValue"]
        s = create_schemas(create_featurevisor({"datafile": section["datafile"], "logLevel": "fatal"}))
        for case in section["forms"]:
            with self.subTest(schema=case["schema"], body=case["body"]):
                handle = s.get(case["schema"])
                if "input" in case:
                    handle = handle.with_input(case["input"])
                value = handle.from_form_data(case["body"])
                self.assertEqual(canonical(value), canonical(case["value"]))
                self.assertEqual([canonical(issue.to_dict()) for issue in handle.validate(value).issues],
                                 [canonical(issue) for issue in case["issues"]])

    def test_describes_fields_by_the_value(self) -> None:
        section = self.expected["byValue"]
        for case in section["fields"]:
            with self.subTest(schema=case["schema"], field=case["field"]):
                s = create_schemas(create_featurevisor({"datafile": section["datafile"], "context": case["context"],
                                                        "logLevel": "fatal"}))
                handle = s.get(case["schema"])
                if "input" in case:
                    handle = handle.with_input(case["input"])
                if case["field"]:
                    handle = handle.field(case["field"])
                found = described(handle)
                self.assertEqual(found["path"], case["path"])
                self.assertEqual(found["renderAs"], case["renderAs"])
                self.assertEqual(canonical(found["constraints"]), canonical(case["constraints"]))
                self.assertEqual(canonical(found["annotations"]), canonical(case["annotations"]))
                self.assertEqual(sorted(found["reads"]), sorted(case["reads"]))
                self.assertEqual(canonical({read: sorted(found["dependents"][read]) for read in found["dependents"]}),
                                 canonical({read: sorted(each) for read, each in case["dependents"].items()}))
                self.assertEqual({"required": sorted(found["progress"]["required"]), "missing": sorted(found["progress"]["missing"])},
                                 {"required": sorted(case["progress"]["required"]), "missing": sorted(case["progress"]["missing"])})
                if "value" in case:
                    self.assertEqual([canonical(issue.to_dict()) for issue in handle.validate(case["value"]).issues],
                                     [canonical(issue) for issue in case["issues"]])

    def test_lists_the_dependents_of_a_change_by_the_value(self) -> None:
        section = self.expected["byValue"]
        s = create_schemas(create_featurevisor({"datafile": section["datafile"], "logLevel": "fatal"}))
        for case in section["dependents"]:
            with self.subTest(schema=case["schema"], path=case["path"]):
                self.assertEqual(sorted(s.get(case["schema"]).dependents(case["path"])), sorted(case["dependents"]))

    def test_starts_by_the_value(self) -> None:
        section = self.expected["byValue"]
        s = create_schemas(create_featurevisor({"datafile": section["datafile"], "logLevel": "fatal"}))
        for case in section["starts"]:
            with self.subTest(schema=case["schema"], saved=case["saved"]):
                self.assertEqual(canonical(s.get(case["schema"]).starting_values(copy.deepcopy(case["saved"]))),
                                 canonical(case["startingValues"]))

    def test_a_datafile_that_keeps_its_revision_reaches_the_version(self) -> None:
        for case in [self.expected["keptRevision"]]:
            steps = case["steps"]
            f = create_featurevisor({"datafile": steps[0]["datafile"], "context": case["context"], "logLevel": "fatal"})
            s = create_schemas(f)
            handle = s.get(case["schema"])
            before = handle.version
            for step in steps:
                f.set_datafile(step["datafile"])
                with self.subTest(schema=case["schema"], changed=step["versionChanged"]):
                    self.assertEqual(handle.version != before, step["versionChanged"])
                    before = handle.version
                    self.assertEqual({name: each.to_dict() for name, each in handle.field_constraints.items()}, step["constraints"])
                    self.assertEqual([canonical(issue.to_dict()) for issue in handle.validate(case["value"]).issues],
                                     [canonical(issue) for issue in step["issues"]])

    def test_runs_checks_in_code_as_javascript_does(self) -> None:
        section = self.expected["checks"]
        for index, case in enumerate(section["cases"]):
            with self.subTest(index=index, schema=case["schema"], value=case["value"]):
                asked: list = []

                def told(key, answer):
                    def ask(given, _info):
                        asked.append([key, given])
                        return answer
                    return ask

                s = create_schemas(create_featurevisor({"datafile": section["datafile"], "logLevel": "fatal"}))
                handle = s.get(case["schema"], refine=[
                    Refinement(key=each["key"], path=each["path"], reads=each.get("reads", ()),
                               message=each.get("message"), check=told(each["key"], each["answer"]))
                    for each in case["refine"]
                ], option_sources=[
                    OptionSource(key=each["key"], path=each["path"], reads=each.get("reads", ()),
                                 message=each.get("message"),
                                 # One that says nothing of finding only searches.
                                 **({"lookup": told(each["key"], "found" if each["finds"] else None)}
                                    if "finds" in each else {"search": lambda _query, _info: []}))
                    for each in case["optionSources"]
                ])
                one = handle.with_input(case["input"]) if "input" in case else handle
                if "field" in case:
                    one = one.field(case["field"])
                result = one.validate(case["value"])
                self.assertEqual([canonical(issue.to_dict()) for issue in result.issues],
                                 [canonical(issue) for issue in case["issues"]])
                self.assertEqual(sorted(map(canonical, asked)), sorted(map(canonical, case["asked"])))
                self.assertEqual(sorted(handle.reads), sorted(case["reads"]))
                for path, dependents in case["dependents"].items():
                    self.assertEqual(handle.dependents(path), dependents, path)

    def test_writes_a_path_as_the_reader_reads_it(self) -> None:
        for case in self.expected["paths"]:
            with self.subTest(schema=case["schema"], field=case["field"]):
                handle = self.schemas().get(case["schema"]).field(case["field"])
                self.assertEqual((handle.path, handle.name), (case["path"], case["name"]))


def grouped_name_unique(data, name) -> bool:
    return [each for each, _ in data].count(name) == 1


def unordered_issues(issues):
    """Issues as their canonical texts, sorted, since the contract leaves them unordered."""
    return sorted(canonical(issue) for issue in issues)


def recorded_issues(issues):
    """Issues as schemas-agreement.json records them, without the schema they are of."""
    return unordered_issues({"message": issue.message, "path": list(issue.path), "code": issue.code,
                             "params": dict(issue.params),
                             **({} if issue.mutation is None else {"mutation": issue.mutation})}
                            for issue in issues)


def value_at(value, path):
    """What a value holds at a field's path, or MISSING."""
    for step in path.split("."):
        if isinstance(value, dict):
            value = value.get(step, MISSING)
        elif isinstance(value, list) and step.isdigit() and int(step) < len(value):
            value = value[int(step)]
        else:
            return MISSING
    return value


class AgreementTests(unittest.TestCase):
    """conformance/schemas-agreement.json: random schemas and values with the answers of the JavaScript package.
    Point FEATUREVISOR_SCHEMAS_AGREEMENT at a longer file, from scripts/generate-schemas-agreement-conformance.mjs,
    to run it instead."""

    def test_every_case(self) -> None:
        path = os.environ.get("FEATUREVISOR_SCHEMAS_AGREEMENT") or str(ROOT / "conformance" / "schemas-agreement.json")
        fixture = json.loads(Path(path).read_text())
        self.assertEqual((fixture["kind"], fixture["schemaVersion"]), ("featurevisor.schemas-agreement", 2))
        self.assertTrue(fixture["cases"])
        for index, case in enumerate(fixture["cases"]):
            f = create_featurevisor({
                "datafile": {"schemaVersion": "4", "revision": "1", "segments": fixture["segments"], "features": {},
                             "variables": fixture["variables"], "schemas": case["schemas"]},
                "context": case["context"], "logLevel": "fatal"})
            handle = create_schemas(f).get("form")
            self.assertEqual(sorted(handle.reads), sorted(case["reads"]), f"case {index} reads")
            for position, expected in enumerate(case["values"]):
                self.check_value(handle, expected, (f"case {index} value {position}\n{json.dumps(case['schemas'])}\n"
                                                    f"{json.dumps(case['context'])}\n{json.dumps(expected['value'])}"))

    def check_value(self, handle, expected, where) -> None:
        def same(actual, wanted, what):
            self.assertEqual(canonical(actual), canonical(wanted), f"{where}\n{what}")

        value = copy.deepcopy(expected["value"])
        view = handle.with_input(value)
        result = handle.validate(value)
        self.assertEqual(recorded_issues(result.issues), unordered_issues(expected["issues"]), f"{where}\nissues")
        if result.issues:
            flat, wanted = flatten_issues(result.issues).to_dict(), expected["flat"]
            self.assertEqual(sorted(flat["formErrors"]), sorted(wanted["formErrors"]), f"{where}\nform errors")
            same({name: sorted(found) for name, found in flat["fieldErrors"].items()},
                 {name: sorted(found) for name, found in wanted["fieldErrors"].items()}, "field errors")
            places = [list(issue.path) for issue in order_issues(result.issues, view)]
            same([place for at, place in enumerate(places) if at == 0 or place != places[at - 1]],
                 expected["ordered"], "ordered")
        else:
            same(result.value, expected["validated"], "validated")
        same(value, expected["value"], "the value given")
        same(view.payload, expected["payload"], "payload")
        same(view.progress.to_dict(), expected["progress"], "progress")
        same(handle.starting_values(value), expected["startingValues"], "starting values")
        same(handle.from_form_data([tuple(pair) for pair in expected["post"]]), expected["posted"], "posted")
        for path, wanted in expected["fields"].items():
            field = view.field(path)
            found = described(field)
            answers = {name: found[name] for name in ("annotations", "constraints", "options", "renderAs", "excluded")}
            # The fixture holds only what says something.
            answers = {name: each for name, each in answers.items()
                       if each is not None and each is not False and each != {} and each != []}
            same(answers, {name: each for name, each in wanted.items() if name not in ("dependents", "issues")},
                 f"field {path}")
            self.assertEqual(sorted(handle.dependents(path)), sorted(wanted.get("dependents", [])),
                             f"{where}\nfield {path} dependents")
            self.assertEqual(recorded_issues(field.validate(value_at(value, path)).issues),
                             unordered_issues(wanted.get("issues", [])), f"{where}\nfield {path} issues")


if __name__ == "__main__":
    unittest.main()
